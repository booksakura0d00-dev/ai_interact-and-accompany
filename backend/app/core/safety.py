import re


class SafetyPolicy:
    """独立的保守规则层；并非医疗分类器，不能保证识别所有高风险表达。"""

    medical = ("药", "藥", "诊断", "診斷", "血压", "血壓", "胸痛", "胸口", "呼吸困难", "喘不过气", "剂量", "劑量", "胰岛素", "头晕", "头疼", "心脏", "急救", "停药", "生病")
    financial = ("转账", "轉帳", "汇款", "匯款", "银行卡", "验证码", "密码", "投资", "投資", "股票", "贷款")

    def check(self, text: str) -> str | None:
        normalized = re.sub(r"[\s，。！？、…,.!?]", "", text)
        if any(word in normalized for word in self.medical):
            return "这涉及健康或用药，我不能据此诊断或决定用药。请联系医生或药师核实；如果情况紧急，请立即寻求当地急救帮助。"
        if any(word in normalized for word in self.financial):
            return "这涉及资金或账户安全，我不会代您操作，也不能替您作投资决定。请通过官方渠道核实，并向可信赖的专业人员咨询；不要提供密码或验证码。"
        return None
