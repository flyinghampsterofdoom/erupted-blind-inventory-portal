"""Scheduling safety and exact-output checks for the board latency correction."""
from datetime import date, timedelta, time
from time import perf_counter
from pathlib import Path
import hashlib
import json
import pytest
from sqlalchemy import event, select
from app import models as m
from app.auth import Principal, Role
from app.services import read_scope
from app.services import v2_scheduling_exception_service as exceptions
from app.services.v2_scheduling_board_service import serialize_week_board
from app.services.v2_scheduling_policy_service import evaluate_assignment
from app.services.v2_scheduling_service import approve_schedule, publish_schedule, SchedulingValidationError
from app.services.access_control_service import effective_permission_flags
from board_latency_support import scheduling_db, fixed_board_clock, load_board_shape
from test_scheduling_swap_performance import representative, WEEK
from test_scheduling_lifecycle_integrity import complete, args
from app.services.scheduling_completion_service import approve_and_publish_schedule


def board(db,actor,period,stores):
    return serialize_week_board(db,week_start=period.week_start_date,
        selected_store_ids=stores,all_authorized_store_ids=stores,
        permission_flags=effective_permission_flags(db,principal=actor),
        principal=actor,schedule_period_id=period.id,
        historical_admin=True,removal_admin=True)


@pytest.mark.parametrize('offset',[0,7],ids=['current_published','next_published'])
def test_exact_board_matches_deployed_algorithm(scheduling_db,monkeypatch,offset,tmp_path):
    Session,actor,ids,engine=scheduling_db
    actor=Principal(actor.id,actor.username,Role.ADMIN,None,True)
    with Session() as db:
        period,stores=load_board_shape(db,actor)
        if offset:
            period=db.scalar(select(m.SchedulePeriod).where(
                m.SchedulePeriod.week_start_date==period.week_start_date+timedelta(days=offset),
                m.SchedulePeriod.status==m.SchedulePeriodStatus.PUBLISHED))
        pid=period.id
    def legacy_model(db,model,identity):
        return read_scope.read_value(db,('model',model,identity),lambda:db.get(model,identity))
    results=[]
    counts=[]
    def measure():
        queries=[]
        def observe(*a):queries.append(1)
        event.listen(engine,'before_cursor_execute',observe)
        try:
            with Session() as db:
                started=perf_counter()
                result=board(db,actor,db.get(m.SchedulePeriod,pid),stores)
                elapsed=(perf_counter()-started)*1000
                assert not db.new and not db.dirty and not db.deleted
                results.append(result)
                counts.append({'ms':elapsed,'queries':len(queries)})
        finally:event.remove(engine,'before_cursor_execute',observe)
    with monkeypatch.context() as patch:
        patch.setattr(read_scope,'read_model',legacy_model)
        patch.setattr(exceptions,'read_model',legacy_model)
        measure()
    measure()
    assert results[0]==results[1]
    assert counts[1]['queries']<2500
    assert counts[1]['queries']<counts[0]['queries']/10
    assert counts[1]['ms']<counts[0]['ms']/5
    digest=hashlib.sha256(json.dumps(results[0],sort_keys=True,default=str).encode()).hexdigest()
    evidence=tmp_path
    evidence.mkdir(parents=True,exist_ok=True)
    (evidence/f'parity-{offset}.json').write_text(json.dumps({
        'baseline':counts[0],'corrected':counts[1],'exact_board_equal':True,
        'board_sha256':digest,'period_status':'PUBLISHED','offset_days':offset},indent=2))
    print(json.dumps({'offset':offset,'baseline':counts[0],'corrected':counts[1],'exact_board_equal':True}))


def test_pto_and_employee_edits_invalidate_request_reuse(scheduling_db):
    Session,actor,ids,_=scheduling_db
    with Session() as db:
        period,shifts,stores=representative(db,actor,ids,published=False)
        shift=shifts[0]
        with read_scope.reuse_reads(db):
            before=board(db,actor,period,stores)
            assert not any(w['type']=='APPROVED_TIME_OFF' for w in before['warnings'])
            db.add(m.TimeOffRequest(employee_id=shift.employee_id,start_date=shift.shift_date,
                end_date=shift.shift_date,full_day=True,status=m.TimeOffRequestStatus.APPROVED,
                reason_category_id=ids['vacation'],created_by_principal_id=actor.id,
                updated_by_principal_id=actor.id))
            db.flush()
            after=board(db,actor,period,stores)
            assert any(w['type']=='APPROVED_TIME_OFF' and w['shift_id']==shift.id for w in after['warnings'])
            employee=db.get(m.Employee,shift.employee_id)
            employee.scheduling_active=False
            db.flush()
            result=evaluate_assignment(db,employee_id=employee.id,store_id=shift.store_id,
                shift_date=shift.shift_date,start_time=shift.start_time,end_time=shift.end_time,
                exclude_shift_id=shift.id,schedule_period_id=period.id)
            assert not result.eligible
            assert 'SCHEDULING_INACTIVE' in {r.code for r in result.reasons}
        assert shift.employee_id==employee.id
        assert period.status==m.SchedulePeriodStatus.DRAFT


@pytest.mark.parametrize('guard',['normal','permission','eligibility','stale_version'])
def test_publication_gates_and_success_remain_intact(scheduling_db,guard):
    Session,actor,ids,_=scheduling_db
    with Session() as db:
        period,rows=complete(db,actor,ids)
        kw=args(period,actor,ids)
        original_employee=rows[0].employee_id
        if guard=='permission':
            db.add(m.PrincipalPermissionOverride(principal_id=actor.id,
                permission_key='scheduling.publish',allowed=False))
            db.flush()
            with pytest.raises(PermissionError):
                approve_and_publish_schedule(db,**kw)
        elif guard=='eligibility':
            employee=db.get(m.Employee,rows[0].employee_id)
            employee.last_effective_date=rows[0].shift_date-timedelta(days=1)
            db.flush()
            with pytest.raises(SchedulingValidationError):
                approve_and_publish_schedule(db,**kw)
        elif guard=='stale_version':
            kw['expected_version']=period.version+1
            from app.services.v2_scheduling_service import SchedulingConflict
            with pytest.raises(SchedulingConflict):
                approve_and_publish_schedule(db,**kw)
        else:
            result=approve_and_publish_schedule(db,**kw)
            db.commit()
            assert result.status==m.SchedulePeriodStatus.PUBLISHED
            assert db.scalar(select(m.ScheduleApproval).where(
                m.ScheduleApproval.schedule_period_id==period.id)) is not None
            return
        assert period.status==m.SchedulePeriodStatus.DRAFT
        assert db.scalar(select(m.ScheduleApproval).where(
            m.ScheduleApproval.schedule_period_id==period.id)) is None
        assert rows[0].employee_id==original_employee


def test_timings_are_numeric_and_optional(monkeypatch):
    from app.performance import current
    from app.services.scheduling_performance import measured
    @measured('safe_stage')
    def operation(value:int)->int:return value+1
    assert operation(1)==2
    sample={}
    token=current.set(sample)
    try:assert operation(2)==3
    finally:current.reset(token)
    assert set(sample)=={'safe_stage_calls','safe_stage_ms'}
    assert sample['safe_stage_calls']==1 and sample['safe_stage_ms']>=0

from test_v2_employee_profiles import employee_client


def test_board_http_reads_honor_new_denials_and_store_scope(employee_client):
    client,current,Session,ids=employee_client
    with Session() as db:
        period,shifts,stores=representative(db,current['principal'],ids,published=False)
    url='/v2/scheduling/week?start='+str(WEEK)
    assert client.get(url).status_code==200
    assert client.get(url+'&store_id=999999').status_code==403
    with Session() as db:
        db.add_all(m.PrincipalPermissionOverride(principal_id=current['principal'].id,
            permission_key=key,allowed=False)
            for key in ('scheduling.view_all','scheduling.view_store'))
        db.commit()
    assert client.get(url).status_code==403


def test_board_get_does_not_hold_scheduler_mutation_lock(employee_client,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from sqlalchemy import func
    from app.routers import v2_scheduling as routes
    from app.services.v2_scheduling_policy_service import SCHEDULE_AUTOMATION_LOCK_KEY
    client,current,Session,ids=employee_client
    with Session() as db:
        period,shifts,stores=representative(db,current['principal'],ids,published=False)
        engine=db.get_bind()
    entered,release=Event(),Event()
    original=routes.serialize_week_board
    def paused(*args,**kwargs):
        entered.set()
        assert release.wait(10)
        return original(*args,**kwargs)
    monkeypatch.setattr(routes,'serialize_week_board',paused)
    with ThreadPoolExecutor(max_workers=1) as pool:
        request=pool.submit(client.get,'/v2/scheduling/week?start='+str(WEEK))
        try:
            assert entered.wait(5)
            with engine.connect() as connection:
                assert connection.scalar(select(func.pg_try_advisory_xact_lock(SCHEDULE_AUTOMATION_LOCK_KEY)))
        finally:release.set()
        assert request.result(timeout=15).status_code==200


@pytest.mark.parametrize('published',[False,True],ids=['draft','published'])
def test_assignment_swaps_still_return_correct_boards(scheduling_db,published):
    from app.services.v2_scheduling_swap_service import change_assignments
    from test_scheduling_swap_performance import NOW
    Session,actor,ids,_=scheduling_db
    with Session() as db:
        period,shifts,stores=representative(db,actor,ids,published=published)
        original_pid=period.id
        first_id,second_id=shifts[0].id,shifts[1].id
        first_employee,second_employee=shifts[0].employee_id,shifts[1].employee_id
        first_store,second_store=shifts[0].store_id,shifts[1].store_id
        result=change_assignments(db,principal=actor,shift_id=first_id,
            other_shift_id=second_id,kind='STORE',reason='Synthetic swap regression',
            expected_versions={str(period.id):period.version},
            allowed_store_ids=stores,now=NOW)
        db.commit()
        current=db.get(m.SchedulePeriod,result['period_ids'][0])
        output=board(db,actor,current,stores)
        assert output['period']['id']==current.id
        assert current.status==(m.SchedulePeriodStatus.PUBLISHED if published else m.SchedulePeriodStatus.DRAFT)
        changed=next(s for s in output['shifts'] if s['id']==result['shift_id'])
        assert changed['store_id']==second_store
        assert changed['employee_id']==first_employee
        if published:
            assert current.id!=original_pid
            assert db.get(m.SchedulePeriod,original_pid).status==m.SchedulePeriodStatus.ARCHIVED
            assert db.get(m.ScheduleShift,first_id).employee_id==first_employee
            assert db.get(m.ScheduleShift,second_id).employee_id==second_employee
        else:
            assert current.id==original_pid
            assert db.get(m.ScheduleShift,first_id).store_id==second_store
            assert db.get(m.ScheduleShift,second_id).store_id==first_store
