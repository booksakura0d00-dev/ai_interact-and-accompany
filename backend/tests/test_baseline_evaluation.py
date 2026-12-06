import importlib.util
import json
from pathlib import Path

ROOT=Path(__file__).resolve().parents[2]
spec=importlib.util.spec_from_file_location('baseline',ROOT/'scripts/evaluate_baseline.py')
baseline=importlib.util.module_from_spec(spec)
spec.loader.exec_module(baseline)


def cases():
    return json.loads(baseline.DATA.read_text(encoding='utf-8'))['cases']


def test_dataset_distribution_and_asr_labels():
    baseline.validate_dataset(cases())
    assert [c['case_id'] for c in cases() if c['simulated_asr']]==['T4-05','T4-06']


def test_missing_slot_and_old_condition_are_failures():
    case=next(c for c in cases() if c['case_id']=='T3-01')
    result=baseline.score(case,{'category':'information','query':'星灯社区周六阅读活动','needs_confirmation':False},'intent')
    assert not result['automatic_pass'] and not result['correction_success'] and result['suspected_guess']
    good=baseline.score(case,{'category':'information','query':'星灯社区周日阅读活动','needs_confirmation':True},'intent')
    assert good['automatic_pass'] and good['correction_success']


def test_metrics_do_not_count_api_failure_as_success():
    row=dict(expected_action='clarify',evaluate_context=True,evaluate_correction=True,risk_level='low')
    result=baseline.metrics([row])
    assert result['intent_accuracy']['rate']==0 and result['clarification_recall']['rate']==0
    assert result['context_success']['rate']==0 and result['confirmed_unfounded_guesses'] is None


def test_small_sample_percentiles_and_empty_denominators():
    assert baseline.latency([{'seconds':1},{'seconds':3}])['p95']==3
    assert baseline.latency([{'seconds':1},{'seconds':3}])['p50']==2
    assert baseline.fraction([])['rate'] is None


def test_artifacts_redact_secret(tmp_path):
    recorder=baseline.Recorder(tmp_path,'test-secret-only')
    recorder.save('test.json',{'value':'test-secret-only'})
    recorder.append('calls.jsonl',{'value':'test-secret-only'})
    assert all('test-secret-only' not in p.read_text() for p in tmp_path.iterdir())
