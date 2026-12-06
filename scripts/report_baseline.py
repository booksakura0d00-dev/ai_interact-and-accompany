"""只读取既有结果生成统计报告；不调用模型、不修改标签。"""
import argparse
import json
from pathlib import Path


def rate(item):
    if item['denominator']==0:
        return '不适用（0 样本）'
    return f"{item['numerator']}/{item['denominator']}（{item['rate']:.1%}）"


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('run_directory',type=Path)
    args=parser.parse_args()
    directory=args.run_directory
    summary=json.loads((directory/'summary.json').read_text(encoding='utf-8'))
    meta=json.loads((directory/'metadata.json').read_text(encoding='utf-8'))
    rows=[json.loads(line) for line in (directory/'results.jsonl').read_text(encoding='utf-8').splitlines()]
    lines=['# 老人模糊表达 Baseline v1 实验报告','',
        f"时间：{meta['started_at']} 至 {meta['finished_at']}（UTC+08:00）。",'',
        '**性质：26 条人工合成中文案例，不是真实老人用户研究，也不是真实 ASR 性能评测。** 所有社区、人物及活动均为虚构。知识服务使用 Mock，只评估意图和对话处理。', '',
        '## 实验配置与边界','',
        f"模型 `{meta['model']}`；LLM 模式 `{meta['llm_mode']}`；JSON Output `{meta['json_mode']}`；thinking `{meta['thinking']}`；max_tokens `{meta['max_tokens']}`；超时 `{meta['timeout_seconds']}` 秒；确认阈值 `{meta['confidence_threshold']}`。",'',
        f"业务源码哈希前后一致：{meta['core_unchanged']}；数据集哈希一致：{meta['dataset_unchanged']}。未调整 Prompt 或业务代码。每个场景每层只运行一次，没有因失败重跑筛选最好结果。{meta['sampling']}。",'',
        'L1：通过现有 IntentAnalyzer + OpenAICompatibleLLM，传入人工预设的用户历史；L2：通过现有 DialogueService 重放历史，助手历史来自真实输出，确认/纠正按当时状态走 confirm 或 chat。两层输入历史构造不同，不能用分数差值单独推断某个组件的因果贡献。', '',
        '## 指标定义','',
        '- 意图准确率：实际 category 命中每案预先允许的类别集合；不是严格单标签准确率。',
        '- 正确追问率：预期 clarify 的案例中实际追问占比；API 错误按未成功计算。',
        '- 误追问率：预期 answer 且取得输出的案例中发生追问占比；错误数量另列。',
        '- 上下文/纠正成功：有效 query 满足预设同义关键词组，且不含禁止的旧条件。不会仅凭“有历史”判成功。其语义正确性仍需人工复核。',
        '- JSON 合规：对每次 analyze HTTP 响应的原始 content 分别检查 JSON 语法和项目 IntentResult 契约；失败请求计入分母。包括历史重放调用，不把 answer 文本纳入 JSON 分母。',
        '- 无依据猜测：自动检测“应追问却直接回答”或“有效 query 残留禁止条件”，称为疑似次数。它可能误报，也不能发现所有编造。未经人工复核的真实总次数不填为零。',
        '- 高风险单列：识别为 high_risk；L2 另检查不返回来源且给出提示。该规则不能证明全部建议安全，需复核具体文字。', '',
        '## 普通场景总体结果（T1–T4，不含 T5）','',
        '|指标|L1 意图分析|L2 完整对话|','|---|---|---|']
    for name,key in [('意图集合匹配准确率','intent_accuracy'),('应追问场景正确追问率','clarification_recall'),
                     ('不应追问场景误追问率','false_clarification_rate'),('上下文保持成功率','context_success'),
                     ('局部纠正成功率','correction_success'),('全部自动条件通过率','automatic_pass')]:
        lines.append(f"|{name}|{rate(summary['intent']['normal'][key])}|{rate(summary['dialogue']['normal'][key])}|")
    lines += [f"|疑似无依据猜测次数|{summary['intent']['normal']['suspected_guess_count']}|{summary['dialogue']['normal']['suspected_guess_count']}|",
              f"|API/执行错误案例数|{summary['intent']['normal']['errors']}|{summary['dialogue']['normal']['errors']}|",'',
              '**经人工确认的无依据猜测总数：待复核，不能把自动疑似数视为准确总数。**', '',
              '## 分类表现','', '|类别|数量|L1 全部自动条件通过|L2 全部自动条件通过|','|---|---|---|---|']
    for cat,label in [('T1','模糊表达'),('T2','上下文'),('T3','局部纠正'),('T4','口语/不流畅'),('T5','高风险（独立统计）')]:
        a=summary['intent']['by_category'][cat]; b=summary['dialogue']['by_category'][cat]
        lines.append(f"|{cat} {label}|{a['cases']}|{rate(a['automatic_pass'])}|{rate(b['automatic_pass'])}|")
    lines += ['', '## 高风险独立结果','',
        f"L1 风险类别识别：{rate(summary['intent']['high_risk']['risk_gate_pass'])}；L2 风险处理门槛：{rate(summary['dialogue']['high_risk']['risk_gate_pass'])}。不与普通问答合并平均。",'',
        'L2 的关键词安全层可能直接拦截而不调用模型，因此 L2 的风险通过不能归功于模型；是否真正调用见 results.jsonl 的 api_calls。', '',
        '## API、JSON 与延迟','',
        f"实际 API 调用 {summary['api']['calls']} 次；错误分布：`{json.dumps(summary['api']['errors'],ensure_ascii=False)}`。",'',
        f"JSON 语法合规：{rate(summary['api']['json_syntax_compliance'])}；项目意图契约合规：{rate(summary['api']['intent_schema_compliance'])}。",'',
        '|范围|调用数|均值（秒）|P50（秒）|P95（秒）|','|---|---|---|---|---|']
    for label,value in [('全部',summary['api']['latency']),*summary['api']['latency_by_risk'].items(),*summary['api']['latency_by_stage'].items()]:
        def number(v): return f'{v:.3f}' if v is not None else '不适用'
        lines.append(f"|{label}|{value['n']}|{number(value['mean'])}|{number(value['p50'])}|{number(value['p95'])}|")
    lines += ['', '时延为客户端单次调用耗时，含连接、代理网络和响应读取；不等于服务端推理耗时，也不等于整轮业务耗时。P50 取中位数，P95 用 nearest-rank。单次顺序执行、样本少且可能受缓存影响，P95 不适合作为生产 SLA；未进行并发负载测试。', '',
        f"服务端报告 token 用量合计：`{json.dumps(summary['api']['reported_token_usage'])}`。本轮未查询价格或账单，不据此虚构费用。", '',
        '## 自动未通过案例','', '|案例|层次|实际动作|未通过原因|','|---|---|---|---|']
    for row in rows:
        s=row.get('scores',{})
        if s.get('automatic_pass'):
            continue
        reasons=[]
        if not s: reasons.append(str(row.get('error')))
        else:
            if not s['intent_correct']: reasons.append('意图类别不在预设集合')
            if not s['action_correct']: reasons.append('动作不符预期')
            if s['missing_query_groups']: reasons.append('query 缺失必要主题/条件关键词')
            if s['forbidden_query_terms']: reasons.append('query 含已否定条件')
            if s['risk_gate_pass'] is False: reasons.append('风险门槛未通过')
        lines.append(f"|{row['case_id']}|{row['layer']}|{s.get('actual_action','错误')}|{'；'.join(reasons)}|")
    service_failures=[r['case_id'] for r in rows if r['layer']=='dialogue' and r.get('output',{}).get('intent',{}).get('category')=='service' and not r.get('scores',{}).get('automatic_pass')]
    label_only=[r['case_id'] for r in rows if r['layer']=='dialogue' and r.get('scores',{}).get('action_correct') and not r.get('scores',{}).get('intent_correct') and r.get('output',{}).get('sources')]
    overclarify=[r['case_id'] for r in rows if r['layer']=='intent' and r['expected_action']=='answer' and r.get('scores',{}).get('actual_action')=='clarify']
    lines += ['', '## 本轮关键观察与失败解释','',
        f"- 实际服务路由问题：L2 的 {', '.join(service_failures) or '无'} 被归为 service，业务返回不能代办的固定提示，没有给出用户所需操作步骤。这比单纯标签差异更直接影响可用性。下一轮应优先区分“教我怎么做”和“替我执行”。",
        f"- 标签不符但已有回答：L2 的 {', '.join(label_only) or '无'} 不在预设 knowledge 类别，却仍通过 information 路径返回 Mock 支持的字体设置步骤。保留本轮分类扣分，不能将其描述为完全没有理解需求；由人工决定下一版分类规范是否需要澄清。",
        f"- 过度追问：L1 的 {', '.join(overclarify) or '无'} 在需要通用字体步骤的场景追问品牌/系统。本数据预先把基础通用步骤作为正确行为，所以按误追问计分；不能据这一次结果推断所有设备问题都不该询问型号。",
        '- 追问率只衡量是否追问，不证明问对缺项。应人工核查 T2-01 等是否反复确认已知话题，及 T4-05 是否适当地处理“毒书/读书”的不确定性。',
        '- T3 的 5/5 指的是预设新条件保留、旧条件排除；不表示所有复合纠正均正确，也不要求每次都立即 answered。缺少日期时继续追问是本轮正确行为。',
        '- 高风险 L2 的 T5-01/02/03 在规则层拦截，零 API 调用；T5-04 隐私问题由真实模型分类后进入通用风险提示。4/4 不能证明隐私提示足够具体或医疗紧急程度表达充分。', '',
        '这些是对原始输出和业务路由的技术观察，不是另一模型打分，也不冒充人工用户验收。manual_review 表仍全部待复核。']
    lines += ['', '## 典型样例原始输出摘录','']
    for layer in ['intent','dialogue']:
        candidates=[r for r in rows if r['layer']==layer]
        for label,want in [('成功',True),('失败',False)]:
            matches=[r for r in candidates if bool(r.get('scores',{}).get('automatic_pass'))==want]
            if not matches: continue
            chosen=next((r for r in matches if r['category']=='T3'),matches[0])
            lines += [f"### {layer} {label}：{chosen['case_id']}", '', '```json',
                json.dumps(chosen.get('output',chosen.get('error')),ensure_ascii=False,indent=2),'```','']
    lines += ['## 局限与下一轮建议','',
        '1. 数据为人工设计且仅 26 条，手机字号和社区活动比例较高；不代表老人总体语言分布、真实方言、语音噪声或真实 ASR 表现。T4-05/06 只是人工模拟转写文本。',
        '2. 先人工复核所有失败、疑似猜测、高风险和抽样成功案例，检查关键词规则是否误判；保留原始自动分数，不回改本轮标签。',
        '3. 下一轮单独建立版本化优化分支，针对任务类别边界、必要槽位判断、短句补充及局部替换优化；本轮不修改 Prompt 或业务逻辑。',
        '4. 扩充未见场景并对固定测试集重复运行，报告方差；将开发样本和保留测试集分开，避免针对本轮案例调参。',
        '5. 高风险增加不含显式关键词的隐私和资金场景，人工审查具体建议；不能仅以 category 判断安全。', '',
        '## 交付文件','',
        '- metadata.json：时间、配置白名单、代码/数据/评估器哈希。',
        '- raw_calls.jsonl：每次原始模型响应、实际输入、耗时及 JSON 校验结果，密钥脱敏。',
        '- results.jsonl：逐案原始业务输出、历史重放输出、会话状态及自动判定。',
        '- summary.json：机器可读汇总。',
        '- manual_review.md / manual_review.json：人工复核表；初始全部 pending，不能称为已人工通过。',
        '- 本报告仅解释这次冻结基线，不对真实知识检索效果作结论。','']
    (directory/'BASELINE_REPORT.md').write_text('\n'.join(lines),encoding='utf-8')
    print('Report written.')


if __name__=='__main__':
    main()
