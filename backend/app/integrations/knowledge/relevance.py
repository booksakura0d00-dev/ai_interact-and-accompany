"""Rank Zhihu excerpts by evidence for the requested task."""
from dataclasses import dataclass
import re

from app.schemas.knowledge import SourceExcerpt

from .models import Source
from .ranking import canonical_url, domain_of
from .text import clean_text, query_tokens, split_sentences


@dataclass(frozen=True)
class Topic:
    name: str
    terms: re.Pattern[str]
    actions: re.Pattern[str]


_GUIDE = r"打开|进入|选择|轻点|点击|滑块|长按|按住|按下|切换|在.{0,14}(?:设置|菜单|键盘)|设置.{0,8}选项|调到|调至"
_TITLE_GUIDE = re.compile(r"如何|怎么|教程|步骤|指南|设置方法|怎么办")


def _topic(name: str, terms: str, actions: str = _GUIDE) -> Topic:
    return Topic(name, re.compile(terms, re.I), re.compile(actions, re.I))


_TOPICS = (
    _topic("字体放大", r"字体(?:大小|放大|调大|调整|设置)|调大.{0,4}字体|放大.{0,4}字体|字号|显示大小|文字(?:大小|放大)|文本大小|大字号"),
    _topic("屏幕朗读", r"屏幕(?:朗读|阅读器)|读屏|TalkBack|无障碍朗读|旁白|语音反馈|朗读屏幕"),
    _topic("手机选购", r"手机(?:选购|购买|推荐)|(?:选购|购买|推荐|挑选|买什么).{0,8}手机|(?:怎么|如何)选.{0,5}手机",
           r"预算|价位|价格|对比|挑选|续航|售后|保修|系统更新|对照"),
    _topic("社区活动通知", r"社区活动|社区.{0,8}(?:活动通知|活动公告)|居民活动|活动公告|活动通知",
           r"查询|查看|公示|发布|报名|举办|将于|时间|地点|张贴"),
    _topic("健康讲座", r"(?:社区|居民)?健康讲座|健康知识讲座|健康科普讲座",
           r"何时|几点|预约|时间|地点|报名|举办|举行|将于|周[一二三四五六日天]"),
    _topic("手机音量", r"手机音量|媒体音量|铃声音量|音量键|调(?:大|高).{0,4}音量|声音大小"),
    _topic("语音输入", r"语音输入|语音转文字|语音打字|语音键盘|语音听写|语音识别输入|键盘.{0,5}听写",
           _GUIDE + r"|麦克风按钮|说出.{0,6}(?:文字|内容)|按.{0,3}麦克风"),
)
_BACKGROUND = query_tokens("手机 老年人 老人 长辈 父母 适老化 智能手机 安卓手机 如何 怎么 相关 功能 使用 用户 查询 建议")
_ANDROID = re.compile(r"安卓|\bandroid\b", re.I)
_IOS = re.compile(r"苹果|\bios\b|\biphone\b", re.I)


def _detect(query: str) -> tuple[Topic, ...]:
    topics = tuple(topic for topic in _TOPICS if topic.terms.search(query))
    if not topics and re.search(r"手机.{0,4}字体|字体.{0,4}手机", query):
        return (_TOPICS[0],)
    return topics


def requested_topic_names(query: str) -> list[str]:
    return [topic.name for topic in _detect(query)]


def zhihu_query(query: str, limit: int) -> tuple[str, int]:
    """Give multi-topic retrieval more candidates from the same single request."""
    topics = _detect(query)
    if len(topics) < 2:
        return query, limit
    anchors = " ".join(topic.name for topic in topics)
    # Keep device, platform, and any other constraints from the intent query.
    return f"{anchors} {query}"[:2000], 10


def _supports_terms(topic: Topic, text: str) -> bool:
    hits = list(topic.terms.finditer(text))
    if topic.name == "屏幕朗读" and hits and all(hit.group() == "语音反馈" for hit in hits):
        return bool(re.search(r"无障碍|读出|朗读|焦点|屏幕", text))
    return bool(hits)


def _score(topic: Topic, source: Source) -> int:
    title_hit = _supports_terms(topic, source.title)
    title_guide = title_hit and bool(topic.actions.search(source.title) or _TITLE_GUIDE.search(source.title))
    sentences = split_sentences(source.snippet, min_len=1, split_semicolon=True)
    snippet_hits = [sentence for sentence in sentences if _supports_terms(topic, sentence)]
    if any(topic.actions.search(sentence) for sentence in snippet_hits):
        return 4 + 2 * title_guide + title_hit
    if title_guide and snippet_hits:
        return 2
    return 0


def _generic_score(source: Source, wanted: set[str]) -> int:
    title_hits = wanted & query_tokens(source.title)
    excerpt_hits = wanted & query_tokens(source.snippet)
    if max(len(title_hits), len(excerpt_hits)) < 2:
        return 0
    return 2 * len(title_hits) + len(excerpt_hits)


@dataclass
class SearchRanking:
    sources: list[Source]
    missing_topics: list[str]
    coverage_notice: str | None = None
    partial_excerpts: tuple[SourceExcerpt, ...] = ()


def _partial_excerpts(
    sources: list[Source], topics: tuple[Topic, ...], source_coverage: list[frozenset[str]], missing: list[str],
) -> tuple[SourceExcerpt, ...]:
    excerpts = []
    for index, (source, covered) in enumerate(zip(sources, source_coverage), 1):
        selected = [topic for topic in topics if topic.name in covered]
        excluded = [topic for topic in topics if topic.name in missing]
        for sentence in split_sentences(source.snippet, min_len=1, split_semicolon=True):
            excluded_terms = any(_supports_terms(topic, sentence) for topic in excluded)
            voiceover_without_coverage = "屏幕朗读" in missing and "voiceover" in sentence.lower()
            if sentence.endswith(("…", "...")) or excluded_terms or voiceover_without_coverage:
                continue
            if any(_supports_terms(topic, sentence) and topic.actions.search(sentence) for topic in selected):
                excerpts.append(SourceExcerpt(source_index=index, text=sentence))
    return tuple(excerpts)


def rank_zhihu(sources: list[Source], query: str, limit: int) -> SearchRanking:
    topics = _detect(query)
    wanted = query_tokens(clean_text(query)) - _BACKGROUND
    android, ios = bool(_ANDROID.search(query)), bool(_IOS.search(query))
    candidates = []
    for source in sources:
        identity = canonical_url(source.url)
        if identity is None:
            continue
        if android != ios:
            text = f"{source.title} {source.snippet}"
            opposite, matching = (_IOS, _ANDROID) if android else (_ANDROID, _IOS)
            if opposite.search(text) and not matching.search(text):
                continue
        minimum = 4 if len(topics) > 1 else 2
        scores = {topic.name: score for topic in topics if (score := _score(topic, source)) >= minimum}
        score = sum(scores.values()) if topics else _generic_score(source, wanted)
        if score:
            candidates.append((source, identity, frozenset(scores), score))

    # Compare evidence strength within each level of uncovered-topic gain. Keep upstream order for ties.
    retained = []
    seen = set()
    source_coverage: list[frozenset[str]] = []
    domain_counts: dict[str, int] = {}
    covered: set[str] = set()
    for _ in range(limit):
        choices = [row for row in candidates if row[1] not in seen and domain_counts.get(domain_of(row[0].url), 0) < 2]
        if not choices:
            break
        source, identity, matching, _score_sum = max(choices, key=lambda row: (len(row[2] - covered), row[3]))
        domain = domain_of(source.url)
        retained.append(source)
        seen.add(identity)
        domain_counts[domain] = domain_counts.get(domain, 0) + 1
        covered.update(matching)
        source_coverage.append(matching)

    missing = [topic.name for topic in topics if topic.name not in covered]
    notice = None
    if retained and len(topics) > 1:
        present = "、".join(topic.name for topic in topics if topic.name in covered)
        by_source = "，".join(
            f"来源 {index} 对应{'、'.join(topic.name for topic in topics if topic.name in supported)}"
            for index, supported in enumerate(source_coverage, 1)
        )
        notice = f"检索覆盖{present}。{by_source}。"
        if missing:
            notice = f"检索仅覆盖{present}；未找到{'、'.join(missing)}的可靠资料。{by_source}。"
    excerpts = _partial_excerpts(retained, topics, source_coverage, missing) if missing else ()
    return SearchRanking(retained, missing, notice, excerpts)
