"""Dated departures and returns retain one identity and existing authorization."""
from datetime import date, time
from decimal import Decimal
import pytest
from sqlalchemy import select, func, text
from sqlalchemy.exc import IntegrityError
from app.models import Employee, SchedulingEligibilityPeriod, ScheduleShift, AuditLog
from app.services.v2_scheduling_lifecycle_service import (
    eligible_on, eligible_during, scheduling_status, change_eligibility)
from app.services.v2_scheduling_policy_service import evaluate_assignment, regenerate_period
from app.services.v2_scheduling_service import create_draft_period, create_shift, ShiftInput
from app.services.v2_scheduling_rules_service import upsert_employee_profile, create_coverage_requirement
from app.services.v2_scheduling_roster_service import list_scheduling_candidates, set_last_effective_date
from tests.test_v2_scheduling_foundation import scheduling_db, opening_hours


@pytest.mark.parametrize('day,expected', [
    (date(2026,10,27), False), (date(2026,10,28), True),
    (date(2026,10,29), True), (date(2026,11,1), True), (date(2026,11,2), False)])
def test_inclusive_dates(scheduling_db, day, expected):
    Session, manager, ids, _ = scheduling_db
    with Session() as db:
        e = db.get(Employee, ids['inactive'])
        change_eligibility(db, principal=manager, employee_id=e.id, action='reactivate', day=date(2026,10,28))
        change_eligibility(db, principal=manager, employee_id=e.id, action='end', day=date(2026,11,1))
        assert eligible_on(e, day) is expected
        assert e.active is False  # Scheduling actions never reactivate accounts.
        assert eligible_during(e,date(2026,10,25),date(2026,10,31))


def test_rehire_preserves_identity_unknown_start_and_gap(scheduling_db):
    Session, manager, ids, _ = scheduling_db
    with Session() as db:
        e=db.get(Employee, ids['alex']); e.last_effective_date=date(2026,9,29)
        old=(e.id,e.principal_id,e.active,e.scheduling_active,e.scheduling_lead_capable)
        change_eligibility(db, principal=manager, employee_id=e.id, action='reactivate', day=date(2026,10,28))
        assert e.eligibility_periods[0].start_date is None
        assert eligible_on(e,date(2026,9,29)) and not eligible_on(e,date(2026,9,30))
        assert not eligible_on(e,date(2026,10,27)) and eligible_on(e,date(2026,10,28))
        assert (e.id,e.principal_id,e.active,e.scheduling_active,e.scheduling_lead_capable)==old
        assert scheduling_status(e,date(2026,10,15))=='Scheduled Return'
        assert scheduling_status(e,date(2026,10,28))=='Active'
        assert e in list_scheduling_candidates(db)
        with pytest.raises(ValueError, match='Use End Scheduling'):
            set_last_effective_date(db, principal=manager, employee_id=e.id,last_effective_date=None)
        assert db.scalar(select(func.count(AuditLog.id)).where(AuditLog.action=='V2:SCHEDULING:SCHEDULING_ELIGIBILITY_CHANGED'))==1


def test_future_departure_and_status(scheduling_db):
    Session, manager, ids, _ = scheduling_db
    with Session() as db:
        e=change_eligibility(db,principal=manager,employee_id=ids['alex'],action='end',day=date(2026,10,23))
        assert scheduling_status(e,date(2026,10,15))=='Scheduled Departure'
        assert eligible_on(e,date(2026,10,23)) and not eligible_on(e,date(2026,10,24))
        assert scheduling_status(e,date(2026,10,24))=='Inactive'


def test_database_rejects_overlap_and_inclusive_same_day(scheduling_db):
    Session, manager, ids, _ = scheduling_db
    with Session() as db:
        e=db.get(Employee,ids['inactive'])
        change_eligibility(db,principal=manager,employee_id=e.id,action='reactivate',day=date(2026,10,28));db.commit()
        with pytest.raises(ValueError,match='cannot overlap'):
            change_eligibility(db,principal=manager,employee_id=e.id,action='reactivate',day=date(2026,11,1))
        db.add(SchedulingEligibilityPeriod(employee_id=e.id,start_date=date(2026,10,1),end_date=date(2026,10,28)))
        with pytest.raises(IntegrityError,match='scheduling_eligibility_no_overlap'): db.flush()


@pytest.mark.parametrize('published',[False,True])
def test_departure_conflicts_block_without_modifying_assignment(scheduling_db,published):
    from app.models import SchedulePeriodStatus
    Session,manager,ids,_=scheduling_db
    with Session() as db:
        p=create_draft_period(db,principal=manager,week_start=date(2027,1,3))
        opening_hours(db,manager,ids['north'],1)
        result=create_shift(db,principal=manager,schedule_period_id=p.id,expected_version=p.version,
            values=ShiftInput(store_id=ids['north'],employee_id=ids['alex'],shift_date=date(2027,1,4),
            start_time=time(8,45),end_time=time(22)),allowed_store_ids=(ids['north'],ids['south']))
        if published:p.status=SchedulePeriodStatus.PUBLISHED
        db.flush(); version=p.version
        with pytest.raises(ValueError,match=f'assignment #{result.shift_id}') as conflict:
            change_eligibility(db,principal=manager,employee_id=ids['alex'],action='end',day=date(2027,1,3),today=date(2027,1,1))
        assert conflict.value.assignment_ids == (result.shift_id,)
        assert db.get(Employee,ids['alex']).eligibility_periods==[]
        assert db.get(ScheduleShift,result.shift_id).employee_id==ids['alex'] and p.version==version


@pytest.mark.parametrize('return_day', [28, 29])
def test_generator_midweek_return_before_return_date(scheduling_db, return_day):
    Session,manager,ids,_=scheduling_db
    with Session() as db:
        for key in ('alex','blair'):db.get(Employee,ids[key]).scheduling_active=False
        e=db.get(Employee,ids['inactive'])
        change_eligibility(db,principal=manager,employee_id=e.id,action='reactivate',day=date(2026,10,return_day))
        upsert_employee_profile(db,principal=manager,employee_id=e.id,home_store_id=ids['north'],
            target_weekly_hours=Decimal('0'),target_shifts_per_week=3,approval_weekly_hours=Decimal('60'),
            allowed_store_ids=(ids['north'],ids['south']))
        for weekday in range(7):
            opening_hours(db,manager,ids['north'],weekday)
            create_coverage_requirement(db,principal=manager,store_id=ids['north'],day_of_week=weekday,
                start_time=time(9),end_time=time(22),minimum_employee_count=1,
                allowed_store_ids=(ids['north'],ids['south']))
        p=create_draft_period(db,principal=manager,week_start=date(2026,10,25))
        regenerate_period(db,principal=manager,schedule_period_id=p.id)
        rows=list(db.scalars(select(ScheduleShift).where(ScheduleShift.schedule_period_id==p.id)))
        assigned=[s for s in rows if s.employee_id==e.id]
        assert len(assigned)==3
        assert all(s.shift_date>=date(2026,10,return_day) for s in assigned)
        assert all(evaluate_assignment(db,employee_id=e.id,store_id=s.store_id,shift_date=s.shift_date,start_time=s.start_time,end_time=s.end_time,exclude_shift_id=s.id,schedule_period_id=p.id).eligible for s in assigned)
        assert all(s.employee_id is None for s in rows if s.shift_date<date(2026,10,return_day))
        assert not evaluate_assignment(db,employee_id=e.id,store_id=ids['north'],shift_date=date(2026,10,27),start_time=time(8,45),end_time=time(22)).eligible


def test_legacy_unknown_dates_not_reinterpreted(scheduling_db):
    Session,manager,ids,_=scheduling_db
    with Session() as db:
        assert eligible_on(db.get(Employee,ids['alex']),date(1990,1,1))
        assert not eligible_on(db.get(Employee,ids['inactive']),date(2026,10,28))
        assert db.scalar(select(func.count(SchedulingEligibilityPeriod.id)))==0


def test_permissions_denial_preserves_employee(scheduling_db):
    from app.models import PrincipalPermissionOverride
    Session,manager,ids,_=scheduling_db
    with Session() as db:
        db.add(PrincipalPermissionOverride(principal_id=manager.id,permission_key='scheduling.manage_preferences',allowed=False));db.flush()
        with pytest.raises(PermissionError):
            change_eligibility(db,principal=manager,employee_id=ids['alex'],action='end',day=date(2026,10,23))
        assert db.get(Employee,ids['alex']).eligibility_periods==[]


def test_concurrent_rehires_do_not_create_overlapping_periods(scheduling_db):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    Session,manager,ids,_=scheduling_db
    barrier=Barrier(2)
    def attempt(day):
        with Session() as db:
            barrier.wait()
            try:
                change_eligibility(db,principal=manager,employee_id=ids['inactive'],action='reactivate',day=day)
                db.commit();return 'saved'
            except ValueError:
                db.rollback();return 'rejected'
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(attempt,[date(2026,10,28),date(2026,10,29)]))
    assert sorted(results)==['rejected','saved']
    with Session() as db:assert len(db.get(Employee,ids['inactive']).eligibility_periods)==1


def test_ineligible_gap_does_not_accumulate_weekend_opportunities(scheduling_db):
    from app.services.v2_scheduling_request_pattern_service import _raw_pattern
    Session,manager,ids,_=scheduling_db
    with Session() as db:
        e=db.get(Employee,ids['alex']);e.last_effective_date=date(2026,8,15)
        change_eligibility(db,principal=manager,employee_id=e.id,action='reactivate',day=date(2026,10,28))
        raw=_raw_pattern(db,employee=e,profile=None,start=date(2026,8,16),end=date(2026,10,27))
        assert raw['saturday'].eligible_dates==() and raw['sunday'].eligible_dates==()


@pytest.mark.parametrize('day,allowed',[(27,False),(28,True),(31,True)])
def test_callout_and_manual_workflows_use_return_date(scheduling_db,day,allowed):
    from app.services.v2_scheduling_exception_service import commitment_eligibility
    from tests.test_v2_lead_duty import period, shift
    from app.services.v2_scheduling_service import SchedulingValidationError
    Session,manager,ids,_=scheduling_db
    with Session() as db:
        e=db.get(Employee,ids['blair']);e.last_effective_date=date(2026,9,29)
        change_eligibility(db,principal=manager,employee_id=e.id,action='reactivate',day=date(2026,10,28))
        p=period(db,manager,date(2026,10,day),status='DRAFT')
        row=shift(db,manager,p,ids['alex'],ids['north'],date(2026,10,day),lead=False)
        assert commitment_eligibility(db,row,e.id,today=date(2026,10,15)).eligible is allowed
        opening_hours(db,manager,ids['south'],(date(2026,10,day).weekday()+1)%7)
        def manual():return create_shift(db,principal=manager,schedule_period_id=p.id,expected_version=p.version,
            values=ShiftInput(store_id=ids['south'],employee_id=e.id,shift_date=date(2026,10,day),start_time=time(8,45),end_time=time(22)),
            allowed_store_ids=(ids['north'],ids['south']))
        if allowed:assert manual().shift_id
        else:
            with pytest.raises(SchedulingValidationError,match='not eligible'):manual()


def test_nonoverlap_database_constraint_serializes_raw_concurrent_writes(scheduling_db):
    from sqlalchemy.exc import DBAPIError
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    Session,manager,ids,_=scheduling_db
    barrier=Barrier(2)
    def insert(day):
        with Session() as db:
            barrier.wait()
            try:
                db.execute(text('INSERT INTO scheduling_eligibility_periods(employee_id,start_date) VALUES (:id,:day)'),{'id':ids['inactive'],'day':day})
                db.commit();return 'saved'
            except DBAPIError as exc:
                # Concurrent exclusion checks can reject the loser as either
                # an exclusion violation or a deadlock victim. Other failures
                # must still escape, and exactly one transaction must commit.
                if getattr(exc.orig,'sqlstate',None) not in ('23P01','40P01'):
                    raise
                db.rollback();return 'rejected'
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(insert,[date(2026,10,28),date(2026,10,29)]))==['rejected','saved']
    with Session() as db:
        retained=list(db.scalars(select(SchedulingEligibilityPeriod).where(
            SchedulingEligibilityPeriod.employee_id==ids['inactive'],
            SchedulingEligibilityPeriod.start_date.in_([date(2026,10,28),date(2026,10,29)]))))
        assert len(retained)==1 and retained[0].end_date is None


@pytest.mark.parametrize('override',[False,True])
def test_approval_publication_cannot_override_dated_eligibility(scheduling_db,override):
    from app.services.v2_scheduling_service import approve_schedule,publish_schedule,SchedulingValidationError
    Session,manager,ids,_=scheduling_db
    with Session() as db:
        e=db.get(Employee,ids['alex']);e.last_effective_date=date(2026,9,29)
        change_eligibility(db,principal=manager,employee_id=e.id,action='reactivate',day=date(2026,10,28))
        p=create_draft_period(db,principal=manager,week_start=date(2026,10,25))
        opening_hours(db,manager,ids['north'],2)
        row=ScheduleShift(schedule_period_id=p.id,employee_id=e.id,store_id=ids['north'],shift_date=date(2026,10,27),
            start_time=time(8,45),end_time=time(22),created_by_principal_id=manager.id,updated_by_principal_id=manager.id)
        db.add(row);db.flush()
        with pytest.raises(SchedulingValidationError,match='not eligible'):
            approve_schedule(db,principal=manager,schedule_period_id=p.id,expected_version=p.version,allowed_store_ids=(ids['north'],ids['south']))
        with pytest.raises(SchedulingValidationError,match='not eligible'):
            publish_schedule(db,principal=manager,schedule_period_id=p.id,expected_version=p.version,
                allowed_store_ids=(ids['north'],ids['south']),allow_serious_warnings=override,confirmed=override,override_reason='Cannot bypass dates')
        assert row.employee_id==e.id


def test_rehire_detects_existing_assignments_during_gap(scheduling_db):
    from tests.test_v2_lead_duty import period,shift
    Session,manager,ids,_=scheduling_db
    with Session() as db:
        e=db.get(Employee,ids['blair']);e.scheduling_active=False;e.last_effective_date=date(2026,9,29)
        row=shift(db,manager,period(db,manager,date(2026,10,20)),e.id,ids['north'],date(2026,10,20))
        with pytest.raises(ValueError,match=f'assignment #{row.id}') as conflict:
            change_eligibility(db,principal=manager,employee_id=e.id,action='reactivate',day=date(2026,10,28),today=date(2026,10,15))
        assert conflict.value.assignment_ids == (row.id,)
        assert e.eligibility_periods==[] and not e.scheduling_active


def test_rehire_retains_disabled_profile_restrictions_without_extra_toggle(scheduling_db):
    from app.models import EmployeeSchedulingProfile
    Session,manager,ids,_=scheduling_db
    with Session() as db:
        e=db.get(Employee,ids['blair']);e.scheduling_active=False;e.last_effective_date=date(2026,9,29)
        profile=EmployeeSchedulingProfile(employee_id=e.id,active=False,maximum_weekly_hours=Decimal('10'),
            target_weekly_hours=Decimal('0'),target_shifts_per_week=3,
            created_by_principal_id=manager.id,updated_by_principal_id=manager.id)
        db.add(profile);db.flush()
        change_eligibility(db,principal=manager,employee_id=e.id,action='reactivate',day=date(2026,10,28))
        result=evaluate_assignment(db,employee_id=e.id,store_id=ids['north'],shift_date=date(2026,10,28),start_time=time(8,45),end_time=time(22))
        assert 'MAX_WEEKLY_HOURS' in {reason.code for reason in result.reasons}
        assert not profile.active and not e.scheduling_active


def test_edit_rehire_in_place_with_audit_and_stale_protection(scheduling_db):
    from app.services.v2_scheduling_lifecycle_service import edit_eligibility_period
    Session,manager,ids,_=scheduling_db
    with Session() as db:
        employee=db.get(Employee,ids['alex']);employee.last_effective_date=date(2026,9,29)
        identity=(employee.id,employee.principal_id,employee.active,employee.scheduling_active)
        change_eligibility(db,principal=manager,employee_id=employee.id,action='reactivate',day=date(2026,10,23))
        period=next(p for p in employee.eligibility_periods if p.start_date)
        before=period.updated_at;original_ids=[p.id for p in employee.eligibility_periods]
        edit_eligibility_period(db,principal=manager,employee_id=employee.id,period_id=period.id,
            start_date=date(2026,10,28),end_date=None,expected_updated_at=before,reason='Correct entered return')
        assert [p.id for p in employee.eligibility_periods]==original_ids
        assert not eligible_on(employee,date(2026,10,27)) and eligible_on(employee,date(2026,10,28))
        assert identity==(employee.id,employee.principal_id,employee.active,employee.scheduling_active)
        assert db.scalar(select(func.count(AuditLog.id)).where(AuditLog.action=='V2:SCHEDULING:SCHEDULING_ELIGIBILITY_CHANGED'))==2
        with pytest.raises(ValueError,match='another user'):
            edit_eligibility_period(db,principal=manager,employee_id=employee.id,period_id=period.id,
                start_date=date(2026,10,29),end_date=None,expected_updated_at=before)
        assert period.start_date==date(2026,10,28)
        edit_eligibility_period(db,principal=manager,employee_id=employee.id,period_id=period.id,
            start_date=date(2026,10,28),end_date=date(2026,11,3))
        assert eligible_on(employee,date(2026,11,3)) and not eligible_on(employee,date(2026,11,4))


def test_edit_rejects_overlap_missing_start_and_wrong_employee(scheduling_db):
    from app.services.v2_scheduling_lifecycle_service import edit_eligibility_period
    Session,manager,ids,_=scheduling_db
    with Session() as db:
        employee=db.get(Employee,ids['alex']);employee.last_effective_date=date(2026,9,29)
        change_eligibility(db,principal=manager,employee_id=employee.id,action='reactivate',day=date(2026,10,23))
        period=next(p for p in employee.eligibility_periods if p.start_date)
        for start,end,message in [(date(2026,9,29),None,'overlap'),(None,None,'first eligible'),(date(2026,10,23),date(2026,10,22),'on or after')]:
            with pytest.raises(ValueError,match=message):
                edit_eligibility_period(db,principal=manager,employee_id=employee.id,period_id=period.id,start_date=start,end_date=end)
        with pytest.raises(ValueError,match='not found for this employee'):
            edit_eligibility_period(db,principal=manager,employee_id=ids['blair'],period_id=period.id,start_date=date(2026,10,24),end_date=None)
        assert period.start_date==date(2026,10,23) and len(employee.eligibility_periods)==2


@pytest.mark.parametrize('published',[False,True])
def test_edit_dates_preserves_conflicting_assignments(scheduling_db,published):
    from app.models import SchedulePeriodStatus
    from app.services.v2_scheduling_lifecycle_service import edit_eligibility_period
    Session,manager,ids,_=scheduling_db
    with Session() as db:
        employee=db.get(Employee,ids['alex']);employee.last_effective_date=date(2026,9,29)
        change_eligibility(db,principal=manager,employee_id=employee.id,action='reactivate',day=date(2027,1,3))
        period=next(p for p in employee.eligibility_periods if p.start_date)
        schedule=create_draft_period(db,principal=manager,week_start=date(2027,1,3))
        opening_hours(db,manager,ids['north'],1)
        outcome=create_shift(db,principal=manager,schedule_period_id=schedule.id,expected_version=schedule.version,
            values=ShiftInput(store_id=ids['north'],employee_id=employee.id,shift_date=date(2027,1,4),start_time=time(8,45),end_time=time(22)),allowed_store_ids=(ids['north'],ids['south']))
        if published:schedule.status=SchedulePeriodStatus.PUBLISHED
        version=schedule.version
        with pytest.raises(ValueError,match=f'assignment #{outcome.shift_id}') as conflict:
            edit_eligibility_period(db,principal=manager,employee_id=employee.id,period_id=period.id,start_date=date(2027,1,5),end_date=None)
        assert conflict.value.assignment_ids == (outcome.shift_id,)
        assert period.start_date==date(2027,1,3) and schedule.version==version
        assert db.get(ScheduleShift,outcome.shift_id).employee_id==employee.id


def test_required_coverage_ignores_preferred_hours_but_keeps_hard_maximum(scheduling_db):
    from app.models import SchedulePeriodStatus,EmployeeSchedulingProfile
    from app.services.v2_scheduling_policy_service import choose_employee_for_shift
    from app.services.v2_scheduling_service import validate_publication_assignments,SchedulingValidationError
    Session,manager,ids,_=scheduling_db
    with Session() as db:
        db.get(Employee,ids['blair']).scheduling_active=False
        profile=upsert_employee_profile(db,principal=manager,employee_id=ids['alex'],home_store_id=None,target_weekly_hours=Decimal('0'),
            target_shifts_per_week=3,approval_weekly_hours=Decimal('40'),allowed_store_ids=(ids['north'],ids['south']))
        period=create_draft_period(db,principal=manager,week_start=date(2027,1,3))
        for day,weekday in [(3,0),(4,1),(5,2),(8,5)]:opening_hours(db,manager,ids['north'],weekday)
        for day in (3,4,5):
            create_shift(db,principal=manager,schedule_period_id=period.id,expected_version=period.version,
                values=ShiftInput(store_id=ids['north'],employee_id=ids['alex'],shift_date=date(2027,1,day),start_time=time(8,45),end_time=time(22)),allowed_store_ids=(ids['north'],ids['south']))
        row=ScheduleShift(schedule_period_id=period.id,store_id=ids['north'],shift_date=date(2027,1,8),
            start_time=time(8,45),end_time=time(22),created_by_principal_id=manager.id,updated_by_principal_id=manager.id)
        db.add(row);db.flush()
        chosen,_=choose_employee_for_shift(db,shift=row)
        assert chosen.id==ids['alex']
        row.employee_id=chosen.id;db.flush()
        result=evaluate_assignment(db,employee_id=chosen.id,store_id=row.store_id,shift_date=row.shift_date,
            start_time=row.start_time,end_time=row.end_time,exclude_shift_id=row.id)
        assert result.eligible and result.requires_hour_approval and result.resulting_hours==Decimal('53.00')
        profile.maximum_weekly_hours=Decimal('50');db.flush()
        with pytest.raises(SchedulingValidationError,match='maximum is 50'):
            validate_publication_assignments(db,period=period,allowed_store_ids=(ids['north'],ids['south']))


def test_edit_eligibility_honors_explicit_permission_denial(scheduling_db):
    from app.models import PrincipalPermissionOverride
    from app.services.v2_scheduling_lifecycle_service import edit_eligibility_period
    Session,manager,ids,_=scheduling_db
    with Session() as db:
        employee=db.get(Employee,ids['inactive'])
        change_eligibility(db,principal=manager,employee_id=employee.id,action='reactivate',day=date(2026,10,28))
        period=employee.eligibility_periods[0]
        db.add(PrincipalPermissionOverride(principal_id=manager.id,permission_key='scheduling.manage_preferences',allowed=False));db.flush()
        with pytest.raises(PermissionError):
            edit_eligibility_period(db,principal=manager,employee_id=employee.id,period_id=period.id,start_date=date(2026,10,29),end_date=None)
        assert period.start_date==date(2026,10,28)


def test_leave_and_new_hire_stay_on_board_without_being_assignable(scheduling_db, monkeypatch):
    from app.services.v2_scheduling_board_service import serialize_week_board

    Session, manager, ids, _ = scheduling_db
    today = date(2027, 1, 1)
    last_day = date(2027, 1, 9)
    first_day = date(2027, 4, 12)
    stores = (ids['north'], ids['south'])
    monkeypatch.setattr('app.services.v2_scheduling_lead_duty_service.business_today', lambda db: today)

    with Session() as db:
        for key in ('alex', 'blair'):
            upsert_employee_profile(db, principal=manager, employee_id=ids[key], home_store_id=ids['north'],
                target_weekly_hours=Decimal('0'), target_shifts_per_week=3,
                approval_weekly_hours=Decimal('60'), allowed_store_ids=stores)
        # Start from an existing dated period to exercise closing and opening it in one save.
        leave = change_eligibility(db, principal=manager, employee_id=ids['alex'],
            action='start', day=today, today=today)
        change_eligibility(db, principal=manager, employee_id=leave.id,
            action='end', day=last_day, resume_date=first_day, today=today)
        # An inactive hire with an old date saved from the training screen can
        # activate directly, then move the date without creating another period.
        incoming = db.get(Employee, ids['blair'])
        incoming.scheduling_active = False
        incoming.first_schedule_date = date(2027, 5, 1)
        hire = change_eligibility(db, principal=manager, employee_id=incoming.id,
            action='start', day=date(2027, 4, 19), today=today)
        change_eligibility(db, principal=manager, employee_id=hire.id,
            action='start', day=first_day, today=today)
        assert len(hire.eligibility_periods) == 1 and hire.first_schedule_date is None
        assert leave.active and hire.active and eligible_on(leave, last_day)

        def board(week, store):
            result = serialize_week_board(db, week_start=week, selected_store_ids=(store,),
                all_authorized_store_ids=stores, permission_flags={})
            return {row['id']: row for row in result['employees']}

        gap = board(date(2027, 3, 7), ids['north'])
        for employee in (leave, hire):
            row = gap[employee.id]
            assert not row['active']
            assert all(day['indicators'][0]['label'] == 'Outside scheduling dates' for day in row['days'])
            assert employee.id not in board(date(2027, 3, 7), ids['south'])
        assert all(board(date(2027, 4, 11), ids['north'])[e.id]['active'] for e in (leave, hire))

        opening_hours(db, manager, ids['north'], 0)
        opening_hours(db, manager, ids['north'], 1)
        period = create_draft_period(db, principal=manager, week_start=date(2027, 4, 11))
        for employee in (leave, hire):
            for day, allowed in ((date(2027, 4, 11), False), (first_day, True)):
                result = evaluate_assignment(db, employee_id=employee.id, store_id=ids['north'],
                    shift_date=day, start_time=time(8, 45), end_time=time(22), schedule_period_id=period.id)
                assert result.eligible is allowed


def test_leave_return_does_not_conflict_with_existing_shift_on_return(scheduling_db):
    Session, manager, ids, _ = scheduling_db
    today = date(2027, 1, 1)
    first_day = date(2027, 4, 12)
    with Session() as db:
        period = create_draft_period(db, principal=manager, week_start=date(2027, 4, 11))
        opening_hours(db, manager, ids['north'], 1)
        shift = create_shift(db, principal=manager, schedule_period_id=period.id, expected_version=period.version,
            values=ShiftInput(store_id=ids['north'], employee_id=ids['alex'], shift_date=first_day,
                start_time=time(8, 45), end_time=time(22)), allowed_store_ids=(ids['north'], ids['south']))
        employee = change_eligibility(db, principal=manager, employee_id=ids['alex'],
            action='end', day=date(2027, 1, 9), resume_date=first_day, today=today)
        assert db.get(ScheduleShift, shift.shift_id).employee_id == employee.id
        assert eligible_on(employee, first_day)
