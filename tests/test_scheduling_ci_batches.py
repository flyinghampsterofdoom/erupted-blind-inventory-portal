"""Scheduling batching must retain the complete conservative CI selection."""
import importlib.util
from pathlib import Path
import pytest

spec=importlib.util.spec_from_file_location('scheduling_ci_batches',
    Path(__file__).resolve().parents[1]/'scripts/development/scheduling_ci_batches.py')
batches=importlib.util.module_from_spec(spec)
spec.loader.exec_module(batches)

@pytest.mark.parametrize('size',[4,5,49,50,51])
def test_every_scheduling_file_is_assigned_once(size):
    files=[f'tests/test_scheduling_{i:03}.py' for i in range(size)]
    parts=batches.partition(files,4)
    assert all(parts)
    assert sorted(f for part in parts for f in part)==files
    assert len({f for part in parts for f in part})==size
    assert max(map(len,parts))-min(map(len,parts))<=1

@pytest.mark.parametrize('files,count', [([],1),(['one'],0),(['one'],2),(['one','one'],1)])
def test_invalid_or_duplicate_selection_fails_closed(files,count):
    with pytest.raises(ValueError):batches.partition(files,count)

def test_full_matrix_and_fast_only_matrix_keep_every_required_suite():
    full=['fast',*batches.policy.GROUPS]
    matrix=batches.entries(full)
    assert len(matrix)==len(full)+3
    assert len({entry['id'] for entry in matrix})==len(matrix)
    assert [e['suite'] for e in matrix].count('schedule-a')==4
    assert {e['suite'] for e in matrix}==set(full)
    assert batches.entries(['fast'])==[dict(suite='fast',batch=1,batches=1,id='fast',label='fast')]
    with pytest.raises(ValueError):batches.entries(['schedule-a'])

def test_actual_policy_selection_is_complete_and_disjoint():
    full=['fast',*batches.policy.GROUPS]
    matrix=batches.entries(full)
    actual=[f for e in matrix for f in batches.batch_files(e['suite'],e['batch'],e['batches'])[1]]
    expected=[f for suite in full for f in batches.policy.selected(suite)]
    assert sorted(actual)==sorted(expected)
    assert len(actual)==len(set(actual))

@pytest.mark.parametrize('suite,index,count', [('fast',1,4),('schedule-a',0,4),('schedule-a',5,4),('schedule-a',1,1)])
def test_wrong_or_missing_batch_is_rejected(suite,index,count):
    with pytest.raises(ValueError):batches.batch_files(suite,index,count,selector=lambda s:['a','b','c','d'])

def environment():
    return dict(ENVIRONMENT='test',
        TEST_POSTGRES_ADMIN_URL='postgresql+psycopg://postgres:ci_only@127.0.0.1:5433/postgres',
        DATABASE_URL='postgresql+psycopg://postgres:ci_only@127.0.0.1:5432/postgres')

def test_scheduling_direct_transport_requires_identical_pinned_server():
    env=environment();calls=[]
    def inspect(url):
        calls.append(url.port);return ('same-system-id','18.6 (test)')
    result=batches.scheduling_transport('schedule-a',env,inspect)
    assert calls==[5433,5432] and result['same_server_verified']
    assert ':5432/' in env['TEST_POSTGRES_ADMIN_URL']

def test_other_groups_keep_existing_attestation_relay():
    env=environment();before=dict(env)
    result=batches.scheduling_transport('purchasing',env,lambda url:pytest.fail('Must not alter non-scheduling transport'))
    assert env==before and result==dict(changed=False)

@pytest.mark.parametrize('key,value',[
 ('ENVIRONMENT','production'),
 ('TEST_POSTGRES_ADMIN_URL','postgresql+psycopg://postgres:ci_only@production.example:5433/postgres'),
 ('DATABASE_URL','postgresql+psycopg://postgres:ci_only@127.0.0.1:5432/other_database')])
def test_unsafe_targets_fail_before_any_connection(key,value):
    env=environment();env[key]=value;before=dict(env)
    with pytest.raises(ValueError):
        batches.scheduling_transport('schedule-a',env,lambda url:pytest.fail('Unsafe target reached'))
    assert env==before

@pytest.mark.parametrize('identities',[
 [('one','18.6 (test)'),('two','18.6 (test)')],
 [('one','18.7 (test)'),('one','18.7 (test)')]])
def test_server_identity_or_version_mismatch_keeps_original_environment(identities):
    env=environment();before=dict(env);values=iter(identities)
    with pytest.raises(ValueError):
        batches.scheduling_transport('schedule-a',env,lambda url:next(values))
    assert env==before

def required_gate():
    import re,textwrap
    source=(Path(__file__).resolve().parents[1]/'.github/workflows/ci.yml').read_text()
    match=re.search(r"python3 - <<'PY'\n(.*?)\n          PY",source,re.S)
    assert match
    return textwrap.dedent(match.group(1))

def gate_environment(monkeypatch,matrix):
    import json
    for key,value in dict(PLAN_RESULT='success',VALIDATION_RESULT='success',EXPANDED='true',
        SUITES=json.dumps(['fast',*batches.policy.GROUPS]),CI_EVENT='workflow_dispatch',
        MATRIX=json.dumps(dict(include=matrix))).items():
        monkeypatch.setenv(key,value)

def test_required_gate_accepts_every_expected_batch(monkeypatch):
    gate_environment(monkeypatch,batches.entries(['fast',*batches.policy.GROUPS]))
    exec(compile(required_gate(),'<reviewed CI required gate>','exec'),{})

@pytest.mark.parametrize('change',['missing','duplicate'])
def test_required_gate_rejects_missing_or_duplicated_batch(monkeypatch,change):
    matrix=batches.entries(['fast',*batches.policy.GROUPS])
    if change=='missing':matrix.pop(2)
    else:matrix.append(matrix[2])
    gate_environment(monkeypatch,matrix)
    with pytest.raises(AssertionError,match='CI batch'):
        exec(compile(required_gate(),'<reviewed CI required gate>','exec'),{})
