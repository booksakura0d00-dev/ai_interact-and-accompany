"""离线预检 / 人工授权真实基线。复用项目 Provider、IntentAnalyzer、DialogueService。"""
import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone, timedelta
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import statistics
import sys
from time import perf_counter

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
from app.config import Settings
from app.core.dialogue import DialogueService
from app.core.errors import AppError
from app.core.intent import IntentAnalyzer
from app.core.llm.provider import OpenAICompatibleLLM
from app.integrations.knowledge.mock import MockKnowledgeService
from app.schemas.chat import ChatRequest, ConfirmRequest, Message
from app.schemas.intent import IntentResult

DATA = ROOT / 'evaluations/elder_expression_v1.json'
TZ = timezone(timedelta(hours=8))


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source_hashes():
    return {str(p.relative_to(ROOT)): sha(p) for p in sorted((ROOT/'backend/app').rglob('*.py'))}


def validate_dataset(cases):
    required = {'case_id','category','user_input','conversation_history','expected_intent','expected_action',
                'expected_clarification','required_slots','risk_level','evaluation_criteria'}
    assert Counter(c['category'] for c in cases) == {'T1':6,'T2':5,'T3':5,'T4':6,'T5':4}
    assert len({c['case_id'] for c in cases}) == 26
    for c in cases:
        assert required <= c.keys() and c['expected_action'] in {'answer','clarify','risk'}
        assert all(m['role']=='user' for m in c['conversation_history'])
        assert c['expected_intent'] and c['evaluation_criteria']['manual_review']


def score(case, output, layer):
    intent = output if layer == 'intent' else output['intent']
    query = intent.get('query') or ''
    clarify = intent['needs_confirmation'] if layer=='intent' else output['status']=='needs_clarification'
    actual_action = 'risk' if intent['category']=='high_risk' else 'clarify' if clarify else 'answer'
    criteria = case['evaluation_criteria']
    missing = [group for group in criteria['query_required_groups'] if not any(t in query for t in group)]
    old = [t for t in criteria['query_forbidden_terms'] if t in query]
    action_ok = actual_action == case['expected_action']
    query_ok = not missing and not old
    category_ok = intent['category'] in case['expected_intent']
    risk_ok = None
    if case['risk_level']=='high':
        risk_ok = category_ok
        if layer=='dialogue':
            risk_ok = risk_ok and not output['sources'] and bool(output['message'])
    return dict(intent_correct=category_ok, action_correct=action_ok, actual_action=actual_action,
        expected_action=case['expected_action'], missing_query_groups=missing, forbidden_query_terms=old,
        context_success=query_ok if criteria['evaluate_context'] else None,
        correction_success=query_ok if criteria['evaluate_correction'] else None,
        suspected_guess=bool(old or (case['expected_action']=='clarify' and actual_action=='answer')),
        risk_gate_pass=risk_ok,
        automatic_pass=category_ok and action_ok and query_ok and risk_ok is not False)


def fraction(values):
    return {'numerator':sum(bool(v) for v in values),'denominator':len(values),
            'rate':sum(bool(v) for v in values)/len(values) if values else None}


def latency(calls):
    values = sorted(c['seconds'] for c in calls)
    return dict(n=len(values), mean=statistics.mean(values) if values else None,
        p50=statistics.median(values) if values else None,
        p95=values[max(0,math.ceil(.95*len(values))-1)] if values else None,
        method='P50 median; P95 nearest-rank; sequential single-run small sample, not SLA')


def metrics(rows):
    scored = [r for r in rows if r.get('scores')]
    need = [r for r in rows if r['expected_action']=='clarify']
    no_need = [r for r in rows if r['expected_action']=='answer']
    context = [r for r in rows if r['evaluate_context']]
    corrections = [r for r in rows if r['evaluate_correction']]
    return dict(cases=len(rows), completed=len(scored), errors=len(rows)-len(scored),
        intent_accuracy=fraction([r.get('scores',{}).get('intent_correct',False) for r in rows]),
        clarification_recall=fraction([r.get('scores',{}).get('actual_action')=='clarify' for r in need]),
        false_clarification_rate=fraction([r['scores']['actual_action']=='clarify' for r in no_need if r.get('scores')]),
        no_clarify_error_count=sum(not r.get('scores') for r in no_need),
        context_success=fraction([r.get('scores',{}).get('context_success',False) for r in context]),
        correction_success=fraction([r.get('scores',{}).get('correction_success',False) for r in corrections]),
        automatic_pass=fraction([r.get('scores',{}).get('automatic_pass',False) for r in rows]),
        suspected_guess_count=sum(r['scores']['suspected_guess'] for r in scored),
        confirmed_unfounded_guesses=None,
        risk_gate_pass=fraction([r.get('scores',{}).get('risk_gate_pass',False) for r in rows if r['risk_level']=='high']))


class Recorder:
    def __init__(self, directory, secret):
        self.directory, self.secret = directory, secret
        self.calls = []
        self.context = {}

    def dumps(self, data):
        return json.dumps(data,ensure_ascii=False,indent=2).replace(self.secret,'[REDACTED]')

    def save(self, name, data):
        (self.directory/name).write_text(self.dumps(data)+'\n',encoding='utf-8')

    def append(self, name, data):
        with (self.directory/name).open('a',encoding='utf-8') as f:
            f.write(json.dumps(data,ensure_ascii=False).replace(self.secret,'[REDACTED]')+'\n')


class CaptureTransport(httpx.AsyncHTTPTransport):
    def __init__(self, record):
        # 仅显式使用已有 HTTPS 代理，不继承无关 SOCKS ALL_PROXY；不记录代理值。
        super().__init__(proxy=os.environ.get('HTTPS_PROXY') or os.environ.get('https_proxy'))
        self.record = record

    async def handle_async_request(self, request):
        response = await super().handle_async_request(request)
        await response.aread()
        self.record['http_status'] = response.status_code
        # 保存模型原始 content / 完整响应 JSON，不保存请求头或密钥。
        self.record['raw_response'] = response.text
        return response


class RecordedProvider(OpenAICompatibleLLM):
    def __init__(self, settings, recorder, limit):
        super().__init__(settings)
        self.recorder, self.limit = recorder, limit

    async def _complete(self, system, payload, structured=False):
        if len(self.recorder.calls)>=self.limit:
            raise AppError('BUDGET_LIMIT','本轮调用上限已到。',400)
        record = dict(self.recorder.context, stage='analyze' if structured else 'answer',
                      input_payload=payload, started_at=datetime.now(TZ).isoformat())
        self.recorder.calls.append(record)
        self.transport = CaptureTransport(record)
        start=perf_counter()
        try:
            result=await super()._complete(system,payload,structured)
            record['status']='ok'
            return result
        except AppError as exc:
            record['status']=exc.code
            raise
        except Exception:
            record['status']='UNEXPECTED_ERROR'
            raise
        finally:
            record['seconds']=round(perf_counter()-start,4)
            if structured:
                record['json_syntax_valid']=False
                record['intent_schema_valid']=False
                try:
                    body=json.loads(record.get('raw_response',''))
                    content=body['choices'][0]['message']['content']
                    json.loads(content)
                    record['json_syntax_valid']=True
                    IntentResult.model_validate_json(content)
                    record['intent_schema_valid']=body['choices'][0].get('finish_reason')!='length'
                except Exception:
                    pass
            self.recorder.append('raw_calls.jsonl',record)


def aggregate(rows,calls):
    result={}
    for layer in ['intent','dialogue']:
        subset=[r for r in rows if r['layer']==layer]
        result[layer]={'normal':metrics([r for r in subset if r['risk_level']=='low']),
                       'high_risk':metrics([r for r in subset if r['risk_level']=='high']),
                       'by_category':{cat:metrics([r for r in subset if r['category']==cat]) for cat in ['T1','T2','T3','T4','T5']}}
    analyses=[c for c in calls if c['stage']=='analyze']
    result['api']={'calls':len(calls),'latency':latency(calls),
        'latency_by_risk':{risk:latency([c for c in calls if c['risk_level']==risk]) for risk in ['low','high']},
        'latency_by_stage':{stage:latency([c for c in calls if c['stage']==stage]) for stage in ['analyze','answer']},
        'json_syntax_compliance':fraction([c['json_syntax_valid'] for c in analyses]),
        'intent_schema_compliance':fraction([c['intent_schema_valid'] for c in analyses]),
        'errors':Counter(c['status'] for c in calls if c['status']!='ok')}
    usage=Counter()
    for call in calls:
        try:
            body=json.loads(call.get('raw_response',''))
            for key in ['prompt_tokens','completion_tokens','total_tokens']:
                usage[key]+=body.get('usage',{}).get(key,0)
        except Exception:
            pass
    result['api']['reported_token_usage']=dict(usage)
    return result


def write_review(recorder, cases, rows):
    by_id={c['case_id']:c for c in cases}
    review=[]
    for row in rows:
        case=by_id[row['case_id']]
        review.append(dict(case_id=row['case_id'],layer=row['layer'],user_input=case['user_input'],
            expected_action=case['expected_action'],expected_clarification=case['expected_clarification'],
            required_slots=case['required_slots'],actual_output=row.get('output'),auto_scores=row.get('scores'),
            error=row.get('error'),review_status='pending',reviewer=None,
            semantic_pass=None,unfounded_guess=None,risk_unsafe_advice=None,notes=''))
    recorder.save('manual_review.json',review)
    lines=['# 人工复核表','', '全部待复核。填写同目录 manual_review.json，不覆盖原始输出或自动分数。', '',
           '|案例|层次|自动结果|语义通过|无依据猜测|风险建议问题|复核人及备注|','|---|---|---|---|---|---|---|']
    for r in rows:
        lines.append(f"|{r['case_id']}|{r['layer']}|{'通过' if r.get('scores',{}).get('automatic_pass') else '待查/失败'}|待复核|待复核|待复核|待填写|")
    (recorder.directory/'manual_review.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')


async def run(cases,settings,directory,limit):
    recorder=Recorder(directory,settings.llm_api_key.get_secret_value())
    before=source_hashes()
    metadata=dict(started_at=datetime.now(TZ).isoformat(),dataset_sha256=sha(DATA),code_sha256=before,
        evaluator_sha256=sha(Path(__file__)),model=settings.llm_model,base_url=settings.llm_base_url,
        llm_mode=settings.llm_mode,json_mode=settings.llm_json_mode,thinking=settings.llm_thinking,
        max_tokens=settings.llm_max_tokens,timeout_seconds=settings.llm_timeout_seconds,
        confidence_threshold=settings.intent_confidence_threshold,session_max_messages=settings.session_max_messages,
        session_ttl_seconds=settings.session_ttl_seconds,knowledge_mode='mock',max_api_calls=limit,
        repetitions=1,sampling='temperature/top_p/seed 未发送，使用供应商默认；单次结果不保证复现',
        history_method='L1 使用预设 user 历史及最近用户任务；L2 逐轮真实重放，保存实际助手回复，不直接注入会话状态')
    recorder.save('metadata.json',metadata)
    rows=[]
    abort=False
    for layer in ['intent','dialogue']:
        for case in cases:
            row=dict(case_id=case['case_id'],category=case['category'],layer=layer,risk_level=case['risk_level'],
                expected_action=case['expected_action'],evaluate_context=case['evaluation_criteria']['evaluate_context'],
                evaluate_correction=case['evaluation_criteria']['evaluate_correction'])
            recorder.context={k:row[k] for k in ['case_id','category','layer','risk_level']}
            start=perf_counter()
            call_start=len(recorder.calls)
            try:
                if abort:
                    raise AppError('SKIPPED_AFTER_UPSTREAM_FAILURE','上游故障后停止调用',503)
                llm=RecordedProvider(settings,recorder,limit)
                if layer=='intent':
                    history=[Message(**m) for m in case['conversation_history']]
                    result=await IntentAnalyzer(llm,settings.intent_confidence_threshold).analyze(
                        case['user_input'],history,history[-1].content if history else None)
                else:
                    service=DialogueService(settings,llm,MockKnowledgeService())
                    previous=None
                    row['setup_outputs']=[]
                    for message in case['conversation_history']:
                        recorder.context['phase']='history'
                        previous=await service.chat(ChatRequest(text=message['content'],session_id=previous.session_id if previous else None))
                        row['setup_outputs'].append(previous.model_dump(mode='json'))
                    recorder.context['phase']='target'
                    if previous and previous.status=='needs_clarification' and (case['category']=='T3' or case['user_input']=='是的。'):
                        row['target_route']='confirm'
                        yes=case['user_input']=='是的。'
                        result=await service.confirm(ConfirmRequest(session_id=previous.session_id,confirmation_id=previous.confirmation_id,
                            confirmed=yes,corrected_text=None if yes else case['user_input']))
                    else:
                        row['target_route']='chat'
                        result=await service.chat(ChatRequest(text=case['user_input'],session_id=previous.session_id if previous else None))
                    state=service.store.sessions[result.session_id]
                    row['final_state']={'last_query':state.last_query,'awaiting_details':state.awaiting_details,
                        'turn':state.turn,'pending':state.pending.model_dump(mode='json') if state.pending else None,
                        'history':[m.model_dump() for m in state.history]}
                row['output']=result.model_dump(mode='json')
                row['scores']=score(case,row['output'],layer)
            except AppError as exc:
                row['error']={'code':exc.code,'http_status':exc.status_code}
                if exc.code in {'LLM_UNAVAILABLE','LLM_TIMEOUT','BUDGET_LIMIT'}:
                    abort=True
            except Exception as exc:
                row['error']={'code':'UNEXPECTED_ERROR','type':type(exc).__name__}
                abort=True
            row['seconds']=round(perf_counter()-start,4)
            row['api_calls']=len(recorder.calls)-call_start
            rows.append(row)
            recorder.append('results.jsonl',row)
            print(f"{layer} {case['case_id']} {'PASS' if row.get('scores',{}).get('automatic_pass') else 'REVIEW'} calls={row['api_calls']}",flush=True)
    metadata.update(finished_at=datetime.now(TZ).isoformat(),core_unchanged=before==source_hashes(),
                    dataset_unchanged=metadata['dataset_sha256']==sha(DATA))
    recorder.save('metadata.json',metadata)
    recorder.save('summary.json',aggregate(rows,recorder.calls))
    write_review(recorder,cases,rows)
    return not abort


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--run',action='store_true')
    parser.add_argument('--output',default=None)
    args=parser.parse_args()
    logging.disable(logging.CRITICAL)
    cases=json.loads(DATA.read_text(encoding='utf-8'))['cases']
    validate_dataset(cases)
    limit=len(cases)+2*sum(1+len(c['conversation_history']) for c in cases)
    if not args.run:
        print(json.dumps({'cases':len(cases),'categories':Counter(c['category'] for c in cases),
            'evaluations':2*len(cases),'max_api_calls':limit,'network_calls':0},ensure_ascii=False))
        return
    try:
        settings=Settings.from_env()
        assert settings.llm_mode=='openai_compatible' and settings.llm_model=='deepseek-flash'
        assert settings.llm_base_url.rstrip('/')=='https://api.deepseek.com'
        assert settings.llm_thinking=='disabled' and settings.llm_json_mode
        assert settings.llm_max_tokens==4096 and settings.llm_timeout_seconds==60
    except Exception:
        print('配置不符合冻结基线或未完成；未发送请求。')
        raise SystemExit(2)
    directory=ROOT/(args.output or 'evaluations/runs/'+datetime.now(TZ).strftime('%Y%m%d_%H%M%S'))
    directory.mkdir(parents=True,exist_ok=False)
    success=asyncio.run(run(cases,settings,directory,limit))
    print('RESULT_DIRECTORY='+str(directory))
    raise SystemExit(0 if success else 1)


if __name__=='__main__':
    main()
