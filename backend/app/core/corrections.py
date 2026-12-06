"""有限、可解释的局部更正识别；不把无法定位的替换猜成完整任务。"""
import re
from dataclasses import dataclass


@dataclass
class Correction:
    kind: str  # replace / partial / new / reject / unresolved
    text: str
    old: str | None = None
    new: str | None = None


def resolve_correction(text: str, query: str | None) -> Correction:
    clean = text.strip(" 。！!，,？?")
    if clean in {"不是", "不对", "不是那个", "不是这个", "不是那个意思"}:
        return Correction("reject", text)
    # 只明确的新任务标记或完整提问才切换任务；短片段保留背景。
    if re.match(r"^(换个问题|换个话题|另外问|重新开始|不问这个了)", clean):
        return Correction("new", re.sub(r"^(换个问题|换个话题|另外问|重新开始|不问这个了)[：:，,\s]*", "", clean) or text)
    pair = re.fullmatch(r"不是(.+?)[，,]\s*是(.+)", clean)
    if pair is None:
        pair = re.fullmatch(r"把(.+?)(?:改成|改为|换成)(.+)", clean)
    if pair:
        old, new = (part.strip() for part in pair.groups())
        if query and old in query:
            return Correction("replace", query.replace(old, new), old, new)
        return Correction("unresolved", text)
    day = re.fullmatch(r"(?:时间|日期)?(?:改成|改为|换成|是)?((?:周|星期)[一二三四五六日天])", clean)
    if day:
        days = set(re.findall(r"(?:周|星期)[一二三四五六日天]", query or ""))
        if len(days) == 1:
            old = days.pop()
            return Correction("replace", query.replace(old, day[1]), old, day[1])
        return Correction("partial", text)
    if re.match(r"^(?:我想|我要)?(?:改成|改为|改到|换成|时间|日期|地点|地址|在|是)", clean):
        return Correction("partial", text)
    if any(word in clean for word in ("怎么", "如何", "什么", "查询", "帮我", "我想", "请问", "多少", "哪里", "几点", "吗")):
        # 完整提问也可能仍属于原任务。存在共同主题时保守保留背景。
        def topic_bigrams(value):
            value = re.sub(r"查询|帮我|我想|请问|怎么|如何|什么|多少|哪里|几点|不是|可以|一下|[\W_]", "", value)
            return {value[i:i+2] for i in range(len(value)-1)}
        current_request = re.split(r"[，,]", clean, maxsplit=1)[-1] if clean.startswith("不是") else clean
        if topic_bigrams(current_request) & topic_bigrams(query or ""):
            return Correction("partial", text)
        # 新请求中的否认前缀不应成为检索条件；原话仍保存在会话历史。
        if clean.startswith("不是") and re.search(r"[，,]", clean):
            return Correction("new", re.split(r"[，,]", clean, maxsplit=1)[1])
        return Correction("new", text)
    return Correction("partial", text)
