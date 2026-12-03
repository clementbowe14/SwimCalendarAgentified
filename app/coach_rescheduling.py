from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from threading import BoundedSemaphore
from uuid import uuid4

from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app import db, timezones
from app.api_errors import (
    AppointmentNotReschedulable, AppointmentStale, AvailabilitySearchBudgetExceeded, CalendarAvailabilityUnavailable,
    ProviderSetupRequired, RescheduleOptionUnavailable, ResourceNotFound, SchedulingConflict,
)
from app.api_schemas import (
    CoachAppointmentReschedule, CoachAppointmentRescheduleOptions, CoachAppointmentRescheduleResponse,
    CoachAppointmentRescheduleSearch, CoachAppointmentRescheduleSlot, CoachClientAvailabilityWindowMutation,
    OneTimeAvailabilityCriteria,
)
from app.api_services import _client_availability_response, _search_coach_one_time_availability, _slot_response
from app.availability_search import AvailabilityRange, reschedule_inputs_are_current
from app.coach_appointments import load_coach_appointment
from app.external_calendar import CalendarBusySource, ExternalCalendarUnavailable
from app.google_calendar_availability_fence import lock_current_google_calendar_availability_fence
from app.models import (
    AppointmentDB, AppointmentRescheduleOptionDB, InstructorDB, LessonRequestDB, LocationInfo,
    ProviderWorkingHoursDB, SchedulerSettingsDB,
)
from app.provider_settings import ProviderNotFound, ProviderSetupIncomplete, require_provider_setup
from app.public_tokens import SLOT_OFFER_TTL_MINUTES


@dataclass(frozen=True)
class _AppointmentDetails:
    client_name: str
    location: LocationInfo
    duration_mins: int
    windows: list[CoachClientAvailabilityWindowMutation]
    start_time: datetime


def search_reschedule_options(
    instructor_id: str,
    appointment_id: str,
    request: CoachAppointmentRescheduleSearch,
    *,
    build_calendar_source: Callable[[Callable[[], Session]], CalendarBusySource],
) -> CoachAppointmentRescheduleOptions:
    with db.SessionLocal() as session:
        original, linked = load_coach_appointment(session, instructor_id, appointment_id)
        details = _appointment_details(session, original, linked, request.expected_revision)
    result = _search_replacement_times(
        instructor_id, appointment_id, details, request.requested_date, build_calendar_source,
    )
    with _availability_transaction(result) as session:
        original, linked = load_coach_appointment(session, instructor_id, appointment_id, lock=True)
        if _appointment_details(session, original, linked, request.expected_revision, lock=True) != details:
            raise AppointmentStale()
        _lock_calendar(session, result)
        now = _utc_now()
        expires_at = now + timedelta(minutes=SLOT_OFFER_TTL_MINUTES)
        existing = session.query(AppointmentRescheduleOptionDB).filter_by(appointment_id=appointment_id)
        existing.filter(
            (AppointmentRescheduleOptionDB.expires_at <= now)
            | (AppointmentRescheduleOptionDB.appointment_revision != request.expected_revision)
        ).delete()
        options = {(option.start_time, option.end_time): option for option in existing}
        slots = []
        for slot in result.slots:
            start = timezones.to_utc_storage(slot.start_time)
            end = timezones.to_utc_storage(slot.end_time)
            if start <= now:
                continue
            option = options.get((start, end))
            if option is None:
                option = AppointmentRescheduleOptionDB(
                    id=f"move_{uuid4().hex}", appointment_id=appointment_id,
                    appointment_revision=request.expected_revision, start_time=start, end_time=end,
                )
                session.add(option)
            option.expires_at = expires_at
            slots.append(CoachAppointmentRescheduleSlot(
                id=option.id, **_slot_response(slot).model_dump(), evidence=slot.evidence,
            ))
    return CoachAppointmentRescheduleOptions(
        client_name=details.client_name, location_address=details.location.address,
        duration_mins=details.duration_mins, timezone=result.timezone,
        start_date=result.start_date, end_date=result.end_date, slots=slots,
    )


def reschedule_coach_appointment(
    instructor_id: str,
    appointment_id: str,
    request: CoachAppointmentReschedule,
    *,
    permits: BoundedSemaphore,
    build_calendar_source: Callable[[Callable[[], Session]], CalendarBusySource],
) -> CoachAppointmentRescheduleResponse:
    with db.SessionLocal() as session:
        original, linked = load_coach_appointment(session, instructor_id, appointment_id)
        selection = _resolve_option(session, original, request)
        if isinstance(selection, CoachAppointmentRescheduleResponse):
            return selection
        details = _appointment_details(session, original, linked, request.expected_revision)
        selected_start = timezones.storage_to_aware_utc(selection.start_time)
        try:
            provider = require_provider_setup(instructor_id, session=session)
        except ProviderSetupIncomplete as exc:
            raise ProviderSetupRequired(list(exc.missing_fields)) from None
        except ProviderNotFound:
            raise ResourceNotFound("The instructor could not be found.") from None
        requested_date = timezones.requested_local_date(selected_start, provider.timezone)

    if not permits.acquire(blocking=False):
        raise AvailabilitySearchBudgetExceeded()
    try:
        result = _search_replacement_times(
            instructor_id, appointment_id, details, requested_date, build_calendar_source,
            requested_start=selected_start,
        )
        with _availability_transaction(result) as session:
            original, linked = load_coach_appointment(session, instructor_id, appointment_id, lock=True)
            selection = _resolve_option(session, original, request)
            if isinstance(selection, CoachAppointmentRescheduleResponse):
                return selection
            if (
                _appointment_details(session, original, linked, request.expected_revision, lock=True) != details
                or not any(
                    timezones.to_utc_storage(slot.start_time) == selection.start_time
                    and timezones.to_utc_storage(slot.end_time) == selection.end_time
                    for slot in result.slots
                )
            ):
                raise SchedulingConflict("This time is no longer available. Refresh recommended times.")
            db.lock_provider_schedule_starts(
                session, instructor_id, result.timezone, original.start_time, selection.start_time,
            )
            _lock_calendar(session, result)
            _lock_scheduling_configuration(session, instructor_id)
            if not reschedule_inputs_are_current(session, result, excluded_appointment_id=appointment_id):
                raise SchedulingConflict("This time is no longer available. Refresh recommended times.")
            now = _utc_now()
            if min(selection.expires_at, selection.start_time) <= now:
                raise RescheduleOptionUnavailable()
            return _replace_appointment(session, original, selection, now)
    except IntegrityError:
        raise SchedulingConflict("This time is no longer available. Refresh recommended times.") from None
    finally:
        permits.release()


@contextmanager
def _availability_transaction(result: AvailabilityRange) -> Iterator[Session]:
    try:
        with result.session_factory() as session, session.begin():
            yield session
    except OperationalError as exc:
        if getattr(exc.orig, "sqlstate", None) in {"55P03", "57014"}:
            raise AvailabilitySearchBudgetExceeded() from None
        raise


def _lock_scheduling_configuration(session: Session, instructor_id: str) -> None:
    # Provider settings hold this row while replacing working hours.
    # Its foreign key lock also keeps a first-time scheduling policy insert behind this commit.
    session.query(InstructorDB.id).filter_by(id=instructor_id).with_for_update().one()
    session.query(ProviderWorkingHoursDB.weekday).filter_by(instructor_id=instructor_id).order_by(
        ProviderWorkingHoursDB.weekday,
    ).with_for_update(read=True).all()
    session.query(SchedulerSettingsDB.instructor_id).filter_by(
        instructor_id=instructor_id,
    ).with_for_update(read=True).one_or_none()


def _appointment_details(
    session: Session, original: AppointmentDB, linked: LessonRequestDB | None,
    expected_revision: int, *, lock: bool = False,
) -> _AppointmentDetails:
    if original.revision != expected_revision:
        raise AppointmentStale()
    if (
        original.event_type != "lesson" or original.status != "scheduled" or original.is_break
        or original.cancelled_at is not None or not original.location_address
        or original.lat is None or original.lng is None
        or (linked is not None and (linked.status != "confirmed" or linked.recurrence != "single"))
    ):
        raise AppointmentNotReschedulable()
    seconds = (original.end_time - original.start_time).total_seconds()
    if not 900 <= seconds <= 14400 or seconds % 900:
        raise AppointmentNotReschedulable()

    client = db.get_client_profile_for_instructor(
        original.instructor_id, original.client_id, session=session, lock=lock,
    ) if original.client_id is not None else None
    try:
        if client and client["availability"]:
            windows = _client_availability_response(client)
            availability = [
                CoachClientAvailabilityWindowMutation.model_validate(window.model_dump(exclude={"id"}))
                for window in windows
            ]
        else:
            saved_windows = linked.client_availability_windows if linked is not None else None
            availability = [
                CoachClientAvailabilityWindowMutation.model_validate(window)
                for window in (saved_windows or [])
            ]
    except ValidationError:
        raise AppointmentNotReschedulable() from None

    saved_name = linked.client_name if linked is not None else original.title.removeprefix("Lesson with ")
    return _AppointmentDetails(
        client_name=client["name"] if client else saved_name,
        location=LocationInfo(
            address=original.location_address, lat=original.lat, lng=original.lng,
            is_instructor_facility=linked is not None and linked.location_type == "facility",
        ),
        duration_mins=int(seconds // 60),
        windows=availability,
        start_time=original.start_time,
    )


def _search_replacement_times(
    instructor_id: str, appointment_id: str, details: _AppointmentDetails, requested_date: date | None,
    build_calendar_source: Callable[[Callable[[], Session]], CalendarBusySource],
    *, requested_start: datetime | None = None,
) -> AvailabilityRange:
    criteria = OneTimeAvailabilityCriteria(
        start_date=requested_date, end_date=requested_date, duration_mins=details.duration_mins,
        windows=details.windows, limit=12 if requested_start is None else 1,
    )
    return _search_coach_one_time_availability(
        instructor_id, criteria, client_address=details.location.address,
        is_instructor_facility=details.location.is_instructor_facility,
        build_calendar_source=build_calendar_source, excluded_appointment_id=appointment_id,
        excluded_start=timezones.storage_to_aware_utc(details.start_time),
        target_location=details.location, requested_start=requested_start,
    )


def _resolve_option(
    session: Session, original: AppointmentDB, request: CoachAppointmentReschedule,
) -> AppointmentRescheduleOptionDB | CoachAppointmentRescheduleResponse:
    option = session.query(AppointmentRescheduleOptionDB).filter_by(
        id=request.slot_id, appointment_id=original.id, appointment_revision=request.expected_revision,
    ).one_or_none()
    if original.status == "rescheduled":
        replacement = session.query(AppointmentDB).filter_by(
            replaces_appointment_id=original.id, instructor_id=original.instructor_id,
        ).one_or_none()
        if (
            original.revision == request.expected_revision + 1
            and option is not None and replacement is not None
            and (option.start_time, option.end_time) == (replacement.start_time, replacement.end_time)
        ):
            return _response(replacement)
        raise AppointmentStale()
    if original.revision != request.expected_revision:
        raise AppointmentStale()
    if option is None or min(option.expires_at, option.start_time) <= _utc_now():
        raise RescheduleOptionUnavailable()
    return option


def _lock_calendar(session: Session, result: AvailabilityRange) -> None:
    if result.calendar_fence is not None:
        try:
            lock_current_google_calendar_availability_fence(session, fence=result.calendar_fence)
        except ExternalCalendarUnavailable:
            raise CalendarAvailabilityUnavailable() from None


def _replace_appointment(
    session: Session, original: AppointmentDB, option: AppointmentRescheduleOptionDB, now: datetime,
) -> CoachAppointmentRescheduleResponse:
    original.status = "rescheduled"
    original.revision += 1
    original.updated_at = now
    session.flush()
    replacement = AppointmentDB(
        id=f"app_{uuid4().hex[:8]}", instructor_id=original.instructor_id, client_id=original.client_id,
        request_id=original.request_id, title=original.title, start_time=option.start_time, end_time=option.end_time,
        location_address=original.location_address, lat=original.lat, lng=original.lng,
        event_type="lesson", status="scheduled", replaces_appointment_id=original.id,
    )
    session.add(replacement)
    session.flush()
    session.query(AppointmentRescheduleOptionDB).filter(
        AppointmentRescheduleOptionDB.appointment_id == original.id,
        AppointmentRescheduleOptionDB.id != option.id,
    ).delete()
    return _response(replacement)


def _response(appointment: AppointmentDB) -> CoachAppointmentRescheduleResponse:
    return CoachAppointmentRescheduleResponse(
        appointment_id=appointment.id,
        start_iso=timezones.storage_to_aware_utc(appointment.start_time),
        end_iso=timezones.storage_to_aware_utc(appointment.end_time),
    )


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)
