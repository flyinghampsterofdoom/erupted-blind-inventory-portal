"""Measure the combined release in independently bounded fresh processes."""
from pathlib import Path
import json,subprocess,sys,statistics
import pytest
from sqlalchemy import select
from app import models as m
from app.auth import Principal,Role
from board_latency_support import scheduling_db,fixed_board_clock,load_board_shape


@pytest.mark.parametrize('workload',['board','review','both_serial','both_concurrent'])
def test_services_independently_and_together_with_peak_memory(scheduling_db,workload,tmp_path):
    Sessions,actor,ids,engine=scheduling_db
    actor=Principal(actor.id,actor.username,Role.ADMIN,None,True)
    with Sessions() as db:period,stores=load_board_shape(db,actor);period_id=period.id;week=str(period.week_start_date)
    measurements=[]
    for index,mode in enumerate(('baseline','candidate','candidate','candidate')):
        config=dict(database_url=engine.url.render_as_string(hide_password=False),principal_id=actor.id,period_id=period_id,stores=stores,week=week,mode=mode,workload=workload)
        child=subprocess.run([sys.executable,'-B','tests/timeoff_release_benchmark.py',json.dumps(config)],capture_output=True,text=True,timeout=240)
        assert child.returncode==0,child.stdout[-1000:]+child.stderr[-3000:]
        result=next(json.loads(line.split('TIMEOFF_BENCHMARK ',1)[1]) for line in child.stdout.splitlines() if line.startswith('TIMEOFF_BENCHMARK '))
        assert result['fresh_process_peak_rss_bytes']<512*1024*1024
        measurements.append(result)
    expected=[(op['kind'],op['full_result_sha256']) for op in measurements[0]['operations']]
    for result in measurements[1:]:
        assert [(op['kind'],op['full_result_sha256']) for op in result['operations']]==expected
        for op in result['operations']:
            if op['kind']=='board':assert op['metrics']['scheduling_assignment_data_calls']==1 and op['metrics']['sql_count']<2500
        assert sum(op['metrics']['sql_count'] for op in result['operations'])<=sum(op['metrics']['sql_count'] for op in measurements[0]['operations'])
    baseline=measurements[0]['wall_seconds'];median=statistics.median(r['wall_seconds'] for r in measurements[1:])
    assert median<baseline*(1.3 if workload=='board' else .5)
    evidence=dict(workload=workload,measurements=measurements,candidate_median_seconds=median,baseline_seconds=baseline,
        full_result_parity=True,native_synthetic_database=True,production_performance=False)
    (tmp_path/'measurements.json').write_text(json.dumps(evidence,indent=2)+'\n')
    print('QUALIFIED_SERVICE_MEASUREMENTS '+json.dumps(evidence),flush=True)
