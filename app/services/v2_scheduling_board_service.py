from __future__ import annotations
from app.services.scheduling_performance import measured

from app.services.read_scope import read_operation
from app.services.v2_scheduling_allocation_service import allocation_on, weekly_allocation, leave_exception

from collections import defaultdict
from copy import copy
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.services.v2_scheduling_lifecycle_service import within_employment_dates, eligible_during, eligible_on
from app.models import (
    AttendancePointEntry,
    CoverageRequirement,
    Employee,
    EmployeeSchedulingProfile,
    EmployeeSchedulingStorePreference,
    EmployeeSchedulingWindow,
    ScheduleAttendanceEvent,
    SchedulePeriod,
    SchedulePeriodStatus,
    ScheduleShift,
    ScheduleShiftType,
    ScheduleWarning,
    ScheduleWarningSeverity,
    Store,
    TimeOffRequest,
    TimeOffRequestStatus,
)
from app.models import (
    Principal as PrincipalModel,
)
from app.services.v2_scheduling_attendance_service import serialize_attendance_event
from app.services.v2_scheduling_coverage_service import (
    rebuild_schedule_warnings,
    scheduling_weekday,
)
from app.services.v2_scheduling_pattern_service import (
    alternating_week_for_date,
    mask_label,
)
from app.services.v2_scheduling_roster_service import is_scheduling_candidate
from app.services.v2_scheduling_rules_service import estimate_labor_cost
from app.services.v2_scheduling_service import scheduled_paid_minutes
from app.services.v2_store_shift_service import list_store_shifts

COVERAGE_WARNING_TYPES = frozenset({
    'EXCESS_COVERAGE',
    'NO_ASSIGNED_EMPLOYEE',
    'INSUFFICIENT_COVERAGE',
    'DOUBLE_COVERAGE_UNFILLED',
    'SHIFT_ON_CLOSED_DATE',
    'SHIFT_OUTSIDE_OPERATING_HOURS',
})
WEEKDAY_NAMES = ('Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday')


def normalize_week_start(value: date) -> date:
    return value - timedelta(days=(value.weekday() + 1) % 7)


def _hours(minutes: int) -> float:
    return float((Decimal(minutes) / Decimal(60)).quantize(Decimal('0.01')))


def _duration_label(minutes: int) -> str:
    hours, remaining = divmod(minutes, 60)
    return f'{hours}h {remaining:02d}m'


def _clock(value) -> str:
    return value.strftime('%-I:%M %p')


@measured('scheduling_period_data')
def _period_for_week(
    db: Session, week_start: date, schedule_period_id: int | None = None,
) -> tuple[SchedulePeriod | None, SchedulePeriod | None, list[SchedulePeriod]]:
    periods = db.execute(
        select(SchedulePeriod).where(SchedulePeriod.week_start_date == week_start).order_by(
            SchedulePeriod.revision_number.desc()
        )
    ).scalars().all()
    from app.services.v2_scheduling_lead_duty_service import business_today
    # Current/future board selection must never inherit retrospective editing.
    if week_start + timedelta(days=6) >= business_today(db):
        periods = [row for row in periods if not row.is_historical]
        if schedule_period_id is not None and not any(row.id == schedule_period_id for row in periods):
            schedule_period_id = None
    selected = next((row for row in periods if row.id == schedule_period_id), None)
    if schedule_period_id is not None and selected is None:
        raise ValueError('The requested schedule period does not match this week.')
    draft = next((row for row in periods if row.status == SchedulePeriodStatus.DRAFT), None)
    published = next((row for row in periods if row.status == SchedulePeriodStatus.PUBLISHED), None)
    historical = next((row for row in periods if row.historical_locked_at), None)
    return selected or draft or historical or published, published, periods


def _indicator_label(kind: str) -> str:
    return {
        'PREFERRED': 'Preferred time',
        'AVAILABLE': 'Available time',
        'HARD_UNAVAILABLE': 'Hard unavailable',
        'TIME_OFF': 'Approved time off',
    }[kind]


@read_operation
@measured('scheduling_board')
def serialize_week_board(
    db: Session,
    *,
    week_start: date,
    selected_store_ids: tuple[int, ...],
    all_authorized_store_ids: tuple[int, ...],
    permission_flags: dict[str, bool],
    schedule_period_id: int | None = None,
    historical_admin: bool = False,
    removal_admin: bool = False,
    historical_edit: bool = False,
    include_former: bool = False,
    fresh_warning_revision: tuple[int, int] | None = None,
    mutation_shift_ids: tuple[int, ...] | None = None,
    principal=None,
) -> dict:
    from app.services.scheduling_shift_lead_service import has_shift_lead_permission
    if schedule_period_id is not None:
        requested_period = db.get(SchedulePeriod, schedule_period_id)
        if requested_period is None:
            raise ValueError('Schedule period not found.')
        week_start = requested_period.week_start_date
    week_start = normalize_week_start(week_start)
    week_end = week_start + timedelta(days=6)
    from app.services.v2_scheduling_lead_duty_service import business_today
    past_week = week_end < business_today(db)
    historical_edit = bool(historical_edit and historical_admin and past_week)
    include_former = bool(include_former and historical_admin and past_week)
    period, current_published, history = _period_for_week(db, week_start, schedule_period_id)
    historical_edit = bool(historical_edit and period and period.is_historical
                           and period.status == SchedulePeriodStatus.DRAFT)
    direct_edit = bool(not past_week and period and not period.is_historical
        and not period.cleared_at and permission_flags.get('scheduling.edit_draft_shifts')
        and (period.status == SchedulePeriodStatus.DRAFT or period.status == SchedulePeriodStatus.PUBLISHED
             and permission_flags.get('scheduling.modify_published')
             and not any(row.status == SchedulePeriodStatus.DRAFT for row in history)))
    selected_set = set(selected_store_ids)
    stores = db.execute(
        select(Store).where(
            Store.id.in_(selected_store_ids), Store.active.is_(True),
        ).order_by(Store.name, Store.id)
    ).scalars().all() if selected_store_ids else []
    store_by_id = {row.id: row for row in stores}
    summary_stores = db.execute(
        select(Store).where(
            Store.id.in_(all_authorized_store_ids), Store.active.is_(True),
        ).order_by(Store.name, Store.id)
    ).scalars().all() if all_authorized_store_ids else []
    shift_types = db.execute(
        select(ScheduleShiftType).where(ScheduleShiftType.active.is_(True)).order_by(
            ScheduleShiftType.display_order, ScheduleShiftType.name
        )
    ).scalars().all()

    shifts = []
    warnings = []
    if period is not None:
        shifts = db.execute(
            select(ScheduleShift).where(
                ScheduleShift.schedule_period_id == period.id,
                ScheduleShift.store_id.in_(selected_store_ids),
            ).order_by(ScheduleShift.shift_date, ScheduleShift.start_time, ScheduleShift.id)
        ).scalars().all()
        warnings = db.execute(
            select(ScheduleWarning).where(
                ScheduleWarning.schedule_period_id == period.id,
                ScheduleWarning.store_id.in_(selected_store_ids),
            ).order_by(
                ScheduleWarning.severity.desc(), ScheduleWarning.warning_date,
                ScheduleWarning.start_time, ScheduleWarning.id,
            )
        ).scalars().all()
        if (period.cleared_at is None and not period.is_historical
                and fresh_warning_revision != (period.id, period.version)):
            # A GET observes fresh rules/evidence without maintaining shared rows.
            # IDs are view-local anchors; no transient warning is attached to db.
            from app.services.v2_scheduling_coverage_service import evaluate_schedule_warnings
            warnings = [row for row in evaluate_schedule_warnings(db, schedule_period_id=period.id)
                        if row.store_id in selected_set]
            for index, warning in enumerate(warnings, 1):
                warning.id = -index
            warnings.sort(key=lambda w: (-list(ScheduleWarningSeverity).index(w.severity), w.warning_date,
                                         w.start_time is None, w.start_time or time.min, -w.id))

    if period and period.is_historical:
        warnings = []
    from app.services.v2_scheduling_exception_service import effective_shift_segments
    effective_by_shift = {row.id: effective_shift_segments(db, row) for row in shifts}
    if mutation_shift_ids is not None and any(getattr(segment, 'is_coverage', False)
            for segments in effective_by_shift.values() for segment in segments):
        mutation_shift_ids = None  # Linked cards require a complete canonical projection.
    referenced_employee_ids = {row.employee_id for row in shifts if row.employee_id is not None}
    referenced_employee_ids.update(segment.employee_id for segments in effective_by_shift.values()
                                   for segment in segments if segment.employee_id is not None)
    historical_evidence_ids = set()
    if past_week:
        for event in db.scalars(select(ScheduleAttendanceEvent).join(ScheduleShift,
                ScheduleShift.id == ScheduleAttendanceEvent.schedule_shift_id).where(
                ScheduleShift.shift_date.between(week_start, week_end),
                ScheduleShift.store_id.in_(selected_store_ids), ScheduleAttendanceEvent.voided_at.is_(None))):
            historical_evidence_ids.update(eid for eid in (event.original_employee_id, event.replacement_employee_id) if eid)
    employee_rows = db.execute(
        select(Employee, EmployeeSchedulingProfile).outerjoin(
            EmployeeSchedulingProfile,
            EmployeeSchedulingProfile.employee_id == Employee.id,
        ).order_by(Employee.full_name, Employee.id)
    ).all()
    all_scope = set(selected_store_ids) == set(all_authorized_store_ids)
    from app.services.scheduling_training_service import training_on
    included: list[tuple[Employee, EmployeeSchedulingProfile | None]] = []
    for employee, profile in employee_rows:
        referenced = employee.id in referenced_employee_ids or employee.id in historical_evidence_ids
        trainee = any(training_on(db,employee.id,week_start+timedelta(days=i)) for i in range(7))
        if trainee and employee.active and (all_scope or profile and profile.home_store_id in selected_set):
            included.append((employee,profile));continue
        if include_former:
            included.append((employee, profile))
            continue
        dated_historical_candidate = (past_week and employee.last_effective_date is not None
                                      and employee.last_effective_date >= week_start)
        has_upcoming_start = any(p.start_date and p.start_date > week_end
                                 for p in employee.eligibility_periods)
        # Board membership is separate from eligibility to take a shift.
        keep_dated_row = not past_week and (
            has_upcoming_start or (employee.eligibility_periods and employee.active))
        roster_candidate = (keep_dated_row or dated_historical_candidate
                            or eligible_during(employee, week_start, week_end))
        if not roster_candidate and not referenced:
            continue
        if referenced:
            included.append((employee, profile))
            continue
        if (
            profile is not None and profile.home_store_id in selected_set
        ) or (
            roster_candidate and all_scope
            and (profile is None or profile.home_store_id is None)
        ):
            included.append((employee, profile))
    employee_ids = {row.id for row, _ in included}

    attendance_rows = list(db.execute(select(ScheduleAttendanceEvent).where(
        ScheduleAttendanceEvent.schedule_shift_id.in_([row.id for row in shifts] or (-1,))
    ).order_by(ScheduleAttendanceEvent.created_at, ScheduleAttendanceEvent.id)).scalars())
    attendance_employee_ids = {
        employee_id for row in attendance_rows
        for employee_id in (row.original_employee_id, row.replacement_employee_id)
        if employee_id is not None
    }
    attendance_employees = {row.id: row for row in db.execute(select(Employee).where(
        Employee.id.in_(attendance_employee_ids or (-1,)))).scalars()}
    attendance_principal_ids = {
        principal_id for row in attendance_rows
        for principal_id in (row.recorded_by_principal_id, row.voided_by_principal_id)
        if principal_id is not None
    }
    attendance_principals = {row.id: row for row in db.execute(select(PrincipalModel).where(
        PrincipalModel.id.in_(attendance_principal_ids or (-1,)))).scalars()}
    attendance_point_rows = list(db.execute(select(AttendancePointEntry).where(
        AttendancePointEntry.attendance_event_id.in_(
            [row.id for row in attendance_rows] or (-1,)))).scalars())
    attendance_points_by_event: dict[int, list[AttendancePointEntry]] = defaultdict(list)
    for point in attendance_point_rows:
        attendance_points_by_event[point.attendance_event_id].append(point)
    attendance_by_shift: dict[int, list[dict]] = defaultdict(list)
    for row in attendance_rows:
        serialized = serialize_attendance_event(
            row, employees=attendance_employees, principals=attendance_principals)
        linked_points = attendance_points_by_event.get(row.id, [])
        serialized.update({
            'point_entry_count': len(linked_points),
            'active_point_entry_count': sum(point.reversed_at is None for point in linked_points),
            'point_reconciliation_required': bool(
                row.voided_at is not None
                and any(point.reversed_at is None for point in linked_points)),
        })
        attendance_by_shift[row.schedule_shift_id].append(serialized)
    can_record_attendance = bool(permission_flags.get('scheduling.attendance.record', False))
    today = datetime.now(ZoneInfo('America/Los_Angeles')).date()
    from app.models import LeadDutyOutcome
    from app.services.v2_scheduling_lead_duty_service import lead_duty_facts
    lead_people = {e.id: e.full_name for e in db.scalars(select(Employee))}
    lead_facts = {f['business_date']: f for f in lead_duty_facts(
        db, start_date=week_start, end_date=week_end, as_of_date=today,
        current_period_id=period.id if period else None)}
    lead_history = defaultdict(list)
    for resolution in db.scalars(select(LeadDutyOutcome).where(
            LeadDutyOutcome.business_date.between(week_start, week_end)).order_by(LeadDutyOutcome.id)):
        lead_history[resolution.business_date].append({
            'id': resolution.id, 'outcome': resolution.outcome,
            'employee_name': lead_people.get(resolution.employee_id), 'reason': resolution.reason,
            'voided': resolution.voided_at is not None, 'void_reason': resolution.void_reason,
            'recorded_at': resolution.created_at.isoformat(),
            'recorded_by_principal_id': resolution.recorded_by_principal_id,
            'recorded_by': db.get(PrincipalModel, resolution.recorded_by_principal_id).username})
    for day, fact in lead_facts.items():
        fact.update(business_date=day.isoformat(),
                    scheduled_employee_name=lead_people.get(fact['scheduled_employee_id']),
                    employee_name=lead_people.get(fact['employee_id']),
                    display_outcome=('Needs reassignment' if fact['reason'] == 'LEAD_REASSIGNMENT_NEEDED' else
                        'Current (scheduled)' if day == today and fact['outcome'] == 'RESERVATION' else
                        'Current (handoff)' if fact['outcome'] == 'CURRENT' else fact['outcome'].replace('_', ' ').title()))


    windows = db.execute(
        select(EmployeeSchedulingWindow).where(
            EmployeeSchedulingWindow.employee_id.in_(employee_ids),
            EmployeeSchedulingWindow.active.is_(True),
        ).order_by(EmployeeSchedulingWindow.day_of_week, EmployeeSchedulingWindow.start_time)
    ).scalars().all() if employee_ids else []
    windows_by_employee_day: dict[tuple[int, int], list[EmployeeSchedulingWindow]] = defaultdict(list)
    for row in windows:
        windows_by_employee_day[(row.employee_id, row.day_of_week)].append(row)

    preferences = db.execute(
        select(EmployeeSchedulingStorePreference).where(
            EmployeeSchedulingStorePreference.employee_id.in_(employee_ids),
            EmployeeSchedulingStorePreference.store_id.in_(selected_store_ids),
            EmployeeSchedulingStorePreference.active.is_(True),
        ).order_by(EmployeeSchedulingStorePreference.preference_rank.nullslast())
    ).scalars().all() if employee_ids else []
    preferred_stores: dict[int, list[int]] = defaultdict(list)
    for row in preferences:
        preferred_stores[row.employee_id].append(row.store_id)

    time_off = db.execute(
        select(TimeOffRequest).where(
            TimeOffRequest.employee_id.in_(employee_ids),
            TimeOffRequest.status == TimeOffRequestStatus.APPROVED,
            TimeOffRequest.start_date <= week_end,
            TimeOffRequest.end_date >= week_start,
        )
    ).scalars().all() if employee_ids else []
    time_off_by_employee_day: dict[tuple[int, date], list[dict]] = defaultdict(list)
    for row in time_off:
        day = max(row.start_date, week_start)
        through = min(row.end_date, week_end)
        while day <= through:
            time_off_by_employee_day[(row.employee_id, day)].append({
                'kind': 'TIME_OFF',
                'label': _indicator_label('TIME_OFF'),
                'full_day': row.full_day,
                'start_time': row.start_time.isoformat() if row.start_time else None,
                'end_time': row.end_time.isoformat() if row.end_time else None,
                'display': 'All day' if row.full_day else f'{_clock(row.start_time)}–{_clock(row.end_time)}',
            })
            day += timedelta(days=1)

    warning_count_by_employee: dict[int, int] = defaultdict(int)
    warning_ids_by_shift: dict[int, list[int]] = defaultdict(list)
    warning_count_by_store: dict[int, int] = defaultdict(int)
    warning_count_by_date: dict[date, int] = defaultdict(int)
    for warning in warnings:
        if warning.employee_id is not None and warning.severity in {
            ScheduleWarningSeverity.INFO, ScheduleWarningSeverity.CONFLICT, ScheduleWarningSeverity.SERIOUS,
        }:
            warning_count_by_employee[warning.employee_id] += 1
        if warning.shift_id is not None:
            warning_ids_by_shift[warning.shift_id].append(warning.id)
        warning_count_by_store[warning.store_id] += 1
        warning_count_by_date[warning.warning_date] += 1

    from app.services.scheduling_training_service import is_staffing
    double_coverage_shift_ids = {
        shift.id for shift in shifts
        if shift.is_double_coverage and not shift.is_training
    }
    if period is not None:
        double_coverage_requirements: dict[tuple[int, int], int] = {}
        for row in db.execute(select(CoverageRequirement).where(
                CoverageRequirement.active.is_(True),
                CoverageRequirement.minimum_employee_count > 1,
                CoverageRequirement.store_id.in_(selected_store_ids),
            )).scalars():
            key = (row.store_id, row.day_of_week)
            double_coverage_requirements[key] = max(
                double_coverage_requirements.get(key, 1),
                row.minimum_employee_count,
            )
        assigned_by_store_day: dict[tuple[int, date], list[ScheduleShift]] = defaultdict(list)
        for shift in shifts:
            if (shift.employee_id is not None and is_staffing(db,shift)
                    and within_employment_dates(db.get(Employee, shift.employee_id), shift.shift_date)):
                assigned_by_store_day[(shift.store_id, shift.shift_date)].append(shift)
        for (store_id, shift_date), assigned in assigned_by_store_day.items():
            required = double_coverage_requirements.get(
                (store_id, scheduling_weekday(shift_date)), 1)
            if required <= 1:
                continue
            ordered = sorted(assigned, key=lambda row: (row.start_time, row.end_time, row.id))
            double_coverage_shift_ids.update(
                row.id for row in ordered[1:required]
            )

    from app.models import StoreSpecialHour
    closed_dates = {(r.store_id, r.calendar_date) for r in db.scalars(select(StoreSpecialHour).where(
        StoreSpecialHour.active.is_(True), StoreSpecialHour.closed_all_day.is_(True),
        StoreSpecialHour.calendar_date.between(week_start, week_end)))}
    shifts_by_employee_day: dict[tuple[int, date], list[ScheduleShift]] = defaultdict(list)
    open_by_store_day: dict[tuple[int, date], list[ScheduleShift]] = defaultdict(list)
    paid_minutes_by_employee: dict[int, int] = defaultdict(int)
    original_minutes_by_employee: dict[int, int] = defaultdict(int)
    actual_minutes_by_employee: dict[int, int] = defaultdict(int)
    actual_known_employee_ids = set()
    original_assigned_minutes = 0
    coverage_cards = []
    assigned_minutes = 0
    open_minutes = 0
    assigned_shifts_by_employee: dict[int, int] = defaultdict(int)
    employees_by_id = {row.id: row for row, _ in included}
    from app.services.v2_scheduling_attendance_service import resolve_attendance_outcome
    from app.services.read_scope import active_evidence
    from app.services.v2_scheduling_exception_service import shift_lineage
    actual_outcomes = {}
    for shift in shifts:
        minutes = scheduled_paid_minutes(shift)
        if shift.employee_id is None:
            if not shift.owner_principal_id:
                open_minutes += minutes
            open_by_store_day[(shift.store_id, shift.shift_date)].append(shift)
        else:
            original_assigned_minutes += minutes
            original_minutes_by_employee[shift.employee_id] += minutes
            # The original assignment is historical intent and always remains visible.
            shifts_by_employee_day[(shift.employee_id, shift.shift_date)].append(shift)
        effective_people = set()
        for segment in effective_by_shift[shift.id]:
            if segment.employee_id is None:
                if segment.owner_principal_id and getattr(segment, 'is_coverage', False):
                    card = copy(segment)
                    card.id = -segment.coverage_assignment_id
                    card.source_shift_id = shift.id
                    coverage_cards.append(card)
                    open_by_store_day[(card.store_id, card.shift_date)].append(card)
                continue
            segment_minutes = scheduled_paid_minutes(segment)
            assigned_minutes += segment_minutes
            paid_minutes_by_employee[segment.employee_id] += segment_minutes
            effective_people.add(segment.employee_id)
            if getattr(segment, 'is_coverage', False):
                card = copy(segment)
                card.id = -(segment.coverage_assignment_id or (1_000_000_000 + shift.id))
                card.source_shift_id = shift.id
                coverage_cards.append(card)
                shifts_by_employee_day[(card.employee_id, card.shift_date)].append(card)
        for employee_id in effective_people:
            if within_employment_dates(employees_by_id.get(employee_id), shift.shift_date):
                assigned_shifts_by_employee[employee_id] += 1
        active_events = active_evidence(db, ScheduleAttendanceEvent,
            [row.id for row in shift_lineage(db, shift)
             if row.employee_id == shift.employee_id and row.shift_date == shift.shift_date])
        actual = resolve_attendance_outcome(shift, active_events, db=db)
        actual_outcomes[shift.id] = actual
        if actual['evidence_class'] == 'CONFIRMED_EVENT':
            if actual['outcome'] in ('CONFIRMED_ABSENCE', 'CONFIRMED_REPLACEMENT') and shift.employee_id:
                actual_known_employee_ids.add(shift.employee_id)
            for employee_id in actual['credited_employee_ids']:
                actual_known_employee_ids.add(employee_id)
                actual_minutes_by_employee[employee_id] += minutes

    from app.services.scheduling_training_service import is_staffing

    assigned_shifts_by_store: dict[int, int] = defaultdict(int)
    if period is not None and summary_stores:
        for row in db.scalars(select(ScheduleShift).where(
                ScheduleShift.schedule_period_id == period.id,
                ScheduleShift.store_id.in_([store.id for store in summary_stores]))):
            segments = effective_by_shift.get(row.id)
            if segments is None:
                segments = effective_shift_segments(db, row)
            assigned_shifts_by_store[row.store_id] += int(bool(row.owner_principal_id)) + len({
                ('owner', segment.owner_principal_id) if segment.owner_principal_id else ('employee', segment.employee_id)
                for segment in segments if (segment.employee_id is not None or segment.owner_principal_id)
                and is_staffing(db, segment)})

    from app.services.v2_scheduling_exception_service import exception_facts

    shifts_by_id = {row.id: row for row in shifts}

    owner_accounts = list(db.scalars(select(PrincipalModel).where((PrincipalModel.role == 'ADMIN') | PrincipalModel.id.in_({s.owner_principal_id for s in [*shifts, *coverage_cards] if s.owner_principal_id}))))
    owners = {p.id: p.username for p in owner_accounts}

    def shift_dict(shift: ScheduleShift) -> dict:
        is_coverage = bool(getattr(shift, 'is_coverage', False))
        original_shift = shifts_by_id[shift.source_shift_id] if is_coverage else shift
        source_id = original_shift.id
        original = original_shift.employee_id
        effective_minutes = (0 if shift.owner_principal_id else scheduled_paid_minutes(shift) if is_coverage else sum(
            scheduled_paid_minutes(segment) for segment in effective_by_shift[source_id]
            if segment.employee_id == original and not getattr(segment, 'is_coverage', False)))
        actual = actual_outcomes[source_id]
        actual_minutes = (scheduled_paid_minutes(shift) if shift.employee_id in actual['credited_employee_ids']
                          and actual['evidence_class'] == 'CONFIRMED_EVENT' else
                          0 if not is_coverage and actual['outcome'] in ('CONFIRMED_ABSENCE', 'CONFIRMED_REPLACEMENT') else None)
        shift_type = next((row for row in shift_types if row.id == shift.shift_type_id), None)
        assigned_employee = next((row for row, _profile in included if row.id == shift.employee_id), None)
        return {
            'id': shift.id,
            'schedule_period_id': shift.schedule_period_id,
            'is_training': bool(getattr(shift,'is_training',False)),
            'trainer_employee_id': getattr(shift,'trainer_employee_id',None),
            'trainer_name': lead_people.get(getattr(shift,'trainer_employee_id',None)),
            'is_coverage': is_coverage,
            'source_shift_id': source_id if is_coverage else shift.source_shift_id,
            'coverage_assignment_id': getattr(shift, 'coverage_assignment_id', None),
            'covering_employee_name': lead_people.get(original) if is_coverage else None,
            'original_scheduled_hours': 0 if is_coverage else _hours(scheduled_paid_minutes(shift)),
            'effective_hours': _hours(effective_minutes),
            'actual_hours': _hours(actual_minutes) if actual_minutes is not None else None,
            'employee_id': shift.employee_id,
            'employee_name': lead_people.get(shift.employee_id),
            'owner_principal_id': getattr(shift, 'owner_principal_id', None),
            'owner_name': owners.get(getattr(shift, 'owner_principal_id', None)),
            'store_id': shift.store_id,
            'store_name': store_by_id[shift.store_id].name if shift.store_id in store_by_id else f'Store {shift.store_id}',
            'shift_date': shift.shift_date.isoformat(),
            'start_time': shift.start_time.isoformat(timespec='minutes'),
            'end_time': shift.end_time.isoformat(timespec='minutes'),
            'time_label': f'{_clock(shift.start_time)}–{_clock(shift.end_time)}',
            'unpaid_break_minutes': shift.unpaid_break_minutes,
            'paid_hours': _hours(scheduled_paid_minutes(shift)),
            'paid_duration_label': _duration_label(scheduled_paid_minutes(shift)),
            'source_store_shift_id': shift.source_store_shift_id,
            'shift_type_id': shift.shift_type_id,
            'shift_type_name': shift_type.name if shift_type else None,
            'is_opener': shift.is_opener,
            'is_closer': shift.is_closer,
            'lead_duty': None if is_coverage else lead_facts.get(shift.shift_date),
            'lead_duty_history': [] if is_coverage else lead_history.get(shift.shift_date, []),
            'can_resolve_lead_duty': bool(not is_coverage and not shift.is_training and permission_flags.get('scheduling.lead_duty.resolve') and period
                and (period.status == SchedulePeriodStatus.PUBLISHED or period.published_at)
                and shift.shift_date <= today),
            'can_change_lead_designation': bool(shift.employee_id is not None and not shift.is_training and (shift.shift_date >= today or period and period.status == SchedulePeriodStatus.DRAFT and not period.published_at)),
            'is_shift_lead': bool(shift.is_shift_lead),
            'is_lead_of_day': False if is_coverage else shift.is_lead_of_day,
            'lead_of_day_manually_assigned': False if is_coverage else shift.lead_of_day_manually_assigned,
            'is_double_coverage': not is_coverage and not shift.is_training and shift.id in double_coverage_shift_ids,
            'double_coverage_manually_assigned': shift.double_coverage_manually_assigned,
            'employee_lead_capable': bool(not shift.is_training and assigned_employee and assigned_employee.scheduling_lead_capable),
            'employee_note': shift.employee_note,
            'is_open': shift.employee_id is None and not getattr(shift, 'owner_principal_id', None),
            'intentionally_unfilled': shift.employee_id is None and shift.manually_locked,
            'business_closed': (shift.store_id, shift.shift_date) in closed_dates,
            'requires_coverage': shift.employee_id is None and not getattr(shift, 'owner_principal_id', None) and (shift.store_id, shift.shift_date) not in closed_dates,
            'warning_ids': warning_ids_by_shift.get(shift.id, []),
            'has_warning': bool(warning_ids_by_shift.get(shift.id)),
            'manually_locked': shift.manually_locked,
            'lock_reason': shift.lock_reason,
            'base_pattern_expected_day': shift.base_pattern_expected_day,
            'base_pattern_deviation_reason': shift.base_pattern_deviation_reason,
            'exception': None if is_coverage else exception_facts(db, shift, today),
            'exception_timing': {'future': shift.shift_date > today, 'historical': shift.shift_date < today,
                'completed': shift.shift_date < today or (shift.shift_date == today and shift.end_time <= datetime.now(ZoneInfo('America/Los_Angeles')).time()),
                'started': shift.shift_date < today or (shift.shift_date == today and shift.start_time <= datetime.now(ZoneInfo('America/Los_Angeles')).time())},
            'attendance_events': [] if is_coverage else attendance_by_shift.get(shift.id, []),
            'attendance_statuses': [
                row['event_label'] for row in attendance_by_shift.get(shift.id, [])
                if not row['voided']],
            'attendance_eligible': bool(
                period
                and (period.status == SchedulePeriodStatus.PUBLISHED or period.published_at is not None)
                and original_shift.employee_id is not None),
            'can_record_attendance': bool(
                (can_record_attendance or (principal is not None and
                    has_shift_lead_permission(db, principal=principal, permission_key='scheduling.attendance.record', shift=original_shift))) and period
                and (period.status == SchedulePeriodStatus.PUBLISHED or period.published_at is not None)
                and original_shift.employee_id is not None),
        }

    days = [
        {
            'date': (week_start + timedelta(days=index)).isoformat(),
            'iso': (week_start + timedelta(days=index)).isoformat(),
            'weekday': WEEKDAY_NAMES[index],
            'short_weekday': WEEKDAY_NAMES[index][:3],
            'date_label': (week_start + timedelta(days=index)).strftime('%b %-d'),
            'warning_count': warning_count_by_date[week_start + timedelta(days=index)],
        }
        for index in range(7)
    ]

    employees_out = []
    for employee, profile in included:
        if mutation_shift_ids is not None:
            # A move does not change availability, profiles, or grid layout.
            # Return canonical counters without repeating every card in day cells.
            employees_out.append({
                'id': employee.id, 'name': employee.full_name,
                'home_store_id': profile.home_store_id if profile else None,
                'home_store_name': store_by_id.get(profile.home_store_id).name if profile and profile.home_store_id in store_by_id else None,
                'assigned_shift_count': assigned_shifts_by_employee[employee.id],
                'target_shift_count': weekly_allocation(db, employee.id, week_start, profile=profile) or 0,
                'scheduled_shift_count': assigned_shifts_by_employee[employee.id],
                'scheduled_hours': _hours(paid_minutes_by_employee[employee.id]),
                'original_scheduled_hours': _hours(original_minutes_by_employee[employee.id]),
                'effective_scheduled_hours': _hours(paid_minutes_by_employee[employee.id]),
                'actual_confirmed_hours': (_hours(actual_minutes_by_employee[employee.id])
                                           if employee.id in actual_known_employee_ids else None),
                'scheduled_duration_label': _duration_label(paid_minutes_by_employee[employee.id]),
                'warning_count': warning_count_by_employee[employee.id],
            })
            continue
        preferred_days = sorted({row.day_of_week for row in windows if row.employee_id == employee.id and row.kind.value == 'PREFERRED'})
        preferred_ranges = [row for row in windows if row.employee_id == employee.id and row.kind.value == 'PREFERRED']
        day_cells = []
        for day in days:
            shift_date = date.fromisoformat(day['date'])
            indicators = [
                {
                    'kind': row.kind.value,
                    'label': _indicator_label(row.kind.value),
                    'start_time': row.start_time.isoformat(timespec='minutes'),
                    'end_time': row.end_time.isoformat(timespec='minutes'),
                    'display': f'{_clock(row.start_time)}–{_clock(row.end_time)}',
                }
                for row in windows_by_employee_day.get((employee.id, scheduling_weekday(shift_date)), [])
            ]
            indicators.extend(time_off_by_employee_day.get((employee.id, shift_date), []))
            if not past_week and employee.eligibility_periods and not eligible_on(employee, shift_date):
                indicators = [{
                    'kind': 'HARD_UNAVAILABLE',
                    'label': 'Outside scheduling dates',
                    'start_time': '00:00',
                    'end_time': '23:59',
                    'display': 'All day',
                }, *(item for item in indicators if item['kind'] == 'TIME_OFF')]
            day_cells.append({
                **day,
                'cell_id': f'schedule-cell-{employee.id}-{day["iso"]}',
                'indicators': indicators,
                'shifts': [shift_dict(row) for row in shifts_by_employee_day.get((employee.id, shift_date), [])],
            })
        home_store_name = store_by_id.get(profile.home_store_id).name if profile and profile.home_store_id in store_by_id else None
        target_shift_count = (
            weekly_allocation(db, employee.id, week_start, profile=profile) or 0
        )
        employee_out = {
            'id': employee.id,
            'name': employee.full_name,
            'active': eligible_during(employee, week_start, week_start + timedelta(days=6)),
            'lead_capable': employee.scheduling_lead_capable,
            'double_coverage': employee.scheduling_double_coverage,
            'home_store_id': profile.home_store_id if profile else None,
            'home_store_name': home_store_name,
            'target_hours': float(profile.target_weekly_hours) if profile else None,
            'target_shifts': weekly_allocation(db, employee.id, week_start, profile=profile),
            'normal_target_shifts': allocation_on(db, employee.id, week_start, profile=profile),
            'leave_allocation_exception': (lambda e: {'id':e.id,'normal_shifts':e.normal_shifts,'work_shifts':e.work_shifts} if e else None)(leave_exception(db,employee.id,week_start)),
            'scheduled_shift_count': assigned_shifts_by_employee[employee.id],
            'scheduled_hours': _hours(paid_minutes_by_employee[employee.id]),
            'original_scheduled_hours': _hours(original_minutes_by_employee[employee.id]),
            'effective_scheduled_hours': _hours(paid_minutes_by_employee[employee.id]),
            'actual_confirmed_hours': (_hours(actual_minutes_by_employee[employee.id])
                                       if employee.id in actual_known_employee_ids else None),
            'scheduled_duration_label': _duration_label(paid_minutes_by_employee[employee.id]),
            'week_a_pattern_label': mask_label(profile.week_a_workdays_mask) if profile else 'Not configured',
            'week_b_pattern_label': mask_label(profile.week_b_workdays_mask) if profile else 'Not configured',
            'preferred_days': [WEEKDAY_NAMES[index] for index in preferred_days],
            'preferred_days_summary': ', '.join(WEEKDAY_NAMES[index][:3] for index in preferred_days) or 'No preferred days set',
            'preferred_time_summary': (
                f'{_clock(min(row.start_time for row in preferred_ranges))}–{_clock(max(row.end_time for row in preferred_ranges))}'
                if preferred_ranges else 'No preferred time set'
            ),
            'assigned_shift_count': assigned_shifts_by_employee[employee.id],
            'target_shift_count': target_shift_count,
            'preferred_store_ids': preferred_stores.get(employee.id, []),
            'warning_count': warning_count_by_employee[employee.id],
            'days': day_cells,
        }
        if permission_flags.get('scheduling.manage_preferences') and profile is not None:
            employee_out['scheduler_note'] = profile.scheduler_note
        employees_out.append(employee_out)

    groups = []
    if mutation_shift_ids is None:
        group_order = {store.id: index + 1 for index, store in enumerate(stores)}
        employees_out.sort(key=lambda row: (
            group_order.get(row['home_store_id'], 0),
            row['home_store_name'] or '', row['name'], row['id'],
        ))
        groups = []
        rotating = [row for row in employees_out if row['home_store_id'] not in selected_set]
        if rotating:
            groups.append({
                'store_id': None,
                'store_name': 'Employees',
                'warning_count': sum(row['warning_count'] for row in rotating),
                'employees': rotating,
                'open_days': [],
            })
        for store in stores:
            group_employees = [row for row in employees_out if row['home_store_id'] == store.id]
            has_open_shifts = any(
                key[0] == store.id and rows for key, rows in open_by_store_day.items()
            )
            if group_employees or has_open_shifts or direct_edit:
                groups.append({
                    'store_id': store.id,
                    'store_name': store.name,
                    'warning_count': warning_count_by_store[store.id],
                    'employees': group_employees,
                    'open_days': [
                        {
                            **day,
                            'cell_id': f'schedule-cell-open-{store.id}-{day["iso"]}',
                            'shifts': [shift_dict(row) for row in open_by_store_day.get((store.id, date.fromisoformat(day['date'])), [])],
                        }
                        for day in days
                    ] if has_open_shifts or direct_edit else [],
                })
    # Reuse only current-version captured explanations; never present stale
    # planning evidence as a diagnosis after another manual or policy change.
    from app.services.v2_scheduling_freshness_service import requires_regeneration
    vacancy_explanations = {}
    optimization_notes = []
    if period and not requires_regeneration(period):
        from app.models import ScheduleGeneratorSnapshot
        from app.services.v2_scheduling_snapshot_service import canonical_checksum
        snapshot=db.scalar(select(ScheduleGeneratorSnapshot).where(
            ScheduleGeneratorSnapshot.schedule_period_id==period.id,
            ScheduleGeneratorSnapshot.version_after==period.version,
            ScheduleGeneratorSnapshot.generation_kind.in_(['INITIAL','REGENERATION']))
            .order_by(ScheduleGeneratorSnapshot.sequence.desc()).limit(1))
        if snapshot and canonical_checksum(snapshot.payload)==snapshot.checksum:
            evidence=snapshot.payload.get('diagnostics',{})
            evidence=evidence.get('allocation',evidence.get('optimization',{}))
            if permission_flags.get('scheduling.edit_draft_shifts'):
                optimization_notes = [note['message'] for note in evidence.get('management_explanations', [])
                    if set(note.get('store_ids',[])).issubset(selected_set)
                    and set(note.get('employee_ids',[])).issubset(employee_ids)]
            for item in evidence.get('diagnostics',[]):
                if item.get('code')!='UNFILLED_COVERAGE' or item.get('store_id') not in selected_set:
                    continue
                reasons=[]
                for eid,constraints in item.get('employee_constraints',{}).items():
                    if int(eid) not in employee_ids:
                        continue
                    name=item.get('employee_names',{}).get(str(eid),str(eid))
                    reasons.append(name+': '+', '.join(r['message'] for r in constraints))
                vacancy_explanations[item['store_id'],item['date']]=(
                    ' Manual removal retained.' if item.get('manual_removal') else ' '+ '; '.join(reasons))
    warning_out = []
    for warning in warnings:
        target = (
            f'shift-card-{warning.shift_id}' if warning.shift_id is not None
            else f'schedule-day-{warning.warning_date.isoformat()}'
        )
        warning_out.append({
            'id': warning.id,
            'type': warning.warning_type,
            'severity': warning.severity.value,
            'store_id': warning.store_id,
            'store_name': store_by_id[warning.store_id].name if warning.store_id in store_by_id else f'Store {warning.store_id}',
            'date': warning.warning_date.isoformat(),
            'date_label': warning.warning_date.strftime('%A, %b %-d'),
            'start_time': warning.start_time.isoformat(timespec='minutes') if warning.start_time else None,
            'end_time': warning.end_time.isoformat(timespec='minutes') if warning.end_time else None,
            'employee_id': warning.employee_id,
            'shift_id': warning.shift_id,
            'required_count': warning.required_count,
            'actual_count': warning.actual_count,
            'message': warning.message + (vacancy_explanations.get((warning.store_id,warning.warning_date.isoformat()),'') if warning.warning_type in COVERAGE_WARNING_TYPES else ''),
            'target_id': target,
        })

    mode = 'EMPTY'
    if period is not None:
        if past_week:
            mode = 'HISTORICAL_ENTRY' if historical_edit else 'PAST_WEEK'
        elif period.status == SchedulePeriodStatus.PUBLISHED:
            mode = 'PUBLISHED'
        elif period.supersedes_schedule_period_id is not None:
            mode = 'REPLACEMENT_DRAFT'
        else:
            mode = 'DRAFT'
    editable = bool(period and period.status == SchedulePeriodStatus.DRAFT and permission_flags.get('scheduling.edit_draft_shifts'))
    if past_week:
        editable = bool(historical_edit and period and period.is_historical
                        and period.status == SchedulePeriodStatus.DRAFT)
    elif period and period.is_historical:
        editable = False
    from app.services.v2_scheduling_lead_duty_service import business_today
    past_week = week_end < business_today(db)
    summary = {
        'effective_shift_count': sum(assigned_shifts_by_employee.values()) + sum(1 for row in [*shifts, *coverage_cards] if row.employee_id is None),
        'assigned_hours': _hours(assigned_minutes),
        'original_scheduled_hours': _hours(original_assigned_minutes),
        'effective_scheduled_hours': _hours(assigned_minutes),
        'actual_confirmed_hours': _hours(sum(actual_minutes_by_employee.values())),
        'assigned_duration_label': _duration_label(assigned_minutes),
        'open_hours': _hours(open_minutes),
        'open_duration_label': _duration_label(open_minutes),
        'total_hours': _hours(assigned_minutes + open_minutes),
        'unique_employee_count': len({eid for eid, minutes in paid_minutes_by_employee.items() if minutes}),
        'open_shift_count': sum(1 for row in shifts if row.employee_id is None and not row.owner_principal_id),
        'coverage_warning_count': sum(1 for row in warnings if row.warning_type in COVERAGE_WARNING_TYPES),
        'info_warning_count': sum(1 for row in warnings if row.severity == ScheduleWarningSeverity.INFO),
        'conflict_count': sum(1 for row in warnings if row.severity == ScheduleWarningSeverity.CONFLICT),
        'serious_warning_count': sum(1 for row in warnings if row.severity == ScheduleWarningSeverity.SERIOUS),
        'stores': [
            {
                'store_id': store.id,
                'store_name': store.name,
                'assigned_shift_count': assigned_shifts_by_store[store.id],
            }
            for store in summary_stores
        ],
    }
    labor = None
    if period is not None and permission_flags.get('scheduling.view_labor_cost'):
        estimate = estimate_labor_cost(
            db,
            schedule_period_id=period.id,
            permitted=True,
            allowed_store_ids=selected_store_ids,
        )
        labor = {
            'estimated_cost': float(estimate.estimated_cost),
            'costed_paid_hours': float(estimate.costed_paid_hours),
            'missing_rate_paid_hours': float(estimate.missing_rate_paid_hours),
            'missing_rate_shift_count': estimate.missing_rate_shift_count,
        }

    can_view_store_shifts = permission_flags.get('scheduling.store_shifts.view', False)
    can_manage_store_shifts = permission_flags.get('scheduling.store_shifts.manage', False)
    store_shifts = list_store_shifts(
        db,
        allowed_store_ids=selected_store_ids,
        include_inactive=can_manage_store_shifts,
        include_manager_note=can_manage_store_shifts,
        period=period,
    ) if can_view_store_shifts else []

    from app.services.v2_scheduling_freshness_service import requires_regeneration
    publisher = db.get(PrincipalModel, period.published_by_principal_id) if period and period.published_by_principal_id else None
    from app.models import ScheduleApproval
    approval = db.scalar(select(ScheduleApproval).where(ScheduleApproval.schedule_period_id == period.id,
        ScheduleApproval.version == period.version)) if period and period.status == SchedulePeriodStatus.DRAFT else None
    if approval is not None:
        from app.services.v2_scheduling_snapshot_service import verify_approved_content
        from app.services.v2_scheduling_service import SchedulingValidationError
        try:
            verify_approved_content(db, period=period, approval=approval)
        except SchedulingValidationError:
            approval = None
    from app.models import StoreSpecialHour
    business_hours = [dict(date=r.calendar_date.isoformat(),store_name=store_by_id[r.store_id].name,
        event_name=r.event_name,closed=r.closed_all_day,
        hours=None if r.closed_all_day else f'{_clock(r.opening_time)}–{_clock(r.closing_time)}')
        for r in db.scalars(select(StoreSpecialHour).where(StoreSpecialHour.active.is_(True),
            StoreSpecialHour.store_id.in_(selected_store_ids),
            StoreSpecialHour.calendar_date.between(week_start,week_end)).order_by(StoreSpecialHour.calendar_date,StoreSpecialHour.store_id))]
    from app.security.manual_scheduling_session import generated_schedule
    return {
        'optimization_notes': optimization_notes,
        'business_hours': business_hours,
        'week': {
            'start': week_start.isoformat(),
            'end': week_end.isoformat(),
            'range_label': f'{week_start.strftime("%b %-d")} – {week_end.strftime("%b %-d, %Y")}',
            'previous_start': (week_start - timedelta(days=7)).isoformat(),
            'next_start': (week_start + timedelta(days=7)).isoformat(),
            'days': days,
            'alternating_week': (
                period.alternating_week if period and period.alternating_week
                else alternating_week_for_date(week_start)),
        },
        'mode': mode,
        'requires_regeneration': bool(period and period.status == SchedulePeriodStatus.DRAFT and requires_regeneration(period)),
        'historical_edit': historical_edit,
        'include_former': include_former,
        'can_search_former': historical_admin and past_week,
        'past_week': past_week,
        'mode_label': ('Editing previous week' if historical_edit else 'Completed week' if past_week else mode.replace('_', ' ').title()),
        'period': None if period is None else {
            'id': period.id,
            'is_historical': period.is_historical,
            'historical_locked_at': period.historical_locked_at.isoformat() if period.historical_locked_at else None,
            'historical_reason': period.historical_reason,
            'status': period.status.value,
            'lifecycle_stage': period.lifecycle_stage.value,
            'revision_number': period.revision_number,
            'cleared_at': period.cleared_at.isoformat() if period.cleared_at else None,
            'version': period.version,
            'supersedes_schedule_period_id': period.supersedes_schedule_period_id,
            'published_at': period.published_at.isoformat() if period.published_at else None,
            'generated_at': period.generated_at.isoformat() if period.generated_at else None,
            'generated_origin': generated_schedule(db, period),
            'automatic_publication_at': period.automatic_publication_at.isoformat() if period.automatic_publication_at else None,
            'publication_hold': period.publication_hold,
            'publication_hold_reason': period.publication_hold_reason,
            'publisher': publisher.username if publisher else None,
            'approval': {'actor': approval.actor_principal_id, 'at': approval.created_at.isoformat(), 'version': approval.version} if approval else None,
            'alternating_week': (
                period.alternating_week or alternating_week_for_date(period.week_start_date)),
        },
        'current_published_period_id': current_published.id if current_published else None,
        'historical_revision_count': len(history),
        'owners': [{'id': p.id, 'name': p.username} for p in owner_accounts if p.active and p.role.value == 'ADMIN'],
        'editable': editable,
        'actions': {
            'emergency_coverage': permission_flags.get('scheduling.edit_draft_shifts', False),
            'edit_history': bool(historical_admin and past_week and not historical_edit),
            'save_history': bool(historical_edit and editable),
            'create_draft': not (past_week and historical_admin) and period is None and permission_flags.get('scheduling.create_draft', False),
            'clone_published': bool(period and not (past_week and historical_admin) and period.status == SchedulePeriodStatus.PUBLISHED and permission_flags.get('scheduling.modify_published')),
            'approve': bool(period and not period.is_historical and period.status == SchedulePeriodStatus.DRAFT and approval is None and permission_flags.get('scheduling.approve')),
            'publish': bool(
                period and not period.is_historical and period.status == SchedulePeriodStatus.DRAFT
                and permission_flags.get('scheduling.publish')
            ),
            'publish_with_warnings': permission_flags.get(
                'scheduling.publish_with_warnings', False
            ),
            'edit_shifts': editable,
            'direct_edit': direct_edit,
            'assign_lead_of_day': bool(historical_admin and direct_edit),
            'direct_remove': direct_edit and permission_flags.get('scheduling.delete_draft_shifts', False),
            'remove_assignments': bool(editable and (removal_admin or historical_admin)),
            'delete_shifts': bool(editable and permission_flags.get('scheduling.delete_draft_shifts')),
            'override_operational': bool(not (period and period.is_historical) and permission_flags.get('scheduling.override_operational',False)),
            'override_hard_unavailability': not (period and period.is_historical) and permission_flags.get('scheduling.override_hard_unavailability', False),
            'view_labor_cost': permission_flags.get('scheduling.view_labor_cost', False),
            'view_store_shifts': can_view_store_shifts,
            'manage_store_shifts': can_manage_store_shifts,
            'place_store_shifts': bool(
                editable and permission_flags.get('scheduling.store_shifts.place', False)
            ),
            'generate': bool(editable and not period.is_historical and permission_flags.get('scheduling.generate', False)),
            'manage_automation': permission_flags.get('scheduling.manage_automation', False),
            'manage_training': bool(permission_flags.get('scheduling.manage_preferences') and permission_flags.get('scheduling.edit_draft_shifts')),
            'manage_designations': (historical_admin and editable if period and period.is_historical else bool(period and period.status==SchedulePeriodStatus.DRAFT and permission_flags.get('scheduling.manage_preferences', False))),
            'record_attendance': can_record_attendance,
            'swap': not past_week and permission_flags.get('scheduling.swap', False),
            'manage_attendance_points': permission_flags.get(
                'scheduling.attendance.points.manage', False),
        },
        'stores': [{'id': row.id, 'name': row.name} for row in stores],
        'shift_types': [{'id': row.id, 'name': row.name} for row in shift_types],
        'employees': employees_out,
        'current_lead_employee_ids': [e.id for e in db.scalars(select(Employee)) if eligible_on(e, today) and e.scheduling_lead_capable],
        'lead_duty_employees': [{'id': e.id, 'name': e.full_name} for e, _ in included if is_scheduling_candidate(e) or past_week],
        'attendance_replacements': [
            {'id': employee.id, 'name': employee.full_name}
            for employee in db.scalars(select(Employee).order_by(Employee.full_name))
            if is_scheduling_candidate(employee) or employee.id in referenced_employee_ids or employee.id in historical_evidence_ids or include_former
        ],
        'groups': groups,
        'shifts': [shift_dict(row) for row in [*shifts, *coverage_cards] if mutation_shift_ids is None or row.id in mutation_shift_ids],
        **({'shift_warning_states': [{'id': row.id, 'warning_ids': warning_ids_by_shift.get(row.id, []),
                                     'has_warning': bool(warning_ids_by_shift.get(row.id))} for row in shifts]}
           if mutation_shift_ids is not None else {}),
        'warnings': warning_out,
        'store_shifts': store_shifts,
        'summary': summary,
        'labor': labor,
    }
