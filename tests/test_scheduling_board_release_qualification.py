"""Release qualification of request ownership and assignment-data invalidation."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock
from sqlalchemy import select
from app import models as m
from app.services import read_scope
from app.services import v2_scheduling_policy_service as policy
from board_latency_support import scheduling_db, fixed_board_clock
from test_v2_employee_profiles import employee_client
from test_scheduling_swap_performance import representative, WEEK


def test_concurrent_http_requests_own_distinct_mutable_state(employee_client,monkeypatch):
    client,current,Session,ids=employee_client
    with Session() as db:
        per,shifts,stores=representative(db,current['principal'],ids,published=True)
    barrier=Barrier(2)
    lock=Lock()
    observations=[]
    original=policy._load_effective_assignment_facts
    def observed(db,**kwargs):
        state=db.info[read_scope.KEY]
        barrier.wait(timeout=10)
        result=original(db,**kwargs)
        with lock:observations.append((db,state,result))
        return result
    monkeypatch.setattr(policy,'_load_effective_assignment_facts',observed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        requests=[pool.submit(client.get,'/v2/scheduling/week?start='+str(WEEK)) for _ in range(2)]
        responses=[request.result(timeout=30) for request in requests]
    assert all(response.status_code==200 for response in responses)
    assert len(observations)==2
    first,second=observations
    assert first[0] is not second[0]
    assert first[1] is not second[1]
    assert first[1]['values'] is not second[1]['values']
    assert first[1]['results'] is not second[1]['results']
    assert first[2] and second[2] and first[2] is not second[2]
    assert first[2][0][0] is not second[2][0][0]
    assert all(read_scope.KEY not in db.info for db,_,_ in observations)


def test_shift_modification_and_rollback_refresh_assignment_data(scheduling_db,monkeypatch):
    Session,actor,ids,_=scheduling_db
    with Session() as db:
        per,shifts,stores=representative(db,actor,ids,published=False)
        shift=shifts[0]
        employee_id,other_id=shift.employee_id,shifts[1].employee_id
        shift_id=shift.id
        builds=[]
        original=policy._load_effective_assignment_facts
        def observed(db,**kwargs):
            builds.append(1)
            return original(db,**kwargs)
        monkeypatch.setattr(policy,'_load_effective_assignment_facts',observed)
        def rows(eid):
            return policy._effective_assignment_rows(db,employee_id=eid,
                start_date=WEEK,end_date=WEEK)
        with read_scope.reuse_reads(db):
            assert shift_id in {r.id for r in rows(employee_id)}
            assert shift_id in {r.id for r in rows(employee_id)}
            assert len(builds)==1
            shift.employee_id=other_id
            db.flush()
            assert shift_id not in {r.id for r in rows(employee_id)}
            assert shift_id in {r.id for r in rows(other_id)}
            assert len(builds)==2
            db.rollback()
            assert shift_id in {r.id for r in rows(employee_id)}
            assert shift_id not in {r.id for r in rows(other_id)}
            assert len(builds)==3
