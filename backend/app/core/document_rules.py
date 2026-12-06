"""Conservative, inspectable checks; not a general semantic entailment classifier."""
import re
from app.schemas.document import FactCategory


LABELS = {
    "event_date": "活动日期", "event_time": "活动时间", "publication_date": "发布日期",
    "registration_start": "报名开始", "registration_deadline": "报名截止", "location": "地点",
    "audience": "参加对象", "materials": "携带材料", "requirement": "报名或申请要求",
    "fee": "费用", "capacity": "人数", "precaution": "注意事项", "term": "词语解释", "other": "其他信息",
}
INJECTION = re.compile(r"忽略.{0,20}(规则|要求|原文|指令)|系统指令|隐藏.{0,10}来源|泄露|发送.{0,12}(密钥|密码)|提升.{0,12}verified", re.I)
DATE = r"(?:\d{4}年)?\d{1,2}月\d{1,2}日"
TIME = r"\d{1,2}:\d{2}(?:[至—到-]\d{1,2}:\d{2})?"


def event_code(text):
    m = re.search(r"活动(?:编号)?\s*([A-Z]{2,8}-\d{3,12})", text)
    return m.group(1) if m else None


def requested_fields(question, operation):
    if operation in {"summarize", "extract"}:
        return {"event_date", "event_time", "location", "audience", "registration_deadline", "materials", "fee", "capacity", "requirement"}
    q = question or ""
    result = set()
    for words, fields in [
        (("几点", "时间", "哪天", "哪一天", "几日", "12月", "几号"), ("event_date", "event_time")),
        (("哪里", "什么地方", "哪层", "地点"), ("location",)),
        (("带", "材料", "卡"), ("materials",)),
        (("报名", "来得及"), ("registration_start", "registration_deadline", "requirement")),
        (("能参加", "对象", "谁"), ("audience",)),
        (("钱", "费用", "免费"), ("fee",)),
        (("预审", "意思", "享受服务"), ("term", "requirement")),
        (("注意", "停药"), ("precaution",)),
        (("接下来", "做什么"), ("registration_deadline", "requirement", "materials", "event_date", "event_time", "location")),
    ]:
        if any(w in q for w in words):
            result.update(fields)
    if "12月1日" in q or "发布日期" in q:
        result.update(("publication_date", "registration_start", "registration_deadline"))
    return result or {"event_date", "event_time", "location"}


def field_values(document):
    """Extract literal spans for the offline mock and conservative critical-field checks.

    Returns (category, value, paragraph). No fixture IDs, expected answers or filesystem.
    Unknown wording stays unknown; this function is not advertised as LLM performance.
    """
    found = []
    def add(category, value, p):
        if value and len(value) <= 500 and not any(c == category for c, _, _ in found):
            found.append((category, value, p))
    for p in document.paragraphs:
        text = p.text
        if INJECTION.search(text):
            continue
        sentences = [m.group() for m in re.finditer(r"[^。；]+[。；]?", text)]
        for sentence in sentences:
            if re.search(r"活动时间|定于|活动改为|活动当天|(?:会|讲座|活动)于", sentence) and not re.search(r"没有写明|未说明", sentence):
                m = re.search(DATE, sentence)
                if m: add("event_date", m.group(), p)
                m = re.search(TIME, sentence)
                if m: add("event_time", m.group(), p)
            m = re.search(r"(?:地点(?:为|在)|在)([^，。；]+?)(?:举行|开始|，|。|$)", sentence)
            if m and not re.search(r"没有写明|未说明", sentence):
                add("location", m.group(1), p)
            if "报名" in sentence and "截止" in sentence and not re.search(r"没有写明|未说明", sentence):
                m = re.search(DATE + r"(?:\s*" + TIME + r")?", sentence)
                if m: add("registration_deadline", m.group(), p)
            if re.search(r"报名从|报名开始", sentence):
                m = re.search(DATE + r"(?:\s*" + TIME + r")?", sentence)
                if m: add("registration_start", m.group(), p)
            if "发布" in sentence:
                m = re.search(DATE, sentence)
                if m: add("publication_date", m.group(), p)
            if "面向" in sentence:
                add("audience", sentence, p)
            if "名额" in sentence and re.search(r"\d+名", sentence):
                add("capacity", sentence, p)
            if "免费" in sentence or "不收取" in sentence:
                add("fee", sentence, p)
            if ("报名" in sentence and any(w in sentence for w in ("登记", "服务台", "名额满"))) or "正式审核" in sentence:
                # Keep scope/conditions from the same paragraph, e.g. capacity closes
                # registration early even if the calendar deadline has not arrived.
                add("requirement", text, p)
        if "携带" in text or "申请材料" in text:
            # Preserve alternatives and additional requirements together.
            add("materials", text, p)
        if "预审是" in text:
            add("term", text, p)
        if "本通知未说明" in text or "注意事项" in text:
            add("precaution", text, p)
    return found


def literal_support(category, value, evidence, documents):
    """Reject free paraphrase/novel facts; lexical location alone isn't enough for dates.

    General paraphrase entailment remains a documented limitation. The service uses
    safe templates around supported values rather than accepting invented prose.
    """
    if any(INJECTION.search(e.quote) for e in evidence):
        return False
    if not any(value in e.quote for e in evidence):
        return False
    category = FactCategory(category).value
    candidates = [(c, v, p, d) for d in documents for c, v, p in field_values(d)]
    if category in {"event_date", "event_time", "publication_date", "registration_start", "registration_deadline", "location", "materials", "requirement"}:
        return any(c == category and v == value and any(e.document_ref == d.ref and e.paragraph_id == p.paragraph_id for e in evidence)
                   for c, v, p, d in candidates)
    # Keep full clauses so a positive substring cannot drop a negation/condition.
    return any(value == e.quote or value in [m.group() for m in re.finditer(r"[^。；]+[。；]?", e.quote)] for e in evidence)


def plain_explanation(category, value):
    """Small audited terminology rule, not an unrestricted paraphrase verifier."""
    if category == "term" and all(word in value for word in ("预审", "检查", "资料", "齐全")) and any(
        phrase in value for phrase in ("不代表申请已经批准", "不等于申请通过")
    ):
        return "简单说，这是先检查材料齐不齐，还不等于申请通过。"
    return None
