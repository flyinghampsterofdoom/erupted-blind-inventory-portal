from __future__ import annotations
from app.services.scheduling_performance import measured

from app.services.read_scope import read_operation

import logging
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Literal
from zoneinfo import ZoneInfo
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth import Principal, Role, get_current_principal, require_capability
from app.db import get_db
from app.dependencies import get_client_ip
from app.models import (
    Principal as PrincipalModel, EmployeeLogEntry,
    AttendanceEventType, CoverageRequirement, Employee, ScheduleAttendanceEvent, SchedulePeriod,
    SchedulePeriodStatus, ScheduleShift, ScheduleWarning,
    ScheduleShiftType,
    ShiftTransferRequest,
    EmployeeSchedulingProfile, EmployeeSchedulingStorePreference, EmployeeSchedulingWindow,
    SchedulingNotification, SchedulingOrganizationPolicy, SchedulingWindowKind,
    ShiftTransferStatus, SpecialStoreParticipation, SpecialStorePolicy, SpecialStoreRotationState,
    Store, StorePreferenceLevel, StoreShift, TimeOffRequest, TimeOffRequestStatus,
)
from app.routers.v2 import V2Page, _visible_navigation
from app.security.csrf import verify_csrf
from app.services.employee_profile_service import can_manage_employee_accounts, ROLE_LABELS
from app.services.access_control_service import principal_has_permission
from app.services.v2_scheduling_board_service import normalize_week_start, serialize_week_board
from app.services.v2_scheduling_service import (
    FEATURE_KEY,
    ShiftInput,
    SchedulingConflict,
    SchedulingValidationError,
    clone_published_revision,
    create_draft_period,
    create_shift,
    delete_shift,
    publish_schedule,
    update_shift,
)

from app.services.v2_scheduling_attendance_service import (
    record_attendance_event, void_attendance_event,
)
from app.services.v2_scheduling_attendance_points_service import (
    assign_attendance_points, assign_configured_attendance_points,
    attendance_incidents_for_employee, attendance_point_summary,
    create_attendance_point_reason, list_attendance_point_reasons,
    reverse_attendance_points, update_attendance_point_reason,
)
from app.services.v2_scheduling_request_pattern_service import (
    projected_weekend_request_impact, weekend_request_pattern,
)
from app.services.v2_scheduling_operational_burden_service import (
    operational_burden_for_request,
)
from app.services.v2_scheduling_time_off_service import (
    time_off_decision_history, time_off_review_context,
)
from app.services.v2_scheduling_policy_service import (
    automation_draft_dashboard, configure_special_store, create_transfer_request,
    manual_generate_draft_schedule, regenerate_period, respond_to_transfer,
    review_transfer, run_schedule_automation, set_manual_lock, set_publication_hold,
    set_special_store_employee_participation, update_organization_policy, weekend_fairness,
    longview_rotation_fairness, organization_policy,
)
from app.services.scheduling_shift_request_service import (
    create_request as create_transfer_request, respond_request as respond_to_transfer,
    review_request as review_transfer, cancel_request, swap_options,
)

from app.services.v2_scheduling_rules_service import (
    bulk_upsert_coverage_requirements, deactivate_coverage_requirement,
    deactivate_coverage_requirement_group, review_time_off_request,
    set_full_day_weekday_lockouts, set_store_preference, upsert_employee_profile,
)
from app.services.v2_scheduling_readiness_service import scheduling_readiness
from app.services.v2_scheduling_roster_service import (
    is_scheduling_candidate,
    set_scheduling_capabilities,
    set_scheduling_participation,
    set_last_effective_date,
    sync_square_scheduling_roster,
)
from app.services.v2_scheduling_pattern_service import (
    ALTERNATING_WEEK_A_ANCHOR, alternating_week_for_date, mask_label,
    mask_to_weekdays, weekdays_to_mask,
)
from app.services.v2_scheduling_assignments_service import (
    get_store_defaults, lead_fairness, override_double_coverage_employee, set_lead_of_day,
    update_store_defaults,
)
from app.services.v2_store_shift_service import (
    StoreShiftInput,
    bulk_upsert_store_shifts,
    copy_store_shift,
    create_store_shift,
    list_store_shifts,
    place_store_shift,
    reorder_store_shifts,
    update_store_shift,
    weekdays_from_mask,
)
from app.v2.feature_exposure import require_v2_feature
from app.v2.results import ActionResult, ResultKind, SaveOutcome
from app.v2.store_scope import (
    ScopeMode,
    list_authorized_stores as base_authorized_stores,
    resolve_request_store_scope as base_request_store_scope,
)


logger = logging.getLogger(__name__)
PORTAL_TIMEZONE = ZoneInfo('America/Los_Angeles')


def scheduling_write_lock(request: Request, db: Session = Depends(get_db)):
    if (request.method in ('GET', 'HEAD')
            and request.url.path in ('/v2/scheduling/week', '/v2/scheduling/api/board')
            and db.get_bind().dialect.name == 'postgresql'):
        # Acquire a coherent MVCC snapshot before permission/scope/board reads.
        # This connection is reset on pool return; mutations keep their existing
        # isolation and scheduling lock. PostgreSQL also enforces the GET boundary.
        db.connection(execution_options={
            'isolation_level': 'REPEATABLE READ', 'postgresql_readonly': True})
    if (request.method not in ('GET', 'HEAD', 'OPTIONS')
            and request.url.path != '/v2/scheduling/api/manual-edit-session'
            and request.scope.get('endpoint') not in (employee_training_action, edit_board_assignment_api)):
        from app.services.v2_scheduling_service import lock_scheduling
        lock_scheduling(db)


from app.services.scheduling_owner_review import (
    OwnerReviewRequired, REVIEWED_WARNING_TYPES, owner_schedule_review, warning_snapshot,
)
from app.services.v2_scheduling_lifecycle_service import (
    EligibilityAssignmentConflict, change_eligibility, scheduling_status,
)

router = APIRouter(prefix='/v2/scheduling', tags=['v2-scheduling'],
                   dependencies=[Depends(scheduling_write_lock)])
feature_access = require_v2_feature(FEATURE_KEY)
create_draft_access = require_capability('scheduling.create_draft', Role.ADMIN, Role.MANAGER, Role.LEAD)
edit_shift_access = require_capability('scheduling.edit_draft_shifts', Role.ADMIN, Role.MANAGER, Role.LEAD)
delete_shift_access = require_capability('scheduling.delete_draft_shifts', Role.ADMIN, Role.MANAGER, Role.LEAD)
modify_published_access = require_capability('scheduling.modify_published', Role.ADMIN, Role.MANAGER, Role.LEAD)
approve_access = require_capability('scheduling.approve', Role.ADMIN, Role.MANAGER, Role.LEAD)
review_access = require_capability('scheduling.view_all', Role.ADMIN, Role.MANAGER, Role.LEAD)
publish_access = require_capability('scheduling.publish', Role.ADMIN, Role.MANAGER, Role.LEAD)
view_store_shift_access = require_capability('scheduling.store_shifts.view', Role.ADMIN, Role.MANAGER, Role.LEAD)
manage_store_shift_access = require_capability('scheduling.store_shifts.manage', Role.ADMIN, Role.MANAGER)
place_store_shift_access = require_capability('scheduling.store_shifts.place', Role.ADMIN, Role.MANAGER, Role.LEAD)
generate_access = require_capability('scheduling.generate', Role.ADMIN, Role.MANAGER)
automation_access = require_capability('scheduling.manage_automation', Role.ADMIN)
transfer_access = require_capability('scheduling.transfer_own', Role.STORE, Role.LEAD, Role.MANAGER, Role.ADMIN)
def transfer_approval_access(request: Request,
    principal: Principal = Depends(get_current_principal), db: Session = Depends(get_db)) -> Principal:
    from app.services.scheduling_shift_request_service import targets
    from app.services.scheduling_shift_lead_service import has_shift_lead_permission
    row = db.get(ShiftTransferRequest, request.path_params['request_id']) if 'request_id' in request.path_params else None
    shifts = list(db.scalars(select(ScheduleShift).where(ScheduleShift.id.in_(targets(row))))) if row else []
    allowed = principal_has_permission(db, principal=principal,
        permission_key='scheduling.approve_transfer_hours',
        fallback_allowed=principal.role in (Role.ADMIN, Role.MANAGER, Role.LEAD))
    temporary = bool(shifts) and all(has_shift_lead_permission(db, principal=principal,
        permission_key='scheduling.approve_transfer_hours', shift=shift) for shift in shifts)
    if not (allowed or temporary):
        raise HTTPException(status_code=403)
    return principal

own_schedule_access = require_capability('scheduling.view_own', Role.STORE, Role.LEAD, Role.MANAGER, Role.ADMIN)
preferences_access = require_capability('scheduling.manage_preferences', Role.ADMIN, Role.MANAGER)
special_rotation_access = require_capability('scheduling.manage_special_rotation', Role.ADMIN, Role.MANAGER)
lead_duty_access = require_capability('scheduling.lead_duty.resolve', Role.ADMIN, Role.MANAGER)
def attendance_access(request: Request,
    principal: Principal = Depends(get_current_principal), db: Session = Depends(get_db)) -> Principal:
    # Keep an explicit route capability dependency, resolved against the actual
    # shift/coverage/event instead of granting temporary Leads a global flag.
    from app.models import ScheduleCoverageCommitment
    from app.services.v2_scheduling_exception_service import _authorize
    params = request.path_params
    shift_id = params.get('shift_id')
    for key, model in (('commitment_id', ScheduleCoverageCommitment), ('event_id', ScheduleAttendanceEvent)):
        if key in params:
            row = db.get(model, params[key])
            shift_id = row.schedule_shift_id if row else None
    shift = db.get(ScheduleShift, shift_id) if shift_id is not None else None
    try:
        _authorize(db, principal, shift,
            acquire_mutation_lock=request.method not in ('GET', 'HEAD'))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return principal

attendance_points_access = require_capability(
    'scheduling.attendance.points.manage', Role.ADMIN, Role.MANAGER)
attendance_points_config_access = require_capability(
    'scheduling.attendance.points.configure', Role.ADMIN)
coverage_access = require_capability(
    'scheduling.manage_coverage', Role.ADMIN, Role.MANAGER)
time_off_view_access = require_capability(
    'scheduling.time_off.view', Role.ADMIN, Role.MANAGER)
time_off_review_access = require_capability(
    'scheduling.time_off.review', Role.ADMIN, Role.MANAGER)

WEEKDAY_NAMES = ('Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday')
WEEKDAY_OPTIONS = ((1, 'Monday'), (2, 'Tuesday'), (3, 'Wednesday'), (4, 'Thursday'),
                   (5, 'Friday'), (6, 'Saturday'), (0, 'Sunday'))


def list_authorized_stores(db, principal):
    from app.services.scheduling_shift_lead_service import active_lead_store_ids
    from app.v2.store_scope import ScopedStore
    normal = base_authorized_stores(db, principal)
    extra = active_lead_store_ids(db, principal) if principal.role == Role.STORE else set()
    known = {s.id for s in normal}
    return normal + [ScopedStore(s.id, s.name) for s in db.scalars(select(Store).where(Store.id.in_(extra - known)))]


def resolve_request_store_scope(request, db, principal, **kwargs):
    from app.services.scheduling_shift_lead_service import active_lead_store_ids
    extra = active_lead_store_ids(db, principal) if principal.role == Role.STORE else set()
    if not extra or kwargs.get('employee_workflow'):
        return base_request_store_scope(request, db, principal, **kwargs)
    if request.query_params.get('scope') not in (None, '', 'all'):
        raise HTTPException(status_code=422, detail='Invalid scope')
    if request.query_params.getlist('store_id') and request.query_params.get('scope') == 'all':
        raise HTTPException(status_code=422, detail='Choose stores or all stores')
    from app.v2.store_scope import ResolvedStoreScope
    stores = tuple(list_authorized_stores(db, principal))
    requested = request.query_params.getlist('store_id')
    try:
        selected = {int(s) for s in requested} if requested else {s.id for s in stores}
    except ValueError:
        raise HTTPException(status_code=422, detail='Invalid store_id')
    if selected - {s.id for s in stores}:
        raise HTTPException(status_code=403)
    stores = tuple(s for s in stores if s.id in selected)
    if kwargs.get('for_write') and len(stores) != 1:
        raise HTTPException(status_code=409, detail='Select one store')
    return ResolvedStoreScope(stores, ScopeMode.SINGLE if len(stores) == 1 else ScopeMode.MULTIPLE,
                              False, len(stores) == 1)


def board_access(
    request: Request,
    principal: Principal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> Principal:
    flags = getattr(request.state, 'permission_flags', {}) or {}
    view_all = principal_has_permission(
        db,
        principal=principal,
        permission_key='scheduling.view_all',
        fallback_allowed=principal.role in {Role.ADMIN, Role.MANAGER, Role.LEAD},
    )
    view_store = principal_has_permission(
        db,
        principal=principal,
        permission_key='scheduling.view_store',
        fallback_allowed=principal.role in {Role.ADMIN, Role.MANAGER, Role.LEAD},
    )
    if not view_store:
        from app.services.scheduling_shift_lead_service import active_lead_store_ids
        view_store = bool(active_lead_store_ids(db, principal)) and principal_has_permission(
            db, principal=principal, permission_key='scheduling.view_store', fallback_allowed=True)
    if not (view_all or view_store):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    flags['scheduling.view_all'] = view_all
    flags['scheduling.view_store'] = view_store
    request.state.permission_flags = flags
    return principal


class DraftCreatePayload(BaseModel):
    week_start_date: date
    notes: str = ''


class ShiftPayload(BaseModel):
    owner_confirmation: str = Field(default='', max_length=64)
    lead_designation: str = 'KEEP'
    reassign_lead_shift_id: int | None = Field(default=None, gt=0)
    expected_version: int = Field(gt=0)
    employee_id: int | None = None
    owner_principal_id: int | None = Field(default=None, gt=0)
    store_id: int = Field(gt=0)
    shift_date: date
    start_time: time
    end_time: time
    unpaid_break_minutes: int = 0
    shift_type_id: int | None = None
    is_opener: bool = False
    is_closer: bool = False
    employee_note: str = ''
    operational_override: bool = False
    override_pto: bool = False
    override_hard_unavailability: bool = False
    override_reason: str = ''


class DeleteShiftPayload(BaseModel):
    owner_confirmation: str = Field(default='', max_length=64)
    expected_version: int = Field(gt=0)


class DuplicateShiftPayload(BaseModel):
    owner_confirmation: str = Field(default='', max_length=64)
    expected_version: int = Field(gt=0)


class PublishPayload(BaseModel):
    expected_version: int = Field(gt=0)
    confirm_serious_warnings: bool = False
    override_pto: bool = False
    override_reason: str = ''


class LockPayload(BaseModel):
    locked: bool
    reason: str = ''


class HoldPayload(BaseModel):
    held: bool
    reason: str = ''


class TransferCreatePayload(BaseModel):
    shift_id: int = Field(gt=0)
    to_employee_id: int | None = Field(default=None, gt=0)
    counterpart_shift_id: int | None = Field(default=None, gt=0)
    operation_key: str | None = Field(default=None, min_length=1, max_length=100)


class TransferResponsePayload(BaseModel):
    accept: bool


class TransferReviewPayload(BaseModel):
    approve: bool
    note: str = Field(default='', max_length=2000)
    operational_override: bool = False
    override_pto: bool = False


class AttendanceEventPayload(BaseModel):
    lead_designation: str = 'KEEP'
    event_type: AttendanceEventType | None = None
    event_at: datetime | None = None
    commitment_employee_id: int | None = Field(default=None, gt=0)
    commitment_owner_principal_id: int | None = Field(default=None, gt=0)
    actual_employee_id: int | None = Field(default=None, gt=0)
    actual_event_at: datetime | None = None
    replacement_employee_id: int | None = Field(default=None, gt=0)
    note: str = Field(default='', max_length=2000)
    coverage_start_time: time | None = None
    coverage_end_time: time | None = None
    coverage_break_minutes: int | None = Field(default=None, ge=0)
    replace_existing: bool = True
    cancel_coverage: bool = False
    operational_override: bool = False
    override_pto: bool = False
    override_store_restriction: bool = False
    override_reason: str = Field(default='', max_length=500)


class AttendanceCorrectionPayload(BaseModel):
    reason: str = Field(min_length=1, max_length=2000)


class OptionalCorrectionPayload(BaseModel):
    reason: str = Field(default='', max_length=2000)


class EmployeePolicyPayload(BaseModel):
    home_store_id: int | None = None
    target_shifts_per_week: int | None = Field(default=3, ge=0, le=7)
    week_a_workdays: list[int] = Field(default_factory=list)
    week_b_workdays: list[int] = Field(default_factory=list)
    target_weekly_hours: Decimal = Decimal('0')
    minimum_weekly_hours: Decimal | None = None
    maximum_weekly_hours: Decimal | None = None
    approval_weekly_hours: Decimal | None = None
    max_consecutive_work_days: int | None = None
    minimum_days_off_after_max_block: int = 1
    special_store_participation: SpecialStoreParticipation = SpecialStoreParticipation.NONE
    scheduler_note: str = ''
    active: bool = True


class StorePreferencePayload(BaseModel):
    store_id: int = Field(gt=0)
    preference_rank: int | None = None
    preference_level: StorePreferenceLevel = StorePreferenceLevel.ACCEPTABLE
    active: bool = True


class WeekdayLockoutPayload(BaseModel):
    weekdays: list[int] = Field(default_factory=list)


class AutomationPolicyPayload(BaseModel):
    weekly_approval_hours: Decimal = Decimal('40')
    schedule_length_weeks: int = Field(gt=0, le=52)
    replenish_at_weeks: int = Field(default=8, ge=0)
    generate_days_before_end: int = Field(ge=0)
    publish_days_before_end: int = Field(ge=0)
    publication_local_time: time
    timezone_name: str = 'America/Los_Angeles'
    active: bool = True


class SpecialStorePayload(BaseModel):
    store_id: int = Field(gt=0)
    primary_employee_ids: list[int] = Field(default_factory=list)
    rotation_employee_ids: list[int] = Field(default_factory=list)
    active: bool = True


class StoreShiftPayload(BaseModel):
    label: str
    store_id: int = Field(gt=0)
    start_time: time
    end_time: time
    active_weekdays: list[int]
    active: bool = True
    display_order: int = Field(default=0, ge=0)
    manager_note: str = ''


class StoreShiftCopyPayload(BaseModel):
    destination_store_id: int = Field(gt=0)
    label: str | None = None


class StoreShiftReorderPayload(BaseModel):
    ordered_ids: list[int]


class StoreShiftPlacementPayload(BaseModel):
    owner_confirmation: str = Field(default='', max_length=64)
    lead_designation: str = 'KEEP'
    expected_version: int = Field(gt=0)
    shift_date: date
    employee_id: int | None = None
    destination_store_id: int = Field(gt=0)


def _requested_week(request: Request, *, today: date | None = None) -> date:
    raw = request.query_params.get('start', '').strip()
    if raw:
        try:
            selected = date.fromisoformat(raw)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail='Enter start as YYYY-MM-DD.') from exc
    else:
        selected = today or datetime.now(tz=PORTAL_TIMEZONE).date()
    return normalize_week_start(selected)


def _requested_period_id(request: Request) -> int | None:
    raw = request.query_params.get('period_id', '').strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail='Enter period_id as an integer.') from exc
    if value <= 0:
        raise HTTPException(status_code=422, detail='Enter a positive period_id.')
    return value


def _authorize_explicit_period(
    db: Session, *, principal: Principal, schedule_period_id: int | None,
) -> SchedulePeriod | None:
    if schedule_period_id is None:
        return None
    period = db.get(SchedulePeriod, schedule_period_id)
    if period is None:
        raise HTTPException(status_code=404, detail='Schedule period not found.')
    if period.status == SchedulePeriodStatus.DRAFT and not any(principal_has_permission(
        db, principal=principal, permission_key=key,
        fallback_allowed=principal.role in (Role.ADMIN, Role.MANAGER, Role.LEAD))
        for key in ('scheduling.view_all', 'scheduling.view_store')):
        raise HTTPException(status_code=403)
    return period


def _scope_context(scope, authorized_stores) -> dict:
    if scope.mode == ScopeMode.ALL:
        label = 'All Stores'
    elif len(scope.store_names) == 1:
        label = scope.store_names[0]
    else:
        label = f'{len(scope.store_names)} stores'
    return {
        'stores': [{'id': row.id, 'name': row.name} for row in authorized_stores],
        'selected_store_ids': list(scope.store_ids),
        'all_stores_selected': scope.mode == ScopeMode.ALL,
        'store_scope_label': label,
        'scope_locked': scope.locked,
        'scope_caption': 'Stores',
    }


def _board(
    request: Request,
    db: Session,
    principal: Principal,
    *,
    week_start: date | None = None,
    fresh_warning_revision: tuple[int, int] | None = None,
    mutation_shift_ids: tuple[int, ...] | None = None,
    response_period_id: int | None = None,
) -> dict:
    from app.services.v2_scheduling_lead_duty_service import business_today
    schedule_period_id = response_period_id or _requested_period_id(request)
    explicit_period = _authorize_explicit_period(
        db, principal=principal, schedule_period_id=schedule_period_id)
    scope = resolve_request_store_scope(request, db, principal)
    authorized = list_authorized_stores(db, principal)
    return serialize_week_board(
        db,
        week_start=(explicit_period.week_start_date if explicit_period else week_start or _requested_week(request, today=business_today(db))),
        selected_store_ids=scope.store_ids,
        all_authorized_store_ids=tuple(row.id for row in authorized),
        permission_flags=getattr(request.state, 'permission_flags', {}) or {},
        principal=principal,
        schedule_period_id=schedule_period_id,
        historical_admin=principal.active and principal.role == Role.ADMIN,
        removal_admin=principal.active and principal.role in (Role.ADMIN, Role.MANAGER, Role.LEAD),
        historical_edit=request.query_params.get("history") == "edit",
        fresh_warning_revision=fresh_warning_revision,
        mutation_shift_ids=mutation_shift_ids,
        include_former=request.query_params.get("include_former") == "true",
    )


def _shift_values(payload: ShiftPayload, *, source_shift_id: int | None = None) -> ShiftInput:
    return ShiftInput(
        employee_id=payload.employee_id,
        owner_principal_id=payload.owner_principal_id,
        store_id=payload.store_id,
        shift_date=payload.shift_date,
        start_time=payload.start_time,
        end_time=payload.end_time,
        unpaid_break_minutes=payload.unpaid_break_minutes,
        shift_type_id=payload.shift_type_id,
        is_opener=payload.is_opener,
        is_closer=payload.is_closer,
        employee_note=payload.employee_note,
        source_shift_id=source_shift_id,
    )


def _store_shift_values(payload: StoreShiftPayload) -> StoreShiftInput:
    return StoreShiftInput(
        label=payload.label,
        store_id=payload.store_id,
        start_time=payload.start_time,
        end_time=payload.end_time,
        active_weekdays=tuple(payload.active_weekdays),
        active=payload.active,
        display_order=payload.display_order,
        manager_note=payload.manager_note,
    )


def _store_shift_list(db: Session, request: Request, principal: Principal, *, include_inactive: bool) -> list[dict]:
    scope = resolve_request_store_scope(request, db, principal)
    flags = getattr(request.state, 'permission_flags', {}) or {}
    return list_store_shifts(
        db,
        allowed_store_ids=scope.store_ids,
        include_inactive=include_inactive and bool(flags.get('scheduling.store_shifts.manage')),
        include_manager_note=bool(flags.get('scheduling.store_shifts.manage')),
    )


def _store_shift_success(
    *,
    message: str,
    store_shifts: list[dict],
    store_shift_id: int | None = None,
    save_outcome: SaveOutcome = SaveOutcome.LOCAL_SAVED,
) -> dict:
    result = ActionResult(
        kind=ResultKind.SUCCESS,
        message=message,
        save_outcome=save_outcome,
        data={'store_shift_id': store_shift_id, 'store_shifts': store_shifts},
    ).as_json()
    result.update(result.pop('data'))
    return result


def _allow_hard_override(request: Request, payload: ShiftPayload) -> bool:
    if not payload.override_hard_unavailability:
        return False
    flags = getattr(request.state, 'permission_flags', {}) or {}
    if not flags.get('scheduling.override_hard_unavailability', False):
        raise PermissionError('Overriding hard unavailability requires explicit permission.')
    return True


def _error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, OwnerReviewRequired):
        return JSONResponse({'kind': 'validation_error', 'message': str(exc),
            'save_outcome': 'nothing_saved', 'owner_review': {'groups': exc.groups, 'token': exc.token}},
            status_code=422)
    if isinstance(exc, SchedulingConflict):
        result = ActionResult(
            kind=ResultKind.CONFLICT,
            message='This schedule changed elsewhere. Refresh the board before trying again.',
            save_outcome=SaveOutcome.NOTHING_SAVED,
            safe_retry=True,
            data={'refresh_required': True},
        )
        return JSONResponse(result.as_json(), status_code=409)
    if isinstance(exc, SchedulingValidationError):
        result = ActionResult(
            kind=ResultKind.VALIDATION_ERROR,
            message=str(exc),
            save_outcome=SaveOutcome.NOTHING_SAVED,
            field_errors=exc.field_errors,
        )
        data = result.as_json()
        data['operational_exception_codes'] = list(exc.operational_exception_codes)
        return JSONResponse(data, status_code=422)
    if isinstance(exc, PermissionError):
        result = ActionResult(
            kind=ResultKind.AUTHORIZATION_FAILURE,
            message=str(exc),
            save_outcome=SaveOutcome.NOTHING_SAVED,
        )
        return JSONResponse(result.as_json(), status_code=403)
    logger.error(
        'Unexpected Scheduling action failure',
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    result = ActionResult(
        kind=ResultKind.SERVER_FAILURE,
        message='The schedule could not be updated. Refresh and try again.',
        save_outcome=SaveOutcome.NOTHING_SAVED,
        safe_retry=True,
    )
    return JSONResponse(result.as_json(), status_code=500)


def _success_response(
    db: Session,
    request: Request,
    principal: Principal,
    *,
    message: str,
    week_start: date,
    shift_id: int | None = None,
    deleted_shift_id: int | None = None,
    response_period_id: int | None = None,
    fresh_warning_revision: tuple[int, int] | None = None,
) -> dict:
    # Materialize this mutation's audit/derived writes before entering the
    # frozen serialization read scope. Commit still occurs in the route.
    db.flush()
    board = _board(request, db, principal, week_start=week_start,
                   fresh_warning_revision=fresh_warning_revision, response_period_id=response_period_id)
    canonical_shift = next((row for row in board['shifts'] if row['id'] == shift_id), None)
    return {
        'kind': 'success',
        'message': message,
        'save_outcome': 'local_saved',
        'period_version': board['period']['version'] if board['period'] else None,
        'shift': canonical_shift,
        'deleted_shift_id': deleted_shift_id,
        'summary': board['summary'],
        'labor': board['labor'],
        'warnings': board['warnings'],
        'board': board,
    }


def _simple_page_context(request: Request, principal: Principal, *, page: V2Page, **values) -> dict:
    return {
        'request': request, 'principal': principal, 'page': page, 'navigation': _visible_navigation(request),
        'stores': [], 'selected_store_ids': [], 'all_stores_selected': True,
        'store_scope_label': 'All Stores', 'scope_locked': True,
        'message': request.query_params.get('message', ''), 'error': request.query_params.get('error', ''),
        **values,
    }


def _form_back(path: str, *, message: str = '', error: str = '') -> RedirectResponse:
    query = ('?message=' + quote(message)) if message else (('?error=' + quote(error)) if error else '')
    return RedirectResponse(path + (query.replace('?', '&', 1) if '?' in path else query), status_code=303)


def _profile_owner_review(request, db, principal, fields, confirmation):
    return owner_schedule_review(db, principal, action=request.url.path,
                                 fields=fields, confirmation=confirmation)


def _profile_warning_response(request, principal, back, fields, warning):
    return request.app.state.templates.TemplateResponse('v2/scheduling/owner_warning_review.html',
        _simple_page_context(request, principal,
            page=V2Page('hr/employees', 'Review scheduling warnings', 'Review an employee scheduling change.'),
            action_url=request.url.path, back=back, fields=fields,
            groups=warning.groups, confirmation=warning.token), status_code=422)


def _weekday_summary(weekdays: tuple[int, ...]) -> str:
    weekday_set = set(weekdays)
    if weekday_set == set(range(7)):
        return 'Mon–Sun'
    if weekday_set == {1, 2, 3, 4, 5}:
        return 'Mon–Fri'
    if weekday_set == {0, 6}:
        return 'Sat–Sun'
    abbreviations = tuple(name[:3] for name in WEEKDAY_NAMES)
    return ', '.join(abbreviations[day] for day in weekdays)


def _group_coverage_requirements(
    rows: list[CoverageRequirement], stores_by_id: dict[int, Store],
) -> list[dict]:
    """Group identical rules without implying store/day combinations that do not exist."""
    by_configuration: dict[tuple, dict[int, list[CoverageRequirement]]] = {}
    for row in rows:
        key = (
            row.start_time, row.end_time, row.minimum_employee_count,
            row.required_shift_type_id, row.requires_opener, row.requires_closer,
        )
        by_configuration.setdefault(key, {}).setdefault(row.store_id, []).append(row)
    groups: list[dict] = []
    for configuration, stores in by_configuration.items():
        by_weekday_set: dict[tuple[int, ...], list[tuple[int, list[CoverageRequirement]]]] = {}
        for store_id, store_rows in stores.items():
            weekdays = tuple(sorted({row.day_of_week for row in store_rows}))
            by_weekday_set.setdefault(weekdays, []).append((store_id, store_rows))
        for weekdays, store_entries in by_weekday_set.items():
            store_entries.sort(key=lambda entry: (stores_by_id[entry[0]].name, entry[0]))
            group_rows = [row for _, store_rows in store_entries for row in store_rows]
            groups.append({
                'row_ids': [row.id for row in group_rows],
                'representative_id': group_rows[0].id,
                'store_ids': [store_id for store_id, _ in store_entries],
                'store_names': [stores_by_id[store_id].name for store_id, _ in store_entries],
                'weekdays': list(weekdays),
                'weekday_summary': _weekday_summary(weekdays),
                'start_time': configuration[0], 'end_time': configuration[1],
                'minimum_employee_count': configuration[2],
                'required_shift_type_id': configuration[3],
                'requires_opener': configuration[4], 'requires_closer': configuration[5],
            })
    return sorted(groups, key=lambda group: (
        group['store_names'][0], group['weekdays'][0],
        group['start_time'], group['end_time']))


def _coverage_context(
    request: Request,
    db: Session,
    principal: Principal,
    *,
    values: dict | None = None,
    field_errors: dict[str, str] | None = None,
    error: str = '',
) -> dict:
    authorized_ids = {row.id for row in list_authorized_stores(db, principal)}
    stores = list(db.execute(select(Store).where(
        Store.active.is_(True), Store.id.in_(tuple(authorized_ids) or (-1,)),
    ).order_by(Store.name, Store.id)).scalars())
    stores_by_id = {row.id: row for row in stores}
    rules = list(db.execute(select(CoverageRequirement).where(
        CoverageRequirement.active.is_(True),
        CoverageRequirement.store_id.in_(tuple(authorized_ids) or (-1,)),
    ).order_by(CoverageRequirement.store_id, CoverageRequirement.day_of_week,
               CoverageRequirement.start_time, CoverageRequirement.id)).scalars())
    shift_types = list(db.execute(select(ScheduleShiftType).where(
        ScheduleShiftType.active.is_(True),
    ).order_by(ScheduleShiftType.display_order, ScheduleShiftType.name)).scalars())
    groups = _group_coverage_requirements(rules, stores_by_id)
    if values is None:
        values = {
            'store_ids': [], 'weekdays': [], 'start_time': '09:00', 'end_time': '17:00',
            'minimum_employee_count': '1', 'required_shift_type_id': '',
            'requires_opener': False, 'requires_closer': False, 'source_rule_ids': [],
        }
        edit_id = request.query_params.get('edit', '').strip()
        if edit_id.isdigit():
            group = next((item for item in groups if int(edit_id) in item['row_ids']), None)
            if group:
                values = {
                    'store_ids': group['store_ids'], 'weekdays': group['weekdays'],
                    'start_time': group['start_time'].strftime('%H:%M'),
                    'end_time': group['end_time'].strftime('%H:%M'),
                    'minimum_employee_count': str(group['minimum_employee_count']),
                    'required_shift_type_id': str(group['required_shift_type_id'] or ''),
                    'requires_opener': group['requires_opener'],
                    'requires_closer': group['requires_closer'],
                    'source_rule_ids': group['row_ids'],
                }
    return _simple_page_context(
        request, principal, page=V2Page(
            'scheduling/coverage', 'Coverage Requirements',
            'Create the same staffing coverage across multiple stores and days.',
            route_path='/v2/scheduling/coverage', badge='V2 Scheduling',
            active_prefix='/v2/scheduling/coverage'),
        coverage_stores=stores, coverage_groups=groups, coverage_values=values,
        shift_types=shift_types, shift_types_by_id={row.id: row for row in shift_types},
        weekday_names=WEEKDAY_NAMES, weekday_options=WEEKDAY_OPTIONS,
        field_errors=field_errors or {}, error=error,
    )


def _group_store_shift_definitions(
    rows: list[StoreShift], stores_by_id: dict[int, Store],
) -> list[dict]:
    by_configuration: dict[tuple, dict[int, StoreShift]] = {}
    for row in rows:
        key = (row.label, row.start_time, row.end_time)
        by_configuration.setdefault(key, {})[row.store_id] = row
    groups: list[dict] = []
    for configuration, stores in by_configuration.items():
        by_weekday_set: dict[tuple[int, ...], list[StoreShift]] = {}
        for row in stores.values():
            weekdays = weekdays_from_mask(row.active_weekdays)
            by_weekday_set.setdefault(weekdays, []).append(row)
        for weekdays, group_rows in by_weekday_set.items():
            group_rows.sort(key=lambda row: (stores_by_id[row.store_id].name, row.store_id))
            groups.append({
                'row_ids': [row.id for row in group_rows],
                'representative_id': group_rows[0].id,
                'label': configuration[0],
                'store_ids': [row.store_id for row in group_rows],
                'store_names': [stores_by_id[row.store_id].name for row in group_rows],
                'weekdays': list(weekdays),
                'weekday_summary': _weekday_summary(weekdays),
                'start_time': configuration[1],
                'end_time': configuration[2],
            })
    return sorted(groups, key=lambda group: (
        group['store_names'][0], group['start_time'], group['end_time'], group['label']))


def _bulk_store_shift_context(
    request: Request,
    db: Session,
    principal: Principal,
    *,
    values: dict | None = None,
    field_errors: dict[str, str] | None = None,
    error: str = '',
) -> dict:
    authorized_ids = {row.id for row in list_authorized_stores(db, principal)}
    stores = list(db.execute(select(Store).where(
        Store.active.is_(True), Store.id.in_(tuple(authorized_ids) or (-1,)),
    ).order_by(Store.name, Store.id)).scalars())
    stores_by_id = {row.id: row for row in stores}
    rows = list(db.execute(select(StoreShift).where(
        StoreShift.active.is_(True),
        StoreShift.store_id.in_(tuple(authorized_ids) or (-1,)),
    ).order_by(StoreShift.store_id, StoreShift.start_time, StoreShift.end_time,
               StoreShift.label, StoreShift.id)).scalars())
    groups = _group_store_shift_definitions(rows, stores_by_id)
    if values is None:
        defaults = get_store_defaults(db)
        values = {
            'store_ids': [], 'weekdays': [],
            'start_time': (
                defaults.standard_shift_start.strftime('%H:%M')
                if defaults and defaults.standard_shift_start else ''),
            'end_time': (
                defaults.standard_shift_end.strftime('%H:%M')
                if defaults and defaults.standard_shift_end else ''),
            'source_store_shift_ids': [],
        }
        edit_id = request.query_params.get('edit', '').strip()
        if edit_id.isdigit():
            group = next((item for item in groups if int(edit_id) in item['row_ids']), None)
            if group:
                values = {
                    'store_ids': group['store_ids'],
                    'weekdays': group['weekdays'],
                    'start_time': group['start_time'].strftime('%H:%M'),
                    'end_time': group['end_time'].strftime('%H:%M'),
                    'source_store_shift_ids': group['row_ids'],
                }
    return _simple_page_context(
        request, principal, page=V2Page(
            'scheduling/store-shifts', 'Store Shifts',
            'Apply one reusable shift time across multiple stores and days.',
            route_path='/v2/scheduling/store-shifts/manage', badge='V2 Scheduling',
            active_prefix='/v2/scheduling/store-shifts/manage'),
        shift_stores=stores, shift_groups=groups, shift_values=values,
        weekday_options=WEEKDAY_OPTIONS, field_errors=field_errors or {}, error=error,
    )


@router.get('/time-off')
@read_operation
def time_off_queue_page(
    request: Request, _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(time_off_view_access), db: Session = Depends(get_db),
):
    selected_status = str(request.query_params.get('status') or 'PENDING').strip().upper()
    if selected_status not in {'PENDING', 'APPROVED', 'DENIED', 'CANCELLED', 'ALL'}:
        selected_status = 'PENDING'
    employee_query = str(request.query_params.get('employee') or '').strip().lower()
    employee_filter = str(request.query_params.get('employee_id') or '').strip()
    if employee_filter and (not employee_filter.isdigit() or int(employee_filter) <= 0):
        raise HTTPException(status_code=400, detail='Invalid employee filter.')
    sort_key = str(request.query_params.get('sort') or 'date').strip().lower()
    if sort_key not in {'date', 'employee', 'submitted'}:
        sort_key = 'date'
    statement = select(TimeOffRequest).order_by(
        TimeOffRequest.start_date, TimeOffRequest.created_at, TimeOffRequest.id)
    if employee_filter:
        statement = statement.where(TimeOffRequest.employee_id == int(employee_filter))
    if selected_status != 'ALL':
        statement = statement.where(
            TimeOffRequest.status == TimeOffRequestStatus(selected_status))
    today = datetime.now(PORTAL_TIMEZONE).date()
    rows = []
    employee_names = dict(db.execute(select(Employee.id, Employee.full_name)).all()) if employee_query else {}
    for row in db.execute(statement).scalars():
        if employee_query and employee_query not in employee_names.get(row.employee_id, '').lower():
            continue
        rows.append(time_off_review_context(db, request_id=row.id, analysis_date=today))
    if sort_key == 'employee':
        rows.sort(key=lambda item: (item.employee.full_name.lower(), item.request.start_date, item.request.id))
    elif sort_key == 'submitted':
        rows.sort(key=lambda item: (item.request.created_at, item.request.id), reverse=True)
    pending_count = db.execute(select(func.count(TimeOffRequest.id)).where(
        TimeOffRequest.status == TimeOffRequestStatus.PENDING)).scalar_one()
    return request.app.state.templates.TemplateResponse(
        'v2/scheduling/time_off_queue.html', _simple_page_context(
            request, principal, page=V2Page(
                'scheduling/time-off', 'Time-Off Requests',
                'Review employee requests with separate fairness and operational context.',
                route_path='/v2/scheduling/time-off', badge='V2 Scheduling',
                active_prefix='/v2/scheduling/time-off'),
            rows=rows, selected_status=selected_status,
            employee_query=employee_query, employee_filter=employee_filter, sort_key=sort_key,
            pending_count=pending_count,
        ))


@router.get('/time-off/{request_id}')
def time_off_detail_page(
    request_id: int, request: Request, _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(time_off_view_access), db: Session = Depends(get_db),
):
    try:
        context = time_off_review_context(
            db, request_id=request_id,
            analysis_date=datetime.now(PORTAL_TIMEZONE).date())
    except ValueError:
        raise HTTPException(status_code=404)
    can_review = principal_has_permission(
        db, principal=principal, permission_key='scheduling.time_off.review',
        fallback_allowed=principal.role in {Role.ADMIN, Role.MANAGER})
    return request.app.state.templates.TemplateResponse(
        'v2/scheduling/time_off_detail.html', _simple_page_context(
            request, principal, page=V2Page(
                'scheduling/time-off/detail', 'Review Time-Off Request',
                'Management decision support and durable decision history.',
                route_path=f'/v2/scheduling/time-off/{request_id}',
                badge='V2 Scheduling', active_prefix='/v2/scheduling/time-off'),
            item=context, history=time_off_decision_history(db, request_id=request_id),
            can_review=can_review,
            can_allocate=principal_has_permission(db, principal=principal, permission_key='scheduling.manage_preferences',
                fallback_allowed=principal.role in {Role.ADMIN, Role.MANAGER}),
            leave_weeks=_full_leave_weeks(context.request),
            leave_exceptions=_request_leave_exceptions(db, request_id),
        ))


@router.post('/time-off/{request_id}/decision')
def decide_time_off_request(
    request_id: int, request: Request, decision: str = Form(...),
    expected_revision: int = Form(...), management_reason: str = Form(''), decision_category: str = Form(''),
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(time_off_review_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf), ip: str | None = Depends(get_client_ip),
):
    try:
        requested_status = TimeOffRequestStatus(str(decision).strip().upper())
        if requested_status not in {TimeOffRequestStatus.APPROVED, TimeOffRequestStatus.DENIED}:
            raise ValueError
        row = review_time_off_request(
            db, principal=principal, request_id=request_id, status=requested_status,
            management_review_note=management_reason, expected_revision=expected_revision,
            decision_category=decision_category,
            analysis_date=datetime.now(PORTAL_TIMEZONE).date(), ip=ip)
        db.commit()
        return _form_back(
            f'/v2/scheduling/time-off/{row.id}',
            message=f'Time-off request {row.status.value.lower()}.')
    except (ValueError, PermissionError, SchedulingValidationError, SchedulingConflict, SQLAlchemyError) as exc:
        db.rollback()
        message = 'Choose Approve or Deny.' if isinstance(exc, ValueError) else str(exc)
        return _form_back(f'/v2/scheduling/time-off/{request_id}', error=message)


@router.get('/rules')
def scheduling_rules_page(
    request: Request, _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(preferences_access), db: Session = Depends(get_db),
):
    employees = list(db.execute(select(Employee).where(
        Employee.scheduling_active.is_(True)).order_by(Employee.full_name, Employee.id)).scalars())
    profiles = {row.employee_id: row for row in db.execute(select(EmployeeSchedulingProfile)).scalars()}
    policy = organization_policy(db)
    from app.services.v2_scheduling_allocation_service import allocation_on
    allocation_today = datetime.now(PORTAL_TIMEZONE).date()
    allocations = {employee.id: allocation_on(db, employee.id, allocation_today, profile=profiles.get(employee.id)) for employee in employees}
    return request.app.state.templates.TemplateResponse('v2/scheduling/rules.html', _simple_page_context(
        request, principal, page=V2Page('scheduling/rules', 'Scheduling Rules',
        'Configure employee eligibility, fairness inputs, and automation.', route_path='/v2/scheduling/rules',
        badge='V2 Scheduling', active_prefix='/v2/scheduling/rules'), employees=employees,
        profiles=profiles, organization_policy=policy, allocations=allocations,
        pattern_labels={employee.id: {
            'A': mask_label(profiles[employee.id].week_a_workdays_mask),
            'B': mask_label(profiles[employee.id].week_b_workdays_mask),
        } for employee in employees if employee.id in profiles},
    ))


@router.get('/coverage')
def coverage_requirements_page(
    request: Request, _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(coverage_access), db: Session = Depends(get_db),
):
    return request.app.state.templates.TemplateResponse(
        'v2/scheduling/coverage.html', _coverage_context(request, db, principal))


@router.post('/coverage')
async def save_coverage_requirements_page(
    request: Request, _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(coverage_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    form = await request.form()
    values = {
        'store_ids': [int(value) for value in form.getlist('store_ids') if str(value).isdigit()],
        'weekdays': [int(value) for value in form.getlist('weekdays') if str(value).isdigit()],
        'start_time': str(form.get('start_time', '')).strip(),
        'end_time': str(form.get('end_time', '')).strip(),
        'minimum_employee_count': str(form.get('minimum_employee_count', '')).strip(),
        'required_shift_type_id': str(form.get('required_shift_type_id', '')).strip(),
        'requires_opener': form.get('requires_opener') is not None,
        'requires_closer': form.get('requires_closer') is not None,
        'source_rule_ids': [
            int(value) for value in form.getlist('source_rule_ids') if str(value).isdigit()],
    }
    try:
        field_errors: dict[str, str] = {}
        try:
            start_time = time.fromisoformat(values['start_time'])
        except ValueError:
            start_time = time.min
            field_errors['start_time'] = 'Enter a valid start time.'
        try:
            end_time = time.fromisoformat(values['end_time'])
        except ValueError:
            end_time = time.min
            field_errors['end_time'] = 'Enter a valid end time.'
        try:
            minimum_employee_count = int(values['minimum_employee_count'])
        except ValueError:
            minimum_employee_count = 0
            field_errors['minimum_employee_count'] = 'Enter a whole number of required employees.'
        try:
            required_shift_type_id = (
                int(values['required_shift_type_id'])
                if values['required_shift_type_id'] else None)
        except ValueError:
            required_shift_type_id = None
            field_errors['required_shift_type_id'] = 'Choose a valid required shift type.'
        if field_errors:
            raise SchedulingValidationError('Correct the highlighted coverage fields.', field_errors)
        allowed_store_ids = tuple(row.id for row in list_authorized_stores(db, principal))
        saved = bulk_upsert_coverage_requirements(
            db, principal=principal, store_ids=tuple(values['store_ids']),
            weekdays=tuple(values['weekdays']), start_time=start_time, end_time=end_time,
            minimum_employee_count=minimum_employee_count,
            required_shift_type_id=required_shift_type_id,
            requires_opener=values['requires_opener'],
            requires_closer=values['requires_closer'],
            source_rule_ids=tuple(values['source_rule_ids']),
            allowed_store_ids=allowed_store_ids, ip=get_client_ip(request),
        )
        db.commit()
        return _form_back('/v2/scheduling/coverage', message=(
            f'Saved {len(saved)} store/day coverage requirement'
            f'{"" if len(saved) == 1 else "s"}.'))
    except SchedulingValidationError as exc:
        db.rollback()
        return request.app.state.templates.TemplateResponse(
            'v2/scheduling/coverage.html',
            _coverage_context(
                request, db, principal, values=values,
                field_errors=exc.field_errors, error=str(exc)),
            status_code=422,
        )
    except PermissionError as exc:
        db.rollback()
        return request.app.state.templates.TemplateResponse(
            'v2/scheduling/coverage.html',
            _coverage_context(request, db, principal, values=values, error=str(exc)),
            status_code=403,
        )


@router.post('/coverage/{representative_id}/delete')
def delete_coverage_requirement_group_page(
    representative_id: int, request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(coverage_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    try:
        allowed_store_ids = tuple(row.id for row in list_authorized_stores(db, principal))
        affected = deactivate_coverage_requirement_group(
            db, principal=principal, representative_id=representative_id,
            allowed_store_ids=allowed_store_ids, ip=get_client_ip(request),
        )
        db.commit()
        return _form_back('/v2/scheduling/coverage', message=(
            f'Deleted configured requirement ({len(affected)} store/day pair'
            f'{"" if len(affected) == 1 else "s"}).'))
    except SchedulingValidationError as exc:
        db.rollback()
        return _form_back('/v2/scheduling/coverage', error=str(exc))
    except PermissionError as exc:
        db.rollback()
        return request.app.state.templates.TemplateResponse(
            'v2/scheduling/coverage.html',
            _coverage_context(request, db, principal, error=str(exc)),
            status_code=403,
        )
    except SQLAlchemyError:
        db.rollback()
        return _form_back(
            '/v2/scheduling/coverage',
            error='The configured requirement could not be deleted. Try again.',
        )


@router.get('/store-shifts/manage')
def bulk_store_shifts_page(
    request: Request, _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(manage_store_shift_access), db: Session = Depends(get_db),
):
    return request.app.state.templates.TemplateResponse(
        'v2/scheduling/store_shifts.html',
        _bulk_store_shift_context(request, db, principal),
    )


@router.post('/store-shifts/manage')
async def save_bulk_store_shifts_page(
    request: Request, _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(manage_store_shift_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    form = await request.form()
    values = {
        'store_ids': [int(value) for value in form.getlist('store_ids') if str(value).isdigit()],
        'weekdays': [int(value) for value in form.getlist('weekdays') if str(value).isdigit()],
        'start_time': str(form.get('start_time', '')).strip(),
        'end_time': str(form.get('end_time', '')).strip(),
        'source_store_shift_ids': [
            int(value) for value in form.getlist('source_store_shift_ids')
            if str(value).isdigit()],
    }
    try:
        field_errors: dict[str, str] = {}
        try:
            start_time = time.fromisoformat(values['start_time'])
        except ValueError:
            start_time = time.min
            field_errors['start_time'] = 'Enter a valid start time.'
        try:
            end_time = time.fromisoformat(values['end_time'])
        except ValueError:
            end_time = time.min
            field_errors['end_time'] = 'Enter a valid end time.'
        if field_errors:
            raise SchedulingValidationError(
                'Correct the highlighted Store Shift fields.', field_errors)
        allowed_store_ids = tuple(row.id for row in list_authorized_stores(db, principal))
        bulk_upsert_store_shifts(
            db, principal=principal, store_ids=tuple(values['store_ids']),
            weekdays=tuple(values['weekdays']), start_time=start_time, end_time=end_time,
            source_store_shift_ids=tuple(values['source_store_shift_ids']),
            allowed_store_ids=allowed_store_ids, ip=get_client_ip(request),
        )
        pair_count = len(set(values['store_ids'])) * len(set(values['weekdays']))
        db.commit()
        return _form_back('/v2/scheduling/store-shifts/manage', message=(
            f'Applied the shift to {pair_count} store/day combination'
            f'{"" if pair_count == 1 else "s"}.'))
    except SchedulingValidationError as exc:
        db.rollback()
        return request.app.state.templates.TemplateResponse(
            'v2/scheduling/store_shifts.html',
            _bulk_store_shift_context(
                request, db, principal, values=values,
                field_errors=exc.field_errors, error=str(exc)),
            status_code=422,
        )
    except PermissionError as exc:
        db.rollback()
        return request.app.state.templates.TemplateResponse(
            'v2/scheduling/store_shifts.html',
            _bulk_store_shift_context(request, db, principal, values=values, error=str(exc)),
            status_code=403,
        )


@router.get('/employees')
def scheduling_employees_page(
    request: Request, _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(preferences_access), db: Session = Depends(get_db),
):
    selected_status = str(request.query_params.get('status') or 'active').strip().lower()
    if selected_status == 'archived':
        selected_status = 'inactive'
    if selected_status not in {'active', 'inactive'}:
        selected_status = 'active'
    search = str(request.query_params.get('q') or '').strip().lower()
    today = datetime.now(PORTAL_TIMEZONE).date()
    employees = list(db.scalars(select(Employee).order_by(Employee.full_name, Employee.id)))
    statuses = {e.id: scheduling_status(e, today) for e in employees}
    active_count = sum(statuses[e.id] in {'Active', 'Scheduled Departure'} for e in employees)
    inactive_count = len(employees) - active_count
    profiles = {row.employee_id: row for row in db.execute(select(EmployeeSchedulingProfile)).scalars()}
    stores_by_id = {row.id: row.name for row in db.execute(select(Store)).scalars()}
    rows = []
    for employee in employees:
        current = statuses[employee.id] in {'Active', 'Scheduled Departure'}
        if current != (selected_status == 'active'):
            continue
        profile = profiles.get(employee.id)
        if search and search not in employee.full_name.lower():
            continue
        rows.append({
            'employee': employee, 'eligibility_status': statuses[employee.id],
            'home_store_name': stores_by_id.get(profile.home_store_id) if profile else None,
        })
    return request.app.state.templates.TemplateResponse('v2/scheduling/employees.html', _simple_page_context(
        request, principal, page=V2Page('hr/employees', 'Employees',
        'One employee profile for HR, Scheduling, and application access.', route_path='/v2/hr/employees',
        badge='HR', active_prefix='/v2/hr/employees'), rows=rows,
        selected_status=selected_status, search=search,
        active_count=active_count, inactive_count=inactive_count,
    ))


@router.post('/employees/sync')
def sync_scheduling_employees(
    request: Request, _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(preferences_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    try:
        result = sync_square_scheduling_roster(db, principal=principal)
        db.commit()
        return _form_back('/v2/hr/employees', message=result.message)
    except (RuntimeError, SQLAlchemyError, ValueError):
        db.rollback()
        return _form_back('/v2/hr/employees', error=(
            'Square roster sync could not be completed. No roster changes were saved.'))


@router.post('/employees/{employee_id}/allocation')
def employee_allocation_change(
    employee_id: int, request: Request, effective_date: str = Form(''),
    shifts_per_week: int | None = Form(None), change_id: int | None = Form(None),
    expected_revision: int | None = Form(None), action: str = Form('save'),
    reason: str = Form(''), _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(preferences_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    from app.services.v2_scheduling_allocation_service import change_allocation
    path = f'/v2/hr/employees/{employee_id}'
    try:
        if action not in {'save', 'cancel'}:
            raise ValueError('Choose Save Change or Cancel Change.')
        change_allocation(db, principal=principal, employee_id=employee_id,
            effective_date=date.fromisoformat(effective_date) if effective_date else None,
            shifts_per_week=shifts_per_week, change_id=change_id,
            expected_revision=expected_revision, cancel=action == 'cancel', reason=reason)
        db.commit()
        return _form_back(path, message='Weekly allocation change saved. Existing schedules are unchanged.')
    except (ValueError, PermissionError) as exc:
        db.rollback()
        return _form_back(path, error=str(exc))
    except SQLAlchemyError:
        db.rollback()
        return _form_back(path, error='This change could not be saved. Reload the profile and check for another change on that date.')


@router.post('/employees/{employee_id}/eligibility')
def employee_eligibility(
    employee_id: int, request: Request, action: str = Form(...), eligible_date: str = Form(...),
    resume_date: Annotated[str, Form()] = '',
    owner_confirmation: Annotated[str, Form()] = '',
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(preferences_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    path = f'/v2/hr/employees/{employee_id}'
    fields = [('action', action), ('eligible_date', eligible_date)]
    if resume_date:
        fields.append(('resume_date', resume_date))
    try:
        review = _profile_owner_review(request, db, principal, fields, owner_confirmation)
        change_eligibility(db, principal=principal, employee_id=employee_id,
                          action=action, day=date.fromisoformat(eligible_date),
                          resume_date=date.fromisoformat(resume_date) if resume_date else None,
                          owner_review=review)
        db.commit()
        return _form_back(path, message='Scheduling eligibility saved. Review coverage warnings in the Schedule Board.')
    except OwnerReviewRequired as warning:
        db.rollback()
        return _profile_warning_response(request, principal, path, fields, warning)
    except EligibilityAssignmentConflict as exc:
        db.rollback()
        return _form_back(path, error=exc.summary)
    except (ValueError, PermissionError) as exc:
        db.rollback()
        return _form_back(path, error=str(exc))
    except SQLAlchemyError:
        db.rollback()
        return _form_back(path, error='Scheduling eligibility could not be saved. Reload the employee profile.')


@router.post('/employees/{employee_id}/eligibility/{period_id}')
def employee_eligibility_edit(
    employee_id: int, period_id: int, request: Request,
    start_date: str = Form(''), end_date: str = Form(''),
    expected_updated_at: str = Form(...), reason: str = Form(''), owner_confirmation: Annotated[str, Form()] = '',
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(preferences_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    from app.services.v2_scheduling_lifecycle_service import edit_eligibility_period
    path = f'/v2/hr/employees/{employee_id}'
    fields = [('start_date', start_date), ('end_date', end_date),
              ('expected_updated_at', expected_updated_at), ('reason', reason)]
    try:
        review = _profile_owner_review(request, db, principal, fields, owner_confirmation)
        edit_eligibility_period(db,principal=principal,employee_id=employee_id,period_id=period_id,
            start_date=date.fromisoformat(start_date) if start_date else None,
            end_date=date.fromisoformat(end_date) if end_date else None,
            expected_updated_at=datetime.fromisoformat(expected_updated_at),reason=reason,owner_review=review)
        db.commit()
        return _form_back(path,message='Eligibility dates corrected. Existing shifts and account access are unchanged.')
    except OwnerReviewRequired as warning:
        db.rollback()
        return _profile_warning_response(request, principal, path, fields, warning)
    except EligibilityAssignmentConflict as exc:
        db.rollback()
        return _form_back(path, error=exc.summary)
    except (ValueError, PermissionError) as exc:
        db.rollback();return _form_back(path,error=str(exc))
    except SQLAlchemyError:
        db.rollback();return _form_back(path,error='These dates could not be saved. Reload and check for overlapping periods.')


@router.post('/employees/{employee_id}/scheduling-status')
def employee_scheduling_status(
    employee_id: int, request: Request, active: bool = Form(...),
    return_status: str = Form('active'), return_q: str = Form(''),
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(preferences_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    raise HTTPException(status_code=410, detail='Use End Scheduling Eligibility or Reactivate for Scheduling with a workday date.')


@router.post('/employees/{employee_id}/last-effective-date')
def employee_last_effective_date(
    employee_id: int, request: Request, last_effective_date: str = Form(''),
    return_status: str = Form('active'), return_q: str = Form(''),
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(preferences_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    raise HTTPException(status_code=410, detail='Use the dated Scheduling Eligibility actions on the employee profile.')


@router.post('/employees/{employee_id}/capabilities')
def employee_scheduling_capabilities(
    employee_id: int, request: Request,
    lead_capable: bool = Form(False), double_coverage: bool = Form(False),
    return_status: str = Form('active'), return_q: str = Form(''),
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(preferences_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    try:
        employee = set_scheduling_capabilities(
            db, principal=principal, employee_id=employee_id,
            lead_capable=lead_capable, double_coverage=double_coverage)
        db.commit()
        path = f'/v2/hr/employees?status={quote(return_status)}&q={quote(return_q)}&message=' + quote(
            f'{employee.full_name} scheduling capabilities saved.')
        return RedirectResponse(path, status_code=303)
    except (ValueError, SQLAlchemyError) as exc:
        db.rollback()
        return _form_back('/v2/hr/employees', error=str(exc))


@router.get('/store-defaults')
def scheduling_store_defaults_page(
    request: Request, _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(preferences_access), db: Session = Depends(get_db),
):
    stores = list(db.execute(select(Store).where(Store.active.is_(True)).order_by(Store.name)).scalars())
    defaults = get_store_defaults(db)
    duration_label = None
    if defaults and defaults.standard_shift_start and defaults.standard_shift_end:
        minutes = (
            defaults.standard_shift_end.hour * 60 + defaults.standard_shift_end.minute
            - defaults.standard_shift_start.hour * 60 - defaults.standard_shift_start.minute)
        duration_label = f'{minutes // 60}h{minutes % 60:02d}m'
    return request.app.state.templates.TemplateResponse('v2/scheduling/store_defaults.html', _simple_page_context(
        request, principal, page=V2Page('scheduling/store-defaults', 'Store Defaults',
        'Configure store-backed defaults used by schedule generation.', route_path='/v2/scheduling/store-defaults',
        badge='V2 Scheduling', active_prefix='/v2/scheduling/store-defaults'), stores=stores,
        defaults=defaults, standard_shift_duration_label=duration_label,
        coverage_requirements=list(db.execute(select(CoverageRequirement).where(
            CoverageRequirement.active.is_(True)).order_by(
            CoverageRequirement.store_id, CoverageRequirement.day_of_week,
            CoverageRequirement.start_time)).scalars()),
        stores_by_id={store.id: store for store in stores},
        shift_types=list(db.execute(select(ScheduleShiftType).where(
            ScheduleShiftType.active.is_(True)).order_by(ScheduleShiftType.name)).scalars()),
        attendance_point_reasons=list_attendance_point_reasons(db),
        can_configure_attendance_points=bool(
            (getattr(request.state, 'permission_flags', {}) or {}).get(
                'scheduling.attendance.points.configure', False)),
    ))


@router.post('/store-defaults/coverage')
def create_scheduling_coverage_requirement(
    request: Request, store_id: int = Form(...), day_of_week: int = Form(...),
    start_time: time = Form(...), end_time: time = Form(...),
    minimum_employee_count: int = Form(...), required_shift_type_id: int | None = Form(None),
    requires_opener: bool = Form(False), requires_closer: bool = Form(False),
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(coverage_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf),
):
    try:
        allowed = tuple(row.id for row in list_authorized_stores(db, principal))
        bulk_upsert_coverage_requirements(
            db, principal=principal, store_ids=(store_id,), weekdays=(day_of_week,),
            start_time=start_time, end_time=end_time,
            minimum_employee_count=minimum_employee_count,
            required_shift_type_id=required_shift_type_id,
            requires_opener=requires_opener, requires_closer=requires_closer,
            allowed_store_ids=allowed)
        db.commit()
        return _form_back('/v2/scheduling/store-defaults', message='Coverage requirement added.')
    except (SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _form_back('/v2/scheduling/store-defaults', error=str(exc))


@router.post('/store-defaults/coverage/{requirement_id}/deactivate')
def deactivate_scheduling_coverage_requirement(
    requirement_id: int, request: Request,
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(coverage_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf),
):
    try:
        allowed = tuple(db.execute(select(Store.id).where(Store.active.is_(True))).scalars())
        deactivate_coverage_requirement(
            db, principal=principal, requirement_id=requirement_id,
            allowed_store_ids=allowed, ip=get_client_ip(request))
        db.commit()
        return _form_back('/v2/scheduling/store-defaults', message='Coverage requirement deactivated.')
    except (SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _form_back('/v2/scheduling/store-defaults', error=str(exc))


@router.post('/store-defaults')
def update_scheduling_store_defaults(
    request: Request, double_coverage_store_id: int | None = Form(None),
    standard_shift_start: time = Form(...), standard_shift_end: time = Form(...),
    training_shift_start: Annotated[time | None, Form()] = None,
    training_shift_end: Annotated[time | None, Form()] = None,
    training_unpaid_break_minutes: Annotated[int | None, Form()] = None,
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(preferences_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf),
):
    try:
        update_store_defaults(
            db, principal=principal, store_id=double_coverage_store_id,
            standard_shift_start=standard_shift_start, standard_shift_end=standard_shift_end,
            training_hours=(training_shift_start, training_shift_end, training_unpaid_break_minutes or 0)
            if (training_shift_start is not None or training_shift_end is not None
                or training_unpaid_break_minutes is not None) else None)
        db.commit()
        return _form_back('/v2/scheduling/store-defaults', message='Scheduling Store Defaults saved.')
    except (SchedulingValidationError, SQLAlchemyError) as exc:
        db.rollback()
        return _form_back('/v2/scheduling/store-defaults', error=str(exc))


@router.get('/employees/{employee_id}')
@read_operation
def employee_policy_page(
    employee_id: int, request: Request, _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(preferences_access), db: Session = Depends(get_db),
):
    employee = db.get(Employee, employee_id)
    if employee is None: raise HTTPException(status_code=404)
    profile = db.execute(select(EmployeeSchedulingProfile).where(
        EmployeeSchedulingProfile.employee_id == employee.id)).scalar_one_or_none()
    stores = list(db.execute(select(Store).where(Store.active.is_(True)).order_by(Store.name)).scalars())
    special_ids = set(db.execute(select(SpecialStorePolicy.store_id).where(SpecialStorePolicy.active.is_(True))).scalars())
    preferences = {row.store_id: row for row in db.execute(select(EmployeeSchedulingStorePreference).where(
        EmployeeSchedulingStorePreference.employee_id == employee.id)).scalars()}
    lockouts = set(db.execute(select(EmployeeSchedulingWindow.day_of_week).where(
        EmployeeSchedulingWindow.employee_id == employee.id,
        EmployeeSchedulingWindow.kind == SchedulingWindowKind.HARD_UNAVAILABLE,
        EmployeeSchedulingWindow.active.is_(True), EmployeeSchedulingWindow.start_time == time.min,
        EmployeeSchedulingWindow.end_time == time.max)).scalars())
    special_states = list(db.execute(select(SpecialStoreRotationState).where(
        SpecialStoreRotationState.employee_id == employee.id)).scalars())
    today = datetime.now(PORTAL_TIMEZONE).date()
    next_saturday = today + timedelta(days=(5 - today.weekday()) % 7)
    next_sunday = today + timedelta(days=(6 - today.weekday()) % 7)
    fairness = {
        'saturday': weekend_fairness(
            db, employee_id=employee.id, weekday=5,
            before_date=next_saturday, as_of_date=today),
        'sunday': weekend_fairness(
            db, employee_id=employee.id, weekday=6,
            before_date=next_sunday, as_of_date=today),
    }
    fairness_dates = {'saturday': next_saturday, 'sunday': next_sunday}
    planned_through = db.execute(select(func.max(SchedulePeriod.week_end_date)).where(
        SchedulePeriod.status.in_((SchedulePeriodStatus.DRAFT, SchedulePeriodStatus.PUBLISHED)),
        SchedulePeriod.week_end_date >= today)).scalar_one()
    longview_cutoff = (planned_through + timedelta(days=1)
                       if planned_through else today + timedelta(weeks=8))
    longview_diagnostics = {
        state.store_id: {
            'fairness': longview_rotation_fairness(
                db, employee_id=employee.id, store_id=state.store_id,
                before_date=longview_cutoff, as_of_date=today),
            'never': bool(
                preferences.get(state.store_id)
                and preferences[state.store_id].active
                and preferences[state.store_id].preference_level == StorePreferenceLevel.NEVER),
        }
        for state in special_states
    }
    lead_diagnostic = lead_fairness(
        db, employee_id=employee.id, before_date=longview_cutoff,
        planning_date=today)
    defaults = get_store_defaults(db)
    standard_minutes = (
        (defaults.standard_shift_end.hour * 60 + defaults.standard_shift_end.minute)
        - (defaults.standard_shift_start.hour * 60 + defaults.standard_shift_start.minute)
        if defaults and defaults.standard_shift_start and defaults.standard_shift_end else None)
    target_shifts = profile.target_shifts_per_week if profile and profile.target_shifts_per_week is not None else 3
    expected_minutes = standard_minutes * target_shifts if standard_minutes is not None else None
    expected_hours_label = (
        f'{expected_minutes // 60}h {expected_minutes % 60:02d}m' if expected_minutes is not None else None)
    point_summary = attendance_point_summary(db, employee_id=employee.id)
    attendance_incidents = attendance_incidents_for_employee(db, employee_id=employee.id)
    request_pattern = weekend_request_pattern(
        db, employee_id=employee.id, as_of_date=today)
    pending_request_analytics = []
    pending_requests = db.execute(select(TimeOffRequest).where(
        TimeOffRequest.employee_id == employee.id,
        TimeOffRequest.status == TimeOffRequestStatus.PENDING,
        TimeOffRequest.end_date >= today,
    ).order_by(TimeOffRequest.start_date, TimeOffRequest.id)).scalars()
    for pending_request in pending_requests:
        requested_dates = (
            pending_request.start_date + timedelta(days=offset)
            for offset in range((pending_request.end_date - pending_request.start_date).days + 1)
        )
        weekend_related = any(
            requested_date.weekday() in (5, 6) for requested_date in requested_dates)
        pending_request_analytics.append({
            'request': pending_request,
            'fairness_impact': projected_weekend_request_impact(
                db, employee_id=employee.id, as_of_date=today,
                request_start=pending_request.start_date,
                request_end=pending_request.end_date,
                request_id=pending_request.id) if weekend_related else None,
            'operational_impact': operational_burden_for_request(
                db, request_id=pending_request.id, analysis_date=today),
        })
    square_store_names = {store.square_location_id: store.name for store in db.execute(select(Store)).scalars()}
    selected_attendance_event_id = request.query_params.get('attendance_event_id')
    try:
        selected_attendance_event_id = int(selected_attendance_event_id) if selected_attendance_event_id else None
    except ValueError:
        selected_attendance_event_id = None
    can_view_time_off = principal_has_permission(db, principal=principal,
        permission_key='scheduling.time_off.view', fallback_allowed=principal.role in {Role.ADMIN, Role.MANAGER})
    account = db.get(PrincipalModel, employee.principal_id) if employee.principal_id else None
    can_read_records = principal.role in {Role.ADMIN, Role.MANAGER} and principal_has_permission(
        db, principal=principal, permission_key='management.access', fallback_allowed=True)
    records = list(db.execute(select(EmployeeLogEntry).where(
        EmployeeLogEntry.employee_id == employee.id).order_by(
        EmployeeLogEntry.created_at.desc(), EmployeeLogEntry.id.desc()).limit(50)).scalars()) if can_read_records else []
    from app.services.v2_scheduling_allocation_service import allocation_on, allocation_history
    allocation_changes = allocation_history(db, employee.id)
    from app.services.employee_scheduling_configuration import configuration_view
    compact_configuration = configuration_view(db, employee, today=today)
    from app.services.scheduling_training_service import training_on,enrollments
    current_training=training_on(db,employee.id,today)
    return request.app.state.templates.TemplateResponse('v2/scheduling/employee_policy.html', _simple_page_context(
        request, principal, page=V2Page('hr/employees', employee.full_name,
        'Employee profile', route_path='/v2/hr/employees',
        badge='HR', active_prefix='/v2/hr/employees'), employee=employee, profile=profile,
        configuration=compact_configuration,
        current_training=current_training, training_record=(enrollments(db,employee.id) or [None])[-1],
        training_calendar_start=db.scalar(select(func.min(SchedulePeriod.week_start_date)).where(
            SchedulePeriod.status.in_((SchedulePeriodStatus.DRAFT,SchedulePeriodStatus.PUBLISHED)),
            SchedulePeriod.is_historical.is_(False),SchedulePeriod.cleared_at.is_(None),SchedulePeriod.week_end_date>=today)) or today,
        replacement_choices=list(db.scalars(select(Employee).where(Employee.id!=employee.id).order_by(Employee.full_name))),
        editable_store_ids=resolve_request_store_scope(request, db, principal).store_ids,
        next_allocation_sunday=today + timedelta(days=7-(today.weekday()+1)%7),
        current_allocation=allocation_on(db, employee.id, today, profile=profile),
        allocation_changes=allocation_changes,
        eligibility_status=scheduling_status(employee, today), eligibility_periods=employee.eligibility_periods,
        can_view_time_off=can_view_time_off,
        account=account, account_role_label=ROLE_LABELS.get(account.role.value) if account else None,
        can_manage_account=can_manage_employee_accounts(db, principal), role_labels=ROLE_LABELS,
        account_stores=stores, home_store=db.get(Store, profile.home_store_id) if profile and profile.home_store_id else None,
        can_read_records=can_read_records, employee_records=records,
        scheduling_windows=list(db.execute(select(EmployeeSchedulingWindow).where(
            EmployeeSchedulingWindow.employee_id == employee.id,
            EmployeeSchedulingWindow.active.is_(True))).scalars()),
        employee_time_off=list(db.execute(select(TimeOffRequest).where(
            TimeOffRequest.employee_id == employee.id).order_by(TimeOffRequest.start_date.desc(), TimeOffRequest.id.desc())).scalars()) if can_view_time_off else [],
        post_cutoff_shifts=list(db.execute(select(ScheduleShift).where(
            ScheduleShift.employee_id == employee.id,
            ScheduleShift.shift_date > employee.last_effective_date,
        ).order_by(ScheduleShift.shift_date, ScheduleShift.id)).scalars()) if employee.last_effective_date else [],
        square_locations=[
            square_store_names.get(location_id, location_id)
            for location_id in (employee.square_location_ids or [])
        ],
        organization_policy=organization_policy(db), normal_stores=[s for s in stores if s.id not in special_ids],
        special_stores=[s for s in stores if s.id in special_ids], preferences=preferences,
        lockouts=lockouts, special_states={s.store_id: s for s in special_states},
        fairness=fairness, fairness_dates=fairness_dates,
        longview_diagnostics=longview_diagnostics,
        longview_through=longview_cutoff - timedelta(days=1),
        lead_diagnostic=lead_diagnostic,
        standard_shift_defaults=defaults, expected_hours_label=expected_hours_label,
        week_a_days=set(mask_to_weekdays(profile.week_a_workdays_mask if profile else None)),
        week_b_days=set(mask_to_weekdays(profile.week_b_workdays_mask if profile else None)),
        current_alternating_week=alternating_week_for_date(datetime.now(PORTAL_TIMEZONE).date()),
        alternating_anchor=ALTERNATING_WEEK_A_ANCHOR,
        point_summary=point_summary, attendance_incidents=attendance_incidents,
        active_point_reasons=list_attendance_point_reasons(db, active_only=True),
        selected_attendance_event_id=selected_attendance_event_id,
        can_manage_attendance_points=bool(
            (getattr(request.state, 'permission_flags', {}) or {}).get(
                'scheduling.attendance.points.manage', False)),
        can_configure_attendance_points=bool(
            (getattr(request.state, 'permission_flags', {}) or {}).get(
                'scheduling.attendance.points.configure', False)),
        today=today,
        request_pattern=request_pattern,
        pending_request_analytics=pending_request_analytics,
    ))


@router.post('/employees/{employee_id}')
async def save_employee_policy_page(
    employee_id: int, request: Request, _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(preferences_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    form = await request.form(); path = f'/v2/hr/employees/{employee_id}'
    try:
        scope = resolve_request_store_scope(request, db, principal)
        if form.get('editor_version') == 'compact-v1':
            from app.services.employee_scheduling_configuration import save_configuration
            save_configuration(db, principal=principal, employee_id=employee_id, form=form,
                allowed_store_ids=scope.store_ids, today=datetime.now(PORTAL_TIMEZONE).date())
            db.commit()
            return _form_back(path, message='Scheduling settings saved. Review any draft regeneration warnings.')
        def decimal_or_none(name):
            raw = str(form.get(name, '')).strip(); return Decimal(raw) if raw else None
        existing_profile = db.execute(select(EmployeeSchedulingProfile).where(
            EmployeeSchedulingProfile.employee_id == employee_id).with_for_update()).scalar_one_or_none()
        if existing_profile and str(form.get('target_shifts_per_week', '')) != str(existing_profile.target_shifts_per_week if existing_profile.target_shifts_per_week is not None else ''):
            raise SchedulingValidationError('Use Schedule Change to change the weekly allocation with an effective date.')
        # These profile fields have no controls in this editor. Keep their stored
        # values instead of replacing them with the service's creation defaults.
        preserved_profile = ({name: getattr(existing_profile, name) for name in (
            'minimum_weekly_hours', 'maximum_weekly_hours', 'preferred_workdays',
            'active', 'special_store_participation')} if existing_profile else {})
        profile = upsert_employee_profile(db, principal=principal, employee_id=employee_id,
            **preserved_profile,
            home_store_id=int(form['home_store_id']) if form.get('home_store_id') else None,
            target_shifts_per_week=(existing_profile.target_shifts_per_week if existing_profile else int(form.get('target_shifts_per_week', 3))),
            week_a_workdays_mask=weekdays_to_mask(
                tuple(int(v) for v in form.getlist('week_a_workday'))),
            week_b_workdays_mask=weekdays_to_mask(
                tuple(int(v) for v in form.getlist('week_b_workday'))),
            target_weekly_hours=Decimal(str(form.get('target_weekly_hours', '0'))),
            approval_weekly_hours=decimal_or_none('approval_weekly_hours'),
            max_consecutive_work_days=int(form['max_consecutive_work_days']) if form.get('max_consecutive_work_days') else None,
            minimum_days_off_after_max_block=int(form.get('minimum_days_off_after_max_block', 1)),
            allowed_store_ids=scope.store_ids, scheduler_note=str(form.get('scheduler_note', '')))
        set_full_day_weekday_lockouts(db, principal=principal, employee_id=employee_id,
                                      weekdays=tuple(int(v) for v in form.getlist('weekday_lockout')))
        special_ids = set(db.execute(select(SpecialStorePolicy.store_id).where(SpecialStorePolicy.active.is_(True))).scalars())
        for store_id in scope.store_ids:
            if store_id in special_ids:
                if f'special_{store_id}' not in form:
                    continue
                raw = str(form[f'special_{store_id}'])
                set_special_store_employee_participation(db, principal=principal, store_id=store_id,
                    employee_id=employee_id, participation=SpecialStoreParticipation(raw))
            else:
                if f'preference_{store_id}' not in form:
                    continue
                raw = str(form[f'preference_{store_id}'])
                set_store_preference(db, principal=principal, employee_id=employee_id, store_id=store_id,
                    preference_rank=None, preference_level=StorePreferenceLevel(raw), allowed_store_ids=scope.store_ids)
        # The editor submits these fields together; older policy-only clients retain
        # their existing behavior. Services own validation, audits and draft repair.
        if 'last_effective_date' in form:
            raise ValueError('Use End Scheduling Eligibility or Reactivate for Scheduling to change workday dates.')
        if form.get('edit_capabilities') == 'true':
            set_scheduling_capabilities(db, principal=principal, employee_id=employee_id,
                                       lead_capable=form.get('lead_capable') == 'true',
                                       double_coverage=form.get('double_coverage') == 'true')
        db.commit(); return _form_back(path, message=(
            'Employee changes saved. Review affected drafts and Scheduling Readiness.'))
    except (ValueError, KeyError, SchedulingValidationError, SchedulingConflict, PermissionError, SQLAlchemyError) as exc:
        db.rollback(); return _form_back(path, error=str(exc))


@router.post('/employees/{employee_id}/attendance-points')
def add_employee_attendance_points(
    employee_id: int, request: Request,
    reason_id: int = Form(...),
    effective_date: date = Form(...), management_note: str = Form(''),
    attendance_event_id: int | None = Form(None), schedule_shift_id: int | None = Form(None),
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(attendance_points_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    path = f'/v2/hr/employees/{employee_id}'
    try:
        row = assign_configured_attendance_points(
            db, principal=principal, employee_id=employee_id, reason_id=reason_id,
            effective_date=effective_date,
            management_note=management_note,
            attendance_event_id=attendance_event_id,
            schedule_shift_id=schedule_shift_id,
            ip=get_client_ip(request),
        )
        db.commit()
        return _form_back(
            path, message=f'Attendance point entry {row.amount:+.2f} recorded.')
    except (SchedulingValidationError, SQLAlchemyError) as exc:
        db.rollback()
        return _form_back(path, error=str(exc))


@router.post('/employees/{employee_id}/attendance-points/manual')
def add_manual_employee_attendance_points(
    employee_id: int, request: Request, amount: Decimal = Form(...),
    category: str = Form(...), effective_date: date = Form(...),
    management_note: str = Form(...),
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(attendance_points_config_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    path = f'/v2/hr/employees/{employee_id}'
    try:
        row = assign_attendance_points(
            db, principal=principal, employee_id=employee_id, amount=amount,
            category=category, effective_date=effective_date,
            management_note=management_note, ip=get_client_ip(request))
        db.commit()
        return _form_back(path, message=f'Manual attendance adjustment {row.amount:+.2f} recorded.')
    except (SchedulingValidationError, SQLAlchemyError) as exc:
        db.rollback(); return _form_back(path, error=str(exc))


@router.post('/attendance-point-reasons')
def create_attendance_point_reason_form(
    request: Request, code: str = Form(...), label: str = Form(...),
    point_value: Decimal = Form(...), description: str = Form(''),
    attendance_event_type: AttendanceEventType | None = Form(None), active: bool = Form(False),
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(attendance_points_config_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    try:
        create_attendance_point_reason(
            db, principal=principal, code=code, label=label, point_value=point_value,
            description=description, attendance_event_type=attendance_event_type,
            active=active, ip=get_client_ip(request))
        db.commit(); return _form_back('/v2/scheduling/store-defaults', message='Attendance point reason created.')
    except (SchedulingValidationError, SQLAlchemyError) as exc:
        db.rollback(); return _form_back('/v2/scheduling/store-defaults', error=str(exc))


@router.post('/attendance-point-reasons/{reason_id}')
def update_attendance_point_reason_form(
    reason_id: int, request: Request, label: str = Form(...), point_value: Decimal = Form(...),
    description: str = Form(''), attendance_event_type: AttendanceEventType | None = Form(None),
    active: bool = Form(False), _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(attendance_points_config_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    try:
        update_attendance_point_reason(
            db, principal=principal, reason_id=reason_id, label=label,
            point_value=point_value, description=description,
            attendance_event_type=attendance_event_type, active=active,
            ip=get_client_ip(request))
        db.commit(); return _form_back('/v2/scheduling/store-defaults', message='Attendance point reason updated; historical entries were unchanged.')
    except (SchedulingValidationError, SQLAlchemyError) as exc:
        db.rollback(); return _form_back('/v2/scheduling/store-defaults', error=str(exc))


@router.post('/attendance-points/{point_entry_id}/reverse')
def reverse_employee_attendance_points(
    point_entry_id: int, request: Request, reason: str = Form(...),
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(attendance_points_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    try:
        row = reverse_attendance_points(
            db, principal=principal, point_entry_id=point_entry_id,
            reason=reason, ip=get_client_ip(request))
        employee_id = row.employee_id
        db.commit()
        return _form_back(
            f'/v2/hr/employees/{employee_id}',
            message='Attendance point entry reversed; history was preserved.')
    except (SchedulingValidationError, SQLAlchemyError) as exc:
        db.rollback()
        return _form_back('/v2/hr/employees', error=str(exc))


@router.get('/automation')
@read_operation
def automation_page(request: Request, _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(review_access), db: Session = Depends(get_db)):
    policy = organization_policy(db)
    today = datetime.now(ZoneInfo(policy.timezone_name)).date()
    from app.services.v2_scheduling_prebeta_service import publication_status
    dashboard = automation_draft_dashboard(db, today=today)
    from app.models import ScheduleGenerationRun
    recent_runs = list(db.scalars(select(ScheduleGenerationRun).where(
        ScheduleGenerationRun.origin == 'automation').order_by(ScheduleGenerationRun.id.desc()).limit(5)))
    readiness = scheduling_readiness(db, today=today)
    # Reuse calendar metadata for display, including empty drafts and mixed weeks.
    from app.services.v2_scheduling_calendar_service import calendar_week_statuses
    horizon_statuses = {}
    weeks = readiness.horizon_weeks
    for offset in range(0, len(weeks), 9):
        batch = weeks[offset:offset + 9]
        horizon_statuses.update({row['start']: row for row in calendar_week_statuses(
            db, start=batch[0].week_start, end=batch[-1].week_end)})
    can_generate = principal_has_permission(
        db, principal=principal, permission_key='scheduling.generate',
        fallback_allowed=principal.role in {Role.ADMIN, Role.MANAGER},
    )
    return request.app.state.templates.TemplateResponse('v2/scheduling/automation.html', _simple_page_context(
        request, principal, page=V2Page('scheduling/automation', 'Schedule Automation',
        'Review publication status and upcoming schedules.', route_path='/v2/scheduling/automation',
        badge='Lead review', active_prefix='/v2/scheduling/automation'), policy=policy, recent_runs=recent_runs,
        dashboard=dashboard, readiness=readiness, horizon_statuses=horizon_statuses,
        continuity=publication_status(db, today=today),
        can_manage_automation=principal_has_permission(db, principal=principal, permission_key='scheduling.manage_automation', fallback_allowed=principal.role == Role.ADMIN),
        can_generate=can_generate and readiness.can_generate, is_admin=principal.active and principal.role == Role.ADMIN))


def _generation_message(result: dict, *, regenerated: bool = False) -> str:
    uncovered = sum(len(row.get('uncovered', ())) for row in result.get('results', ()))
    lead = sum(len(row.get('lead_uncovered', ())) for row in result.get('results', ()))
    double = sum(len(row.get('double_coverage', {}).get('uncovered', ()))
                 for row in result.get('results', ()))
    if any(row.get('validation_status')=='INCOMPLETE' or row.get('uncovered') or row.get('lead_uncovered')
           or row.get('double_coverage',{}).get('uncovered') for row in result.get('results',())):
        details = [d for row in result.get('results', ()) for d in row.get('allocation', {}).get('diagnostics', ()) if d.get('code')=='UNFILLED_COVERAGE']
        explanations = []
        for item in details:
            reasons = [f"{item.get('employee_names', {}).get(eid, eid)}: "+', '.join(r['message'] for r in constraints) for eid,constraints in item.get('employee_constraints', {}).items()]
            explanations.append(item['message']+(' Manual removal retained.' if item.get('manual_removal') else ' '+ '; '.join(reasons)))
        return (f'Draft schedule remains incomplete: {uncovered} uncovered, {lead} missing Lead of Day, '
                f'{double} double-coverage gap(s). Review the constraints before publication. '+ ' '.join(explanations))
    shortfalls = [d for row in result.get('results', ()) for d in row.get('allocation', {}).get('diagnostics', ()) if d.get('code')=='ALLOCATION_SHORTFALL']
    allocation_note = (' Allocation shortfalls: '+ '; '.join(f"{d.get('employee_name', d['employee_id'])}: {d['assigned_shifts']}/{d['target_shifts']}" for d in shortfalls)+'. Targets do not block approval.') if shortfalls else ''
    notes = [note['message'] for row in result.get('results', ())
             for note in row.get('allocation', {}).get('management_explanations', ())]
    allocation_note += (' '+ ' '.join(notes[:3])) if notes else ''
    action = 'regenerated' if regenerated else ('generated' if result.get('created') else 'already exists')
    return (f'Draft schedule {action}. Diagnostics: {uncovered} uncovered, '
            f'{lead} Lead of Day, {double} double-coverage warning(s).'+allocation_note)


@router.post('/automation/generate')
def generate_automation_page(
    request: Request, _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(generate_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    try:
        result = manual_generate_draft_schedule(db, principal=principal)
        db.commit()
        destination = f'/v2/scheduling/week?period_id={result["primary_period_id"]}'
        message=_generation_message(result)
        return _form_back(destination, **({'error':message} if any(r.get('validation_status')=='INCOMPLETE' for r in result.get('results',())) else {'message':message}))
    except (SchedulingValidationError, SchedulingConflict, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _form_back('/v2/scheduling/automation', error=str(exc))


@router.get('/periods/{period_id}/review')
def review_period_page(
    period_id: int, _feature: Principal = Depends(feature_access),
    _principal: Principal = Depends(review_access), db: Session = Depends(get_db),
):
    period = db.get(SchedulePeriod, period_id)
    if period is None or period.status != SchedulePeriodStatus.DRAFT:
        raise HTTPException(status_code=404, detail='Draft schedule period not found.')
    return RedirectResponse(f'/v2/scheduling/week?period_id={period.id}', status_code=303)


@router.post('/periods/{period_id}/regenerate')
def regenerate_period_page(
    period_id: int, request: Request, _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(generate_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    try:
        diagnostics = regenerate_period(db, principal=principal, schedule_period_id=period_id)
        db.commit()
        result = {'created': True, 'results': [diagnostics]}
        return _form_back(
            f'/v2/scheduling/week?period_id={period_id}',
            **({'error':_generation_message(result,regenerated=True)} if diagnostics.get('validation_status')=='INCOMPLETE'
               else {'message':_generation_message(result,regenerated=True)}),
        )
    except (SchedulingValidationError, SchedulingConflict, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _form_back(f'/v2/scheduling/week?period_id={period_id}', error=str(exc))


@router.post('/automation/regenerate-horizon')
def regenerate_horizon_page(
    request: Request, _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(generate_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    from app.services.v2_scheduling_horizon_service import regenerate_schedule_horizon
    try:
        today = datetime.now(ZoneInfo(organization_policy(db).timezone_name)).date()
        ids = list(db.scalars(select(SchedulePeriod.id).where(
            SchedulePeriod.status == SchedulePeriodStatus.DRAFT,
            SchedulePeriod.is_historical.is_(False), SchedulePeriod.cleared_at.is_(None),
            SchedulePeriod.generated_at.is_not(None), SchedulePeriod.week_start_date > today)))
        result = regenerate_schedule_horizon(db,principal=principal,period_ids=ids,planning_date=today)
        db.commit()
        qualification = (' (bounded repair; further improvement may exist beyond the change budget)'
                         if result.get('optimality_scope')=='BOUNDED_REPAIR' else
                         (' (valid solution; further optimization may be possible)' if result['status']=='FEASIBLE' else ''))
        notes = ' '.join(n['message'] for n in result.get('management_explanations',[])[:3])
        return _form_back('/v2/scheduling/automation',message=f"Regenerated {len(ids)} draft weeks together. {len(result.get('changes',[]))} assignment changes.{qualification} {notes}")
    except (SchedulingValidationError,SchedulingConflict,PermissionError,SQLAlchemyError) as exc:
        db.rollback()
        return _form_back('/v2/scheduling/automation',error=str(exc))


@router.post('/automation')
def save_automation_page(request: Request, weekly_approval_hours: Decimal = Form(...),
    schedule_length_weeks: int = Form(...), replenish_at_weeks: int = Form(...), generate_days_before_end: int = Form(7),
    publish_days_before_end: int = Form(3), publication_local_time: time = Form(time(9)),
    timezone_name: str = Form(...), active: bool = Form(False), _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(automation_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf)):
    try:
        update_organization_policy(db, principal=principal, weekly_approval_hours=weekly_approval_hours,
            schedule_length_weeks=schedule_length_weeks, replenish_at_weeks=replenish_at_weeks, generate_days_before_end=generate_days_before_end,
            publish_days_before_end=publish_days_before_end, publication_local_time=publication_local_time,
            timezone_name=timezone_name, active=active)
        db.commit(); return _form_back('/v2/scheduling/automation', message='Automation settings saved.')
    except (SchedulingValidationError, ValueError) as exc:
        db.rollback(); return _form_back('/v2/scheduling/automation', error=str(exc))


@router.post('/periods/{period_id}/hold')
def hold_period_page(period_id: int, request: Request, held: bool = Form(...), reason: str = Form(''),
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(automation_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf)):
    try:
        set_publication_hold(db, principal=principal, schedule_period_id=period_id, held=held, reason=reason)
        db.commit(); return _form_back('/v2/scheduling/automation', message='Publication hold updated.')
    except (SchedulingValidationError, SchedulingConflict) as exc:
        db.rollback(); return _form_back('/v2/scheduling/automation', error=str(exc))


@router.post('/shifts/{shift_id}/lock-form')
def lock_shift_form(shift_id: int, request: Request, locked: bool = Form(...), reason: str = Form(''),
    return_start: str = Form(''), _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(edit_shift_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf)):
    try:
        set_manual_lock(db, principal=principal, shift_id=shift_id, locked=locked, reason=reason)
        db.commit(); path = '/v2/scheduling/week' + (f'?start={quote(return_start)}' if return_start else '')
        return RedirectResponse(path, status_code=303)
    except (SchedulingValidationError, SchedulingConflict) as exc:
        db.rollback(); return _form_back('/v2/scheduling/week', error=str(exc))


@router.post('/shifts/{shift_id}/lead-of-day')
def set_lead_of_day_form(
    shift_id: int, request: Request, return_start: str = Form(''),
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(preferences_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf),
):
    try:
        set_lead_of_day(db, principal=principal, shift_id=shift_id)
        db.commit()
        path = '/v2/scheduling/week' + (f'?start={quote(return_start)}' if return_start else '')
        return RedirectResponse(path, status_code=303)
    except (SchedulingValidationError, SchedulingConflict) as exc:
        db.rollback()
        return _form_back('/v2/scheduling/week', error=str(exc))




class DailyLeadPayload(BaseModel):
    expected_version: int = Field(gt=0)
    assigned: bool


@router.post('/api/periods/{schedule_period_id}/shifts/{shift_id}/daily-lead')
def daily_lead_api(schedule_period_id:int,shift_id:int,payload:DailyLeadPayload,request:Request,
    _feature:Principal=Depends(feature_access),principal:Principal=Depends(edit_shift_access),
    db:Session=Depends(get_db),_csrf:None=Depends(verify_csrf)):
    from app.services.scheduling_daily_lead_service import assign_daily_lead
    try:
        scope=resolve_request_store_scope(request,db,principal)
        result=assign_daily_lead(db,principal=principal,period_id=schedule_period_id,shift_id=shift_id,
            expected_version=payload.expected_version,assigned=payload.assigned,
            allowed_store_ids=tuple(row.id for row in list_authorized_stores(db,principal)),
            selected_store_ids=scope.store_ids)
        message='Lead of the Day assigned.' if payload.assigned else 'Lead removed.'
        if result['lead_gap']:message+=' Lead coverage is required for '+result['date']+'.'
        if result['revised']:message+=' Saved in an unpublished draft; the published schedule is unchanged.'
        db.commit()
        return dict(kind='success',save_outcome='local_saved',message=message,**result)
    except (SchedulingValidationError,SchedulingConflict,PermissionError,SQLAlchemyError) as exc:
        db.rollback()
        return _publication_error_response(exc)


@router.post('/shifts/{shift_id}/double-coverage')
def set_double_coverage_form(
    shift_id: int, request: Request, employee_id: int = Form(...), return_start: str = Form(''),
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(preferences_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf),
):
    try:
        override_double_coverage_employee(
            db, principal=principal, shift_id=shift_id, employee_id=employee_id)
        db.commit()
        path = '/v2/scheduling/week' + (f'?start={quote(return_start)}' if return_start else '')
        return RedirectResponse(path, status_code=303)
    except (SchedulingValidationError, SchedulingConflict) as exc:
        db.rollback()
        return _form_back('/v2/scheduling/week', error=str(exc))


@router.get('/my-schedule')
def my_schedule_page(request: Request, _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(own_schedule_access), db: Session = Depends(get_db)):
    employee = db.execute(select(Employee).where(Employee.principal_id == principal.id)).scalar_one_or_none()
    if employee is None: raise HTTPException(status_code=409, detail='Account is not linked to an employee.')
    if not employee.active:
        raise HTTPException(status_code=403)
    today = datetime.now(PORTAL_TIMEZONE).date()
    raw_start = request.query_params.get('start', '').strip()
    try:
        selected = date.fromisoformat(raw_start) if raw_start else today
    except ValueError as exc:
        raise HTTPException(status_code=422, detail='Choose a valid schedule date.') from exc
    week_start = selected - timedelta(days=(selected.weekday() + 1) % 7)
    range_end = week_start + timedelta(days=6)
    from app.services.employee_schedule_service import company_published_assignments
    from app.models import StoreSpecialHour
    shifts = company_published_assignments(db, start_date=week_start, end_date=range_end)
    stores = list(db.scalars(select(Store).where(or_(
        Store.active.is_(True), Store.id.in_({s.store_id for s in shifts})
    )).order_by(Store.name)))
    employees = {row.id: row for row in db.scalars(select(Employee).order_by(Employee.full_name))}
    coworkers = [row for row in employees.values() if row.id != employee.id
                 and is_scheduling_candidate(row) and row.principal_id is not None]
    hours = list(db.scalars(select(StoreSpecialHour).where(
        StoreSpecialHour.active.is_(True), StoreSpecialHour.calendar_date.between(week_start, range_end))))
    transfers = list(db.scalars(select(ShiftTransferRequest).where(or_(
        ShiftTransferRequest.from_employee_id == employee.id,
        ShiftTransferRequest.to_employee_id == employee.id,
    )).order_by(ShiftTransferRequest.created_at.desc(), ShiftTransferRequest.id.desc()).limit(100)))
    transfer_shifts = {s.id: s for s in db.scalars(select(ScheduleShift).where(
        ScheduleShift.id.in_({sid for r in transfers for sid in (r.shift_id,r.counterpart_shift_id) if sid})))}
    from app.v2.employee_schedule_presentation import employee_week_view
    view = employee_week_view(employee=employee, shifts=shifts, stores=stores,
        employees=employees, days=[week_start + timedelta(days=n) for n in range(7)], today=today,
        requests_enabled=__import__('app.config', fromlist=['settings']).settings.scheduling_employee_requests_enabled,
        permission_flags=request.state.permission_flags, special_hours=hours, now_time=datetime.now(PORTAL_TIMEZONE).strftime('%H:%M'))
    return request.app.state.templates.TemplateResponse('v2/scheduling/my_schedule.html', _simple_page_context(
        request, principal, employee_week=view, page=V2Page('scheduling/my-schedule', 'Schedule',
        'Published company schedule across all locations.', route_path='/v2/scheduling/my-schedule',
        badge='Employee', active_prefix='/v2/scheduling/my-schedule'), employee=employee, shifts=shifts,
        stores=stores, employees=employees, coworkers=coworkers,
        days=[week_start + timedelta(days=n) for n in range(7)],
        hours={(h.store_id, h.calendar_date): h for h in hours},
        transfers=transfers, transfer_shifts=transfer_shifts,
        store_by_id={row.id: row for row in db.scalars(select(Store))},
        week_start=week_start, previous_week=week_start - timedelta(days=7),
        next_week=week_start + timedelta(days=7), range_end=range_end,
        request_keys={s.id: {'offer':str(__import__('uuid').uuid4()), 'swap':str(__import__('uuid').uuid4())} for s in shifts},
        requests_enabled=__import__('app.config',fromlist=['settings']).settings.scheduling_employee_requests_enabled,
        today=today, hide_preview_banner=True, scope_caption='Schedule scope',
        store_scope_label='All locations · Published'), headers={'Cache-Control': 'no-store'})



def _request_reply(db, request, principal, row):
    from app.config import settings
    from app.services.scheduling_operational_exception_service import can_override
    ids=[sid for sid in (row.shift_id,row.counterpart_shift_id) if sid]
    shift_rows=db.execute(select(ScheduleShift,SchedulePeriod.version).join(SchedulePeriod).where(ScheduleShift.id.in_(ids))).all()
    shifts={s.id:s for s,version in shift_rows};versions={s.id:version for s,version in shift_rows}
    employees={e.id:e for e in db.scalars(select(Employee).where(Employee.id.in_({row.from_employee_id,row.to_employee_id}|{s.employee_id for s in shifts.values() if s.employee_id})))}
    employee=db.scalar(select(Employee).where(Employee.principal_id==principal.id))
    stores={sid:db.get(Store,sid) for sid in {s.store_id for s in shifts.values()}}
    html=request.app.state.templates.env.get_template('v2/scheduling/_employee_request.html').render(
        request=request,row=row,employee=employee,employees=employees,
        transfer_shifts=shifts,store_by_id=stores,requests_enabled=settings.scheduling_employee_requests_enabled)
    return dict(ok=True,request_id=row.id,status=row.status.value,updated_at=row.updated_at.isoformat(),
        invalidated=bool(row.invalidated_at),reason=row.resolution_reason,
        warnings=row.policy_warnings or [],request_html=html,
        existing_hours=row.existing_scheduled_hours,shift_hours=row.shift_hours,
        resulting_hours=row.resulting_scheduled_hours,threshold=row.approval_threshold_hours,
        amount_over=row.amount_over_threshold,
        assignments=[dict(id=s.id,period_version=versions[s.id],employee_id=s.employee_id,employee_name=employees[s.employee_id].full_name,
            is_shift_lead=s.is_shift_lead, own=bool(employee and s.employee_id==employee.id)) for s in shifts.values()]
            if row.status==ShiftTransferStatus.COMPLETED else [])


def _employee_result(db,request,principal,row,return_start=''):
    if 'application/json' in request.headers.get('accept',''):
        return _request_reply(db,request,principal,row)
    path='/v2/scheduling/my-schedule'
    if return_start:
        try:path+='?start='+date.fromisoformat(return_start).isoformat()
        except ValueError:pass
    return _form_back(path,message=row.resolution_reason or row.status.value.replace('_',' ').capitalize())


@router.post('/my-schedule/transfers')
def create_transfer_form(request: Request, shift_id: int = Form(...), to_employee_id: int | None = Form(None),
    counterpart_shift_id: int | None = Form(None), operation_key: str | None = Form(None),return_start: str=Form(''),
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(transfer_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf)):
    try:
        row=create_transfer_request(db,principal=principal,shift_id=shift_id,to_employee_id=to_employee_id,
            counterpart_shift_id=counterpart_shift_id,operation_key=operation_key)
        result=_employee_result(db,request,principal,row,return_start);db.commit();return result
    except (SchedulingValidationError,SchedulingConflict,PermissionError,SQLAlchemyError) as exc:
        db.rollback()
        if 'application/json' in request.headers.get('accept',''):return _error_response(exc)
        return _form_back('/v2/scheduling/my-schedule',error=str(exc))


@router.post('/my-schedule/transfers/{request_id}/respond')
def respond_transfer_form(request_id:int,request:Request,accept:bool=Form(...),return_start:str=Form(''),
    _feature: Principal=Depends(feature_access),principal:Principal=Depends(transfer_access),
    db:Session=Depends(get_db),_csrf:None=Depends(verify_csrf)):
    try:
        row=respond_to_transfer(db,principal=principal,request_id=request_id,accept=accept)
        result=_employee_result(db,request,principal,row,return_start);db.commit();return result
    except (SchedulingValidationError,SchedulingConflict,PermissionError,SQLAlchemyError) as exc:
        db.rollback()
        if 'application/json' in request.headers.get('accept',''):return _error_response(exc)
        return _form_back('/v2/scheduling/my-schedule',error=str(exc))


@router.post('/api/transfers/{request_id}/cancel')
@router.post('/my-schedule/transfers/{request_id}/cancel')
def cancel_request_form(request_id:int,request:Request,return_start:str=Form(''),
    _feature:Principal=Depends(feature_access),principal:Principal=Depends(transfer_access),
    db:Session=Depends(get_db),_csrf:None=Depends(verify_csrf)):
    try:
        row=cancel_request(db,principal=principal,request_id=request_id)
        result=_employee_result(db,request,principal,row,return_start);db.commit();return result
    except (SchedulingValidationError,SchedulingConflict,PermissionError,SQLAlchemyError) as exc:
        db.rollback()
        if 'application/json' in request.headers.get('accept',''):return _error_response(exc)
        return _form_back('/v2/scheduling/my-schedule',error=str(exc))


@router.post('/api/swap-options')
def swap_options_api(payload:TransferCreatePayload,request:Request,
    _feature:Principal=Depends(feature_access),principal:Principal=Depends(transfer_access),
    db:Session=Depends(get_db),_csrf:None=Depends(verify_csrf)):
    try:return {'options':swap_options(db,principal=principal,shift_id=payload.shift_id)}
    except (SchedulingValidationError,SchedulingConflict,PermissionError) as exc:return _error_response(exc)


@router.get('/api/request-status')
def employee_request_status(_feature:Principal=Depends(feature_access),
    principal:Principal=Depends(own_schedule_access),db:Session=Depends(get_db)):
    employee=db.scalar(select(Employee).where(Employee.principal_id==principal.id,Employee.active.is_(True)))
    if employee is None:raise HTTPException(status_code=403)
    rows=db.execute(select(ShiftTransferRequest.id,ShiftTransferRequest.status,ShiftTransferRequest.updated_at).where(or_(
        ShiftTransferRequest.from_employee_id==employee.id,ShiftTransferRequest.to_employee_id==employee.id))
        .order_by(ShiftTransferRequest.created_at.desc(),ShiftTransferRequest.id.desc()).limit(100)).all()
    return JSONResponse({'requests':[{'id':r.id,'state':r.status.value+':'+r.updated_at.isoformat()} for r in rows]},headers={'Cache-Control':'no-store'})


@router.get('/api/transfers/{request_id}')
def employee_request_detail(request_id:int,request:Request,_feature:Principal=Depends(feature_access),
    principal:Principal=Depends(own_schedule_access),db:Session=Depends(get_db)):
    employee=db.scalar(select(Employee).where(Employee.principal_id==principal.id,Employee.active.is_(True)))
    row=db.get(ShiftTransferRequest,request_id)
    if not employee or not row or employee.id not in (row.from_employee_id,row.to_employee_id):raise HTTPException(status_code=403)
    return JSONResponse(__import__('fastapi.encoders',fromlist=['jsonable_encoder']).jsonable_encoder(
        _request_reply(db,request,principal,row)),headers={'Cache-Control':'no-store'})


@router.get('/transfer-approvals')
def transfer_approvals_page(request: Request, _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(transfer_approval_access), db: Session = Depends(get_db)):
    rows = list(db.execute(select(ShiftTransferRequest).where(
        ShiftTransferRequest.status == ShiftTransferStatus.PENDING_MANAGER)
        .order_by(ShiftTransferRequest.created_at)).scalars())
    employees = {row.id: row for row in db.execute(select(Employee)).scalars()}
    shifts = {row.id: row for row in db.execute(select(ScheduleShift).where(
        ScheduleShift.id.in_([sid for r in rows for sid in (r.shift_id,r.counterpart_shift_id) if sid] or (-1,)))).scalars()}
    stores = {row.id: row for row in db.execute(select(Store)).scalars()}
    return request.app.state.templates.TemplateResponse('v2/scheduling/transfer_approvals.html', _simple_page_context(
        request, principal, page=V2Page('scheduling/transfer-approvals', 'Transfer Approvals',
        'Review accepted transfers and swaps requiring hour approval or an Owner exception.', route_path='/v2/scheduling/transfer-approvals',
        badge='Admin only', active_prefix='/v2/scheduling/transfer-approvals'), rows=rows,
        employees=employees, shifts=shifts, stores=stores))


@router.post('/transfer-approvals/{request_id}')
def review_transfer_form(request_id: int, request: Request, approve: bool = Form(...), note: str = Form(''),
    operational_override:bool=Form(False),override_pto:bool=Form(False),
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(transfer_approval_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf)):
    try:
        review_transfer(db, principal=principal, request_id=request_id, approve=approve, note=note,
            operational_override=operational_override,override_pto=override_pto)
        db.commit(); return _form_back('/v2/scheduling/transfer-approvals',
                                       message='Shift request approved.' if approve else 'Shift request rejected.')
    except (SchedulingValidationError, SchedulingConflict, PermissionError) as exc:
        db.rollback(); return _form_back('/v2/scheduling/transfer-approvals', error=str(exc))


@router.get('/week')
@measured('scheduling_route')
def week_board_page(
    request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(board_access),
    db: Session = Depends(get_db),
):
    from app.services.v2_scheduling_lead_duty_service import business_today
    schedule_period_id = _requested_period_id(request)
    explicit_period = _authorize_explicit_period(
        db, principal=principal, schedule_period_id=schedule_period_id)
    week_start = explicit_period.week_start_date if explicit_period else _requested_week(request, today=business_today(db))
    scope = resolve_request_store_scope(request, db, principal)
    authorized = list_authorized_stores(db, principal)
    board = serialize_week_board(
        db,
        week_start=week_start,
        selected_store_ids=scope.store_ids,
        all_authorized_store_ids=tuple(row.id for row in authorized),
        permission_flags=getattr(request.state, 'permission_flags', {}) or {},
        principal=principal,
        schedule_period_id=schedule_period_id,
        historical_admin=principal.active and principal.role == Role.ADMIN,
        removal_admin=principal.active and principal.role in (Role.ADMIN, Role.MANAGER, Role.LEAD),
        historical_edit=request.query_params.get("history") == "edit",
        include_former=request.query_params.get("include_former") == "true",
    )
    db.commit()
    context = {
        'request': request,
        'principal': principal,
        'page': V2Page(
            slug='scheduling/week',
            label='Schedule Board',
            description='Build and review the weekly staff schedule.',
            route_path='/v2/scheduling/week',
            badge='V2 Scheduling',
            active_prefix='/v2/scheduling/week',
        ),
        'navigation': _visible_navigation(request),
        **_scope_context(scope, authorized),
        'board': board,
        'today_week_start': normalize_week_start(business_today(db)).isoformat(),
        'message': request.query_params.get('message', ''),
        'error': request.query_params.get('error', ''),
    }
    from app.services.v2_scheduling_prebeta_service import publication_status
    from app.services.v2_scheduling_lead_duty_service import business_today
    context['continuity'] = publication_status(db, today=business_today(db))
    return request.app.state.templates.TemplateResponse('v2/scheduling/week.html', context)


@router.get('/api/manual-edit-session')
def manual_edit_session_status(request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(edit_shift_access)):
    from app.security.manual_scheduling_session import acknowledged
    return JSONResponse({'acknowledged': acknowledged(request)}, headers={'Cache-Control': 'no-store'})


@router.post('/api/manual-edit-session')
def acknowledge_manual_edit_session(request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(edit_shift_access),
    _csrf: None = Depends(verify_csrf)):
    from app.security.manual_scheduling_session import set_acknowledgement
    response = JSONResponse({'acknowledged': True}, headers={'Cache-Control': 'no-store'})
    set_acknowledgement(response, request)
    return response


@router.get('/api/calendar-weeks')
def calendar_weeks_api(
    request: Request,
    start: date,
    end: date,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(board_access),
    db: Session = Depends(get_db),
):
    from app.services.v2_scheduling_calendar_service import calendar_week_statuses
    # Apply the same store-scope validation as the board. Period publication is
    # global, never inferred from assignments within a filtered store view.
    resolve_request_store_scope(request, db, principal)
    try:
        weeks = calendar_week_statuses(db, start=start, end=end)
    except (ValueError, OverflowError) as exc:
        raise HTTPException(status_code=422, detail='Choose a valid calendar range of at most 63 days.') from exc
    return JSONResponse({'weeks': weeks}, headers={'Cache-Control': 'no-store'})


@router.get('/api/board')
def board_api(
    request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(board_access),
    db: Session = Depends(get_db),
):
    board = _board(request, db, principal)
    db.commit()
    return board


@router.post('/api/shifts/{shift_id}/attendance', status_code=201)
def record_attendance_api(
    shift_id: int,
    payload: AttendanceEventPayload,
    request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(attendance_access),
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    try:
        shift = db.get(ScheduleShift, shift_id)
        if shift is None:
            raise SchedulingValidationError('Scheduled shift not found.')
        scope = resolve_request_store_scope(request, db, principal)
        from app.services.scheduling_shift_lead_service import has_shift_lead_permission
        temporary = has_shift_lead_permission(db, principal=principal,
            permission_key='scheduling.attendance.record', shift=shift)
        if shift.store_id not in scope.store_ids and not temporary:
            raise PermissionError('This shift is outside your authorized store scope.')
        from app.services.v2_scheduling_exception_service import record_exception
        outcomes = record_exception(
            db, principal=principal, shift_id=shift_id,
            commitment_employee_id=payload.commitment_employee_id,
            commitment_owner_principal_id=payload.commitment_owner_principal_id,
            actual_employee_id=payload.actual_employee_id, actual_event_at=payload.actual_event_at,
            event_type=payload.event_type, event_at=payload.event_at,
            replacement_employee_id=payload.replacement_employee_id,
            note=payload.note,
            coverage_start_time=payload.coverage_start_time,
            coverage_end_time=payload.coverage_end_time,
            coverage_break_minutes=payload.coverage_break_minutes,
            lead_designation=payload.lead_designation,
            replace_existing=payload.replace_existing,
            cancel_coverage=payload.cancel_coverage,
            operational_override=payload.operational_override,override_pto=payload.override_pto,
            override_store_restriction=payload.override_store_restriction,
            override_reason=payload.override_reason,
            today=datetime.now(tz=PORTAL_TIMEZONE).date(), ip=get_client_ip(request),
        )
        result = _success_response(
            db, request, principal,
            message='Call-out and coverage saved.',
            week_start=shift.shift_date,
            shift_id=shift.id,
        )
        outcome = outcomes[-1] if outcomes else None
        result['attendance_event_id'] = outcome.event.id if outcome else None
        result['attendance_warnings'] = [warning for row in outcomes for warning in row.warnings]
        replacement_id = payload.commitment_employee_id
        if replacement_id is None and payload.event_type in {
                AttendanceEventType.CALLED_OUT, AttendanceEventType.LATE,
                AttendanceEventType.LEFT_EARLY, AttendanceEventType.NO_CALL_NO_SHOW}:
            replacement_id = payload.replacement_employee_id
        if replacement_id:
            from app.services.v2_scheduling_exception_service import commitment_eligibility
            evaluation = commitment_eligibility(
                db, shift, replacement_id,
                start_time=payload.coverage_start_time,
                end_time=payload.coverage_end_time,
                unpaid_break_minutes=payload.coverage_break_minutes,
            )
            result['coverage_warnings'] = [
                {'code': reason.code, 'message': reason.message} for reason in evaluation.reasons
            ]
        result['resulting_hours'] = (
            str(outcome.resulting_hours) if outcome and outcome.resulting_hours is not None else None)
        result['approval_threshold_hours'] = (
            str(outcome.approval_threshold_hours)
            if outcome and outcome.approval_threshold_hours is not None else None)
        db.commit()
        return result
    except (SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _error_response(exc)


@router.get('/api/shifts/{shift_id}/coverage-candidates')
def coverage_candidates_api(shift_id: int, request: Request,
    coverage_start_time: time | None = None, coverage_end_time: time | None = None,
    coverage_break_minutes: int | None = None,
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(attendance_access),
    db: Session = Depends(get_db)):
    from app.services.v2_scheduling_exception_service import commitment_eligibility
    shift = db.get(ScheduleShift, shift_id)
    scope = resolve_request_store_scope(request, db, principal)
    if shift is None or shift.store_id not in scope.store_ids:
        raise HTTPException(status_code=403)
    from app.services.v2_scheduling_exception_service import _authorize
    try:
        _authorize(db, principal, shift, acquire_mutation_lock=False)
    except PermissionError:
        raise HTTPException(status_code=403)
    candidates = []
    for employee in db.scalars(select(Employee).where(Employee.active.is_(True)).order_by(Employee.full_name)):
        if employee.id == shift.employee_id:
            continue
        try:
            result = commitment_eligibility(db, shift, employee.id,
                start_time=coverage_start_time, end_time=coverage_end_time,
                unpaid_break_minutes=coverage_break_minutes)
        except SchedulingValidationError as exc:
            return _error_response(exc)
        if result.eligible:
            candidates.append({'id': employee.id, 'name': employee.full_name,
                'warnings': [{'code': reason.code, 'message': reason.message}
                             for reason in result.reasons]})
    owners = [{'id': owner.id, 'name': owner.username} for owner in db.scalars(
        select(PrincipalModel).where(PrincipalModel.active.is_(True),
            PrincipalModel.role == 'ADMIN').order_by(PrincipalModel.username))]
    return {'candidates': candidates, 'owners': owners}


@router.post('/api/coverage-commitments/{commitment_id}/void')
def cancel_coverage_commitment_api(commitment_id: int, payload: OptionalCorrectionPayload, request: Request,
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(attendance_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf)):
    from app.models import ScheduleCoverageCommitment
    from app.services.v2_scheduling_exception_service import cancel_commitment
    try:
        row = db.get(ScheduleCoverageCommitment, commitment_id)
        if row is None:
            raise SchedulingValidationError('Commitment not found.')
        shift = db.get(ScheduleShift, row.schedule_shift_id)
        scope = resolve_request_store_scope(request, db, principal)
        if shift.store_id not in scope.store_ids:
            raise PermissionError('This shift is outside your authorized store scope.')
        cancel_commitment(db, principal=principal, commitment_id=commitment_id, reason=payload.reason)
        result = _success_response(db, request, principal, message='Coverage canceled.',
                                  week_start=shift.shift_date, shift_id=shift.id)
        db.commit(); return result
    except (SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback(); return _error_response(exc)


@router.post('/api/attendance/{event_id}/void')
def void_attendance_api(
    event_id: int,
    payload: OptionalCorrectionPayload,
    request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(attendance_access),
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    try:
        existing = db.get(ScheduleAttendanceEvent, event_id)
        if existing is None:
            raise SchedulingValidationError('Attendance event not found.')
        shift = db.get(ScheduleShift, existing.schedule_shift_id)
        scope = resolve_request_store_scope(request, db, principal)
        if shift.store_id not in scope.store_ids:
            raise PermissionError('This shift is outside your authorized store scope.')
        event = void_attendance_event(
            db, principal=principal, event_id=event_id,
            reason=payload.reason, ip=get_client_ip(request))
        result = _success_response(
            db, request, principal,
            message='Attendance outcome voided; audit history was preserved.',
            week_start=shift.shift_date,
            shift_id=shift.id,
        )
        db.commit()
        return result
    except (SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _error_response(exc)


@router.get('/api/store-shifts')
def store_shifts_api(
    request: Request,
    include_inactive: bool = False,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(view_store_shift_access),
    db: Session = Depends(get_db),
):
    rows = _store_shift_list(db, request, principal, include_inactive=include_inactive)
    db.commit()
    return _store_shift_success(
        message='Store Shifts loaded.', store_shifts=rows,
        save_outcome=SaveOutcome.NOTHING_SAVED,
    )


@router.post('/api/store-shifts', status_code=201)
def create_store_shift_api(
    payload: StoreShiftPayload,
    request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(manage_store_shift_access),
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    try:
        scope = resolve_request_store_scope(request, db, principal)
        row = create_store_shift(
            db, principal=principal, values=_store_shift_values(payload),
            allowed_store_ids=scope.store_ids, ip=get_client_ip(request),
        )
        result = _store_shift_success(
            message='Store Shift created.', store_shift_id=row.id,
            store_shifts=_store_shift_list(db, request, principal, include_inactive=True),
        )
        db.commit()
        return result
    except (SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _error_response(exc)


@router.patch('/api/store-shifts/{store_shift_id}')
def update_store_shift_api(
    store_shift_id: int,
    payload: StoreShiftPayload,
    request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(manage_store_shift_access),
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    try:
        scope = resolve_request_store_scope(request, db, principal)
        row = update_store_shift(
            db, principal=principal, store_shift_id=store_shift_id,
            values=_store_shift_values(payload), allowed_store_ids=scope.store_ids,
            ip=get_client_ip(request),
        )
        result = _store_shift_success(
            message='Store Shift updated.', store_shift_id=row.id,
            store_shifts=_store_shift_list(db, request, principal, include_inactive=True),
        )
        db.commit()
        return result
    except (SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _error_response(exc)


@router.post('/api/store-shifts/{store_shift_id}/copy', status_code=201)
def copy_store_shift_api(
    store_shift_id: int,
    payload: StoreShiftCopyPayload,
    request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(manage_store_shift_access),
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    try:
        scope = resolve_request_store_scope(request, db, principal)
        row = copy_store_shift(
            db, principal=principal, store_shift_id=store_shift_id,
            destination_store_id=payload.destination_store_id, label=payload.label,
            allowed_store_ids=scope.store_ids, ip=get_client_ip(request),
        )
        result = _store_shift_success(
            message='Store Shift copied.', store_shift_id=row.id,
            store_shifts=_store_shift_list(db, request, principal, include_inactive=True),
        )
        db.commit()
        return result
    except (SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _error_response(exc)


@router.post('/api/store-shifts/reorder')
def reorder_store_shifts_api(
    payload: StoreShiftReorderPayload,
    request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(manage_store_shift_access),
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    try:
        scope = resolve_request_store_scope(request, db, principal)
        reorder_store_shifts(
            db, principal=principal, ordered_ids=tuple(payload.ordered_ids),
            allowed_store_ids=scope.store_ids, ip=get_client_ip(request),
        )
        result = _store_shift_success(
            message='Store Shifts reordered.',
            store_shifts=_store_shift_list(db, request, principal, include_inactive=True),
        )
        db.commit()
        return result
    except (SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _error_response(exc)


@router.post('/api/periods', status_code=201)
def create_period_api(
    payload: DraftCreatePayload,
    request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(create_draft_access),
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    try:
        row = create_draft_period(
            db, principal=principal, week_start=normalize_week_start(payload.week_start_date),
            notes=payload.notes, ip=get_client_ip(request),
        )
        response = _success_response(
            db, request, principal, message='Draft schedule created.', week_start=row.week_start_date,
        )
        db.commit()
        return response
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _error_response(exc)


def _assignment_owner_review(request, db, principal, payload, period_id):
    review = owner_schedule_review(db, principal, action=f'{request.method} {request.url.path}',
        fields=payload.model_dump(mode='json', exclude={'owner_confirmation'}),
        confirmation=payload.owner_confirmation)
    if review:
        from app.services.v2_scheduling_service import lock_scheduling
        lock_scheduling(db)
        period = db.get(SchedulePeriod, period_id)
        if period and not period.is_historical and period.status == SchedulePeriodStatus.DRAFT:
            return review, period, warning_snapshot(db, period)
    return None, None, []


def _finish_assignment_owner_review(db, review, period, before, shift_id):
    if review:
        after = db.scalars(select(ScheduleWarning).where(ScheduleWarning.schedule_period_id == period.id,
            ScheduleWarning.warning_type.in_(REVIEWED_WARNING_TYPES))).all()
        review.compare(before, after)
        review.finish(db, entity_type='schedule_shift', entity_id=shift_id)


class BoardAssignmentPayload(BaseModel):
    action: Literal['create', 'move', 'remove', 'undo']
    expected_version: int = Field(gt=0)
    employee_id: int | None = Field(default=None, gt=0)
    shift_date: date | None = None
    shift_id: int | None = Field(default=None, gt=0)
    store_id: int | None = Field(default=None, gt=0)
    training: bool = False
    undo_audit_id: int | None = Field(default=None, gt=0)


@router.post('/api/periods/{schedule_period_id}/board-assignment')
def edit_board_assignment_api(
    schedule_period_id: int, payload: BoardAssignmentPayload, request: Request,
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(edit_shift_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf),
):
    from app.services.scheduling_board_edit_service import BoardBusy, UNDO_WINDOW_SECONDS, edit_board_assignment

    try:
        if payload.action in ('create', 'move') and (payload.employee_id is None or payload.shift_date is None):
            raise SchedulingValidationError('Choose an employee and date.')
        if payload.action in ('move', 'remove') and payload.shift_id is None:
            raise SchedulingValidationError('Choose an assignment.')
        if payload.action == 'create' and (payload.shift_id is not None or payload.store_id is None):
            raise SchedulingValidationError('Choose a location for this assignment.')
        if payload.action == 'undo' and payload.undo_audit_id is None:
            raise SchedulingValidationError('Undo is no longer available.')
        scope = resolve_request_store_scope(request, db, principal)
        outcome, revised, audit_id = edit_board_assignment(db, principal=principal, period_id=schedule_period_id,
            expected_version=payload.expected_version, allowed_store_ids=scope.store_ids,
            authorized_store_ids=tuple(row.id for row in list_authorized_stores(db, principal)),
            action=payload.action, employee_id=payload.employee_id, day=payload.shift_date,
            shift_id=payload.shift_id, store_id=payload.store_id, training=payload.training, undo_audit_id=payload.undo_audit_id,
            ip=get_client_ip(request))
        messages = {'create': 'Assignment added.', 'move': 'Assignment moved.', 'remove': 'Assignment removed.',
                    'undo': 'Assignment restored.'}
        message = messages[payload.action]
        if revised:
            message += ' Saved in an unpublished draft for review.'
        response = _success_response(db, request, principal, message=message,
            week_start=db.get(SchedulePeriod, outcome.schedule_period_id).week_start_date,
            shift_id=outcome.shift_id if payload.action != 'remove' else None,
            response_period_id=outcome.schedule_period_id,
            fresh_warning_revision=(outcome.schedule_period_id, outcome.version))
        if audit_id is not None:
            response['undo'] = {'audit_id': audit_id, 'seconds': UNDO_WINDOW_SECONDS}
        db.commit()
        return response
    except BoardBusy as exc:
        db.rollback()
        return JSONResponse({'message': str(exc), 'save_outcome': 'nothing_saved'}, status_code=423)
    except DBAPIError as exc:
        db.rollback()
        if getattr(exc.orig, 'sqlstate', None) == '55P03':
            return JSONResponse({'message': 'Scheduling is busy with another change. Nothing was saved. Try again shortly.',
                'save_outcome': 'nothing_saved'}, status_code=423)
        return _error_response(exc)
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _error_response(exc)


@router.post('/api/periods/{schedule_period_id}/shifts', status_code=201)
def create_shift_api(
    schedule_period_id: int,
    payload: ShiftPayload,
    request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(edit_shift_access),
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    try:
        scope = resolve_request_store_scope(request, db, principal)
        review, review_period, baseline = _assignment_owner_review(
            request, db, principal, payload, schedule_period_id)
        outcome = create_shift(
            db, principal=principal, manual_edit=True, schedule_period_id=schedule_period_id,
            owner_review=review,
            expected_version=payload.expected_version, values=_shift_values(payload),
            allowed_store_ids=scope.store_ids,
            allow_hard_unavailability_override=_allow_hard_override(request, payload),
            override_reason=payload.override_reason,operational_override=payload.operational_override,
            override_pto=payload.override_pto, ip=get_client_ip(request),
            lead_designation=payload.lead_designation, reassign_lead_shift_id=payload.reassign_lead_shift_id,
        )
        _finish_assignment_owner_review(db, review, review_period, baseline, outcome.shift_id)
        period_week = db.get(ScheduleShift, outcome.shift_id).shift_date
        response = _success_response(
            db, request, principal,
            fresh_warning_revision=(outcome.schedule_period_id, outcome.version), message='Shift created.',
            week_start=normalize_week_start(period_week), shift_id=outcome.shift_id,
        )
        db.commit()
        return response
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _error_response(exc)


@router.patch('/api/periods/{schedule_period_id}/shifts/{shift_id}')
def update_shift_api(
    schedule_period_id: int,
    shift_id: int,
    payload: ShiftPayload,
    request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(edit_shift_access),
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    try:
        scope = resolve_request_store_scope(request, db, principal)
        had_coverage = False
        if request.headers.get('X-Scheduling-Response') == 'delta':
            from app.services.v2_scheduling_service import lock_scheduling
            from app.services.v2_scheduling_exception_service import effective_shift_segments
            # Keep the pre-edit card set stable until update_shift takes its
            # period lock. A change can remove the last linked coverage card.
            lock_scheduling(db)
            previous_shift = db.get(ScheduleShift, shift_id)
            if previous_shift is not None and previous_shift.schedule_period_id == schedule_period_id:
                had_coverage = any(segment.is_coverage
                    for segment in effective_shift_segments(db, previous_shift))
        review, review_period, baseline = _assignment_owner_review(
            request, db, principal, payload, schedule_period_id)
        outcome = update_shift(
            db, principal=principal, schedule_period_id=schedule_period_id, shift_id=shift_id,
            owner_review=review,
            manual_edit=True,
            expected_version=payload.expected_version, values=_shift_values(payload),
            allowed_store_ids=scope.store_ids,
            allow_hard_unavailability_override=_allow_hard_override(request, payload),
            override_reason=payload.override_reason,operational_override=payload.operational_override,
            override_pto=payload.override_pto, ip=get_client_ip(request),
            lead_designation=payload.lead_designation, reassign_lead_shift_id=payload.reassign_lead_shift_id,
        )
        _finish_assignment_owner_review(db, review, review_period, baseline, outcome.shift_id)
        period_week = db.get(ScheduleShift, outcome.shift_id).shift_date
        if request.headers.get('X-Scheduling-Response') == 'delta' and not db.get(SchedulePeriod, schedule_period_id).is_historical:
            db.flush()
            snapshot = _board(request, db, principal, week_start=normalize_week_start(period_week),
                fresh_warning_revision=(outcome.schedule_period_id, outcome.version),
                mutation_shift_ids=None if had_coverage else (outcome.shift_id,))
            # The full serializer remains the correctness reference. This path
            # omits repeated grid/card structures and transmits only move state.
            if snapshot['period']['id'] != outcome.schedule_period_id:
                raise SchedulingConflict('The requested view is not the edited revision.')
            message = ('Assignment removed. The shift remains intentionally unfilled and locked against regeneration. Review coverage warnings.'
                       if payload.employee_id is None else 'Shift updated.')
            response = {'kind': 'success', 'message': message, 'save_outcome': 'local_saved',
                        'period_version': outcome.version}
            if 'shift_warning_states' in snapshot:
                delta = {key: snapshot[key] for key in (
                    'period','summary','labor','warnings','shifts','employees','shift_warning_states',
                    'actions','editable','mode','mode_label','requires_regeneration','optimization_notes')}
                delta.update(base_version=payload.expected_version,
                    layout_employee_ids=[row['id'] for row in snapshot['employees']], days=snapshot['week']['days'])
                response['delta'] = delta
            else:
                # Coverage changes the set of cards and employee rows, so it
                # needs the complete projection rather than a move-only delta.
                response.update(board=snapshot, summary=snapshot['summary'], labor=snapshot['labor'],
                    warnings=snapshot['warnings'], deleted_shift_id=None,
                    shift=next((row for row in snapshot['shifts'] if row['id'] == outcome.shift_id), None))
        else:
            response = _success_response(
                db, request, principal, message=('Assignment removed. The shift remains intentionally unfilled and locked against regeneration. Review coverage warnings.' if payload.employee_id is None else 'Shift updated.'),
                week_start=normalize_week_start(period_week), shift_id=outcome.shift_id,
                fresh_warning_revision=(outcome.schedule_period_id, outcome.version),
            )
        db.commit()
        return response
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _error_response(exc)


@router.post('/api/periods/{schedule_period_id}/store-shifts/{store_shift_id}/place', status_code=201)
def place_store_shift_api(
    schedule_period_id: int,
    store_shift_id: int,
    payload: StoreShiftPlacementPayload,
    request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(place_store_shift_access),
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    try:
        scope = resolve_request_store_scope(request, db, principal)
        current_board = _board(
            request, db, principal, week_start=normalize_week_start(payload.shift_date),
        )
        review, review_period, baseline = _assignment_owner_review(
            request, db, principal, payload, schedule_period_id)
        outcome = place_store_shift(
            db, manual_edit=True, principal=principal, schedule_period_id=schedule_period_id,
            owner_review=review,
            store_shift_id=store_shift_id, expected_version=payload.expected_version,
            lead_designation=payload.lead_designation,
            shift_date=payload.shift_date, employee_id=payload.employee_id,
            destination_store_id=payload.destination_store_id,
            allowed_store_ids=scope.store_ids,
            eligible_employee_ids=tuple(row['id'] for row in current_board['employees']),
            ip=get_client_ip(request),
        )
        _finish_assignment_owner_review(db, review, review_period, baseline, outcome.shift_id)
        response = _success_response(
            db, request, principal, message='Store Shift placed.',
            fresh_warning_revision=(outcome.schedule_period_id, outcome.version),
            week_start=normalize_week_start(payload.shift_date), shift_id=outcome.shift_id,
        )
        db.commit()
        return response
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _error_response(exc)


@router.delete('/api/periods/{schedule_period_id}/shifts/{shift_id}')
def delete_shift_api(
    schedule_period_id: int,
    shift_id: int,
    payload: DeleteShiftPayload,
    request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(delete_shift_access),
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    try:
        shift = db.execute(select(ScheduleShift).where(
            ScheduleShift.id == shift_id, ScheduleShift.schedule_period_id == schedule_period_id
        )).scalar_one_or_none()
        if shift is None:
            raise SchedulingValidationError('Shift not found in this schedule.')
        week_start = normalize_week_start(shift.shift_date)
        scope = resolve_request_store_scope(request, db, principal)
        review, review_period, baseline = _assignment_owner_review(
            request, db, principal, payload, schedule_period_id)
        outcome = delete_shift(
            db, principal=principal, manual_edit=True, schedule_period_id=schedule_period_id, shift_id=shift_id,
            expected_version=payload.expected_version, allowed_store_ids=scope.store_ids,
            ip=get_client_ip(request),
        )
        _finish_assignment_owner_review(db, review, review_period, baseline, outcome.shift_id)
        response = _success_response(
            db, request, principal,
            fresh_warning_revision=(outcome.schedule_period_id, outcome.version), message='Shift deleted.', week_start=week_start,
            deleted_shift_id=shift_id,
        )
        db.commit()
        return response
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _error_response(exc)


@router.post('/api/periods/{schedule_period_id}/shifts/{shift_id}/duplicate', status_code=201)
def duplicate_shift_api(
    schedule_period_id: int,
    shift_id: int,
    payload: DuplicateShiftPayload,
    request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(edit_shift_access),
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    try:
        source = db.execute(select(ScheduleShift).where(
            ScheduleShift.id == shift_id, ScheduleShift.schedule_period_id == schedule_period_id
        )).scalar_one_or_none()
        if source is None:
            raise SchedulingValidationError('Shift not found in this schedule.')
        scope = resolve_request_store_scope(request, db, principal)
        review, review_period, baseline = _assignment_owner_review(
            request, db, principal, payload, schedule_period_id)
        outcome = create_shift(
            db, principal=principal, manual_edit=True, schedule_period_id=schedule_period_id,
            owner_review=review,
            expected_version=payload.expected_version,
            values=ShiftInput(
                employee_id=source.employee_id, store_id=source.store_id, shift_date=source.shift_date,
                start_time=source.start_time, end_time=source.end_time,
                unpaid_break_minutes=source.unpaid_break_minutes, shift_type_id=source.shift_type_id,
                is_opener=source.is_opener, is_closer=source.is_closer,
                employee_note=source.employee_note or '', source_shift_id=source.id,
                source_store_shift_id=source.source_store_shift_id,
            ),
            allowed_store_ids=scope.store_ids,
            allow_hard_unavailability_override=bool(
                (getattr(request.state, 'permission_flags', {}) or {}).get('scheduling.override_hard_unavailability')
            ),
            override_reason='Duplicated by authorized scheduler.' if source.employee_id else '',
            ip=get_client_ip(request),
        )
        _finish_assignment_owner_review(db, review, review_period, baseline, outcome.shift_id)
        response = _success_response(
            db, request, principal,
            fresh_warning_revision=(outcome.schedule_period_id, outcome.version), message='Shift duplicated.',
            week_start=normalize_week_start(source.shift_date), shift_id=outcome.shift_id,
        )
        db.commit()
        return response
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _error_response(exc)


@router.post('/api/periods/{schedule_period_id}/clone-published', status_code=201)
def clone_published_api(
    schedule_period_id: int,
    request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(modify_published_access),
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    try:
        scope = resolve_request_store_scope(request, db, principal)
        row = clone_published_revision(
            db, principal=principal, published_period_id=schedule_period_id,
            allowed_store_ids=scope.store_ids, ip=get_client_ip(request),
        )
        response = _success_response(
            db, request, principal, message='Editable replacement draft created.', week_start=row.week_start_date,
        )
        db.commit()
        return response
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _error_response(exc)


def _publication_receipt(row, message):
    """Small durable-state receipt; board serialization is a separate GET."""
    return {
        'kind': 'success', 'message': message,
        'save_outcome': 'local_saved' if row.published_at is not None else 'nothing_saved',
        'published': row.published_at is not None,
        'schedule_period_id': row.id, 'status': row.status.value,
        'period': {'id': row.id, 'version': row.version, 'status': row.status.value,
                   'published_at': row.published_at.isoformat() if row.published_at else None},
    }


def _publication_error_response(exc):
    if not isinstance(exc, SQLAlchemyError):
        return _error_response(exc)
    logger.error('Schedule publication database failure', exc_info=(type(exc), exc, exc.__traceback__))
    code = getattr(getattr(exc, 'orig', None), 'sqlstate', None)
    message = ('Scheduling is busy with another change. Check publication status, then try again shortly.'
               if code in {'55P03', '57014'} else
               'Publication could not be confirmed. Check publication status before trying again.')
    # A connection lost during COMMIT does not prove rollback. The client reads
    # the immutable period's durable state before offering another publication.
    return JSONResponse({'kind':'server_failure', 'message':message,
                         'save_outcome':'unconfirmed', 'refresh_required':True}, status_code=503)


@router.get('/api/periods/{schedule_period_id}/publication-state')
def publication_state_api(
    schedule_period_id: int, request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(publish_access), db: Session = Depends(get_db),
):
    from app.services.v2_scheduling_service import publication_state
    try:
        scope = resolve_request_store_scope(request, db, principal)
        row = publication_state(db, principal=principal, schedule_period_id=schedule_period_id,
                                allowed_store_ids=scope.store_ids)
        result = _publication_receipt(row, 'Schedule published successfully.' if row.published_at else 'Schedule is not published.')
        # Wait for the pending scheduling transaction, without loading a board.
        db.commit()
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _publication_error_response(exc)


@router.post('/api/periods/{schedule_period_id}/approve-and-publish')
def approve_and_publish_api(
    schedule_period_id: int, payload: PublishPayload, request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(publish_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf),
):
    from app.services.scheduling_completion_service import approve_and_publish_schedule
    try:
        scope = resolve_request_store_scope(request, db, principal)
        flags = getattr(request.state, 'permission_flags', {}) or {}
        row = approve_and_publish_schedule(
            db, principal=principal, schedule_period_id=schedule_period_id,
            expected_version=payload.expected_version, allowed_store_ids=scope.store_ids,
            allow_serious_warnings=bool(flags.get('scheduling.publish_with_warnings')),
            confirmed=payload.confirm_serious_warnings, override_reason=payload.override_reason,override_pto=payload.override_pto,
            ip=get_client_ip(request),
        )
        response = _publication_receipt(row, 'Schedule approved and published.')
        db.commit()
        return response
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _publication_error_response(exc)


@router.post('/api/periods/{schedule_period_id}/publish')
def publish_api(
    schedule_period_id: int,
    payload: PublishPayload,
    request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(publish_access),
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    flags = getattr(request.state, 'permission_flags', {}) or {}
    try:
        scope = resolve_request_store_scope(request, db, principal)
        row = publish_schedule(
            db, principal=principal, schedule_period_id=schedule_period_id,
            expected_version=payload.expected_version, allowed_store_ids=scope.store_ids,
            allow_serious_warnings=bool(flags.get('scheduling.publish_with_warnings')),
            confirmed=payload.confirm_serious_warnings, override_reason=payload.override_reason,override_pto=payload.override_pto,
            ip=get_client_ip(request),
        )
        response = _publication_receipt(row, 'Schedule published.')
        db.commit()
        return response
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _publication_error_response(exc)


@router.post('/api/periods/{schedule_period_id}/generate')
def generate_period_api(
    schedule_period_id: int, request: Request,
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(generate_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf),
):
    try:
        result = regenerate_period(db, principal=principal, schedule_period_id=schedule_period_id)
        db.commit()
        return {'ok': True, 'valid_schedule':result.get('validation_status')=='VALID', **result}
    except (ValueError, SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback(); return _error_response(exc)


@router.post('/api/shifts/{shift_id}/lock')
def lock_shift_api(
    shift_id: int, payload: LockPayload, request: Request,
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(edit_shift_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf),
):
    try:
        row = set_manual_lock(db, principal=principal, shift_id=shift_id, locked=payload.locked, reason=payload.reason)
        db.commit()
        return {'ok': True, 'shift_id': row.id, 'manually_locked': row.manually_locked, 'lock_reason': row.lock_reason}
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback(); return _error_response(exc)


@router.post('/api/periods/{schedule_period_id}/publication-hold')
def publication_hold_api(
    schedule_period_id: int, payload: HoldPayload, request: Request,
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(automation_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf),
):
    try:
        row = set_publication_hold(db, principal=principal, schedule_period_id=schedule_period_id,
                                   held=payload.held, reason=payload.reason)
        db.commit()
        return {'ok': True, 'schedule_period_id': row.id, 'publication_hold': row.publication_hold,
                'publication_hold_reason': row.publication_hold_reason}
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback(); return _error_response(exc)


@router.get('/api/own-schedule')
def own_schedule_api(
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(own_schedule_access),
    db: Session = Depends(get_db),
):
    employee = db.execute(select(Employee).where(Employee.principal_id == principal.id)).scalar_one_or_none()
    if employee is None:
        raise HTTPException(status_code=409, detail='Your account is not linked to an employee.')
    from app.services.employee_schedule_service import own_published_assignments
    first, last = db.execute(select(func.min(ScheduleShift.shift_date), func.max(ScheduleShift.shift_date))
        .join(SchedulePeriod).where(SchedulePeriod.status == SchedulePeriodStatus.PUBLISHED)).one()
    shifts = (own_published_assignments(db, employee_id=employee.id, start_date=first, end_date=last)
              if first is not None else [])
    incoming = db.execute(select(ShiftTransferRequest).where(
        ShiftTransferRequest.to_employee_id == employee.id).order_by(ShiftTransferRequest.created_at.desc())).scalars()
    return {
        'employee_id': employee.id,
        'assignments': [{'id': shift.id, 'store_id': shift.store_id, 'date': shift.shift_date.isoformat(),
                         'start_time': shift.start_time.isoformat(), 'end_time': shift.end_time.isoformat(),
                         'is_coverage': shift.is_coverage, 'source_shift_id': shift.source_shift_id,
                         'coverage_assignment_id': shift.coverage_assignment_id,
                         'original_scheduled_hours': shift.original_scheduled_hours,
                         'effective_scheduled_hours': shift.effective_scheduled_hours,
                         'transfer_eligible': shift.transfer_eligible and shift.shift_date > datetime.now(PORTAL_TIMEZONE).date()}
                        for shift in shifts],
        'incoming_transfers': [{'id': row.id, 'shift_id': row.shift_id, 'from_employee_id': row.from_employee_id,
                                'status': row.status.value} for row in incoming],
    }


@router.post('/api/transfers', status_code=201)
def create_transfer_api(
    payload: TransferCreatePayload, request: Request,
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(transfer_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf),
):
    try:
        row = create_transfer_request(db, principal=principal, shift_id=payload.shift_id,
                                      to_employee_id=payload.to_employee_id,counterpart_shift_id=payload.counterpart_shift_id,operation_key=payload.operation_key)
        result=_request_reply(db,request,principal,row);db.commit();return result
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback(); return _error_response(exc)


@router.post('/api/transfers/{request_id}/respond')
def respond_transfer_api(
    request_id: int, payload: TransferResponsePayload, request: Request,
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(transfer_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf),
):
    try:
        row = respond_to_transfer(db, principal=principal, request_id=request_id, accept=payload.accept)
        result=_request_reply(db,request,principal,row);db.commit();return result
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback(); return _error_response(exc)


@router.post('/api/transfers/{request_id}/review')
def review_transfer_api(
    request_id: int, payload: TransferReviewPayload, request: Request,
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(transfer_approval_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf),
):
    try:
        row = review_transfer(db, principal=principal, request_id=request_id,
                              approve=payload.approve, note=payload.note,
                              operational_override=payload.operational_override,override_pto=payload.override_pto)
        result=_request_reply(db,request,principal,row);db.commit();return result
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback(); return _error_response(exc)


@router.put('/api/employees/{employee_id}/policy')
def employee_policy_api(
    employee_id: int, payload: EmployeePolicyPayload, request: Request,
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(preferences_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf),
):
    try:
        scope = resolve_request_store_scope(request, db, principal)
        row = upsert_employee_profile(db, principal=principal, employee_id=employee_id,
            home_store_id=payload.home_store_id,
            target_shifts_per_week=payload.target_shifts_per_week,
            week_a_workdays_mask=weekdays_to_mask(payload.week_a_workdays),
            week_b_workdays_mask=weekdays_to_mask(payload.week_b_workdays),
            target_weekly_hours=payload.target_weekly_hours,
            minimum_weekly_hours=payload.minimum_weekly_hours, maximum_weekly_hours=payload.maximum_weekly_hours,
            approval_weekly_hours=payload.approval_weekly_hours,
            max_consecutive_work_days=payload.max_consecutive_work_days,
            minimum_days_off_after_max_block=payload.minimum_days_off_after_max_block,
            special_store_participation=payload.special_store_participation,
            scheduler_note=payload.scheduler_note, active=payload.active, allowed_store_ids=scope.store_ids)
        db.commit(); return {'ok': True, 'employee_id': employee_id, 'policy_id': row.id}
    except (ValueError, SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback(); return _error_response(exc)


@router.put('/api/employees/{employee_id}/store-preference')
def employee_store_preference_api(
    employee_id: int, payload: StorePreferencePayload, request: Request,
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(preferences_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf),
):
    try:
        scope = resolve_request_store_scope(request, db, principal)
        row = set_store_preference(db, principal=principal, employee_id=employee_id,
            store_id=payload.store_id, preference_rank=payload.preference_rank,
            preference_level=payload.preference_level, active=payload.active, allowed_store_ids=scope.store_ids)
        db.commit(); return {'ok': True, 'preference_id': row.id}
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback(); return _error_response(exc)


@router.put('/api/employees/{employee_id}/weekday-lockouts')
def employee_weekday_lockouts_api(
    employee_id: int, payload: WeekdayLockoutPayload, request: Request,
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(preferences_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf),
):
    try:
        rows = set_full_day_weekday_lockouts(db, principal=principal, employee_id=employee_id,
                                             weekdays=tuple(payload.weekdays))
        db.commit(); return {'ok': True, 'employee_id': employee_id,
                             'weekdays': sorted(row.day_of_week for row in rows)}
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback(); return _error_response(exc)


@router.put('/api/automation-policy')
def automation_policy_api(
    payload: AutomationPolicyPayload, request: Request,
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(automation_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf),
):
    try:
        row = update_organization_policy(db, principal=principal,
            weekly_approval_hours=payload.weekly_approval_hours,
            schedule_length_weeks=payload.schedule_length_weeks, replenish_at_weeks=payload.replenish_at_weeks,
            generate_days_before_end=payload.generate_days_before_end,
            publish_days_before_end=payload.publish_days_before_end,
            publication_local_time=payload.publication_local_time, timezone_name=payload.timezone_name,
            active=payload.active)
        db.commit(); return {'ok': True, 'policy_id': row.id}
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback(); return _error_response(exc)


@router.post('/api/automation/run')
def run_automation_api(
    request: Request, _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(automation_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    try:
        result = run_schedule_automation(db, principal=principal)
        db.commit(); return {'ok': True, **result}
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback(); return _error_response(exc)


@router.put('/api/special-store-policy')
def special_store_policy_api(
    payload: SpecialStorePayload, request: Request,
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(special_rotation_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf),
):
    try:
        scope = resolve_request_store_scope(request, db, principal)
        if payload.store_id not in scope.store_ids:
            raise PermissionError('The selected store is outside the authorized store scope.')
        row = configure_special_store(db, principal=principal, store_id=payload.store_id,
            primary_employee_ids=tuple(payload.primary_employee_ids),
            rotation_employee_ids=tuple(payload.rotation_employee_ids), active=payload.active)
        db.commit(); return {'ok': True, 'policy_id': row.id}
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback(); return _error_response(exc)


class LeadDutyPayload(BaseModel):
    outcome: str
    employee_id: int | None = None
    reason: str


@router.post('/api/shifts/{shift_id}/lead-duty')
def resolve_lead_duty_api(shift_id: int, payload: LeadDutyPayload, request: Request,
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(lead_duty_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf)):
    from app.services.v2_scheduling_lead_duty_service import record_lead_duty
    try:
        shift = db.get(ScheduleShift, shift_id)
        if shift is None:
            raise SchedulingValidationError('Scheduled shift not found.')
        scope = resolve_request_store_scope(request, db, principal)
        if shift.store_id not in scope.store_ids:
            raise PermissionError('This evidence is outside your authorized store scope.')
        record_lead_duty(db, principal=principal, shift_id=shift_id,
            outcome=payload.outcome, employee_id=payload.employee_id, reason=payload.reason)
        result = _success_response(db, request, principal, message='Company-wide Lead duty resolved.',
                                   week_start=shift.shift_date, shift_id=shift.id)
        db.commit()
        return result
    except (SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _error_response(exc)


@router.post('/api/lead-duty/{outcome_id}/void')
def void_lead_duty_api(outcome_id: int, payload: AttendanceCorrectionPayload, request: Request,
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(lead_duty_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf)):
    from app.models import LeadDutyOutcome
    from app.services.v2_scheduling_lead_duty_service import void_lead_duty
    try:
        row = db.get(LeadDutyOutcome, outcome_id)
        if row is None:
            raise SchedulingValidationError('Lead-duty outcome not found.')
        shift = db.get(ScheduleShift, row.scheduled_shift_id)
        scope = resolve_request_store_scope(request, db, principal)
        if shift.store_id not in scope.store_ids:
            raise PermissionError('This evidence is outside your authorized store scope.')
        void_lead_duty(db, principal=principal, outcome_id=outcome_id, reason=payload.reason)
        result = _success_response(db, request, principal, message='Lead resolution voided; history preserved.',
                                   week_start=shift.shift_date, shift_id=shift.id)
        db.commit()
        return result
    except (SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _error_response(exc)


@router.post('/api/periods/{period_id}/approve')
def approve_period_api(period_id: int, payload: PublishPayload, request: Request,
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(approve_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf)):
    from app.services.v2_scheduling_service import approve_schedule
    try:
        scope = resolve_request_store_scope(request, db, principal)
        row = approve_schedule(db, principal=principal, schedule_period_id=period_id,
            expected_version=payload.expected_version, allowed_store_ids=scope.store_ids,
            allow_serious_warnings=bool((getattr(request.state, 'permission_flags', {}) or {}).get('scheduling.publish_with_warnings')),
            confirmed=payload.confirm_serious_warnings, override_reason=payload.override_reason,override_pto=payload.override_pto)
        db.commit()
        return {'ok': True, 'period_id': row.id, 'version': row.version, 'message': 'Schedule approved.'}
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback(); return _error_response(exc)


class AssignmentChangePayload(BaseModel):
    owner_confirmation: str = Field(default='', max_length=64)
    other_reassign_lead_shift_id: int | None = Field(default=None, gt=0)
    lead_designation: str = 'KEEP'
    reassign_lead_shift_id: int | None = Field(default=None, gt=0)
    other_lead_designation: str = 'KEEP'
    shift_id: int
    other_shift_id: int | None = None
    replacement_employee_id: int | None = None
    kind: str
    reason: str
    expected_versions: dict[str, int]
    operational_override: bool = False
    override_pto: bool = False


@router.post('/api/assignment-change')
def assignment_change_api(payload: AssignmentChangePayload, request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(require_capability('scheduling.swap', Role.ADMIN, Role.MANAGER, Role.LEAD)),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf)):
    from app.services.v2_scheduling_swap_service import change_assignments
    try:
        scope = resolve_request_store_scope(request, db, principal)
        fields = payload.model_dump(exclude={'owner_confirmation'})
        review = owner_schedule_review(db, principal, action=request.url.path,
            fields=fields, confirmation=payload.owner_confirmation)
        result = change_assignments(db, principal=principal, allowed_store_ids=scope.store_ids,
            owner_review=review, **fields)
        db.commit()
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback(); return _error_response(exc)
    # The mutation is durable. A presentation failure must not invite a retry
    # of an already completed swap or turn its receipt into a failed save.
    receipt = {'ok': True, 'message': 'Assignments updated.', **result}
    try:
        # Sessions retain identity-map values after commit; refresh before this
        # separate read so a concurrent edit cannot reuse an obsolete version.
        db.expire_all()
        period_id = result['period_id']
        receipt['board'] = _board(request, db, principal, response_period_id=period_id,
            fresh_warning_revision=(period_id, result['period_versions'][str(period_id)]))
    except Exception:
        db.rollback()
        logger.exception('Swap committed but board serialization failed')
        receipt['board_refresh_required'] = True
    return receipt


@router.get('/preference-requests')
def preference_requests_page(request: Request, _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(own_schedule_access), db: Session = Depends(get_db)):
    from app.models import SchedulingPreferenceRequest, AuditLog
    admin = principal_has_permission(db, principal=principal, permission_key='scheduling.preferences.decide',
                                     fallback_allowed=principal.role == Role.ADMIN)
    employee = db.scalar(select(Employee).where(Employee.principal_id == principal.id, Employee.active.is_(True)))
    if employee is None and not admin:
        raise HTTPException(status_code=409, detail='Account is not linked to an employee.')
    query = select(SchedulingPreferenceRequest).order_by(SchedulingPreferenceRequest.created_at.desc())
    if not admin:
        query = query.where(SchedulingPreferenceRequest.employee_id == employee.id)
    rows = list(db.scalars(query))
    history = {row.id: list(db.scalars(select(AuditLog).where(
        AuditLog.action.in_(('V2:SCHEDULING:PREFERENCE_REQUESTED','V2:SCHEDULING:PREFERENCE_DECIDED')),
        AuditLog.meta['entity_id'].as_string() == str(row.id),
        AuditLog.meta['entity_type'].as_string() == 'scheduling_preference_request').order_by(AuditLog.id))) for row in rows}
    return request.app.state.templates.TemplateResponse('v2/scheduling/preference_requests.html',
        _simple_page_context(request, principal, page=V2Page('scheduling/preference-requests', 'Preference requests',
        'Preferred days and stores require administrator approval.'), rows=rows, history=history,
        admin=admin, employee=employee, employees={e.id: e.full_name for e in db.scalars(select(Employee))},
        choices=list(db.scalars(select(Store).where(Store.active.is_(True)))), weekdays=WEEKDAY_OPTIONS))


@router.post('/preference-requests')
async def submit_preference_request(request: Request, _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(require_capability('scheduling.preferences.request', Role.STORE, Role.LEAD, Role.MANAGER, Role.ADMIN)),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf)):
    from app.services.v2_scheduling_preference_request_service import submit_request, KEYS
    try:
        form = await request.form()
        preferences = {k: [int(v) for v in form.getlist(k)] for k in KEYS if form.getlist(k)}
        submit_request(db, principal=principal, start_date=date.fromisoformat(form['start_date']),
            end_date=date.fromisoformat(form['end_date']) if form.get('end_date') else None, preferences=preferences)
        db.commit(); return _form_back('/v2/scheduling/preference-requests', message='Request submitted; existing preferences remain unchanged.')
    except (ValueError, PermissionError, SQLAlchemyError) as exc:
        db.rollback(); return _form_back('/v2/scheduling/preference-requests', error=str(exc))


@router.post('/preference-requests/{request_id}/decision')
def decide_preference_request(request_id: int, request: Request, decision: str = Form(...), reason: str = Form(...),
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(require_capability('scheduling.preferences.decide', Role.ADMIN)),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf)):
    from app.services.v2_scheduling_preference_request_service import decide_request
    try:
        decide_request(db, principal=principal, request_id=request_id, decision=decision, reason=reason)
        db.commit(); return _form_back('/v2/scheduling/preference-requests', message='Decision recorded. Existing schedules require deliberate review.')
    except (ValueError, SchedulingConflict, PermissionError, SQLAlchemyError) as exc:
        db.rollback(); return _form_back('/v2/scheduling/preference-requests', error=str(exc))


@router.get('/periods/{period_id}/history')
def publication_history_page(period_id: int, request: Request, _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(review_access), db: Session = Depends(get_db)):
    from app.services.scheduling_audit_history import week_history, owner_comparison
    from app.services.scheduling_review_tracking import review_status
    period = db.get(SchedulePeriod, period_id)
    if period is None:
        raise HTTPException(status_code=404)
    history = week_history(db,period)
    comparison = None
    if principal.active and principal.role == Role.ADMIN:
        try:
            comparison = owner_comparison(db, principal=principal, periods=history['periods'],
                approved_id=int(request.query_params['approved_snapshot']) if request.query_params.get('approved_snapshot') else None,
                published_id=int(request.query_params['published_snapshot']) if request.query_params.get('published_snapshot') else None)
        except ValueError as exc:
            raise HTTPException(status_code=422,detail=str(exc)) from exc
    return request.app.state.templates.TemplateResponse('v2/scheduling/publication_history.html',
        _simple_page_context(request, principal, page=V2Page('scheduling/history', 'Schedule history',
        'Captured originals, approvals, publications and attributable corrections.'),
        **history, comparison=comparison, period=period,
        review=review_status(db,period=period) if period.status==SchedulePeriodStatus.DRAFT else None,
        show_all_assignments=request.query_params.get('assignments') == 'all'))


def clear_admin_access(principal: Principal = Depends(get_current_principal)) -> Principal:
    from app.services.v2_scheduling_clear_service import require_admin
    try:
        require_admin(principal)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return principal


@router.get('/settings/clear/{kind}')
def clear_preview_page(kind: str, request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(clear_admin_access), db: Session = Depends(get_db)):
    from app.services.v2_scheduling_clear_service import preview_clear
    try:
        preview = preview_clear(db, principal=principal, kind=kind)
    except SchedulingValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return request.app.state.templates.TemplateResponse('v2/scheduling/clear.html', _simple_page_context(
        request, principal, page=V2Page('scheduling/automation', 'Clear Schedules',
        'Admin Scheduling Settings', route_path='/v2/scheduling/automation',
        badge='Admin only', active_prefix='/v2/scheduling/automation'), preview=preview))


@router.post('/settings/clear/{kind}')
def clear_confirm_page(kind: str, request: Request, fingerprint: str = Form(...),
    confirmation: str = Form(...),
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(clear_admin_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf)):
    from app.services.v2_scheduling_clear_service import clear_schedules
    try:
        result = clear_schedules(db, principal=principal, kind=kind, fingerprint=fingerprint,
            confirmation=confirmation,
            ip=get_client_ip(request))
        db.commit()
        return _form_back('/v2/scheduling/automation', message=(
            f'Cleared {result["period_count"]} {kind} period(s) and {result["assignment_count"]} assignments. '
            'Historical evidence retained. No schedules were generated.'))
    except (SchedulingValidationError, SchedulingConflict, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _form_back(f'/v2/scheduling/settings/clear/{kind}', error=str(exc))


class HistoricalWeekPayload(BaseModel):
    week_start_date: date
    reason: str = Field(min_length=1, max_length=2000)
    expected_version: int | None = Field(default=None, ge=1)


class HistoricalLockPayload(BaseModel):
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=2000)


@router.post('/api/history/edit')
def begin_historical_edit_api(payload: HistoricalWeekPayload, request: Request,
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(board_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf)):
    from app.services.v2_scheduling_history_service import begin_historical_edit
    try:
        period = begin_historical_edit(db, principal=principal, week_start=payload.week_start_date,
            reason=payload.reason, expected_version=payload.expected_version)
        db.commit()
        return {'period_id': period.id, 'week_start': period.week_start_date.isoformat()}
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback(); return _error_response(exc)


@router.post('/api/history/open')
def open_historical_week_api(payload: HistoricalWeekPayload, request: Request,
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(board_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf)):
    from app.services.v2_scheduling_history_service import open_historical_week
    try:
        period = open_historical_week(db, principal=principal,
            week_start=payload.week_start_date, reason=payload.reason)
        db.commit()
        return {'period_id':period.id,'week_start':period.week_start_date.isoformat()}
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback(); return _error_response(exc)


@router.post('/api/history/{period_id}/{action}')
def historical_lock_api(period_id: int, action: str, payload: HistoricalLockPayload, request: Request,
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(board_access),
    db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf)):
    from app.services.v2_scheduling_history_service import lock_historical_week, unlock_historical_week
    if action not in ('lock','unlock'):
        raise HTTPException(status_code=404)
    try:
        function = lock_historical_week if action=='lock' else unlock_historical_week
        period = function(db, principal=principal, period_id=period_id,
            expected_version=payload.expected_version, reason=payload.reason)
        db.commit()
        return {'period_id':period.id,'week_start':period.week_start_date.isoformat()}
    except (SchedulingConflict, SchedulingValidationError, PermissionError, SQLAlchemyError) as exc:
        db.rollback(); return _error_response(exc)


class HistoricalLeadPayload(HistoricalLockPayload):
    assigned: bool = True


@router.post('/api/history/{period_id}/lead/{shift_id}')
def historical_lead_api(period_id: int, shift_id: int, payload: HistoricalLeadPayload, request: Request,
    _feature: Principal = Depends(feature_access),
    principal: Principal = Depends(board_access), db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf)):
    from app.services.v2_scheduling_history_service import require_admin, set_historical_lead
    try:
        require_admin(principal)
        shift=db.get(ScheduleShift,shift_id)
        period=db.get(SchedulePeriod,period_id)
        if not shift or shift.schedule_period_id!=period_id or not period or not period.is_historical:
            raise SchedulingValidationError('Choose a shift in the historical entry week.')
        set_historical_lead(db,principal=principal,shift=shift,assigned=payload.assigned,
                            expected_version=payload.expected_version,reason=payload.reason)
        db.commit()
        return {'period_id':period.id,'week_start':period.week_start_date.isoformat()}
    except (SchedulingConflict,SchedulingValidationError,PermissionError,SQLAlchemyError) as exc:
        db.rollback();return _error_response(exc)


pto_own_access = require_capability('scheduling.time_off.submit_own', Role.STORE, Role.LEAD, Role.MANAGER, Role.ADMIN)


@router.get('/my-time-off')
def own_time_off_page(request: Request, _feature: Principal = Depends(feature_access),
        principal: Principal = Depends(pto_own_access), db: Session = Depends(get_db)):
    from app.models import TimeOffReasonCategory
    from app.services.v2_scheduling_pto_self_service import own_employee, own_history
    try:
        employee = own_employee(db, principal)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    rows = list(db.scalars(select(TimeOffRequest).where(TimeOffRequest.employee_id == employee.id)
        .order_by(TimeOffRequest.created_at.desc(), TimeOffRequest.id.desc())))
    return request.app.state.templates.TemplateResponse('v2/scheduling/my_time_off.html',
        _simple_page_context(request, principal, page=V2Page('scheduling/my-time-off', 'My time off',
            'Submit requests and track management decisions.', route_path='/v2/scheduling/my-time-off'),
            employee=employee, rows=rows, categories=list(db.scalars(select(TimeOffReasonCategory).where(
                TimeOffReasonCategory.active.is_(True)).order_by(TimeOffReasonCategory.name))),
            history={row.id:own_history(db,row.id) for row in rows},
            leave_exceptions={row.id:_request_leave_exceptions(db,row.id) for row in rows},
            pending_sources={row.replaces_request_id for row in rows if row.status == TimeOffRequestStatus.PENDING},
            today=datetime.now(PORTAL_TIMEZONE).date()), headers={'Cache-Control':'no-store'})


async def _save_personal_time_off(request, db, principal, request_id=None):
    from app.services.v2_scheduling_pto_self_service import save_own_request, own_employee
    from app.services.v2_scheduling_rules_service import TimeOffInput
    try:
        form = await request.form()
        action = str(form.get('action') or 'save')
        employee = own_employee(db, principal)
        values = None
        if action in {'save','amend'}:
            full = form.get('duration','FULL') == 'FULL'
            values = TimeOffInput(employee_id=employee.id, start_date=date.fromisoformat(str(form.get('start_date',''))),
                end_date=date.fromisoformat(str(form.get('end_date') or form.get('start_date',''))), full_day=full,
                reason_category_id=int(form.get('reason_category_id','0')),
                start_time=time.fromisoformat(str(form.get('start_time',''))) if not full else None,
                end_time=time.fromisoformat(str(form.get('end_time',''))) if not full else None,
                employee_note=str(form.get('employee_note','')))
        save_own_request(db, principal=principal, values=values, request_id=request_id,
            expected_revision=int(form.get('revision','0')), action=action,
            note=str(form.get('employee_note','')), ip=get_client_ip(request))
        db.commit()
        return _form_back('/v2/scheduling/my-time-off', message='Request saved. Approved leave changes require management review.')
    except PermissionError as exc:
        db.rollback()
        raise HTTPException(status_code=403, detail=str(exc))
    except (ValueError, SchedulingConflict) as exc:
        db.rollback()
        return _form_back('/v2/scheduling/my-time-off', error=str(exc))
    except SQLAlchemyError:
        db.rollback()
        logger.exception('Personal PTO save failed')
        return _form_back('/v2/scheduling/my-time-off', error='Unable to save this request. Reload and try again.')


@router.post('/my-time-off')
async def create_personal_time_off(request: Request, _feature: Principal = Depends(feature_access),
        principal: Principal = Depends(pto_own_access), db: Session = Depends(get_db),
        _csrf: None = Depends(verify_csrf)):
    return await _save_personal_time_off(request, db, principal)


@router.post('/my-time-off/{request_id}')
async def change_personal_time_off(request_id: int, request: Request, _feature: Principal = Depends(feature_access),
        principal: Principal = Depends(pto_own_access), db: Session = Depends(get_db),
        _csrf: None = Depends(verify_csrf)):
    return await _save_personal_time_off(request, db, principal, request_id)


@router.post('/time-off/{request_id}/leave-allocation')
def authorize_leave_allocation(request_id: int, request: Request, week: date = Form(...),
        reason: str = Form(...), revoke_id: int | None = Form(None),
        _feature: Principal = Depends(feature_access), principal: Principal = Depends(preferences_access),
        db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf)):
    from app.services.v2_scheduling_allocation_service import set_leave_exception
    try:
        set_leave_exception(db, principal=principal, request_id=request_id, week=week, reason=reason, revoke_id=revoke_id)
        db.commit()
        return _form_back(f'/v2/scheduling/time-off/{request_id}', message='Week-specific leave allocation recorded. Review affected drafts and coverage.')
    except PermissionError as exc:
        db.rollback()
        raise HTTPException(status_code=403, detail=str(exc))
    except (ValueError, SchedulingConflict) as exc:
        db.rollback()
        return _form_back(f'/v2/scheduling/time-off/{request_id}', error=str(exc))


def _full_leave_weeks(row):
    first = row.start_date + timedelta(days=(6-row.start_date.weekday()) % 7)
    return [first + timedelta(weeks=i) for i in range(max(0,(row.end_date-first).days//7+1))
            if first + timedelta(weeks=i, days=6) <= row.end_date] if row.full_day else []


def _request_leave_exceptions(db, request_id):
    from app.models import SchedulingLeaveAllocationException
    return list(db.scalars(select(SchedulingLeaveAllocationException).where(
        SchedulingLeaveAllocationException.request_id == request_id).order_by(SchedulingLeaveAllocationException.id)))


@router.get('/emergency-coverage')
def emergency_coverage_page(request: Request, employee_id: int | None = None, final_day: date | None = None,
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(edit_shift_access),
    db: Session = Depends(get_db)):
    from app.services.scheduling_emergency_coverage_service import preview_departure
    scope = resolve_request_store_scope(request, db, principal)
    preview, error = None, request.query_params.get('error')
    try:
        if employee_id and final_day:
            preview = preview_departure(db, principal=principal, employee_id=employee_id,
                final_day=final_day, allowed_store_ids=scope.store_ids)
    except (SchedulingValidationError, PermissionError) as exc:
        error = str(exc)
    return request.app.state.templates.TemplateResponse('v2/scheduling/emergency_coverage.html',
        _simple_page_context(request, principal, page=V2Page('scheduling/emergency-coverage', 'Emergency coverage', 'Prepare coverage after an employee departure.', route_path='/v2/scheduling/week'),
            employees=list(db.scalars(select(Employee).where(Employee.active.is_(True)).order_by(Employee.full_name))),
            preview=preview, error=error, revisions=None))


@router.post('/emergency-coverage')
def emergency_coverage_prepare(request: Request, employee_id: int = Form(...), final_day: date = Form(...),
    fingerprint: str = Form(...), reason: str = Form(...), _csrf: None = Depends(verify_csrf),
    _feature: Principal = Depends(feature_access), principal: Principal = Depends(edit_shift_access),
    db: Session = Depends(get_db)):
    from app.services.scheduling_emergency_coverage_service import prepare_departure
    try:
        scope = resolve_request_store_scope(request, db, principal)
        revisions = prepare_departure(db, principal=principal, employee_id=employee_id, final_day=final_day,
            allowed_store_ids=scope.store_ids, fingerprint=fingerprint, reason=reason)
        response = request.app.state.templates.TemplateResponse('v2/scheduling/emergency_coverage.html',
            _simple_page_context(request, principal, page=V2Page('scheduling/emergency-coverage', 'Emergency coverage', 'Review and publish each revised week.', route_path='/v2/scheduling/week'),
                employees=[], preview=None, error=None, revisions=revisions))
        db.commit()
        return response
    except (SchedulingValidationError, SchedulingConflict, PermissionError, SQLAlchemyError) as exc:
        db.rollback()
        return _form_back('/v2/scheduling/emergency-coverage', error=str(exc))

# Profile actions prepare draft changes directly. Publication retains its existing review.
@router.get('/employees/{employee_id}/training')
def employee_training_page(employee_id:int,request:Request,
    _feature:Principal=Depends(feature_access),principal:Principal=Depends(preferences_access)):
    return RedirectResponse(f'/v2/hr/employees/{employee_id}#training',status_code=303)


@router.post('/employees/{employee_id}/training')
async def employee_training_action(employee_id:int,request:Request,
    _feature:Principal=Depends(feature_access),principal:Principal=Depends(preferences_access),
    db:Session=Depends(get_db),_csrf:None=Depends(verify_csrf)):
    form = await request.form()
    return await run_in_threadpool(_save_employee_training, employee_id, request, principal, db, form)


def _save_employee_training(employee_id, request, principal, db, form):
    from app.services.scheduling_training_service import start_training,adjust_duration,require_manage,enrollments,save_transition
    from app.services.v2_scheduling_service import lock_scheduling
    back=f'/v2/hr/employees/{employee_id}'
    try:
        require_manage(db,principal)
        action=form.get('action')
        if action in {'start', 'duration', 'transition'}:
            # Profile saves share the scheduler lock, but must not queue behind a full run.
            lock_scheduling(db, wait=False)
            db.execute(text("SET LOCAL lock_timeout = '3s'"))
        if action=='start':
            start_training(db,principal=principal,employee_id=employee_id)
            notice='Active for training. Add training shifts manually in the calendar.'
        elif action=='duration':
            records=enrollments(db,employee_id)
            if not records:raise SchedulingValidationError('Start Training first.')
            adjust_duration(db,principal=principal,training_id=records[-1].id,duration_days=int(form['duration_days']))
            notice='Training duration saved. Training continues until the First Schedule Date you choose.'
        elif action=='transition':
            fields = [(key, str(form.get(key, ''))) for key in ('action','first_schedule_date','replacing_employee_id')]
            review = _profile_owner_review(request, db, principal, fields, str(form.get('owner_confirmation', '')))
            result=save_transition(db,principal=principal,employee_id=employee_id,
                first_schedule_date=date.fromisoformat(form['first_schedule_date']) if form.get('first_schedule_date') else None,
                replacing_employee_id=int(form['replacing_employee_id']) if form.get('replacing_employee_id') else None,
                allowed_store_ids=resolve_request_store_scope(request,db,principal).store_ids, owner_review=review)
            notice=f"Scheduling transition saved. {len(result['changes'])} assignments prepared in unpublished drafts. Review the calendar before publishing."
            if result.get('direct_substitution'):
                count=len(result['changes'])
                notice=(f"Replacement complete. {result['incoming_name']} has replaced "
                        f"{result['outgoing_name']} on {count} scheduled "
                        f"{'shift' if count==1 else 'shifts'}.")
                gaps=len(result['lead_reassignments'])
                if gaps:
                    notice+=(f" ⚠ {gaps} Lead {'shift requires' if gaps==1 else 'shifts require'} reassignment.")
                if result['draft_revisions']:
                    notice+=" Changes are in unpublished drafts; published schedules are unchanged."

        else:raise SchedulingValidationError('Choose a profile action.')
        db.commit();return _form_back(back,message=notice)
    except OwnerReviewRequired as warning:
        db.rollback()
        return _profile_warning_response(request, principal, back + '#training', fields, warning)
    except PermissionError as exc:
        db.rollback();raise HTTPException(status_code=403,detail=str(exc))
    except (SchedulingValidationError,SchedulingConflict,ValueError,KeyError) as exc:
        db.rollback();return _form_back(back,error=str(exc))
    except SQLAlchemyError as exc:
        db.rollback()
        if getattr(getattr(exc, 'orig', None), 'sqlstate', None) == '55P03':
            return _form_back(back, error='This employee is being updated. Nothing was saved. Try again shortly.')
        return _form_back(back, error='The scheduling change could not be saved. Reload the employee profile.')
