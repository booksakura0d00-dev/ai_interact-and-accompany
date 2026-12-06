"""Local guidance for presentation requests about an already resolved task."""
from dataclasses import dataclass
import re
from typing import Literal

from app.integrations.knowledge.text import split_sentences
from app.schemas.intent import IntentResult
from app.schemas.knowledge import KnowledgeResult, Source

GuidanceRequest = Literal["simplify", "blocked"]
_SIMPLIFY = re.compile(
    r"(?:你|您)?(?:能不能|能|可不可以|可以|请|麻烦)?(?:帮我|给我|跟我)?"
    r"再?(?:(?:说|讲|解释|教)(?:得|的)?再?)?(?:简单|通俗|慢)(?:一?点儿?|一些)?(?:好吗|行吗|吗|呢|吧)?"
)
_REFERENCE = r"(?:这个功能|那个功能|这个选项|那个选项|这个设置|那项设置|这个菜单|这个入口|设置|刚才的功能|这一步|那一步|上一步|刚才说的)"
_BLOCKED = re.compile(
    r"(?:如果|要是)?(?:我)?(?:还是|一直|怎么也|仍然)?"
    rf"(?:(?:找不到|没找到|看不到|没看到|不会找){_REFERENCE}?(?:了|的话)?(?:该)?(?:怎么办|怎么弄|怎么做|呢|啊)?"
    rf"|{_REFERENCE}(?:找不到|看不到|没有)(?:了|的话)?(?:怎么办|呢)?"
    rf"|{_REFERENCE}(?:应该)?(?:怎么操作|怎么做|怎么办|怎么弄)(?:呢)?)"
)
_PREFACE = re.compile(r"(?:我年纪大了|我是老人|我眼睛不太好|我?不太会找设置|我?有点看不懂|我?没太听懂|我?不太懂)")
_DEVICES = (
    ("华为手机", re.compile(r"华为|Huawei", re.I)),
    ("iPhone", re.compile(r"苹果手机|(?<![A-Za-z])iPhone(?![A-Za-z])", re.I)),
    ("三星手机", re.compile(r"三星|Samsung", re.I)),
    ("小米手机", re.compile(r"小米手机|红米|Xiaomi|Redmi", re.I)),
    ("OPPO 手机", re.compile(r"OPPO", re.I)),
    ("vivo 手机", re.compile(r"vivo", re.I)),
    ("安卓手机", re.compile(r"安卓|Android", re.I)),
)
_TOPICS = (
    ("调大字体", re.compile(r"字体|字号|文字大小|大字|显示大小")),
    ("调整音量", re.compile(r"音量|声音大小")),
    ("屏幕朗读", re.compile(r"屏幕朗读|读屏|旁白|TalkBack|VoiceOver", re.I)),
)
_STEP = re.compile(r"^(?:先|在|从|然后)?(?:打开|进入|点击|轻点|选择|找到|拖动|按下|在|从)")


def guidance_request(text: str) -> GuidanceRequest | None:
    """Match only clauses that ask for guidance, never explicit new tasks."""
    request: GuidanceRequest | None = None
    for clause in filter(None, re.split(r"[，,。！？!?；;\s]+", text.strip())):
        if _SIMPLIFY.fullmatch(clause):
            request = "simplify"
        elif _BLOCKED.fullmatch(clause):
            request = "blocked"
        elif not _PREFACE.fullmatch(clause):
            return None
    return request


def device_name(text: str) -> str | None:
    named = [name for name, pattern in _DEVICES if pattern.search(text)]
    specific = [name for name in named if name != "安卓手机"]
    if specific:
        if "iPhone" in specific and "安卓手机" in named:
            return None
        return specific[0] if len(specific) == 1 else None
    return named[0] if named else None


@dataclass
class GuidanceContext:
    intent: IntentResult
    evidence: KnowledgeResult
    device: str | None

    @property
    def topics(self) -> tuple[str, ...]:
        return tuple(label for label, pattern in _TOPICS if pattern.search(self.intent.query or ""))

    @property
    def goal(self) -> str:
        if self.topics == ("调大字体",):
            return f"把{self.device or '手机'}上的字调大"
        if len(self.topics) == 1:
            return f"在{self.device or '手机'}上{self.topics[0]}"
        return "刚才这个问题"

    def _source_device(self, source: Source) -> str | None:
        if self.evidence.provider_kind == "curated" and source.snippet.startswith("适用范围："):
            return device_name(source.snippet.partition("。")[0]) or device_name(source.title)
        return device_name(source.title)

    def only_other_devices(self) -> bool:
        if not self.device or not self.topics or not self.evidence.results:
            return False
        source_devices = [self._source_device(source) for source in self.evidence.results]
        # A generic Android source can apply to a named Android device. Mixed or
        # unspecified sources are not enough to assert a mismatch.
        compatible = {None, self.device}
        if self.device != "iPhone":
            compatible.add("安卓手机")
        if self.device == "安卓手机":
            return all(device == "iPhone" for device in source_devices)
        return all(device not in compatible for device in source_devices)

    def first_question(self) -> str | None:
        if self.device and len(self.topics) == 1:
            return f"您想{self.goal}。我暂时没有找到适用于这部手机的可靠操作资料。您现在在手机桌面吗？"
        return None

    def next_message(self, request: GuidanceRequest) -> tuple[str, KnowledgeResult | None]:
        if len(self.topics) > 1:
            return f"我们一步一步来。您想先处理{'还是'.join(self.topics)}？", None
        if request == "simplify":
            step = self._supported_step()
            if step:
                text, index = step
                return f"我们继续{self.goal}。先做一步：{text}（来源 {index}）", self.evidence
            if self.topics:
                return f"我们慢慢来，还是{self.goal}。您现在能看到写着「设置」的图标吗？", None
            return "我们接着说刚才的问题。您想让我先讲清楚哪一步？", None
        return f"找不到也没关系。我们继续{self.goal}。先停在现在这一页，您能告诉我屏幕上认得的一个词吗？", None

    def _supported_step(self) -> tuple[str, int] | None:
        if not self.topics:
            return None
        # Read only a complete, short action from the original source. A known
        # device needs an explicitly matching source, not a generic menu guess.
        topic_pattern = next(pattern for name, pattern in _TOPICS if name == self.topics[0])
        for index, source in enumerate(self.evidence.results, 1):
            source_device = self._source_device(source)
            if self.device and source_device != self.device:
                continue
            curated_step = self.evidence.provider_kind == "curated" and any(
                excerpt.source_index == index and excerpt.text == source.snippet
                for excerpt in self.evidence.partial_excerpts
            )
            for sentence in split_sentences(source.snippet, min_len=1, split_semicolon=True):
                if self.device and device_name(sentence) not in {None, self.device}:
                    continue
                if (len(sentence) <= 85 and sentence.endswith(("。", "！", "!", "；", ";"))
                        and _STEP.match(sentence) and (curated_step or topic_pattern.search(sentence))):
                    return sentence, index
        return None
