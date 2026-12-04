"""高风险识别与提示文案。

边界（分工方案第 4 节）：知识服务不提供确定性诊断、用药指令或投资建议；
识别到高风险问题时，回答必须引导核实并寻求专业帮助。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .models import RiskAssessment
from .text import clean_text

HIGH = "high"
CAUTION = "caution"

_LEVEL_ORDER = {"none": 0, "caution": 1, "high": 2}


@dataclass(frozen=True)
class RiskRule:
    category: str
    label: str
    level: str
    pattern: re.Pattern[str]


_RAW_RULES: tuple[tuple[str, str, str, str], ...] = (
    (
        "fraud",
        "钱款与账户安全",
        HIGH,
        r"转账|汇款|打款|验证码|安全账户|资金审查|刷单|中奖|退税|冒充|公检法|洗钱|"
        r"冻结|解冻|涉案|通缉|客服退款|陌生链接",
    ),
    (
        "medication",
        "用药安全",
        HIGH,
        r"吃多少|几片|剂量|停药|换药|加量|减量|吃什么药|用什么药|用药|副作用|"
        r"抗生素|降压药|降糖药|安眠药|止痛药|保健品能治",
    ),
    (
        "diagnosis",
        "疾病判断",
        HIGH,
        r"是不是.{0,8}(癌|肿瘤|中风|心梗|脑梗|痴呆)|确诊|能治好|要不要手术|化疗|放疗|"
        r"需要住院吗|还能活多久",
    ),
    (
        "medical",
        "健康与就医",
        CAUTION,
        r"高血压|糖尿病|血糖|血压|心脏|冠心病|疫苗|头晕|失眠|便秘|关节|骨质疏松|"
        r"白内障|耳背|听力|记忆|体检|挂号|看病|医院",
    ),
    (
        "finance",
        "理财与借贷",
        CAUTION,
        r"理财|收益率|投资|贷款|利率|退保|保险收益|股票|基金|存款|以房养老",
    ),
    (
        "policy",
        "社保与政策办理",
        CAUTION,
        r"养老金|退休金|医保|报销|补贴|社保|资格认证|长护险|低保|高龄津贴|"
        r"就医|备案|异地|挂号|退休",
    ),
    (
        "legal",
        "法律与家庭事务",
        CAUTION,
        r"起诉|遗嘱|继承|离婚|赡养|合同|维权|公证",
    ),
)

RULES: tuple[RiskRule, ...] = tuple(
    RiskRule(category, label, level, re.compile(pattern))
    for category, label, level, pattern in _RAW_RULES
)

_MEDICAL_CATEGORIES = {"medication", "diagnosis"}

_HIGH_NOTICE_MEDICAL = (
    "这个问题涉及{labels}。我只能讲一般情况，不能代替医生诊断，也不能替你判断该吃什么药、吃多少。"
    "请把正在吃的药和检查结果带给医生看，或让家人陪同去社区卫生服务中心、医院核实。"
)
_HIGH_NOTICE_MONEY = (
    "这个问题涉及{labels}。先不要转账、不要汇款，也不要把验证码告诉任何人。"
    "AI 不能代替银行或警方的正式答复：先挂断电话，和家人商量，必要时拨打 110 或 12345 核实。"
)
_HIGH_NOTICE_BOTH = (
    "这个问题涉及{labels}。我只能讲一般情况，不能代替医生、银行或警方的正式答复。"
    "涉及钱款的先不要转账，涉及用药的把药带给医生看，并让家人陪同核实。"
)
_CAUTION_NOTICE = "下面这些信息供你了解，具体办理请以当地官方渠道和专业人员的答复为准。"


def assess(query: str) -> RiskAssessment:
    """识别问题中的高风险话题；返回最高等级、全部类别和提示文案。"""
    text = clean_text(query)
    if not text:
        return RiskAssessment()

    matched: list[RiskRule] = [rule for rule in RULES if rule.pattern.search(text)]
    if not matched:
        return RiskAssessment()

    level = max((rule.level for rule in matched), key=lambda value: _LEVEL_ORDER[value])
    categories = [rule.category for rule in matched]
    labels = "、".join(dict.fromkeys(rule.label for rule in matched))
    if level != HIGH:
        return RiskAssessment(level=level, categories=categories, notice=_CAUTION_NOTICE)

    has_medical = bool(_MEDICAL_CATEGORIES & set(categories))
    has_money = "fraud" in categories
    if has_medical and has_money:
        template = _HIGH_NOTICE_BOTH
    elif has_medical:
        template = _HIGH_NOTICE_MEDICAL
    elif has_money:
        template = _HIGH_NOTICE_MONEY
    else:
        template = _HIGH_NOTICE_BOTH
    return RiskAssessment(level=level, categories=categories, notice=template.format(labels=labels))


def is_high_risk(assessment: RiskAssessment) -> bool:
    return assessment.level == HIGH
