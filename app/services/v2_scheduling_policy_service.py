from __future__ import annotations
from app.services.scheduling_performance import measured
from app.services.v2_scheduling_allocation_service import weekly_allocation
from app.services.v2_scheduling_lifecycle_service import profile_in_use_clause

from app.services.v2_scheduling_service import scheduling_mutation, atomic_schedule_change

import uuid
from app.services.scheduling_execution_control import (
    disabled_automation_result, scheduling_execution_enabled,
)
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from app.services.v2_scheduling_lifecycle_service import (
    POST_CUTOFF, cutoff_message, within_employment_dates, eligible_during,
)
from app.services.v2_scheduling_context import assignment_context, CONTEXT_KEY
from app.auth import Principal, Role
from app.models import (
    AttendanceEventType, CoverageRequirement, Employee, EmployeeSchedulingProfile,
    EmployeeSchedulingStorePreference,
    EmployeeSchedulingWindow, Principal as PrincipalModel, PrincipalRole, ScheduleLifecycleStage,
    ScheduleAttendanceEvent, ScheduleCoverageCommitment, SchedulePeriod, SchedulePeriodStatus, ScheduleShift,
    ScheduleWarning, ScheduleWarningSeverity,
    SchedulingNotification, SchedulingStoreDefaults,
    SchedulingOrganizationPolicy, SchedulingWindowKind, ShiftTransferRequest,
    ShiftTransferStatus, SpecialStoreParticipation, SpecialStorePolicy,
    SpecialStoreRotationState, Store, StorePreferenceLevel, StoreShift, TimeOffRequest,
    TimeOffRequestStatus,
)
from app.services.v2_scheduling_service import SchedulingConflict, SchedulingValidationError, scheduled_paid_minutes, _lock_period
from app.services.v2_scheduling_roster_service import (
    is_scheduling_candidate,
    list_scheduling_candidates,
    square_allows_scheduling,
)
from app.services.v2_scheduling_pattern_service import (
    clear_base_pattern_annotation,
    ALTERNATING_WEEK_A_ANCHOR, alternating_week_for_date, base_pattern_mask,
    is_base_workday, scheduling_weekday,
)
from app.v2.audit import V2AuditEvent, write_v2_audit_event


@dataclass(frozen=True)
class ConstraintReason:
    code: str
    message: str
    hard: bool = True


@dataclass(frozen=True)
class EligibilityResult:
    eligible: bool
    reasons: tuple[ConstraintReason, ...]
    scheduled_hours: Decimal
    resulting_hours: Decimal
    approval_threshold_hours: Decimal
    requires_hour_approval: bool


@dataclass(frozen=True)
class SimulatedAssignment:
    shift_date: date
    start_time: time
    end_time: time
    unpaid_break_minutes: int = 0


@dataclass(frozen=True)
class WeeklyWorkPattern:
    target_shifts: int | None
    worked_shifts: int
    approved_pto_days: int
    accounted_days: int


@dataclass(frozen=True)
class AutomationWindow:
    next_start: date
    next_end: date
    generate_at: datetime
    publish_at: datetime


@dataclass(frozen=True)
class WeekendFairness:
    weekday: int
    historical_assignment_count: int
    last_historical_assignment_date: date | None
    planned_future_assignment_count: int

    @property
    def assignment_count(self) -> int:
        """Backward-compatible total burden used by existing callers."""
        return self.historical_assignment_count + self.planned_future_assignment_count

    @property
    def last_assignment_date(self) -> date | None:
        return self.last_historical_assignment_date


@dataclass(frozen=True)
class LongviewRotationFairness:
    store_id: int
    historical_assignment_count: int
    last_historical_assignment_date: date | None
    planned_future_assignment_count: int
    last_planned_assignment_week: date | None = None
    scheduled_historical_assignment_count: int = 0
    callout_count: int = 0
    no_call_no_show_count: int = 0
    covered_for_others_count: int = 0
    ambiguous_outcome_count: int = 0
    credit_details: tuple[dict, ...] = ()


SCHEDULE_AUTOMATION_LOCK_KEY = 731_202_608_24
ACTIONABLE_WARNING_TYPES = frozenset({
    'NO_ASSIGNED_EMPLOYEE', 'INSUFFICIENT_COVERAGE', 'NO_LEAD_OF_DAY',
    'DOUBLE_COVERAGE_UNFILLED', 'DOUBLE_COVERAGE_STORE_MISSING',
    'LONGVIEW_WEEKLY_TRAVELER_UNSATISFIED',
    'PREOPENING_START_REQUIRED', 'OPENING_CONFIGURATION_REQUIRED', 'EXCESS_COVERAGE',
    'HARD_UNAVAILABLE','APPROVED_TIME_OFF','STORE_NEVER','MAX_CONSECUTIVE_DAYS',
    'REQUIRED_DAYS_OFF','MAX_WEEKLY_HOURS','EMPLOYEE_OVERLAP','ABOVE_MAXIMUM_HOURS','LONGVIEW_NOT_PARTICIPATING',
})
from app.services.scheduling_preferences import MAX_CONSECUTIVE_DAYS
MAX_ALLOWED_CONSECUTIVE_WORK_DAYS = MAX_CONSECUTIVE_DAYS


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _sunday(day: date) -> date:
    return day - timedelta(days=(day.weekday() + 1) % 7)


def _overlaps(start_a: time, end_a: time, start_b: time, end_b: time) -> bool:
    return start_a < end_b and end_a > start_b


def _audit(db: Session, principal: Principal, action: str, entity_type: str, entity_id: int, metadata: dict, *, before=None, after=None) -> None:
    write_v2_audit_event(db, event=V2AuditEvent(
        actor_principal_id=principal.id, action=action, domain='SCHEDULING', entity_type=entity_type,
        entity_id=entity_id, timestamp=_now(), correlation_id=metadata.get('generation_batch_id') or str(uuid.uuid4()), metadata=metadata, before=before, after=after,
    ), ip=None)


def organization_policy(db: Session, *, principal_id: int | None = None) -> SchedulingOrganizationPolicy:
    row = db.execute(select(SchedulingOrganizationPolicy).order_by(
        SchedulingOrganizationPolicy.id).limit(1)).scalar_one_or_none()
    if row is None:
        if principal_id is None:
            # Unsaved default is safe for read-only validation and never invents an actor.
            return SchedulingOrganizationPolicy(
                weekly_approval_hours=Decimal('40'), schedule_length_weeks=9, replenish_at_weeks=8,
                generate_days_before_end=7, publish_days_before_end=3,
                publication_local_time=time(9), timezone_name='America/Los_Angeles',
                active=True, updated_by_principal_id=0,
            )
        row = SchedulingOrganizationPolicy(updated_by_principal_id=principal_id)
        db.add(row)
        db.flush()
    return row


def update_organization_policy(
    db: Session, *, principal: Principal, weekly_approval_hours: Decimal,
    schedule_length_weeks: int, generate_days_before_end: int, publish_days_before_end: int,
    publication_local_time: time, timezone_name: str, active: bool = True,
    replenish_at_weeks: int | None = None,
) -> SchedulingOrganizationPolicy:
    threshold = min(8, schedule_length_weeks - 1) if replenish_at_weeks is None else replenish_at_weeks
    if weekly_approval_hours <= 0 or not 1 <= schedule_length_weeks <= 52 or not 0 <= threshold < schedule_length_weeks:
        raise SchedulingValidationError(
            'Use X between 1 and 52 complete future weeks and Y between zero and X minus one.')
    if min(generate_days_before_end, publish_days_before_end) < 0:
        raise SchedulingValidationError('Automation offsets cannot be negative.')
    try:
        ZoneInfo(timezone_name)
    except Exception as exc:
        raise SchedulingValidationError('Choose a valid IANA timezone.') from exc
    row = organization_policy(db, principal_id=principal.id)
    before = {'weekly_approval_hours': str(row.weekly_approval_hours), 'schedule_length_weeks': row.schedule_length_weeks,
              'replenish_at_weeks': row.replenish_at_weeks, 'timezone_name': row.timezone_name, 'active': row.active}
    row.weekly_approval_hours = weekly_approval_hours
    row.schedule_length_weeks = schedule_length_weeks
    row.replenish_at_weeks = threshold
    row.generate_days_before_end = generate_days_before_end
    row.publish_days_before_end = publish_days_before_end
    row.publication_local_time = publication_local_time
    row.timezone_name = timezone_name
    row.active = active
    row.updated_by_principal_id = principal.id; row.updated_at = _now()
    db.flush()
    _audit(db, principal, 'SCHEDULE_AUTOMATION_POLICY_CHANGED', 'scheduling_organization_policy', row.id,
           {'weekly_approval_hours': str(weekly_approval_hours), 'schedule_length_weeks': schedule_length_weeks,
            'replenish_at_weeks': threshold, 'generate_days_before_end': generate_days_before_end,
            'publish_days_before_end': publish_days_before_end,
            'publication_local_time': publication_local_time.isoformat(), 'timezone_name': timezone_name,
            'active': active}, before=before, after={'weekly_approval_hours': str(weekly_approval_hours),
                'schedule_length_weeks': schedule_length_weeks, 'replenish_at_weeks': threshold,
                'timezone_name': timezone_name, 'active': active})
    return row


def configure_special_store(
    db: Session, *, principal: Principal, store_id: int,
    primary_employee_ids: tuple[int, ...], rotation_employee_ids: tuple[int, ...], active: bool = True,
) -> SpecialStorePolicy:
    if set(primary_employee_ids) & set(rotation_employee_ids):
        raise SchedulingValidationError('An employee cannot be both primary and rotation staff for one special store.')
    policy = db.execute(select(SpecialStorePolicy).where(
        SpecialStorePolicy.store_id == store_id).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    if policy is None:
        policy = SpecialStorePolicy(store_id=store_id, active=active,
            created_by_principal_id=principal.id, updated_by_principal_id=principal.id)
        db.add(policy)
    policy.active = active; policy.updated_by_principal_id = principal.id; policy.updated_at = _now()
    all_ids = primary_employee_ids + rotation_employee_ids
    profiles = {row.employee_id: row for row in db.execute(select(EmployeeSchedulingProfile).where(
        EmployeeSchedulingProfile.employee_id.in_(all_ids or (-1,))).with_for_update().execution_options(populate_existing=True)).scalars()}
    for employee_id in all_ids:
        employee = db.get(Employee, employee_id)
        if employee is None or (not employee.active and not employee.eligibility_periods):
            raise SchedulingValidationError(f'Employee {employee_id} is not active.')
        profile = profiles.get(employee_id)
        if profile is None:
            profile = EmployeeSchedulingProfile(employee_id=employee_id, target_weekly_hours=Decimal('0'),
                created_by_principal_id=principal.id, updated_by_principal_id=principal.id)
            db.add(profile); db.flush(); profiles[employee_id] = profile
        profile.special_store_participation = (
            SpecialStoreParticipation.PRIMARY if employee_id in primary_employee_ids
            else SpecialStoreParticipation.ROTATION)
        profile.updated_by_principal_id = principal.id; profile.updated_at = _now()
    states = {row.employee_id: row for row in db.execute(select(SpecialStoreRotationState).where(
        SpecialStoreRotationState.store_id == store_id).with_for_update().execution_options(populate_existing=True)).scalars()}
    next_position = max((row.queue_position for row in states.values()), default=0) + 1
    for employee_id in all_ids:
        participation = (SpecialStoreParticipation.PRIMARY if employee_id in primary_employee_ids
                         else SpecialStoreParticipation.ROTATION)
        if employee_id not in states:
            db.add(SpecialStoreRotationState(store_id=store_id, employee_id=employee_id,
                                             participation=participation, queue_position=next_position))
            next_position += 1
        else:
            states[employee_id].participation = participation
    db.flush()
    _audit(db, principal, 'SPECIAL_STORE_POLICY_CHANGED', 'special_store_policy', policy.id,
           {'store_id': store_id, 'primary_employee_ids': list(primary_employee_ids),
            'rotation_employee_ids': list(rotation_employee_ids), 'active': active})
    return policy


def set_special_store_employee_participation(
    db: Session, *, principal: Principal, store_id: int, employee_id: int,
    participation: SpecialStoreParticipation,
) -> SpecialStoreRotationState:
    policy = db.execute(select(SpecialStorePolicy).where(
        SpecialStorePolicy.store_id == store_id, SpecialStorePolicy.active.is_(True))).scalar_one_or_none()
    if policy is None:
        raise SchedulingValidationError('Special-store policy is not configured for this store.')
    row = db.execute(select(SpecialStoreRotationState).where(
        SpecialStoreRotationState.store_id == store_id,
        SpecialStoreRotationState.employee_id == employee_id).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    if row is None:
        position = (db.execute(select(func.max(SpecialStoreRotationState.queue_position)).where(
            SpecialStoreRotationState.store_id == store_id)).scalar_one() or 0) + 1
        row = SpecialStoreRotationState(store_id=store_id, employee_id=employee_id,
                                        participation=participation, queue_position=position)
        db.add(row)
    else:
        row.participation = participation
    profile = db.execute(select(EmployeeSchedulingProfile).where(
        EmployeeSchedulingProfile.employee_id == employee_id).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    if profile is not None:
        profile.special_store_participation = participation
        profile.updated_by_principal_id = principal.id; profile.updated_at = _now()
    db.flush()
    _audit(db, principal, 'SPECIAL_STORE_PARTICIPATION_CHANGED', 'special_store_rotation_state', row.id,
           {'store_id': store_id, 'employee_id': employee_id, 'participation': participation.value})
    return row


def scheduled_weekly_hours(
    db: Session, *, employee_id: int, shift_date: date, exclude_shift_id: int | None = None,
) -> Decimal:
    week_start = _sunday(shift_date)
    from app.services.v2_scheduling_history_service import resolved_historical_week_rows
    completed = resolved_historical_week_rows(db, employee_id=employee_id,
        week_start=week_start, exclude_shift_id=exclude_shift_id)
    if completed is not None:
        return (Decimal(sum(scheduled_paid_minutes(row) for row in completed)) / Decimal(60)).quantize(Decimal('0.01'))
    # Reporting without an edit context retains the published revision. Policy
    # evaluation inside a replacement draft must count that draft's hours.
    minutes = sum(scheduled_paid_minutes(shift) for shift in _effective_assignment_rows(
        db, employee_id=employee_id, start_date=week_start,
        end_date=week_start + timedelta(days=6), exclude_shift_id=exclude_shift_id))
    return (Decimal(minutes) / Decimal(60)).quantize(Decimal('0.01'))


def scheduled_weekly_shift_count(
    db: Session, *, employee_id: int, shift_date: date, exclude_shift_id: int | None = None,
) -> int:
    week_start = _sunday(shift_date)
    from app.services.v2_scheduling_history_service import resolved_historical_week_rows
    completed = resolved_historical_week_rows(db, employee_id=employee_id,
        week_start=week_start, exclude_shift_id=exclude_shift_id)
    if completed is not None:
        return len({(row.id, row.shift_date) for row in completed})
    return len({(row.id, row.shift_date) for row in _effective_assignment_rows(
        db, employee_id=employee_id, start_date=week_start,
        end_date=week_start + timedelta(days=6), exclude_shift_id=exclude_shift_id)
        if within_employment_dates(db.get(Employee, employee_id), row.shift_date)})


def weekly_work_pattern(
    db: Session, *, employee_id: int, shift_date: date,
    exclude_shift_id: int | None = None,
) -> WeeklyWorkPattern:
    """Report worked shifts and base-day PTO as separate weekly context.

    ``accounted_days`` is retained for reporting compatibility only. Generation
    target decisions must use ``worked_shifts`` because PTO removes availability
    without replacing a normal worked shift.
    """
    profile = db.execute(select(EmployeeSchedulingProfile).where(
        EmployeeSchedulingProfile.employee_id == employee_id,
        profile_in_use_clause(),
    )).scalar_one_or_none()
    week_start = _sunday(shift_date)
    week_end = week_start + timedelta(days=6)
    worked_rows = _effective_assignment_rows(
        db, employee_id=employee_id, start_date=week_start,
        end_date=week_end, exclude_shift_id=exclude_shift_id)
    from app.services.v2_scheduling_history_service import resolved_historical_week_rows
    completed = resolved_historical_week_rows(db, employee_id=employee_id,
        week_start=week_start, exclude_shift_id=exclude_shift_id)
    employee = db.get(Employee, employee_id)
    worked_rows = (completed if completed is not None else
                   [row for row in worked_rows if within_employment_dates(employee, row.shift_date)])
    worked_dates = {row.shift_date for row in worked_rows}
    worked_shifts = len({(row.id, row.shift_date) for row in worked_rows})
    pto_dates: set[date] = set()
    if profile is not None:
        requests = db.execute(select(TimeOffRequest).where(
            TimeOffRequest.employee_id == employee_id,
            TimeOffRequest.status == TimeOffRequestStatus.APPROVED,
            TimeOffRequest.full_day.is_(True),
            TimeOffRequest.start_date <= week_end,
            TimeOffRequest.end_date >= week_start,
        )).scalars()
        for request in requests:
            current = max(request.start_date, week_start)
            final = min(request.end_date, week_end)
            while current <= final:
                if current not in worked_dates and is_base_workday(profile, current) is True:
                    pto_dates.add(current)
                current += timedelta(days=1)
    return WeeklyWorkPattern(
        target_shifts=weekly_allocation(db, employee_id, shift_date, profile=profile),
        worked_shifts=worked_shifts,
        approved_pto_days=len(pto_dates),
        accounted_days=worked_shifts + len(pto_dates),
    )


def _effective_assignment_rows_with_period(db, *, employee_id, start_date=None, end_date=None, exclude_shift_id=None):
    from app.services.read_scope import read_value
    key = ('effective_assignments', db.info.get(CONTEXT_KEY), employee_id, start_date, end_date, exclude_shift_id)
    return list(read_value(db, key, lambda: _uncached_effective_assignment_rows_with_period(
        db, employee_id=employee_id, start_date=start_date, end_date=end_date, exclude_shift_id=exclude_shift_id)))


def _uncached_effective_assignment_rows_with_period(
    db: Session, *, employee_id: int, start_date: date | None = None,
    end_date: date | None = None, exclude_shift_id: int | None = None,
) -> list[tuple[ScheduleShift, SchedulePeriod]]:
    cache = getattr(db, 'effective_rows_cache', None)
    if cache is None:
        return _load_effective_assignment_rows_with_period(db, employee_id=employee_id,
            start_date=start_date, end_date=end_date, exclude_shift_id=exclude_shift_id)
    key = (db.info.get(CONTEXT_KEY), employee_id)
    if key not in cache:
        cache[key] = _load_effective_assignment_rows_with_period(db, employee_id=employee_id)
    return [(s,p) for s,p in cache[key] if s.id != exclude_shift_id
            and (start_date is None or s.shift_date >= start_date)
            and (end_date is None or s.shift_date <= end_date)]


def _load_effective_assignment_rows_with_period(
    db: Session, *, employee_id: int, start_date: date | None = None,
    end_date: date | None = None, exclude_shift_id: int | None = None,
) -> list[tuple[ScheduleShift, SchedulePeriod]]:
    from app.services.read_scope import read_value, has_read_scope
    if has_read_scope(db):
        swaps = tuple(sorted((str(week), period.id) for week, period in
                             db.info.get('scheduling_swap_periods', {}).items()))
        key = ('effective_assignment_facts', db.info.get(CONTEXT_KEY), swaps)
        # Every eligibility check needs the complete work-date history for its
        # consecutive-day rules. Resolve lineage once in this frozen operation,
        # then slice that same authoritative set for overlap and weekly hours.
        facts = read_value(db, key, lambda: _load_effective_assignment_facts(
            db, start_date=None, end_date=None))
    else:
        facts = _load_effective_assignment_facts(db, start_date=start_date, end_date=end_date)
    return [(shift, period) for shift, period, person in facts
            if person == employee_id and shift.id != exclude_shift_id
            and (start_date is None or shift.shift_date >= start_date)
            and (end_date is None or shift.shift_date <= end_date)]


@measured('scheduling_assignment_data')
def _load_effective_assignment_facts(db, *, start_date, end_date):
    """Resolve revisions and coverage once for all people in a frozen date range."""
    statement = select(ScheduleShift, SchedulePeriod).join(SchedulePeriod).where(
        SchedulePeriod.status.in_((SchedulePeriodStatus.DRAFT, SchedulePeriodStatus.PUBLISHED)),
        SchedulePeriod.is_historical.is_(False),
    )
    if start_date is not None:
        statement = statement.where(ScheduleShift.shift_date >= start_date)
    if end_date is not None:
        statement = statement.where(ScheduleShift.shift_date <= end_date)
    rows = db.execute(statement).all()
    # Select revisions independently of employee rows. An empty replacement
    # draft must not resurrect that employee's published assignments.
    periods = db.scalars(select(SchedulePeriod).where(SchedulePeriod.status.in_(
        (SchedulePeriodStatus.DRAFT, SchedulePeriodStatus.PUBLISHED)))).all()
    from app.services.v2_scheduling_context import effective_periods_by_week
    context = db.get(SchedulePeriod, db.info[CONTEXT_KEY]) if db.info.get(CONTEXT_KEY) else None
    period_by_week = effective_periods_by_week(periods, context)
    period_by_week.update(db.info.get("scheduling_swap_periods", {}))
    from app.services.read_scope import read_model
    from app.services.v2_scheduling_exception_service import effective_shift_segments
    evidence_ids = set(db.scalars(select(ScheduleAttendanceEvent.schedule_shift_id).where(ScheduleAttendanceEvent.voided_at.is_(None))))
    evidence_ids.update(db.scalars(select(ScheduleCoverageCommitment.schedule_shift_id).where(ScheduleCoverageCommitment.voided_at.is_(None))))
    def has_exception(shift):
        # No ancestor can carry attendance/coverage evidence when none exists.
        # Avoid loading every historical source solely to prove that absence.
        if not evidence_ids:
            return False
        seen = set()
        while shift is not None and shift.id not in seen:
            if shift.id in evidence_ids: return True
            seen.add(shift.id)
            shift = read_model(db, ScheduleShift, shift.source_shift_id) if shift.source_shift_id else None
        return False
    effective = []
    for shift, period in rows:
        if period_by_week.get(period.week_start_date) is not period:
            continue
        if period.status == SchedulePeriodStatus.PUBLISHED and has_exception(shift):
            effective.extend((segment, period, segment.employee_id)
                             for segment in effective_shift_segments(db, shift))
        else:
            effective.append((shift, period, shift.employee_id))
    return effective


def _effective_assignment_rows(
    db: Session, *, employee_id: int, start_date: date | None = None,
    end_date: date | None = None, exclude_shift_id: int | None = None,
) -> list[ScheduleShift]:
    return [shift for shift, _period in _effective_assignment_rows_with_period(
        db, employee_id=employee_id, start_date=start_date,
        end_date=end_date, exclude_shift_id=exclude_shift_id)]


def effective_assignment_rows(
    db: Session, *, employee_id: int, start_date: date | None = None,
    end_date: date | None = None, exclude_shift_id: int | None = None,
) -> list[ScheduleShift]:
    """Return the authoritative effective draft/published assignment set."""
    return _effective_assignment_rows(
        db, employee_id=employee_id, start_date=start_date,
        end_date=end_date, exclude_shift_id=exclude_shift_id)


def _work_dates(db: Session, employee_id: int, exclude_shift_id: int | None) -> set[date]:
    return {row.shift_date for row in _effective_assignment_rows(
        db, employee_id=employee_id, exclude_shift_id=exclude_shift_id)}


def consecutive_policy_reasons(
    *, work_dates: set[date], proposed_date: date, max_consecutive_work_days: int,
    minimum_days_off_after_max_block: int,
) -> tuple[ConstraintReason, ...]:
    dates = set(work_dates); dates.add(proposed_date)
    left = proposed_date
    while left - timedelta(days=1) in dates:
        left -= timedelta(days=1)
    right = proposed_date
    while right + timedelta(days=1) in dates:
        right += timedelta(days=1)
    block_length = (right - left).days + 1
    reasons: list[ConstraintReason] = []
    if block_length > max_consecutive_work_days:
        reasons.append(ConstraintReason(
            'MAX_CONSECUTIVE_DAYS',
            f'Assignment would create {block_length} consecutive workdays; maximum is {max_consecutive_work_days}.',
        ))
    required_off = minimum_days_off_after_max_block
    if not required_off:
        return tuple(reasons)

    previous_dates = [day for day in dates if day < left]
    if previous_dates:
        previous_end = max(previous_dates)
        previous_start = previous_end
        while previous_start - timedelta(days=1) in dates:
            previous_start -= timedelta(days=1)
        previous_length = (previous_end - previous_start).days + 1
        gap = (left - previous_end).days - 1
        if previous_length >= max_consecutive_work_days and gap < required_off:
            reasons.append(ConstraintReason(
                'REQUIRED_DAYS_OFF',
                f'Assignment leaves only {gap} day(s) off after a maximum work block; {required_off} required.',
            ))
    next_dates = [day for day in dates if day > right]
    if block_length >= max_consecutive_work_days and next_dates:
        next_start = min(next_dates)
        gap = (next_start - right).days - 1
        if gap < required_off:
            reasons.append(ConstraintReason(
                'REQUIRED_DAYS_OFF',
                f'Assignment leaves only {gap} day(s) off before the next work block; {required_off} required.',
            ))
    return tuple(reasons)


def consecutive_work_block_score(*, work_dates: set[date], proposed_date: date) -> int:
    """Prefer two-day blocks, then three-day blocks, over scattered workdays."""
    dates = set(work_dates)
    dates.add(proposed_date)
    nearby = sorted(day for day in dates if abs((day - proposed_date).days) <= 6)
    if not nearby:
        return 0
    blocks: list[int] = []
    block_start = previous = nearby[0]
    for current in nearby[1:]:
        if current != previous + timedelta(days=1):
            blocks.append((previous - block_start).days + 1)
            block_start = current
        previous = current
    blocks.append((previous - block_start).days + 1)
    return sum(40 if length == 2 else 20 if length == 3 else -5
               for length in blocks)


@assignment_context
@measured('scheduling_eligibility')
def evaluate_assignment(
    db: Session, *, employee_id: int, store_id: int, shift_date: date, start_time: time,
    end_time: time, unpaid_break_minutes: int = 0, exclude_shift_id: int | None = None,
    enforce_hour_limit: bool = True,
    training_assignment: bool = False,
    schedule_period_id: int | None = None,
    simulated_assignments: tuple[SimulatedAssignment, ...] = (),
) -> EligibilityResult:
    reasons: list[ConstraintReason] = []
    from app.services.v2_scheduling_opening_service import special_hours_violation
    hours_violation = special_hours_violation(db,store_id=store_id,day=shift_date,start_time=start_time,end_time=end_time)
    if hours_violation:reasons.append(ConstraintReason(*hours_violation))
    employee = db.get(Employee, employee_id)
    if employee is None or (not employee.active and not employee.eligibility_periods):
        reasons.append(ConstraintReason('INACTIVE_EMPLOYEE', 'Employee is inactive or missing.'))
    elif not employee.scheduling_active and not employee.eligibility_periods:
        reasons.append(ConstraintReason(
            'SCHEDULING_INACTIVE', 'Employee is inactive for Scheduling.'))
    elif not square_allows_scheduling(employee) and not employee.eligibility_periods:
        reasons.append(ConstraintReason(
            'SQUARE_INACTIVE', 'Square reports this Team Member as inactive.'))
    if employee is not None and not within_employment_dates(employee, shift_date):
        reasons.append(ConstraintReason(POST_CUTOFF, cutoff_message(employee)))
    profile = db.execute(select(EmployeeSchedulingProfile).where(
        EmployeeSchedulingProfile.employee_id == employee_id,
        profile_in_use_clause())).scalar_one_or_none()
    from app.services.scheduling_training_service import training_on
    existing_shift = db.get(ScheduleShift, exclude_shift_id) if exclude_shift_id else None
    training_assignment = training_assignment or bool(existing_shift and existing_shift.is_training and existing_shift.employee_id==employee_id and training_on(db,employee_id,shift_date))
    if training_on(db, employee_id, shift_date) and not training_assignment:
        reasons.append(ConstraintReason('TRAINING_EMPLOYEE', 'An employee in training provides additional training coverage only.'))
    if employee and employee.first_schedule_date and shift_date<employee.first_schedule_date and not training_assignment:
        reasons.append(ConstraintReason('BEFORE_FIRST_SCHEDULE', 'Regular work begins on the employee’s First Schedule Date.'))
    weekday = (shift_date.weekday() + 1) % 7
    from app.services.read_scope import has_read_scope, read_value
    if has_read_scope(db):
        windows = read_value(db, ('hard_windows', employee_id), lambda: list(db.scalars(
            select(EmployeeSchedulingWindow).where(EmployeeSchedulingWindow.employee_id == employee_id,
                EmployeeSchedulingWindow.kind == SchedulingWindowKind.HARD_UNAVAILABLE,
                EmployeeSchedulingWindow.active.is_(True)))))
        hard_window = next((row.id for row in windows if row.day_of_week == weekday
                           and row.start_time < end_time and row.end_time > start_time), None)
    else:
        hard_window = db.execute(select(EmployeeSchedulingWindow.id).where(
            EmployeeSchedulingWindow.employee_id == employee_id,
            EmployeeSchedulingWindow.day_of_week == weekday,
            EmployeeSchedulingWindow.kind == SchedulingWindowKind.HARD_UNAVAILABLE,
            EmployeeSchedulingWindow.active.is_(True),
            EmployeeSchedulingWindow.start_time < end_time,
            EmployeeSchedulingWindow.end_time > start_time,
        ).limit(1)).scalar_one_or_none()
    configured_cannot = bool(profile and profile.weekday_preferences is not None
                            and profile.weekday_preferences[weekday] == 'CANNOT_WORK')
    if hard_window is not None or configured_cannot:
        reasons.append(ConstraintReason('HARD_WEEKDAY_LOCKOUT', 'Recurring hard availability blocks this shift.'))
    if has_read_scope(db):
        requests = read_value(db, ('approved_pto', employee_id), lambda: list(db.scalars(
            select(TimeOffRequest).where(TimeOffRequest.employee_id == employee_id,
                TimeOffRequest.status == TimeOffRequestStatus.APPROVED))))
        pto = next((row for row in requests if row.start_date <= shift_date <= row.end_date
                    and (row.full_day or (row.start_time is not None and row.end_time is not None
                         and row.start_time < end_time and row.end_time > start_time))), None)
    else:
        pto = db.execute(select(TimeOffRequest).where(
            TimeOffRequest.employee_id == employee_id, TimeOffRequest.status == TimeOffRequestStatus.APPROVED,
            TimeOffRequest.start_date <= shift_date, TimeOffRequest.end_date >= shift_date,
            or_(TimeOffRequest.full_day.is_(True),
                (TimeOffRequest.start_time < end_time) & (TimeOffRequest.end_time > start_time)),
        ).limit(1)).scalar_one_or_none()
    if pto is not None:
        reasons.append(ConstraintReason('APPROVED_TIME_OFF', 'Approved time off overlaps this shift.'))
    if any(row.shift_date == shift_date and row.start_time < end_time
           and row.end_time > start_time for row in _effective_assignment_rows(
               db, employee_id=employee_id, start_date=shift_date,
               end_date=shift_date, exclude_shift_id=exclude_shift_id)):
        reasons.append(ConstraintReason('OVERLAPPING_SHIFT', 'Employee already has an overlapping assignment.'))
    if any(
        row.shift_date == shift_date
        and row.start_time < end_time and row.end_time > start_time
        for row in simulated_assignments
    ):
        reasons.append(ConstraintReason(
            'SIMULATED_OVERLAP', 'Employee already has an overlapping simulated repair.'))
    preference = db.execute(select(EmployeeSchedulingStorePreference).where(
        EmployeeSchedulingStorePreference.employee_id == employee_id,
        EmployeeSchedulingStorePreference.store_id == store_id,
        EmployeeSchedulingStorePreference.active.is_(True))).scalar_one_or_none()
    if preference is not None and preference.preference_level == StorePreferenceLevel.NEVER:
        reasons.append(ConstraintReason('STORE_NEVER', 'Employee is marked never schedule at this store.'))
    special_store = db.execute(select(SpecialStorePolicy.id).where(
        SpecialStorePolicy.store_id == store_id,
        SpecialStorePolicy.active.is_(True))).scalar_one_or_none()
    if special_store is not None:
        special_participation = db.execute(select(SpecialStoreRotationState.participation).where(
            SpecialStoreRotationState.store_id == store_id,
            SpecialStoreRotationState.employee_id == employee_id)).scalar_one_or_none()
        if special_participation not in (
            SpecialStoreParticipation.PRIMARY, SpecialStoreParticipation.ROTATION):
            reasons.append(ConstraintReason(
                'LONGVIEW_NOT_PARTICIPATING',
                'Employee is not approved for this Longview coverage pool.'))
    if profile is not None and profile.special_store_participation == SpecialStoreParticipation.PRIMARY:
        special_store_ids = set(db.execute(select(SpecialStorePolicy.store_id).where(SpecialStorePolicy.active.is_(True))).scalars())
        if special_store_ids and store_id not in special_store_ids:
            reasons.append(ConstraintReason('SPECIAL_STORE_PRIMARY_ONLY', 'Special-store-primary employee is excluded from the normal store rotation.'))
    reasons.extend(consecutive_policy_reasons(
        work_dates=(
            _work_dates(db, employee_id, exclude_shift_id)
            | {row.shift_date for row in simulated_assignments}
        ), proposed_date=shift_date,
        # The personal maximum is a preference. Required rest follows the
        # organizational maximum, independently of that preference.
        max_consecutive_work_days=MAX_ALLOWED_CONSECUTIVE_WORK_DAYS,
        minimum_days_off_after_max_block=(
            profile.minimum_days_off_after_max_block if profile is not None else 0),
    ))
    existing = scheduled_weekly_hours(db, employee_id=employee_id, shift_date=shift_date, exclude_shift_id=exclude_shift_id)
    week_start = _sunday(shift_date)
    simulated_minutes = sum(
        max(0, (
            (row.end_time.hour * 60 + row.end_time.minute)
            - (row.start_time.hour * 60 + row.start_time.minute)
            - row.unpaid_break_minutes
        ))
        for row in simulated_assignments
        if week_start <= row.shift_date <= week_start + timedelta(days=6)
    )
    existing += (Decimal(simulated_minutes) / Decimal(60)).quantize(Decimal('0.01'))
    shift_hours = (Decimal(max(0, ((end_time.hour * 60 + end_time.minute) - (start_time.hour * 60 + start_time.minute) - unpaid_break_minutes))) / Decimal(60)).quantize(Decimal('0.01'))
    resulting = existing + shift_hours
    org = organization_policy(db)
    threshold = profile.approval_weekly_hours if profile is not None and profile.approval_weekly_hours is not None else org.weekly_approval_hours
    hard_max = profile.maximum_weekly_hours if profile is not None else None
    if enforce_hour_limit and hard_max is not None and resulting > hard_max:
        reasons.append(ConstraintReason('MAX_WEEKLY_HOURS', f'Assignment would result in {resulting} scheduled hours; maximum is {hard_max}.'))
    return EligibilityResult(not reasons, tuple(reasons), existing, resulting, threshold, resulting > threshold)


def assignment_score(db: Session, *, employee_id: int, store_id: int, shift_date: date) -> tuple[int, int]:
    profile = db.execute(select(EmployeeSchedulingProfile).where(EmployeeSchedulingProfile.employee_id == employee_id)).scalar_one_or_none()
    preference = db.execute(select(EmployeeSchedulingStorePreference).where(
        EmployeeSchedulingStorePreference.employee_id == employee_id,
        EmployeeSchedulingStorePreference.store_id == store_id,
        EmployeeSchedulingStorePreference.active.is_(True))).scalar_one_or_none()
    level_score = {StorePreferenceLevel.PREFERRED: 300, StorePreferenceLevel.ACCEPTABLE: 200,
                   StorePreferenceLevel.AVOID: 50, StorePreferenceLevel.NEVER: -10000}
    score = level_score.get(preference.preference_level, 150) if preference else 150
    if preference and preference.preference_rank:
        score -= preference.preference_rank
    from app.services.v2_scheduling_preference_request_service import approved_preferences
    approved = approved_preferences(db, employee_id=employee_id, on_date=shift_date)
    if preference is None or preference.preference_level != StorePreferenceLevel.NEVER:
        if store_id in approved.get('preferred_stores', []): score = 300
        if store_id in approved.get('avoided_stores', []): score = 50
    current = weekly_work_pattern(
        db, employee_id=employee_id, shift_date=shift_date).worked_shifts
    target = weekly_allocation(db, employee_id, shift_date, profile=profile) or 0
    return score, target - current


def _work_pattern_priority(
    db: Session, *, employee_id: int, target_gap: int, shift_date: date,
) -> int:
    """Prioritize below-target regular staff, then below-target one-day reserves."""
    if target_gap <= 0:
        return 0
    target = weekly_allocation(db, employee_id, shift_date)
    return 2 if target is not None and target > 1 else 1


def _candidates_for_work_pattern_layer(
    db: Session, *, employees: list[Employee], shift_date: date, layer: str,
) -> list[Employee]:
    if layer == 'all':
        return employees
    if layer not in {'regular_below', 'reserve_below'}:
        raise ValueError(f'Unknown work-pattern layer: {layer}')
    profiles = {row.employee_id: row for row in db.execute(select(
        EmployeeSchedulingProfile).where(
            EmployeeSchedulingProfile.employee_id.in_(
                [employee.id for employee in employees] or [-1]),
            profile_in_use_clause(),
        )).scalars()}
    selected: list[Employee] = []
    for employee in employees:
        profile = profiles.get(employee.id)
        target = weekly_allocation(db, employee.id, shift_date, profile=profile)
        if target is None or weekly_work_pattern(
            db, employee_id=employee.id, shift_date=shift_date,
        ).worked_shifts >= target:
            continue
        if layer == 'regular_below' and target > 1:
            selected.append(employee)
        elif layer == 'reserve_below' and target == 1:
            selected.append(employee)
    return selected


def base_pattern_score(db: Session, *, employee_id: int, shift_date: date) -> int:
    from app.services.v2_scheduling_preference_request_service import approved_preferences
    approved = approved_preferences(db, employee_id=employee_id, on_date=shift_date)
    if scheduling_weekday(shift_date) in approved.get('work_days', []): return 1
    if scheduling_weekday(shift_date) in approved.get('off_days', []): return -1
    profile = db.execute(select(EmployeeSchedulingProfile).where(
        EmployeeSchedulingProfile.employee_id == employee_id)).scalar_one_or_none()
    if profile is None:
        return 0
    expected = is_base_workday(profile, shift_date)
    return 0 if expected is None else (1 if expected else -1)


def consecutive_preference_score(
    db: Session, *, employee_id: int, shift_date: date,
) -> int:
    from app.services.scheduling_preferences import (
        preferred_consecutive_days, consecutive_preference_windows,
        CONSECUTIVE_PREFERENCE_COST,
        prefers_three_day_blocks, three_day_blocks,
    )
    profile = db.scalar(select(EmployeeSchedulingProfile).where(
        EmployeeSchedulingProfile.employee_id == employee_id))
    days = _work_dates(db, employee_id, None)
    preferred = preferred_consecutive_days(profile)
    if prefers_three_day_blocks(profile):
        return CONSECUTIVE_PREFERENCE_COST * (three_day_blocks(days | {shift_date})
                                              - three_day_blocks(days))
    extra = (consecutive_preference_windows(days | {shift_date}, preferred)
             - consecutive_preference_windows(days, preferred))
    return (consecutive_work_block_score(work_dates=days, proposed_date=shift_date)
            - CONSECUTIVE_PREFERENCE_COST * extra)


def weekend_fairness(
    db: Session, *, employee_id: int, weekday: int, before_date: date,
    as_of_date: date | None = None,
) -> WeekendFairness:
    if weekday not in (5, 6):
        raise ValueError('Weekend fairness is defined independently for Saturday (5) and Sunday (6).')
    special_store_ids = set(db.execute(select(SpecialStorePolicy.store_id).where(
        SpecialStorePolicy.active.is_(True))).scalars())
    planning_date = min(as_of_date or before_date, before_date)
    history_start = planning_date - timedelta(weeks=12)
    store_ids = db.scalars(select(Store.id)).all()
    historical_dates = {
        fact['shift_date'] for store_id in store_ids if store_id not in special_store_ids
        for fact in _longview_historical_credit_rows(db, store_id=store_id, before_date=planning_date)
        if employee_id in fact['credited_employee_ids']
        and history_start <= fact['shift_date'] < planning_date
        and fact['shift_date'].weekday() == weekday
    }
    rows = _effective_assignment_rows_with_period(db, employee_id=employee_id,
        start_date=history_start, end_date=before_date - timedelta(days=1))
    # Preserve the legacy direct-call draft accounting, without ever counting
    # retrospective entry drafts as completed work or future reservations.
    if as_of_date is None:
        historical_dates.update(row.shift_date for row, period in rows
            if period.status == SchedulePeriodStatus.DRAFT
            and row.shift_date.weekday() == weekday and row.store_id not in special_store_ids)
    planned_dates = {row.shift_date for row, _period in rows
        if planning_date <= row.shift_date < before_date
        and row.shift_date.weekday() == weekday and row.store_id not in special_store_ids}
    return WeekendFairness(weekday=weekday,
        historical_assignment_count=len(historical_dates),
        last_historical_assignment_date=max(historical_dates) if historical_dates else None,
        planned_future_assignment_count=len(planned_dates))


def longview_fairness_rank(fairness: LongviewRotationFairness) -> date:
    """Reservations advance the planning order without becoming completions."""
    return max(fairness.last_historical_assignment_date or date.min,
               fairness.last_planned_assignment_week or date.min)


def longview_rotation_pool(db: Session, *, store_id: int, on_date: date, through_date: date | None = None) -> tuple[list[Employee], list[dict]]:
    # Explicit approved ROTATION membership supplies eligibility; a permanent
    # home-store/account designation is not a prerequisite for working here.
    states = list(db.scalars(select(SpecialStoreRotationState).where(
        SpecialStoreRotationState.store_id == store_id,
        SpecialStoreRotationState.participation == SpecialStoreParticipation.ROTATION)))
    pool, excluded = [], []
    for state in states:
        employee = db.get(Employee, state.employee_id)
        profile = db.scalar(select(EmployeeSchedulingProfile).where(
            EmployeeSchedulingProfile.employee_id == state.employee_id))
        reasons = []
        if employee is None or not eligible_during(employee, on_date, through_date or on_date):
            reasons.append('EMPLOYEE_NOT_ACTIVE_FOR_PERIOD')
        if profile and profile.special_store_participation == SpecialStoreParticipation.PRIMARY:
            reasons.append('LONGVIEW_PRIMARY_NOT_TRAVELER')
        if db.scalar(select(EmployeeSchedulingStorePreference.id).where(
            EmployeeSchedulingStorePreference.employee_id == state.employee_id,
            EmployeeSchedulingStorePreference.store_id == store_id,
            EmployeeSchedulingStorePreference.active.is_(True),
            EmployeeSchedulingStorePreference.preference_level == StorePreferenceLevel.NEVER)):
            reasons.append('STORE_NEVER')
        if reasons:
            excluded.append({'employee_id': state.employee_id, 'reasons': reasons})
        else:
            pool.append(employee)
    return sorted(pool, key=lambda e: e.id), excluded


@assignment_context
@measured('scheduling_traveler_validation')
def weekly_longview_travelers(db: Session, *, period: SchedulePeriod,
                             assign: bool = False, principal: Principal | None = None,
                             planning_date: date | None = None,
                             preserve_leads: bool = True) -> list[dict]:
    """Reserve existing positions or explain the final week's unmet requirement.

    Does not create labor, override locks, change publication, or record attendance.
    The same read-only validation feeds readiness and board warnings after edits.
    """
    planning_date = planning_date or datetime.now(ZoneInfo(organization_policy(db).timezone_name)).date()
    results = []
    shifts = list(db.scalars(select(ScheduleShift).where(
        ScheduleShift.schedule_period_id == period.id,
        ScheduleShift.is_double_coverage.is_(False), ScheduleShift.is_training.is_(False)).order_by(
            ScheduleShift.shift_date, ScheduleShift.start_time, ScheduleShift.id)))
    for store_id in db.scalars(select(SpecialStorePolicy.store_id).where(
            SpecialStorePolicy.active.is_(True)).order_by(SpecialStorePolicy.store_id)):
        pool, excluded = longview_rotation_pool(db, store_id=store_id, on_date=period.week_start_date, through_date=period.week_end_date)
        pool_by_id = {employee.id: employee for employee in pool}
        positions = [shift for shift in shifts if shift.store_id == store_id]
        from app.services.v2_scheduling_opening_service import load_opening_calendar
        calendar=load_opening_calendar(db,store_ids={store_id},start_date=period.week_start_date,end_date=period.week_end_date)
        if all(calendar.closed(store_id,period.week_start_date+timedelta(days=offset)) for offset in range(7)):
            results.append(dict(store_id=store_id,week_start=period.week_start_date.isoformat(),
                satisfied=True,employee_ids=[],shift_ids=[],message='Store closed all week; no traveler coverage required.',
                reason_codes=['STORE_CLOSED_ALL_WEEK']))
            continue
        closed_days = sum(calendar.closed(store_id, period.week_start_date + timedelta(days=n)) for n in range(7))
        if closed_days:
            results.append(dict(store_id=store_id, week_start=period.week_start_date.isoformat(),
                satisfied=True, traveler_satisfied=True, primary_coverage_satisfied=True,
                employee_ids=[], shift_ids=[], operating_days=7 - closed_days,
                reason_codes=['CLOSURE_SHORTENED_WEEK'],
                evidence_class='NOT_REQUIRED',
                message=f'{db.get(Store, store_id).name}: {7 - closed_days} operating days after approved closures; no seventh-day traveler required.'))
            continue
        if assign:
            primary_ids = list(db.scalars(select(SpecialStoreRotationState.employee_id).where(
                SpecialStoreRotationState.store_id == store_id,
                SpecialStoreRotationState.participation == SpecialStoreParticipation.PRIMARY)))
            primary = [db.get(Employee,eid) for eid in primary_ids]
            from app.services.v2_scheduling_repair_service import plan_primary_rotation_week
            plan = plan_primary_rotation_week(db,period=period,positions=positions,primary=primary,
                pool=pool,planning_date=planning_date,principal=principal)
            if plan is not None:
                traveler=plan['traveler'];employee=plan['employee'];fairness=plan['fairness']
                results.append({'store_id':store_id,'week_start':period.week_start_date.isoformat(),
                    'satisfied':True,'employee_ids':[employee.id],'shift_ids':[traveler.id],
                    'protected_shift_ids':plan['protected_shift_ids'],'primary_shift_count':6,
                    'rotation_shift_count':1,'pool_size':len(pool),'configuration_exclusions':excluded,
                    'candidate_failures':[],'reason_codes':[],
                    'last_qualifying_week':fairness.last_historical_assignment_date.isoformat() if fairness.last_historical_assignment_date else None,
                    'evidence_class':'PLANNED_RESERVATION',
                    'message':f'{db.get(Store,store_id).name}: six primary shifts and one rotating shift scheduled.'})
                continue
        legal_assigned, options, failures = [], [], []
        for shift in positions:
            for employee in pool:
                result = evaluate_assignment(db, employee_id=employee.id, store_id=store_id,
                    shift_date=shift.shift_date, start_time=shift.start_time, end_time=shift.end_time,
                    unpaid_break_minutes=shift.unpaid_break_minutes, exclude_shift_id=shift.id)
                codes = [reason.code for reason in result.reasons]
                if not result.eligible or codes:
                    failures.append({'employee_id': employee.id, 'shift_id': shift.id, 'reasons': codes})
                    continue
                if shift.employee_id == employee.id:
                    legal_assigned.append(shift)
                if shift.manually_locked:
                    failures.append({'employee_id': employee.id, 'shift_id': shift.id, 'reasons': ['MANUAL_ASSIGNMENT_LOCKED']})
                    continue
                old = db.get(Employee, shift.employee_id) if shift.employee_id else None
                if preserve_leads and old and old.scheduling_lead_capable and not employee.scheduling_lead_capable:
                    other_lead = any(row.id != shift.id and row.shift_date == shift.shift_date
                        and row.employee_id and db.get(Employee, row.employee_id).scheduling_lead_capable
                        and evaluate_assignment(db, employee_id=row.employee_id, store_id=row.store_id,
                            shift_date=row.shift_date, start_time=row.start_time, end_time=row.end_time,
                            unpaid_break_minutes=row.unpaid_break_minutes, exclude_shift_id=row.id).eligible
                        for row in shifts)
                    if not other_lead:
                        failures.append({'employee_id': employee.id, 'shift_id': shift.id, 'reasons': ['WOULD_REMOVE_ONLY_LEAD']})
                        continue
                if not assign:
                    continue
                fairness = longview_rotation_fairness(db, employee_id=employee.id, store_id=store_id,
                    before_date=shift.shift_date, as_of_date=planning_date or period.week_start_date)
                preference, gap = assignment_score(db, employee_id=employee.id, store_id=store_id, shift_date=shift.shift_date)
                key = (longview_fairness_rank(fairness), -_work_pattern_priority(db, employee_id=employee.id, target_gap=gap, shift_date=shift.shift_date),
                       -gap, -consecutive_preference_score(db, employee_id=employee.id, shift_date=shift.shift_date),
                       -base_pattern_score(db, employee_id=employee.id, shift_date=shift.shift_date),
                       -preference, employee.id, shift.shift_date, shift.start_time, shift.id)
                options.append((key, shift, employee, fairness))
        selected_fairness = None
        if not legal_assigned and assign and options:
            if period.status != SchedulePeriodStatus.DRAFT or principal is None:
                raise SchedulingConflict('Traveler generation requires an editable draft and actor.')
            _, shift, employee, selected_fairness = min(options, key=lambda row: row[0])
            shift.employee_id = employee.id
            shift.updated_by_principal_id = principal.id
            shift.updated_at = _now()
            db.flush()
            legal_assigned = [shift]
        # A full seven-day, two-primary plan is a joint six-plus-one obligation.
        # A legal traveler alone must not certify that plan when a primary quota
        # is missing. Report both facts without changing any assignment.
        primary_coverage_satisfied = True
        primary_ids = list(db.scalars(select(SpecialStoreRotationState.employee_id).where(
            SpecialStoreRotationState.store_id == store_id,
            SpecialStoreRotationState.participation == SpecialStoreParticipation.PRIMARY)))
        if len(positions) == 7 and len({s.shift_date for s in positions}) == 7 and len(primary_ids) == 2:
            from app.services.v2_scheduling_allocation_service import weekly_allocation
            quotas = {eid: weekly_allocation(db, eid, period.week_start_date) or 0 for eid in primary_ids}
            if sum(quotas.values()) == 6:
                primary_coverage_satisfied = all(
                    sum(s.employee_id == eid for s in positions) == quota
                    for eid, quota in quotas.items())
        traveler_satisfied = bool(legal_assigned)
        satisfied = traveler_satisfied and primary_coverage_satisfied
        reason_codes = sorted({code for item in failures + excluded for code in item['reasons']})
        if not primary_coverage_satisfied:
            reason_codes.append('LONGVIEW_PRIMARY_COVERAGE_INCOMPLETE')
        if not pool:
            reason_codes.append('NO_ELIGIBLE_VANCOUVER_ROTATION_MEMBERS')
        if not positions:
            reason_codes.append('NO_EXISTING_LONGVIEW_COVERAGE_POSITION')
        if not satisfied and not reason_codes:
            reason_codes.append('NO_VANCOUVER_TRAVELER_ASSIGNED')
        store = db.get(Store, store_id)
        names = [pool_by_id[row.employee_id].full_name for row in legal_assigned]
        results.append({'store_id': store_id, 'week_start': period.week_start_date.isoformat(),
            'satisfied': satisfied, 'traveler_satisfied': traveler_satisfied,
            'primary_coverage_satisfied': primary_coverage_satisfied,
            'employee_ids': sorted({row.employee_id for row in legal_assigned}),
            'shift_ids': [row.id for row in legal_assigned], 'pool_size': len(pool),
            'configuration_exclusions': excluded, 'candidate_failures': failures,
            'reason_codes': [] if satisfied else reason_codes,
            'last_qualifying_week': selected_fairness.last_historical_assignment_date.isoformat()
                if selected_fairness and selected_fairness.last_historical_assignment_date else None,
            'evidence_class': 'PLANNED_RESERVATION',
            'message': (f'{store.name}: weekly Vancouver traveler scheduled — {", ".join(dict.fromkeys(names))}.'
                if satisfied else (f'{store.name}: traveler assigned; primary allocation coverage incomplete. '
                    if traveler_satisfied else f'{store.name}: weekly Vancouver traveler requirement unsatisfied. ')
                + '; '.join(code.replace('_', ' ').lower() for code in reason_codes) + '.')})
    return results


def _longview_historical_credit_rows(
    db: Session, *, store_id: int, before_date: date, through_time: time | None = None,
) -> list[dict]:
    cache = db.info.get('generation_historical_facts')
    if cache is None:
        from copy import deepcopy
        from app.services.read_scope import read_value
        return deepcopy(read_value(
            db, ('historical_credit', store_id, before_date, through_time),
            lambda: _load_longview_historical_credit_rows(
                db, store_id=store_id, before_date=before_date, through_time=through_time)))
    key = (store_id,before_date,through_time)
    if key not in cache:
        cache[key] = _load_longview_historical_credit_rows(db,store_id=store_id,before_date=before_date,through_time=through_time)
    from copy import deepcopy
    return deepcopy(cache[key])


def _load_longview_historical_credit_rows(
    db: Session, *, store_id: int, before_date: date, through_time: time | None = None,
) -> list[dict]:
    """Resolve one historical fact per published shift lineage.

    Attendance is activated per exact shift, not by a guessed global date. A lineage
    with no active attendance event retains legacy scheduled credit. If attendance
    exists on an archived source revision, that exact event-bearing shift wins over
    a later copied revision so correction history never attaches to the wrong row.
    """
    rows = list(db.execute(select(ScheduleShift, SchedulePeriod).join(SchedulePeriod).where(
        or_(ScheduleShift.shift_date < before_date,
            (ScheduleShift.shift_date == before_date) & (ScheduleShift.end_time <= through_time)
            if through_time is not None else False),
        or_(SchedulePeriod.status == SchedulePeriodStatus.PUBLISHED,
            SchedulePeriod.published_at.is_not(None)),
    )).all())
    shift_by_id = {shift.id: shift for shift, _period in rows}
    period_by_shift_id = {shift.id: period for shift, period in rows}
    active_events = list(db.execute(select(ScheduleAttendanceEvent).where(
        ScheduleAttendanceEvent.schedule_shift_id.in_(tuple(shift_by_id)),
        ScheduleAttendanceEvent.voided_at.is_(None),
    ).order_by(ScheduleAttendanceEvent.created_at, ScheduleAttendanceEvent.id)).scalars())
    events_by_shift: dict[int, list[ScheduleAttendanceEvent]] = defaultdict(list)
    for event in active_events:
        events_by_shift[event.schedule_shift_id].append(event)

    def lineage_root(shift: ScheduleShift) -> int:
        current = shift
        seen: set[int] = set()
        while current.source_shift_id in shift_by_id and current.id not in seen:
            source = shift_by_id[current.source_shift_id]
            if period_by_shift_id[source.id].week_start_date != period_by_shift_id[current.id].week_start_date:
                break
            seen.add(current.id)
            current = source
        return current.id

    lineages: dict[int, list[ScheduleShift]] = defaultdict(list)
    for shift, _period in rows:
        lineages[lineage_root(shift)].append(shift)

    facts: list[dict] = []
    for lineage in lineages.values():
        event_shifts = [shift for shift in lineage if events_by_shift.get(shift.id)]
        if event_shifts:
            shift = max(event_shifts, key=lambda row: (
                period_by_shift_id[row.id].revision_number, row.id))
        else:
            published = [shift for shift in lineage
                         if period_by_shift_id[shift.id].status == SchedulePeriodStatus.PUBLISHED]
            shift = max(published or lineage, key=lambda row: (
                period_by_shift_id[row.id].revision_number, row.id))
        # Select the lineage across all stores before interpreting only the
        # selected store's attendance. Other stores cannot contribute facts here.
        if shift.store_id != store_id:
            continue
        events = events_by_shift.get(shift.id, [])
        cleared_at = period_by_shift_id[shift.id].cleared_at
        if cleared_at is not None and not events:
            ended_at = datetime.combine(shift.shift_date, shift.end_time,
                tzinfo=ZoneInfo(organization_policy(db).timezone_name))
            if ended_at > cleared_at:
                continue
        from app.services.v2_scheduling_attendance_service import resolve_attendance_outcome
        outcome = resolve_attendance_outcome(shift, events, presumptive=True, db=db)
        # Independently event-bearing revisions with different assertions cannot
        # be resolved by silently choosing the newest schedule copy.
        outcomes = [resolve_attendance_outcome(row, events_by_shift[row.id], presumptive=True, db=db)
                    for row in event_shifts]
        if len({(row['outcome'], row['credited_employee_ids']) for row in outcomes}) > 1:
            outcome.update(outcome='UNRESOLVED', evidence_class='UNRESOLVED',
                           reason='CONFLICTING_REVISION_ATTENDANCE', ambiguous=True,
                           credited_employee_ids=())
        if shift.store_id == store_id:
            facts.append({'shift_id': shift.id, 'shift_date': shift.shift_date, **outcome})
    from app.services.v2_scheduling_history_service import merge_historical_work
    return merge_historical_work(db, facts, rows, store_id=store_id, before_date=before_date)


def longview_rotation_fairness(
    db: Session, *, employee_id: int, store_id: int, before_date: date,
    as_of_date: date | None = None,
) -> LongviewRotationFairness:
    """Return past attendance-adjusted credit plus future scheduled obligation.

    Counts and recency use Sunday-start weeks, not lifetime shifts. Clean past
    published assignments are presumptive; full attendance assertions confirm
    credit, while absences and unresolved outcomes suppress it. Future effective
    drafts/publications reserve weeks without establishing completed work.
    """
    local_now = datetime.now(ZoneInfo(organization_policy(db).timezone_name))
    planning_date = min(as_of_date or local_now.date(), before_date)
    through_time = local_now.time() if planning_date == local_now.date() else None
    facts = _longview_historical_credit_rows(
        db, store_id=store_id, before_date=planning_date, through_time=through_time)
    credited = [row for row in facts if employee_id in row['credited_employee_ids']]
    scheduled = [row for row in facts if row['scheduled_employee_id'] == employee_id]
    planned = [
        row for row, _period in _effective_assignment_rows_with_period(
            db, employee_id=employee_id, start_date=planning_date,
            end_date=before_date - timedelta(days=1))
        if row.store_id == store_id and not (
            through_time is not None and row.shift_date == planning_date and row.end_time <= through_time)
    ]
    employee_details = tuple({
        **row,
        'shift_date': row['shift_date'].isoformat(),
        'credited': employee_id in row['credited_employee_ids'],
        'scheduled_for_employee': row['scheduled_employee_id'] == employee_id,
        'covered_for_other': (
            employee_id in row['credited_employee_ids']
            and row['scheduled_employee_id'] != employee_id),
    } for row in facts if (
        row['scheduled_employee_id'] == employee_id
        or employee_id in row['credited_employee_ids']))
    return LongviewRotationFairness(
        store_id=store_id,
        historical_assignment_count=len({_sunday(row['shift_date']) for row in credited}),
        last_historical_assignment_date=(
            max(_sunday(row['shift_date']) for row in credited) if credited else None),
        planned_future_assignment_count=len({_sunday(row.shift_date) for row in planned}),
        last_planned_assignment_week=max((_sunday(row.shift_date) for row in planned), default=None),
        scheduled_historical_assignment_count=len(scheduled),
        callout_count=sum(
            row['scheduled_employee_id'] == employee_id
            and AttendanceEventType.CALLED_OUT.value in row['attendance_event_types']
            for row in facts),
        no_call_no_show_count=sum(
            row['scheduled_employee_id'] == employee_id
            and AttendanceEventType.NO_CALL_NO_SHOW.value in row['attendance_event_types']
            for row in facts),
        covered_for_others_count=sum(
            employee_id in row['credited_employee_ids']
            and row['scheduled_employee_id'] != employee_id
            for row in facts),
        ambiguous_outcome_count=sum(
            row['ambiguous'] and (
                row['scheduled_employee_id'] == employee_id
                or employee_id in row['credited_employee_ids'])
            for row in facts),
        credit_details=employee_details,
    )


@assignment_context
def choose_employee_for_shift(
    db: Session, *, shift: ScheduleShift, planning_date: date | None = None,
    weekend_diagnostics: list[dict] | None = None,
    longview_diagnostics: list[dict] | None = None,
    work_pattern_layer: str = 'all',
) -> tuple[Employee | None, tuple[ConstraintReason, ...]]:
    employees = _candidates_for_work_pattern_layer(
        db, employees=list_scheduling_candidates(db),
        shift_date=shift.shift_date, layer=work_pattern_layer)
    special = db.execute(select(SpecialStorePolicy).where(
        SpecialStorePolicy.store_id == shift.store_id, SpecialStorePolicy.active.is_(True))).scalar_one_or_none()
    reasons: list[ConstraintReason] = []
    eligible: list[tuple[Employee, tuple[int, int], int, int, int]] = []
    if special:
        states = {s.employee_id: s for s in db.execute(select(SpecialStoreRotationState).where(
            SpecialStoreRotationState.store_id == shift.store_id).with_for_update().execution_options(populate_existing=True)).scalars()}
        primary = [e for e in employees if states.get(e.id) and states[e.id].participation == SpecialStoreParticipation.PRIMARY]
        pool, exclusions = longview_rotation_pool(db, store_id=shift.store_id, on_date=shift.shift_date)
        reasons.extend(ConstraintReason(code, code.replace('_', ' ').capitalize())
                       for item in exclusions for code in item['reasons'])
        pool_ids = {e.id for e in pool}
        rotation = [e for e in employees if e.id in pool_ids]
        eligible_by_population: dict[
            SpecialStoreParticipation, list[tuple[Employee, tuple[int, int], int, int, int]]
        ] = {
            SpecialStoreParticipation.PRIMARY: [], SpecialStoreParticipation.ROTATION: []}
        for participation, population in (
            (SpecialStoreParticipation.PRIMARY, primary),
            (SpecialStoreParticipation.ROTATION, rotation),
        ):
            for employee in population:
                result = evaluate_assignment(
                    db, employee_id=employee.id, store_id=shift.store_id,
                    shift_date=shift.shift_date, start_time=shift.start_time,
                    end_time=shift.end_time,
                    unpaid_break_minutes=shift.unpaid_break_minutes)
                if result.eligible:
                    assignment = assignment_score(
                        db, employee_id=employee.id, store_id=shift.store_id,
                        shift_date=shift.shift_date)
                    eligible_by_population[participation].append((
                        employee, assignment,
                        base_pattern_score(
                            db, employee_id=employee.id, shift_date=shift.shift_date),
                        _work_pattern_priority(
                            db, employee_id=employee.id, target_gap=assignment[1], shift_date=shift.shift_date),
                        consecutive_preference_score(
                            db, employee_id=employee.id, shift_date=shift.shift_date),
                    ))
                    continue
                reasons.extend(result.reasons)
                state = states[employee.id]
                state.temporarily_skipped_at = _now()
                state.skip_reason = ', '.join(
                    reason.code for reason in result.reasons) or 'WEEKLY_HOURS_APPROVAL_REQUIRED'
                if participation == SpecialStoreParticipation.ROTATION:
                    # Preserve the existing near-front skip behavior: a date-specific
                    # restriction moves the due participant only one place, never to
                    # the queue tail or out of the rotation obligation.
                    next_state = db.execute(select(SpecialStoreRotationState).where(
                        SpecialStoreRotationState.store_id == shift.store_id,
                        SpecialStoreRotationState.participation == SpecialStoreParticipation.ROTATION,
                        SpecialStoreRotationState.queue_position > state.queue_position,
                    ).order_by(SpecialStoreRotationState.queue_position).limit(1).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
                    if next_state is not None:
                        state.queue_position, next_state.queue_position = (
                            next_state.queue_position, state.queue_position)

        for population in eligible_by_population.values():
            preferred = [row for row in population if not evaluate_assignment(db,
                employee_id=row[0].id,store_id=shift.store_id,shift_date=shift.shift_date,
                start_time=shift.start_time,end_time=shift.end_time,
                unpaid_break_minutes=shift.unpaid_break_minutes).requires_hour_approval]
            if preferred:
                population[:] = preferred
        primary_eligible = eligible_by_population[SpecialStoreParticipation.PRIMARY]
        rotation_eligible = eligible_by_population[SpecialStoreParticipation.ROTATION]
        primary_below_target = [row for row in primary_eligible if row[1][1] > 0]
        if primary_below_target:
            # Permanent Longview staff retain first coverage priority until their
            # worked-shift target is met. PTO is availability context, not target
            # credit, so a primary with two worked shifts remains below target.
            primary_below_target.sort(key=lambda row: (
                -row[3],
                -row[4], -row[2], -row[1][1], -row[1][0], row[0].id))
            chosen = primary_below_target[0]
            if longview_diagnostics is not None:
                longview_diagnostics.append({
                    'shift_id': shift.id, 'employee_id': chosen[0].id,
                    'store_id': shift.store_id, 'participant_type': 'PRIMARY',
                    'base_pattern_expected': chosen[2] > 0,
                    'reason': (
                        'Eligible permanent Longview-primary staff retain coverage priority '
                        'while below their worked-shift target.'),
                })
            return chosen[0], ()

        # Once all eligible primary staff have reached their worked-shift target,
        # consider the eligible rotation pool before an unnecessary primary
        # fourth shift. Existing Longview rotation fairness remains authoritative
        # within that pool; weekly target gap remains only its established tie-break.
        if not rotation_eligible and primary_eligible:
            primary_eligible.sort(key=lambda row: (
                -row[3], -row[4], -row[2], -row[1][1], -row[1][0], row[0].id))
            chosen = primary_eligible[0]
            if longview_diagnostics is not None:
                longview_diagnostics.append({
                    'shift_id': shift.id, 'employee_id': chosen[0].id,
                    'store_id': shift.store_id, 'participant_type': 'PRIMARY',
                    'base_pattern_expected': chosen[2] > 0,
                    'reason': (
                        'No eligible Longview rotation employee; '
                        'permanent Longview-primary staff provide fallback coverage.'),
                })
            return chosen[0], ()

        if not rotation_eligible:
            if not primary and not rotation:
                reasons.append(ConstraintReason(
                    'NO_LONGVIEW_PARTICIPANTS',
                    'No employee participates in this Longview coverage pool.'))
            return None, tuple(dict.fromkeys(reasons))
        rotation_fairness = {
            row[0].id: longview_rotation_fairness(
                db, employee_id=row[0].id, store_id=shift.store_id,
                before_date=shift.shift_date, as_of_date=planning_date)
            for row in rotation_eligible
        }
        rotation_eligible.sort(key=lambda row: (
            longview_fairness_rank(rotation_fairness[row[0].id]),
            -row[4], -row[3],
            -row[2], -row[1][1], -row[1][0], row[0].id,
        ))
        chosen = rotation_eligible[0]
        chosen_fairness = rotation_fairness[chosen[0].id]
        chosen_burden_key = (
            longview_fairness_rank(chosen_fairness),
        )
        base_candidates = [row for row in rotation_eligible if row[2] > 0]
        fairness_override = bool(
            chosen[2] < 0 and base_candidates
            and chosen_burden_key < min((
                longview_fairness_rank(rotation_fairness[row[0].id]),
            ) for row in base_candidates)
        )
        if fairness_override:
            shift.base_pattern_deviation_reason = 'LONGVIEW_ROTATION'
        if longview_diagnostics is not None:
            longview_diagnostics.append({
                'shift_id': shift.id, 'employee_id': chosen[0].id,
                'store_id': shift.store_id, 'participant_type': 'ROTATION',
                'historical_assignment_count': chosen_fairness.historical_assignment_count,
                'scheduled_historical_assignment_count': (
                    chosen_fairness.scheduled_historical_assignment_count),
                'longview_callout_count': chosen_fairness.callout_count,
                'longview_no_call_no_show_count': chosen_fairness.no_call_no_show_count,
                'covered_for_others_count': chosen_fairness.covered_for_others_count,
                'ambiguous_attendance_count': chosen_fairness.ambiguous_outcome_count,
                'last_historical_assignment_date': (
                    chosen_fairness.last_historical_assignment_date.isoformat()
                    if chosen_fairness.last_historical_assignment_date else None),
                'planned_future_assignment_count': chosen_fairness.planned_future_assignment_count,
                'base_pattern_expected': chosen[2] > 0,
                'fairness_overrode_base_pattern': fairness_override,
                'candidate_burdens': [{
                    'employee_id': row[0].id,
                    'historical_count': rotation_fairness[row[0].id].historical_assignment_count,
                    'scheduled_historical_count': (
                        rotation_fairness[row[0].id].scheduled_historical_assignment_count),
                    'callout_count': rotation_fairness[row[0].id].callout_count,
                    'no_call_no_show_count': (
                        rotation_fairness[row[0].id].no_call_no_show_count),
                    'covered_for_others_count': (
                        rotation_fairness[row[0].id].covered_for_others_count),
                    'attendance_adjusted': (
                        sum(detail['credited'] for detail in rotation_fairness[row[0].id].credit_details)
                        != rotation_fairness[row[0].id].scheduled_historical_assignment_count
                        or rotation_fairness[row[0].id].covered_for_others_count > 0),
                    'last_historical_date': (
                        rotation_fairness[row[0].id].last_historical_assignment_date.isoformat()
                        if rotation_fairness[row[0].id].last_historical_assignment_date else None),
                    'planned_future_count': rotation_fairness[row[0].id].planned_future_assignment_count,
                    'below_weekly_shift_target': row[1][1] > 0,
                    'work_pattern_priority': row[3],
                    'consecutive_work_block_score': row[4],
                    'weekly_shift_target_gap': row[1][1],
                    'base_pattern_expected': row[2] > 0,
                } for row in rotation_eligible],
                'reason': (
                    'Least-recent qualifying Longview week with earlier planning reservations; '
                    'then workload, work pattern, store preference, and employee ID. '
                    'Clean past published assignments receive presumptive, not confirmed, credit.'),
            })
        return chosen[0], ()
    for employee in employees:
        result = evaluate_assignment(db, employee_id=employee.id, store_id=shift.store_id,
            shift_date=shift.shift_date, start_time=shift.start_time, end_time=shift.end_time,
            unpaid_break_minutes=shift.unpaid_break_minutes)
        if result.eligible:
            assignment = assignment_score(
                db, employee_id=employee.id, store_id=shift.store_id,
                shift_date=shift.shift_date)
            eligible.append((
                employee, assignment,
                base_pattern_score(db, employee_id=employee.id, shift_date=shift.shift_date),
                _work_pattern_priority(
                    db, employee_id=employee.id, target_gap=assignment[1], shift_date=shift.shift_date),
                consecutive_preference_score(
                    db, employee_id=employee.id, shift_date=shift.shift_date),
            ))
        else:
            reasons.extend(result.reasons)
    if not eligible:
        return None, tuple(dict.fromkeys(reasons))
    preferred = [row for row in eligible if not evaluate_assignment(db,
        employee_id=row[0].id,store_id=shift.store_id,shift_date=shift.shift_date,
        start_time=shift.start_time,end_time=shift.end_time,
        unpaid_break_minutes=shift.unpaid_break_minutes).requires_hour_approval]
    if preferred:
        eligible = preferred
    if shift.shift_date.weekday() in (5, 6):
        fairness_by_employee = {
            row[0].id: weekend_fairness(
                db, employee_id=row[0].id, weekday=shift.shift_date.weekday(),
                before_date=shift.shift_date, as_of_date=planning_date)
            for row in eligible
        }
        eligible.sort(key=lambda row: (
            fairness_by_employee[row[0].id].historical_assignment_count,
            (fairness_by_employee[row[0].id].last_historical_assignment_date or date.min),
            fairness_by_employee[row[0].id].planned_future_assignment_count,
            -row[4], -row[3],
            -row[2], -row[1][0], -row[1][1], row[0].id,
        ))
        chosen = eligible[0]
        chosen_fairness = fairness_by_employee[chosen[0].id]
        chosen_fairness_key = (
            chosen_fairness.historical_assignment_count,
            chosen_fairness.last_historical_assignment_date or date.min,
            chosen_fairness.planned_future_assignment_count,
        )
        base_candidates = [row for row in eligible if row[2] > 0]
        fairness_override = bool(
            chosen[2] < 0 and base_candidates
            and chosen_fairness_key < min((
                fairness_by_employee[row[0].id].historical_assignment_count,
                fairness_by_employee[row[0].id].last_historical_assignment_date or date.min,
                fairness_by_employee[row[0].id].planned_future_assignment_count,
            ) for row in base_candidates)
        )
        if fairness_override:
            shift.base_pattern_deviation_reason = 'WEEKEND_FAIRNESS'
        if weekend_diagnostics is not None:
            weekend_diagnostics.append({
                'shift_id': shift.id,
                'employee_id': chosen[0].id,
                'weekend_day': 'SATURDAY' if shift.shift_date.weekday() == 5 else 'SUNDAY',
                'historical_12_week_assignment_count': chosen_fairness.historical_assignment_count,
                'last_historical_assignment_date': (
                    chosen_fairness.last_historical_assignment_date.isoformat()
                    if chosen_fairness.last_historical_assignment_date else None),
                'planned_future_assignment_count': chosen_fairness.planned_future_assignment_count,
                'base_pattern_expected': chosen[2] > 0,
                'fairness_overrode_base_pattern': fairness_override,
                'candidate_burdens': [{
                    'employee_id': row[0].id,
                    'historical_count': fairness_by_employee[row[0].id].historical_assignment_count,
                    'last_historical_date': (
                        fairness_by_employee[row[0].id].last_historical_assignment_date.isoformat()
                        if fairness_by_employee[row[0].id].last_historical_assignment_date else None),
                    'planned_future_count': fairness_by_employee[row[0].id].planned_future_assignment_count,
                    'below_weekly_shift_target': row[1][1] > 0,
                    'work_pattern_priority': row[3],
                    'consecutive_work_block_score': row[4],
                    'weekly_shift_target_gap': row[1][1],
                    'base_pattern_expected': row[2] > 0,
                } for row in eligible],
                'reason': (
                    'Fewest equivalent-day historical assignments, oldest last assignment, '
                    'least planned future burden, then weekly work-pattern category, base pattern, '
                    'store preference, and weekly target gap.'),
            })
    else:
        eligible.sort(key=lambda row: (
            row[3], row[1][1], row[4], row[2], row[1][0], -row[0].id),
            reverse=True)
    return eligible[0][0], ()


def annotate_base_pattern_deviations(
    db: Session, *, period: SchedulePeriod,
) -> list[dict]:
    profiles = {row.employee_id: row for row in db.execute(select(
        EmployeeSchedulingProfile).where(profile_in_use_clause())).scalars()}
    rows = list(db.execute(select(ScheduleShift).where(
        ScheduleShift.schedule_period_id == period.id,
        ScheduleShift.employee_id.is_not(None))).scalars())
    assigned_dates: dict[int, set[date]] = defaultdict(set)
    for row in rows:
        assigned_dates[row.employee_id].add(row.shift_date)
    diagnostics: list[dict] = []
    for row in rows:
        profile = profiles.get(row.employee_id)
        expected = is_base_workday(profile, row.shift_date) if profile else None
        reason_hint = row.base_pattern_deviation_reason
        row.base_pattern_expected_day = expected
        row.base_pattern_deviation_reason = None
        if expected is not False:
            continue
        reason = ('MANUAL_LOCKED_OVERRIDE' if row.manually_locked else
                  reason_hint or 'COVERAGE_REQUIREMENT')
        mask = base_pattern_mask(profile, period.alternating_week or alternating_week_for_date(
            period.week_start_date))
        expected_dates = [period.week_start_date + timedelta(days=offset) for offset in range(7)
                          if mask is not None and mask & (1 << scheduling_weekday(
                              period.week_start_date + timedelta(days=offset)))]
        missing_expected = [day for day in expected_dates if day not in assigned_dates[row.employee_id]]
        for expected_date in missing_expected:
            result = evaluate_assignment(
                db, employee_id=row.employee_id, store_id=row.store_id,
                shift_date=expected_date, start_time=row.start_time, end_time=row.end_time,
                unpaid_break_minutes=row.unpaid_break_minutes)
            codes = {item.code for item in result.reasons}
            if 'APPROVED_TIME_OFF' in codes:
                reason = 'APPROVED_PTO'; break
            if 'HARD_WEEKDAY_LOCKOUT' in codes:
                reason = 'WEEKDAY_LOCKOUT'; break
            if {'MAX_CONSECUTIVE_DAYS', 'REQUIRED_DAYS_OFF'} & codes:
                reason = 'CONSECUTIVE_DAY_AVOIDANCE'; break
        else:
            if row.manually_locked or reason_hint:
                pass
            elif row.is_double_coverage:
                reason = 'DOUBLE_COVERAGE'
            elif len(assigned_dates[row.employee_id]) <= (weekly_allocation(db, row.employee_id, period.week_start_date, profile=profile) or 0):
                reason = 'WEEKLY_TARGET_BALANCING'
        row.base_pattern_deviation_reason = reason
        diagnostics.append({
            'shift_id': row.id, 'employee_id': row.employee_id,
            'date': row.shift_date.isoformat(), 'reason': reason,
            'base_week': period.alternating_week,
        })
    return diagnostics


def materialize_coverage_positions(
    db: Session, *, principal: Principal, period: SchedulePeriod, preserve_existing: bool = False,
) -> dict:
    if period.is_historical:
        raise SchedulingConflict('Historical weeks require manual reconstruction.')
    defaults = db.execute(select(SchedulingStoreDefaults).where(
        SchedulingStoreDefaults.id == 1)).scalar_one_or_none()
    if (defaults is None or defaults.standard_shift_start is None
            or defaults.standard_shift_end is None
            or defaults.standard_shift_end <= defaults.standard_shift_start):
        raise SchedulingValidationError(
            'Configure valid Standard Shift Start and End times before generating a schedule.')
    requirements = list(db.execute(select(CoverageRequirement).where(
        CoverageRequirement.active.is_(True),
        CoverageRequirement.minimum_employee_count > 0,
    ).order_by(CoverageRequirement.store_id, CoverageRequirement.day_of_week,
               CoverageRequirement.id)).scalars())
    if not requirements:
        raise SchedulingValidationError(
            'Configure at least one active coverage requirement before generating a schedule.')

    from app.services.v2_scheduling_opening_service import (
        load_opening_calendar, preparation_start, OpeningConfigurationError,
    )
    calendar = load_opening_calendar(db, store_ids={r.store_id for r in requirements},
        start_date=period.week_start_date, end_date=period.week_end_date)
    # Validate every required opening before replacing any existing draft rows.
    openings = {}
    for offset in range((period.week_end_date - period.week_start_date).days + 1):
        day = period.week_start_date + timedelta(days=offset)
        for requirement in requirements:
            if requirement.day_of_week == scheduling_weekday(day):
                try:
                    openings[(requirement.store_id, day)] = calendar.interval(requirement.store_id, day)
                except OpeningConfigurationError as exc:
                    raise SchedulingValidationError(str(exc)) from exc

    # A day's overlapping coverage windows describe required concurrent headcount. Each
    # resulting position is deliberately expanded to the authoritative complete shift.
    from app.services.v2_scheduling_coverage_service import configured_headcounts
    headcounts = configured_headcounts(requirements)
    by_store_day: dict[tuple[int, int], dict] = {}
    for requirement in requirements:
        key = (requirement.store_id, requirement.day_of_week)
        spec = by_store_day.setdefault(key, {
            'count': 0, 'shift_type_ids': set(), 'opener': False, 'closer': False})
        spec['count'] = headcounts[key]
        if requirement.required_shift_type_id is not None:
            spec['shift_type_ids'].add(requirement.required_shift_type_id)
        spec['opener'] = spec['opener'] or requirement.requires_opener
        spec['closer'] = spec['closer'] or requirement.requires_closer

    store_shifts_by_store: dict[int, list[StoreShift]] = defaultdict(list)
    store_shift_rows = db.execute(select(StoreShift).where(
        StoreShift.active.is_(True),
        StoreShift.store_id.in_(tuple({store_id for store_id, _weekday in by_store_day})),
    ).order_by(
        StoreShift.store_id, StoreShift.display_order, StoreShift.start_time,
        StoreShift.end_time, StoreShift.label, StoreShift.id,
    )).scalars()
    for store_shift in store_shift_rows:
        store_shifts_by_store[store_shift.store_id].append(store_shift)

    shift_times = {}
    for (store_id, day), opening in openings.items():
        if opening is None:
            continue
        weekday_bit = 1 << scheduling_weekday(day)
        source = next((row for row in store_shifts_by_store[store_id]
                       if row.active_weekdays & weekday_bit), None)
        start = preparation_start(day, opening[0])
        end = (opening[1] if (store_id, day) in calendar.specials
               else source.end_time if source else defaults.standard_shift_end)
        if end <= start:
            raise SchedulingValidationError('The preserved shift end must be after pre-opening preparation.')
        shift_times[(store_id, day)] = (source, start, end)

    protected_source_ids = set(db.execute(select(ScheduleShift.source_shift_id).where(
        ScheduleShift.schedule_period_id == period.id,
        ScheduleShift.is_double_coverage.is_(True),
        or_(ScheduleShift.double_coverage_manually_assigned.is_(True), ScheduleShift.manually_locked.is_(True)),
        ScheduleShift.source_shift_id.is_not(None))).scalars())
    auto_statement = select(ScheduleShift).where(
        ScheduleShift.schedule_period_id == period.id,
        ScheduleShift.is_double_coverage.is_(False),
        ScheduleShift.is_training.is_(False),
        ScheduleShift.manually_locked.is_(False),
        ScheduleShift.lead_of_day_manually_assigned.is_(False),
        or_(ScheduleShift.generated_from_coverage_requirement.is_(True),
            ScheduleShift.source_shift_id.is_not(None)),
    )
    if protected_source_ids:
        auto_statement = auto_statement.where(ScheduleShift.id.not_in(protected_source_ids))
    auto_rows = list(db.execute(auto_statement).scalars())
    if preserve_existing:
        disposable_ids = {r.id for r in auto_rows}
        kept = Counter((r.store_id,r.shift_date) for r in db.scalars(select(ScheduleShift).where(
            ScheduleShift.schedule_period_id == period.id)) if r.id not in disposable_ids and not r.is_training)
        replace = []
        for r in sorted(auto_rows,key=lambda r:r.id):
            key = (r.store_id,r.shift_date)
            valid = key in shift_times and (r.start_time,r.end_time) == shift_times[key][1:]
            needed = headcounts.get((r.store_id,scheduling_weekday(r.shift_date)),0)
            if not valid or kept[key] >= needed:
                replace.append(r)
            else:
                kept[key] += 1
        auto_rows = replace
    auto_ids = [row.id for row in auto_rows]
    if auto_ids:
        # Queue metadata is a pointer to a generated plan, not attendance. Clear
        # references before replacing disposable draft positions on regeneration.
        for state in db.scalars(select(SpecialStoreRotationState).where(
                SpecialStoreRotationState.last_assigned_shift_id.in_(auto_ids))):
            state.last_assigned_shift_id = None
        db.flush()
        db.execute(delete(ScheduleShift).where(ScheduleShift.id.in_(auto_ids)))

    preserved = list(db.execute(select(ScheduleShift).where(
        ScheduleShift.schedule_period_id == period.id,
    )).scalars())
    preserved_counts: dict[tuple[int, date], int] = defaultdict(int)
    for row in preserved:
        if row.is_training:continue
        if preserve_existing or row.employee_id is None or within_employment_dates(db.get(Employee, row.employee_id), row.shift_date):
            preserved_counts[(row.store_id, row.shift_date)] += 1

    created = 0
    for day_offset in range((period.week_end_date - period.week_start_date).days + 1):
        shift_date = period.week_start_date + timedelta(days=day_offset)
        # Scheduling coverage weekdays use Sunday=0, while date.weekday() uses Monday=0.
        for (store_id, weekday), spec in by_store_day.items():
            if weekday != (shift_date.weekday() + 1) % 7:
                continue
            opening = openings[(store_id, shift_date)]
            if opening is None:  # Explicit holiday closure; never invent a shift.
                continue
            missing = max(0, spec['count'] - preserved_counts[(store_id, shift_date)])
            shift_type_id = next(iter(spec['shift_type_ids'])) if len(spec['shift_type_ids']) == 1 else None
            store_shift, shift_start, shift_end = shift_times[(store_id, shift_date)]
            for _ in range(missing):
                db.add(ScheduleShift(
                    schedule_period_id=period.id, employee_id=None, store_id=store_id,
                    shift_date=shift_date, start_time=shift_start,
                    end_time=shift_end, unpaid_break_minutes=0,
                    shift_type_id=shift_type_id, is_opener=spec['opener'],
                    is_closer=spec['closer'], generated_from_coverage_requirement=True,
                    source_store_shift_id=store_shift.id if store_shift else None,
                    created_by_principal_id=principal.id,
                    updated_by_principal_id=principal.id,
                ))
                created += 1
    db.flush()
    if created == 0 and not preserved and (not openings or any(value is not None for value in openings.values())):
        raise SchedulingValidationError(
            'Active coverage requirements do not create any positions in this schedule period.')
    return {
        'created': created, 'replaced': len(auto_ids), 'preserved': len(preserved),
        'standard_shift_start': defaults.standard_shift_start.isoformat(),
        'standard_shift_end': defaults.standard_shift_end.isoformat(),
    }


def double_coverage_status(db: Session, *, period: SchedulePeriod) -> dict:
    """Report store/day headcount requirements without assigning employee identities."""
    requirements: dict[tuple[int, int], int] = {}
    for row in db.execute(select(CoverageRequirement).where(
            CoverageRequirement.active.is_(True),
            CoverageRequirement.minimum_employee_count > 1)).scalars():
        key = (row.store_id, row.day_of_week)
        requirements[key] = max(requirements.get(key, 1), row.minimum_employee_count)
    assigned: dict[tuple[int, date], set[int]] = defaultdict(set)
    eligible_employee_ids = {row.id for row in list_scheduling_candidates(db)}
    for row in db.execute(select(ScheduleShift).where(
            ScheduleShift.schedule_period_id == period.id,
            ScheduleShift.employee_id.is_not(None))).scalars():
        from app.services.scheduling_training_service import is_staffing
        if (is_staffing(db,row) and row.employee_id in eligible_employee_ids
                and within_employment_dates(db.get(Employee, row.employee_id), row.shift_date)):
            assigned[(row.store_id, row.shift_date)].add(row.employee_id)
    from app.models import StoreSpecialHour
    closed_dates = {(r.store_id,r.calendar_date) for r in db.scalars(select(StoreSpecialHour).where(
        StoreSpecialHour.active.is_(True),StoreSpecialHour.closed_all_day.is_(True),
        StoreSpecialHour.calendar_date.between(period.week_start_date,period.week_end_date)))}
    satisfied = 0
    uncovered: list[dict] = []
    for offset in range((period.week_end_date - period.week_start_date).days + 1):
        day = period.week_start_date + timedelta(days=offset)
        for (store_id, weekday), required in sorted(requirements.items()):
            if weekday != scheduling_weekday(day) or (store_id,day) in closed_dates:
                continue
            actual = len(assigned[(store_id, day)])
            satisfied += max(0, min(actual, required) - 1)
            if actual < required:
                uncovered.append({
                    'store_id': store_id, 'date': day.isoformat(),
                    'code': 'DOUBLE_COVERAGE_UNFILLED',
                    'required_count': required, 'actual_count': actual,
                    'message': (
                        f'Store/day coverage requires {required} employees; '
                        f'{actual} valid assignment(s) were preserved.'),
                })
    return {'assigned': satisfied, 'uncovered': uncovered, 'store_id': None}


@assignment_context
def complete_weekly_targets(db: Session, *, principal: Principal, period: SchedulePeriod,
                            diagnostics: list[dict] | None = None) -> int:
    """Resolve exact allocations using existing positions; never create labor."""
    if period.is_historical:
        raise SchedulingConflict('Historical weeks require manual reconstruction.')
    from app.services.v2_scheduling_repair_service import allocate_weekly_positions
    result = allocate_weekly_positions(db, principal=principal, period=period,
        planning_date=datetime.now(ZoneInfo(organization_policy(db).timezone_name)).date())
    if diagnostics is not None:
        diagnostics.append(result)
    return 0


@assignment_context
def regenerate_period(db: Session, *, principal: Principal, schedule_period_id: int,
                      generation_batch_id: str | None = None,
                      generation_origin: str = 'period_regeneration',
                      initial_generation: bool | None = None) -> dict:
    from app.services.v2_scheduling_snapshot_service import serialize_schedule, capture_snapshot
    from app.services.v2_scheduling_service import lock_scheduling
    lock_scheduling(db)

    # One savepoint includes output, evidence, and audit. A caller catching a
    # serialization/insertion error cannot accidentally commit partial generation.
    with db.begin_nested():
        period = db.execute(select(SchedulePeriod).where(
            SchedulePeriod.id == schedule_period_id).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
        if period is None or period.is_historical or period.status != SchedulePeriodStatus.DRAFT:
            raise SchedulingConflict('Only an operational draft schedule can be generated.')
        before = serialize_schedule(db, period)
        initial = period.generated_at is None if initial_generation is None else initial_generation
        batch_id = generation_batch_id or str(uuid.uuid4())
        previous_facts = db.info.get('generation_historical_facts')
        previous_lead_facts = db.info.get('generation_lead_facts')
        db.info['generation_historical_facts'] = {}
        db.info['generation_lead_facts'] = {}
        try:
            result = _regenerate_period(db, principal=principal, schedule_period_id=schedule_period_id)
        finally:
            if previous_facts is None:
                db.info.pop('generation_historical_facts', None)
            else:
                db.info['generation_historical_facts'] = previous_facts
            if previous_lead_facts is None:
                db.info.pop('generation_lead_facts',None)
            else:
                db.info['generation_lead_facts'] = previous_lead_facts
        allocation = result.get('allocation', {})
        had_plan = (before['period']['generated_at'] is not None or
                    any(row['employee_id'] is not None for row in before['shifts']))
        if allocation.get('status') == 'UNRESOLVED' and had_plan:
            codes = sorted({item['code'] for item in allocation.get('diagnostics', ())
                            if item.get('code')})
            detail = f" ({', '.join(codes)})" if codes else ''
            capacity_notes = []
            for item in allocation.get('diagnostics', ()):
                for employee_id, loss in item.get('hard_capacity_losses', {}).items():
                    employee = db.get(Employee, int(employee_id))
                    name = employee.full_name if employee else f'Employee {employee_id}'
                    capacity_notes.append(
                        f"{name}: allocation {loss['configured']}, eligible capacity {loss['capacity']}.")
            capacity_notes.extend(item.get('message','') for item in allocation.get('diagnostics', ()))
            capacity_notes.extend('Conflicting hard constraints: '+', '.join(item['conflicting_constraints']) for item in allocation.get('diagnostics', ()) if item.get('conflicting_constraints'))
            capacity_detail = (' ' + ' '.join(dict.fromkeys(capacity_notes))) if capacity_notes else ''
            # Returning diagnostics is not an exception. Fail inside this
            # savepoint so replaced positions, assignments and bookkeeping are
            # rolled back together, even when a caller catches and commits.
            raise SchedulingValidationError(
                'Regeneration could not resolve the schedule' + detail +
                '. The draft was left unchanged.' + capacity_detail +
                ' Review PTO, availability and weekly allocations before retrying.')
        snapshot = capture_snapshot(
            db, period=period, principal=principal, batch_id=batch_id,
            origin=generation_origin, before=before, diagnostics=result, initial=initial)
        _audit(db, principal, 'SCHEDULE_REGENERATED', 'schedule_period', period.id, {
            **result, 'generation_batch_id': batch_id, 'snapshot_id': snapshot.id,
            'schedule_period_id': period.id, 'version_before': snapshot.version_before,
            'version_after': snapshot.version_after,
        })
        return result


def _regenerate_period(db: Session, *, principal: Principal, schedule_period_id: int) -> dict:
    period = db.execute(select(SchedulePeriod).where(SchedulePeriod.id == schedule_period_id).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    if period is None or period.is_historical or period.status != SchedulePeriodStatus.DRAFT:
        raise SchedulingConflict('Only an operational draft schedule can be generated.')
    period.alternating_week = alternating_week_for_date(period.week_start_date)
    from app.services.v2_scheduling_assignments_service import (
        clear_automatic_double_coverage,
        ensure_daily_lead_staffing, reconcile_lead_designations,
    )
    manual_leads = {
        row.shift_date: row.employee_id for row in db.execute(select(ScheduleShift).where(
            ScheduleShift.schedule_period_id == period.id,
            ScheduleShift.is_lead_of_day.is_(True),
            ScheduleShift.lead_of_day_manually_assigned.is_(True),
            ScheduleShift.employee_id.is_not(None))).scalars()
    }
    from app.services.v2_scheduling_coverage_service import validate_coverage_headcount
    # Reject excess manual/copied proposals before disposable source rows or
    # assignments are changed. Existing automatic supplemental output may be
    # replaced, but manual evidence must survive a failed regeneration unchanged.
    preserved_proposals = list(db.scalars(select(ScheduleShift).where(
        ScheduleShift.schedule_period_id == period.id,
        or_(ScheduleShift.manually_locked.is_(True),
            ScheduleShift.lead_of_day_manually_assigned.is_(True),
            ScheduleShift.generated_from_coverage_requirement.is_(False)),
        or_(ScheduleShift.is_double_coverage.is_(False),
            ScheduleShift.double_coverage_manually_assigned.is_(True)))))
    validate_coverage_headcount(db, period=period, shifts=preserved_proposals)
    # Legacy automatic Double Coverage rows reference their ordinary source shift.
    # Remove the dependent rows before coverage materialization replaces sources.
    clear_automatic_double_coverage(db, schedule_period_id=period.id)
    positions = materialize_coverage_positions(db, principal=principal, period=period, preserve_existing=True)
    validate_coverage_headcount(db, period=period)
    shifts = list(db.scalars(select(ScheduleShift).where(
        ScheduleShift.schedule_period_id == period.id).order_by(
            ScheduleShift.shift_date, ScheduleShift.store_id, ScheduleShift.id)))
    planning_date = datetime.now(ZoneInfo(organization_policy(db).timezone_name)).date()
    from app.services.v2_scheduling_horizon_service import optimize_weekly_positions
    allocation = optimize_weekly_positions(db, principal=principal, period=period,
                                          planning_date=planning_date)
    protected_conflicts = [d for d in allocation['diagnostics'] if d['code']=='PROTECTED_ASSIGNMENT_CONFLICT']
    if protected_conflicts:
        details = '; '.join(f"Employee {d['employee_id']}, store {d.get('store_id')}, {d.get('date')}, locked shift {d['shift_id']}: "+'; '.join(r['message'] for r in d['constraints'])
                            for d in protected_conflicts)
        raise SchedulingValidationError('Protected assignments require an authorized correction before regeneration. '+details)
    # An unsuccessful search must never certify retained illegal assignments.
    from app.services.v2_scheduling_repair_service import _PlanningReads
    validation_reads = _PlanningReads(db)
    violations = []
    for row in shifts:
        if row.employee_id is None:
            continue
        verdict = evaluate_assignment(validation_reads,employee_id=row.employee_id,store_id=row.store_id,
            shift_date=row.shift_date,start_time=row.start_time,end_time=row.end_time,
            unpaid_break_minutes=row.unpaid_break_minutes,exclude_shift_id=row.id,schedule_period_id=period.id)
        violations.extend(f'Shift {row.id}: {reason.message}' for reason in verdict.reasons)
    if violations:
        raise SchedulingValidationError('Generation could not produce valid assignments. '+'; '.join(violations))
    repair_decisions = [dict(action='WEEKLY_ALLOCATION_SEARCH', **allocation)]
    weekend_decisions = []
    lead_decisions = []
    reserve_fallbacks = allocation['exceptions']
    longview_decisions = []
    for exception in allocation['exceptions']:
        _audit(db, principal, 'WEEKLY_ALLOCATION_EXCEPTION', 'schedule_period', period.id, exception)
    from app.services.v2_scheduling_opening_service import load_opening_calendar
    uncovered = [{'shift_id': row.id, 'store_id': row.store_id,
        'date': row.shift_date.isoformat(), 'start_time': row.start_time.isoformat(),
        'end_time': row.end_time.isoformat(), 'reasons': allocation['diagnostics']}
        for row in shifts if row.employee_id is None and not (row.manually_locked and
            load_opening_calendar(db, store_ids={row.store_id}, start_date=row.shift_date, end_date=row.shift_date).closed(row.store_id, row.shift_date))]
    for shift in shifts:
        if shift.employee_id is None or shift.manually_locked:
            continue
        state = db.scalar(select(SpecialStoreRotationState).where(
            SpecialStoreRotationState.store_id == shift.store_id,
            SpecialStoreRotationState.employee_id == shift.employee_id,
            SpecialStoreRotationState.participation == SpecialStoreParticipation.ROTATION))
        if state is not None:
            max_position = db.scalar(select(func.max(SpecialStoreRotationState.queue_position)).where(
                SpecialStoreRotationState.store_id == shift.store_id)) or 0
            state.queue_position = max_position + 1
            state.assignment_count += 1
            state.last_assigned_at = _now(); state.last_assigned_shift_id = shift.id
            state.temporarily_skipped_at = None; state.skip_reason = None
            longview_decisions.append({'shift_id':shift.id,'employee_id':shift.employee_id,
                'store_id':shift.store_id,'participant_type':'ROTATION',
                'reason':'Rotation fairness among valid whole-week allocations.',
                'evidence_class':'PLANNED_RESERVATION'})
    lead_uncovered = reconcile_lead_designations(
        db, schedule_period_id=period.id, preferred_manual_by_date=manual_leads,
        planning_date=planning_date, diagnostics=lead_decisions)
    lead_uncovered = [dict(constraints=[], **item) for item in lead_uncovered]
    assigned = db.scalar(select(func.count(ScheduleShift.id)).where(
        ScheduleShift.schedule_period_id == period.id, ScheduleShift.employee_id.is_not(None)))
    uncovered = [item for item in uncovered if db.get(ScheduleShift, item['shift_id']).employee_id is None]
    validate_coverage_headcount(db, period=period)
    double_coverage = double_coverage_status(db, period=period)
    deviations = annotate_base_pattern_deviations(db, period=period)
    period.lifecycle_stage = ScheduleLifecycleStage.REVIEW
    period.generated_at = _now(); period.version += 1
    from app.services.v2_scheduling_coverage_service import rebuild_schedule_warnings
    final_warnings = rebuild_schedule_warnings(db, schedule_period_id=period.id)
    hard_warning_codes = ACTIONABLE_WARNING_TYPES | {'SHIFT_ON_CLOSED_DATE','SHIFT_OUTSIDE_OPERATING_HOURS','EMPLOYEE_OVERLAP','ABOVE_MAXIMUM_HOURS'}
    unresolved_hard_warnings = any(w.warning_type in hard_warning_codes for w in final_warnings)
    from app.services.scheduling_training_service import regular_during
    targets = [{
        'employee_id': employee.id,
        'target_shifts': pattern.target_shifts,
        'assigned_shifts': pattern.worked_shifts,
        'approved_pto_days': pattern.approved_pto_days,
        'accounted_days': pattern.accounted_days,
    } for employee in list_scheduling_candidates(db)
      if eligible_during(employee, period.week_start_date, period.week_end_date) and regular_during(db,employee,period.week_start_date,period.week_end_date)
      for pattern in [weekly_work_pattern(
          db, employee_id=employee.id, shift_date=period.week_start_date)]]
    from app.services.v2_scheduling_allocation_service import allocation_report
    from app.services.scheduling_approval_validation import validate_complete_schedule
    allocation_review = allocation_report(db, period)
    satisfied_training = {r['employee_id'] for r in allocation_review
                          if r['effective_shifts'] is not None and r['actual_shifts'] >= r['effective_shifts']}
    allocation['diagnostics'] = [r for r in allocation['diagnostics'] if not (
        r.get('code') == 'ALLOCATION_SHORTFALL' and r.get('employee_id') in satisfied_training)]
    allocation['weekly_allocations'] = [dict(employee_id=r['employee_id'], configured_shifts=r['effective_shifts'],
                                           assigned_shifts=r['actual_shifts']) for r in allocation_review]
    final_gate_errors = []
    try:
        validate_complete_schedule(db, period=period, allowed_store_ids=tuple({row.store_id for row in shifts}))
    except SchedulingValidationError as exc:
        final_gate_errors.append(str(exc))
    valid = (allocation['status']=='PASS' and not uncovered and not lead_uncovered
             and not double_coverage['uncovered'] and not unresolved_hard_warnings and not final_gate_errors)
    if valid:
        completion_state = 'VALID'
    elif any(row['requires_leave_authorization'] for row in allocation_review):
        completion_state = 'ALLOCATION_EXCEPTION_REQUIRED'
    elif sum(row['effective_shifts'] or 0 for row in allocation_review) < len(shifts):
        completion_state = 'COVERAGE_SHORTAGE'
    else:
        completion_state = 'INCOMPLETE'
    return {'validation_status':'VALID' if valid else 'INCOMPLETE',
            'completion_state':completion_state, 'effective_allocations':allocation_review,
            'final_validation_errors':final_gate_errors,
            'allocation': allocation, 'assigned': assigned, 'uncovered': uncovered, 'lead_uncovered': lead_uncovered,
            'positions': positions, 'shift_targets': targets,
            'unmet_shift_targets': [{**row, 'shortfall': row['target_shifts'] - row['assigned_shifts']}
                for row in targets if row['target_shifts'] is not None
                and row['assigned_shifts'] < row['target_shifts']], 'reassignment_repairs': repair_decisions,
            'base_pattern_week': period.alternating_week,
            'base_pattern_deviations': deviations,
            'lead_fairness': lead_decisions,
            'reserve_fallbacks': reserve_fallbacks,
            'double_coverage': double_coverage, 'weekend_fairness': weekend_decisions,
            'longview_rotation': longview_decisions,
            'longview_weekly_travelers': weekly_longview_travelers(db, period=period, planning_date=planning_date),
            'locked_preserved': sum(s.manually_locked for s in shifts)}


@scheduling_mutation
def set_manual_lock(db: Session, *, principal: Principal, shift_id: int, locked: bool, reason: str = '') -> ScheduleShift:
    shift = db.execute(select(ScheduleShift).where(ScheduleShift.id == shift_id).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    if shift is None:
        raise SchedulingValidationError('Shift not found.')
    from app.services.v2_scheduling_history_service import require_historical_editor
    require_historical_editor(db, _lock_period(db, shift.schedule_period_id), principal)
    if _lock_period(db, shift.schedule_period_id).cleared_at is not None:
        raise SchedulingConflict('Cleared schedule revisions are read-only evidence.')
    period = _lock_period(db, shift.schedule_period_id)
    from app.services.v2_scheduling_service import _require_draft
    _require_draft(period)
    clear_base_pattern_annotation(shift)
    shift.manually_locked = locked; shift.locked_by_principal_id = principal.id if locked else None
    shift.locked_at = _now() if locked else None; shift.lock_reason = reason.strip() or None if locked else None
    period.version += 1
    period.updated_by_principal_id = principal.id
    period.updated_at = _now()
    _audit(db, principal, 'MANUAL_ASSIGNMENT_LOCK_CHANGED', 'schedule_shift', shift.id,
           {'locked': locked, 'reason': shift.lock_reason, 'schedule_period_id':period.id, 'version':period.version})
    return shift


def compute_automation_window(current_end: date, policy: SchedulingOrganizationPolicy) -> AutomationWindow:
    next_start = current_end + timedelta(days=1)
    next_end = next_start + timedelta(weeks=policy.schedule_length_weeks) - timedelta(days=1)
    tz = ZoneInfo(policy.timezone_name)
    generate_local = datetime.combine(current_end - timedelta(days=policy.generate_days_before_end), policy.publication_local_time, tzinfo=tz)
    publish_local = datetime.combine(current_end - timedelta(days=policy.publish_days_before_end), policy.publication_local_time, tzinfo=tz)
    return AutomationWindow(next_start, next_end, generate_local.astimezone(timezone.utc), publish_local.astimezone(timezone.utc))


@scheduling_mutation
def set_publication_hold(db: Session, *, principal: Principal, schedule_period_id: int, held: bool, reason: str = '') -> SchedulePeriod:
    period = db.execute(select(SchedulePeriod).where(SchedulePeriod.id == schedule_period_id).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    if period is None or period.is_historical or period.status != SchedulePeriodStatus.DRAFT:
        raise SchedulingConflict('Only an operational draft schedule may be held from publication.')
    if held and not reason.strip():
        raise SchedulingValidationError('A publication hold reason is required.')
    period.publication_hold = held; period.publication_hold_reason = reason.strip() or None
    _audit(db, principal, 'PUBLICATION_HOLD_CHANGED', 'schedule_period', period.id,
           {'held': held, 'reason': period.publication_hold_reason})
    return period


def _copy_generation_source(
    db: Session, *, principal: Principal, period: SchedulePeriod,
    source: SchedulePeriod | None, week_offset: int,
) -> None:
    if source is None:
        return
    if source.is_historical:
        raise SchedulingConflict('Historical evidence cannot seed future scheduling reservations.')
    for old in db.execute(select(ScheduleShift).where(
            ScheduleShift.schedule_period_id == source.id,
            ScheduleShift.is_double_coverage.is_(False), ScheduleShift.is_training.is_(False)).order_by(ScheduleShift.id)).scalars():
        db.add(ScheduleShift(
            schedule_period_id=period.id, employee_id=None, store_id=old.store_id,
            shift_date=old.shift_date + timedelta(weeks=week_offset),
            start_time=old.start_time, end_time=old.end_time,
            unpaid_break_minutes=old.unpaid_break_minutes, shift_type_id=old.shift_type_id,
            is_opener=old.is_opener, is_closer=old.is_closer,
            employee_note=old.employee_note, source_shift_id=old.id,
            source_store_shift_id=old.source_store_shift_id,
            created_by_principal_id=principal.id, updated_by_principal_id=principal.id,
        ))
    db.flush()


def _create_generated_period(
    db: Session, *, principal: Principal, week_start: date,
    source: SchedulePeriod | None, source_week_offset: int,
    publication_at: datetime | None, generated_at: datetime, note: str,
    generation_batch_id: str | None = None, generation_origin: str = 'generation',
) -> tuple[SchedulePeriod, dict]:
    with db.begin_nested():
        from app.services.v2_scheduling_service import create_draft_period

        period = create_draft_period(
            db, principal=principal, week_start=week_start, notes=note)
        _copy_generation_source(
            db, principal=principal, period=period, source=source,
            week_offset=source_week_offset)
        period.generated_at = generated_at
        from app.services.scheduling_review_tracking import monday_deadline
        period.review_due_at = monday_deadline(generated_at, organization_policy(db).timezone_name)
        period.automatic_publication_at = publication_at
        period.lifecycle_stage = ScheduleLifecycleStage.GENERATED
        db.flush()
        result = regenerate_period(db, principal=principal, schedule_period_id=period.id,
            generation_batch_id=generation_batch_id, generation_origin=generation_origin,
            initial_generation=True)
        return period, result


def _effective_planning_periods(db: Session, *, start_date: date) -> dict[date, SchedulePeriod]:
    rows = list(db.execute(select(SchedulePeriod).where(
        SchedulePeriod.week_start_date >= start_date,
        SchedulePeriod.status.in_((SchedulePeriodStatus.DRAFT, SchedulePeriodStatus.PUBLISHED)),
        SchedulePeriod.is_historical.is_(False),
    ).order_by(SchedulePeriod.week_start_date, SchedulePeriod.revision_number.desc()).with_for_update().execution_options(populate_existing=True)).scalars())
    selected: dict[date, SchedulePeriod] = {}
    for row in rows:
        current = selected.get(row.week_start_date)
        if current is None or (
            current.status == SchedulePeriodStatus.PUBLISHED
            and row.status == SchedulePeriodStatus.DRAFT
        ):
            selected[row.week_start_date] = row
    return selected


@scheduling_mutation
def ensure_rolling_schedule_horizon(
    db: Session, *, principal: Principal, now: datetime | None = None,
    generation_batch_id: str | None = None, generation_origin: str = 'rolling_horizon',
) -> dict:
    """Fill, but never rewrite, the current rolling planning horizon."""
    generation_batch_id = generation_batch_id or str(uuid.uuid4())
    now = now or _now()
    policy = organization_policy(db, principal_id=principal.id)
    business_timezone = ZoneInfo(policy.timezone_name)
    today = now.astimezone(business_timezone).date()
    horizon_start = _sunday(today) + timedelta(weeks=1)
    existing = _effective_planning_periods(db, start_date=horizon_start)
    desired_starts = [horizon_start + timedelta(weeks=offset)
                      for offset in range(policy.schedule_length_weeks)]
    generated: list[SchedulePeriod] = []
    results: list[dict] = []
    for week_start in desired_starts:
        if week_start in existing:
            continue
        period, result = _create_generated_period(
            db, principal=principal, week_start=week_start, source=None,
            source_week_offset=0,
            publication_at=None,
            generated_at=now,
            note='Appended by rolling schedule generation.',
            generation_batch_id=generation_batch_id, generation_origin=generation_origin)
        existing[week_start] = period
        generated.append(period)
        results.append(result)
    ordered = [existing[start] for start in desired_starts]
    drafts = [row for row in ordered if row.status == SchedulePeriodStatus.DRAFT]
    return {
        'created': bool(generated),
        'created_period_ids': [row.id for row in generated],
        'period_ids': [row.id for row in drafts],
        'planned_period_ids': [row.id for row in ordered],
        'primary_period_id': (generated[0].id if generated else
                              (drafts[0].id if drafts else ordered[0].id)),
        'week_start_date': ordered[0].week_start_date,
        'week_end_date': ordered[-1].week_end_date,
        'publication_at': generated[0].automatic_publication_at if generated else None,
        'results': results,
        'horizon_weeks': len(ordered),
        'anchor_date': ALTERNATING_WEEK_A_ANCHOR,
    }


from app.services.v2_scheduling_prebeta_service import generation_outcome


@generation_outcome('manual_horizon')
def manual_generate_draft_schedule(
    db: Session, *, principal: Principal, now: datetime | None = None,
) -> dict:
    """Idempotently fill the rolling horizon without regenerating existing weeks."""
    db.execute(select(func.pg_advisory_xact_lock(SCHEDULE_AUTOMATION_LOCK_KEY))).scalar_one()
    now = now or _now()
    policy = organization_policy(db, principal_id=principal.id)
    from app.services.v2_scheduling_readiness_service import require_generation_readiness
    require_generation_readiness(
        db, today=now.astimezone(ZoneInfo(policy.timezone_name)).date())
    generation_batch_id = str(uuid.uuid4())
    result = ensure_rolling_schedule_horizon(
        db, principal=principal, now=now, generation_batch_id=generation_batch_id,
        generation_origin='manual_horizon')
    _audit(db, principal, 'MANUAL_SCHEDULE_GENERATED', 'schedule_period',
           result['primary_period_id'], {
               'created_period_ids': result['created_period_ids'],
               'planned_period_ids': result['planned_period_ids'],
               'week_start_date': result['week_start_date'].isoformat(),
               'week_end_date': result['week_end_date'].isoformat(),
               'rolling_horizon': True, 'generation_batch_id': generation_batch_id,
           })
    return result


def automation_draft_dashboard(
    db: Session, *, today: date,
) -> dict:
    drafts = list(db.execute(select(SchedulePeriod).where(
        SchedulePeriod.status == SchedulePeriodStatus.DRAFT, SchedulePeriod.is_historical.is_(False)).order_by(
        SchedulePeriod.week_start_date, SchedulePeriod.revision_number.desc())).scalars())
    period_ids = [row.id for row in drafts]
    shift_counts = dict(db.execute(select(
        ScheduleShift.schedule_period_id, func.count(ScheduleShift.id)).where(
        ScheduleShift.schedule_period_id.in_(period_ids)).group_by(
        ScheduleShift.schedule_period_id)).all()) if period_ids else {}
    warning_rows = db.execute(select(
        ScheduleWarning.schedule_period_id,
        func.count(ScheduleWarning.id).filter(
            ScheduleWarning.warning_type.in_(ACTIONABLE_WARNING_TYPES)),
        func.count(ScheduleWarning.id).filter(
            ScheduleWarning.severity == ScheduleWarningSeverity.SERIOUS),
    ).where(ScheduleWarning.schedule_period_id.in_(period_ids)).group_by(
        ScheduleWarning.schedule_period_id)).all() if period_ids else []
    warning_counts = {period_id: (actionable, serious)
                      for period_id, actionable, serious in warning_rows}

    from app.services.v2_scheduling_freshness_service import requires_regeneration
    from app.services.scheduling_review_tracking import review_status

    def summary(row: SchedulePeriod) -> dict:
        actionable, serious = warning_counts.get(row.id, (0, 0))
        return {
            'period': row, 'shift_count': int(shift_counts.get(row.id, 0)),
            'uncovered_count': int(actionable or 0), 'serious_warning_count': int(serious or 0),
            'constraints_changed': requires_regeneration(row),
            'review': review_status(db,period=row),
        }

    upcoming = [summary(row) for row in drafts if row.week_end_date >= today]
    historical = [summary(row) for row in drafts if row.week_end_date < today]
    return {
        'upcoming': upcoming, 'historical': historical,
        'range_start': upcoming[0]['period'].week_start_date if upcoming else None,
        'range_end': upcoming[-1]['period'].week_end_date if upcoming else None,
        'publication_at': upcoming[0]['period'].automatic_publication_at if upcoming else None,
        'publication_hold': any(row['period'].publication_hold for row in upcoming),
        'uncovered_count': sum(row['uncovered_count'] for row in upcoming),
        'serious_warning_count': sum(row['serious_warning_count'] for row in upcoming),
    }


def run_schedule_automation(db: Session, *, principal: Principal, now: datetime | None = None) -> dict:
    if not scheduling_execution_enabled():
        return disabled_automation_result()
    return _run_schedule_automation(db, principal=principal, now=now)


@generation_outcome('automation')
def _run_schedule_automation(db: Session, *, principal: Principal, now: datetime | None = None) -> dict:
    """Idempotent job entry point; callers own the transaction and invocation cadence."""
    if not scheduling_execution_enabled():
        return disabled_automation_result()
    # One transaction-wide PostgreSQL advisory lock makes overlapping cron invocations serialize.
    db.execute(select(func.pg_advisory_xact_lock(SCHEDULE_AUTOMATION_LOCK_KEY))).scalar_one()
    now = now or _now()
    policy = organization_policy(db, principal_id=principal.id)
    if not policy.active:
        return {'generated_period_ids': [], 'published_period_ids': [], 'blocked_period_ids': [],
                'message': 'Schedule automation is disabled.'}
    from app.services.v2_scheduling_readiness_service import require_generation_readiness
    today = now.astimezone(ZoneInfo(policy.timezone_name)).date()
    first = _sunday(today) + timedelta(weeks=1)
    existing = _effective_planning_periods(db, start_date=first)
    desired = [first + timedelta(weeks=i) for i in range(policy.schedule_length_weeks)]
    missing = [week for week in desired if week not in existing]
    generated_ids = []
    generation_results = []
    if missing:
        if missing != [desired[-1]]:
            raise SchedulingValidationError(
                'Weekly maintenance found an unexpected horizon gap or missed runs. '
                'Review missing weeks and use explicit manual recovery; no schedules were changed.')
        require_generation_readiness(db, today=today)
        period, result = _create_generated_period(
            db, principal=principal, week_start=missing[0], source=None,
            source_week_offset=0, publication_at=None, generated_at=now,
            note='Appended by weekly scheduling maintenance.',
            generation_batch_id=str(uuid.uuid4()), generation_origin='automation')
        from app.services.scheduling_approval_validation import validate_complete_schedule
        store_ids = tuple(db.scalars(select(Store.id).where(Store.active.is_(True))))
        validate_complete_schedule(db, period=period, allowed_store_ids=store_ids)
        generated_ids = [period.id]
        generation_results = [result]
    return {'generated_period_ids': generated_ids, 'published_period_ids': [], 'blocked_period_ids': [], 'results':generation_results,
            'message': 'Generated weeks require Lead approval and publication.'}


def _notify(db: Session, principal_id: int | None, event: str, message: str, entity_id: int) -> None:
    if principal_id:
        db.add(SchedulingNotification(principal_id=principal_id, event_type=event, message=message,
            entity_type='shift_transfer_request', entity_id=entity_id))


def _employee_for_principal(db: Session, principal: Principal) -> Employee:
    employee = db.execute(select(Employee).where(Employee.principal_id == principal.id, Employee.active.is_(True))).scalar_one_or_none()
    if employee is None:
        raise PermissionError('Your account is not linked to an active employee.')
    return employee


@scheduling_mutation
def create_transfer_request(db: Session, *, principal: Principal, shift_id: int, to_employee_id: int, today: date | None = None) -> ShiftTransferRequest:
    giver = _employee_for_principal(db, principal)
    shift = db.execute(select(ScheduleShift).where(ScheduleShift.id == shift_id).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    if shift is None or shift.employee_id != giver.id:
        raise PermissionError('You may transfer only your own assigned shift.')
    if shift.shift_date <= (today or datetime.now(ZoneInfo('America/Los_Angeles')).date()):
        raise SchedulingValidationError('Only future shifts may be transferred.')
    recipient = db.get(Employee, to_employee_id)
    if recipient is None or not is_scheduling_candidate(recipient) or recipient.id == giver.id:
        raise SchedulingValidationError('Choose another active Scheduling employee.')
    period = _lock_period(db, shift.schedule_period_id)
    if period.status == SchedulePeriodStatus.ARCHIVED:
        raise SchedulingConflict('Only an effective assignment may be offered for transfer.')
    if principal.role == Role.STORE and period.status != SchedulePeriodStatus.PUBLISHED:
        raise PermissionError('Employees may transfer only published assignments.')
    if (period and period.status == SchedulePeriodStatus.PUBLISHED and shift.is_lead_of_day
            and not recipient.scheduling_lead_capable):
        raise SchedulingValidationError(
            'A manager must change Lead of the Day before this Lead shift can be offered to a non-Lead employee.')
    eligibility = evaluate_assignment(db, employee_id=recipient.id, store_id=shift.store_id,
        shift_date=shift.shift_date, start_time=shift.start_time, end_time=shift.end_time,
        unpaid_break_minutes=shift.unpaid_break_minutes, exclude_shift_id=shift.id)
    if not eligibility.eligible:
        raise SchedulingValidationError('Recipient is not eligible: ' + '; '.join(r.message for r in eligibility.reasons))
    row = ShiftTransferRequest(shift_id=shift.id, from_employee_id=giver.id, to_employee_id=recipient.id,
        initiated_by_principal_id=principal.id, status=ShiftTransferStatus.PENDING_RECIPIENT)
    db.add(row); db.flush()
    _notify(db, recipient.principal_id, 'SHIFT_TRANSFER_REQUESTED', f'{giver.full_name} offered you a shift on {shift.shift_date}.', row.id)
    _audit(db, principal, 'SHIFT_TRANSFER_REQUESTED', 'shift_transfer_request', row.id,
           {'shift_id': shift.id, 'from_employee_id': giver.id, 'to_employee_id': recipient.id})
    return row


def _validate_transfer_boundary(db, request, shift, *, today=None):
    if shift is None:
        raise SchedulingConflict('The offered shift no longer exists.')
    day = today or datetime.now(ZoneInfo(organization_policy(db).timezone_name)).date()
    period = db.scalar(select(SchedulePeriod).where(
        SchedulePeriod.id == shift.schedule_period_id).with_for_update().execution_options(populate_existing=True))
    newer = db.scalar(select(SchedulePeriod.id).where(
        SchedulePeriod.week_start_date == period.week_start_date,
        SchedulePeriod.status == SchedulePeriodStatus.PUBLISHED,
        SchedulePeriod.revision_number > period.revision_number).limit(1)) if period else None
    if (period is None or period.status == SchedulePeriodStatus.ARCHIVED or newer
            or shift.shift_date <= day or shift.employee_id != request.from_employee_id):
        raise SchedulingConflict('Transfer is stale: only an effective future assignment can be transferred.')
    from app.models import ScheduleCoverageCommitment
    from app.services.v2_scheduling_exception_service import shift_lineage
    ids = [s.id for s in shift_lineage(db, shift)]
    if db.scalar(select(ScheduleAttendanceEvent.id).where(
            ScheduleAttendanceEvent.schedule_shift_id.in_(ids)).limit(1)) or db.scalar(
            select(ScheduleCoverageCommitment.id).where(
                ScheduleCoverageCommitment.schedule_shift_id.in_(ids),
                ScheduleCoverageCommitment.voided_at.is_(None)).limit(1)):
        raise SchedulingConflict('This shift has exception evidence; use the coverage workflow, not a transfer.')


def _complete_transfer(db: Session, *, principal: Principal, request: ShiftTransferRequest, shift: ScheduleShift, today: date | None = None) -> None:
    _validate_transfer_boundary(db, request, shift, today=today)
    # Revalidate under the request and shift row locks immediately before mutation.
    result = evaluate_assignment(db, employee_id=request.to_employee_id, store_id=shift.store_id,
        shift_date=shift.shift_date, start_time=shift.start_time, end_time=shift.end_time,
        unpaid_break_minutes=shift.unpaid_break_minutes, exclude_shift_id=shift.id)
    if not result.eligible:
        raise SchedulingValidationError('Recipient is no longer eligible: ' + '; '.join(r.message for r in result.reasons))
    recipient_check = db.get(Employee, request.to_employee_id)
    period = db.get(SchedulePeriod, shift.schedule_period_id)
    from app.services.v2_scheduling_service import _shift_values
    before = _shift_values(shift)
    from app.services.access_control_service import principal_has_permission
    owner_approval = bool(principal.active and principal.role == Role.ADMIN and
        principal_has_permission(db, principal=principal,
            permission_key='scheduling.approve_transfer_hours', fallback_allowed=True))
    if (period and period.status == SchedulePeriodStatus.PUBLISHED and shift.is_lead_of_day
            and (recipient_check is None or not recipient_check.scheduling_lead_capable)):
        if not owner_approval:
            raise SchedulingValidationError(
                'Change Lead of the Day before transferring this published Lead shift to a non-Lead employee.')
        shift.is_lead_of_day = False
        shift.lead_of_day_manually_assigned = False
        _audit(db, principal, 'LEAD_AVAILABILITY_OWNER_APPROVED', 'schedule_shift', shift.id,
            {'request_id': request.id, 'before': before, 'reason': 'Owner final transfer approval'})
    clear_base_pattern_annotation(shift)
    shift.employee_id = request.to_employee_id; shift.updated_by_principal_id = principal.id; shift.updated_at = _now()
    from app.services.scheduling_shift_lead_service import apply_designation
    apply_designation(db, principal=principal, shift=shift, before=before, allowed_store_ids=(shift.store_id,))
    request.status = ShiftTransferStatus.COMPLETED; request.completed_at = _now(); request.updated_at = _now()
    giver = db.get(Employee, request.from_employee_id); recipient = db.get(Employee, request.to_employee_id)
    _notify(db, giver.principal_id if giver else None, 'SHIFT_TRANSFER_COMPLETED', f'Shift transfer to {recipient.full_name if recipient else "recipient"} completed.', request.id)
    for manager in db.execute(select(PrincipalModel).where(PrincipalModel.active.is_(True),
            PrincipalModel.role.in_((PrincipalRole.ADMIN, PrincipalRole.MANAGER)))).scalars():
        _notify(db, manager.id, 'SHIFT_TRANSFER_COMPLETED',
                f'{giver.full_name if giver else "Employee"} transferred a shift to {recipient.full_name if recipient else "recipient"}.', request.id)
    _audit(db, principal, 'SHIFT_TRANSFER_COMPLETED', 'shift_transfer_request', request.id,
           {'shift_id': shift.id, 'original_employee_id': request.from_employee_id, 'new_employee_id': request.to_employee_id})
    if period and period.status == SchedulePeriodStatus.DRAFT:
        from app.services.v2_scheduling_assignments_service import reconcile_lead_designations
        missing = reconcile_lead_designations(db, schedule_period_id=period.id)
        if any(row['date'] == shift.shift_date.isoformat() for row in missing) and not owner_approval:
            raise SchedulingValidationError('Transfer would leave this operating day without an eligible Lead of the Day.')
    from app.services.v2_scheduling_coverage_service import rebuild_schedule_warnings
    rebuild_schedule_warnings(db, schedule_period_id=shift.schedule_period_id)


@atomic_schedule_change
def respond_to_transfer(db: Session, *, principal: Principal, request_id: int, accept: bool, today: date | None = None) -> ShiftTransferRequest:
    existing_request=db.get(ShiftTransferRequest,request_id)
    if existing_request and (existing_request.counterpart_shift_id or existing_request.assignment_snapshot):
        from app.services.scheduling_shift_request_service import respond_request
        return respond_request(db,principal=principal,request_id=request_id,accept=accept,today=today)
    recipient = _employee_for_principal(db, principal)
    # Serialize all acceptance/hour calculations for this recipient.
    db.execute(select(Employee).where(Employee.id == recipient.id).with_for_update().execution_options(populate_existing=True)).scalar_one()
    request = db.execute(select(ShiftTransferRequest).where(ShiftTransferRequest.id == request_id).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    if request is None or request.to_employee_id != recipient.id or request.status != ShiftTransferStatus.PENDING_RECIPIENT:
        raise SchedulingConflict('Transfer request is unavailable or already resolved.')
    shift = db.execute(select(ScheduleShift).where(ScheduleShift.id == request.shift_id).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    if (principal.role == Role.STORE and shift is not None
            and db.get(SchedulePeriod, shift.schedule_period_id).status != SchedulePeriodStatus.PUBLISHED):
        raise PermissionError('Employees may respond only to published assignments.')
    if accept:
        _validate_transfer_boundary(db, request, shift, today=today)
    if shift is None or shift.employee_id != request.from_employee_id:
        raise SchedulingConflict('The shift assignment changed before this request was accepted.')
    request.recipient_responded_at = _now(); request.updated_at = _now()
    giver = db.get(Employee, request.from_employee_id)
    if not accept:
        request.status = ShiftTransferStatus.DECLINED
        _notify(db, giver.principal_id if giver else None, 'SHIFT_TRANSFER_DECLINED', f'{recipient.full_name} declined the transfer.', request.id)
        _audit(db, principal, 'SHIFT_TRANSFER_DECLINED', 'shift_transfer_request', request.id, {'shift_id': shift.id})
        return request
    result = evaluate_assignment(db, employee_id=recipient.id, store_id=shift.store_id,
        shift_date=shift.shift_date, start_time=shift.start_time, end_time=shift.end_time,
        unpaid_break_minutes=shift.unpaid_break_minutes, exclude_shift_id=shift.id)
    if not result.eligible:
        raise SchedulingValidationError('Cannot accept this shift: ' + '; '.join(r.message for r in result.reasons))
    request.existing_scheduled_hours = result.scheduled_hours
    request.shift_hours = result.resulting_hours - result.scheduled_hours
    request.resulting_scheduled_hours = result.resulting_hours
    request.approval_threshold_hours = result.approval_threshold_hours
    request.amount_over_threshold = max(Decimal('0'), result.resulting_hours - result.approval_threshold_hours)
    if result.requires_hour_approval:
        request.status = ShiftTransferStatus.PENDING_MANAGER
        managers = db.execute(select(PrincipalModel).where(PrincipalModel.active.is_(True),
            PrincipalModel.role.in_((PrincipalRole.ADMIN, PrincipalRole.MANAGER)))).scalars()
        for manager in managers:
            _notify(db, manager.id, 'SHIFT_TRANSFER_APPROVAL_REQUIRED',
                    f'Transfer would schedule {recipient.full_name} for {result.resulting_hours} hours.', request.id)
        _notify(db, giver.principal_id if giver else None, 'SHIFT_TRANSFER_PENDING_MANAGER', 'Transfer requires manager approval for scheduled hours.', request.id)
        _audit(db, principal, 'SHIFT_TRANSFER_PENDING_MANAGER', 'shift_transfer_request', request.id,
               {'existing_hours': str(result.scheduled_hours), 'shift_hours': str(request.shift_hours),
                'resulting_hours': str(result.resulting_hours), 'threshold': str(result.approval_threshold_hours),
                'amount_over': str(request.amount_over_threshold)})
    else:
        _complete_transfer(db, principal=principal, request=request, shift=shift, today=today)
    return request


@atomic_schedule_change
def review_transfer(db: Session, *, principal: Principal, request_id: int, approve: bool, note: str = '', today: date | None = None) -> ShiftTransferRequest:
    existing_request=db.get(ShiftTransferRequest,request_id)
    if existing_request and (existing_request.counterpart_shift_id or existing_request.assignment_snapshot):
        from app.services.scheduling_shift_request_service import review_request
        return review_request(db,principal=principal,request_id=request_id,approve=approve,note=note,today=today)
    request = db.execute(select(ShiftTransferRequest).where(ShiftTransferRequest.id == request_id).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    if request is None or request.status != ShiftTransferStatus.PENDING_MANAGER:
        raise SchedulingConflict('Transfer is not awaiting manager approval.')
    db.execute(select(Employee).where(Employee.id == request.to_employee_id).with_for_update().execution_options(populate_existing=True)).scalar_one()
    shift = db.execute(select(ScheduleShift).where(ScheduleShift.id == request.shift_id).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    if approve:
        _validate_transfer_boundary(db, request, shift, today=today)
    if shift is None or shift.employee_id != request.from_employee_id:
        raise SchedulingConflict('The shift assignment changed before manager review.')
    from app.services.scheduling_shift_request_service import access
    access(db, principal, management=True, shifts=[shift])
    request.manager_principal_id = principal.id; request.manager_responded_at = _now()
    request.manager_note = note.strip() or None; request.updated_at = _now()
    giver = db.get(Employee, request.from_employee_id)
    if not approve:
        request.status = ShiftTransferStatus.REJECTED
        _notify(db, giver.principal_id if giver else None, 'SHIFT_TRANSFER_REJECTED', 'Manager rejected the transfer.', request.id)
        _audit(db, principal, 'SHIFT_TRANSFER_REJECTED', 'shift_transfer_request', request.id, {'note': request.manager_note})
        return request
    request.status = ShiftTransferStatus.APPROVED
    _audit(db, principal, 'SHIFT_TRANSFER_APPROVED', 'shift_transfer_request', request.id,
           {'existing_hours': str(request.existing_scheduled_hours), 'shift_hours': str(request.shift_hours),
            'resulting_hours': str(request.resulting_scheduled_hours), 'threshold': str(request.approval_threshold_hours),
            'amount_over': str(request.amount_over_threshold), 'note': request.manager_note})
    _complete_transfer(db, principal=principal, request=request, shift=shift, today=today)
    return request
