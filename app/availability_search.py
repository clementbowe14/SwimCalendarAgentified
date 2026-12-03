"""Bounded, provider-local search using the existing one-day scheduler."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from functools import partial
from time import monotonic
from typing import TypeVar

from sqlalchemy import event
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session

from app import db, timezones, tools
from app.api_errors import AvailabilitySearchBudgetExceeded, InvalidSchedulingRequest
from app.api_schemas import (
    PILOT_AVAILABILITY_DAYS,
    PROVIDER_WEEKDAYS,
    AvailabilityEmptyReason,
    OneTimeAvailabilityCriteria,
)
from app.engine import BufferPolicy
from app.external_calendar import (
    MAX_BUSY_QUERY_WINDOW,
    CalendarBusyInterval,
    CalendarBusySnapshot,
    CalendarBusySource,
    normalize_busy_intervals,
)
from app.google_calendar_availability_fence import (
    GoogleCalendarAvailabilityFence,
    check_current_google_calendar_availability_fence,
    claim_google_calendar_availability_fence,
    revalidate_google_calendar_availability_fence,
)
from app.models import (
    AppointmentDB, InstructorDB, LocationInfo, ProviderWorkingHoursDB, SchedulerSettingsDB, TimeSlotDTO,
)
from app.provider_settings import (
    ProviderConfiguration,
    ProviderNotFound,
    ProviderSetupIncomplete,
    require_provider_setup,
)
from app.routing import BaseRoutingProvider, RouteEstimate
from app.routing_cache import route_cache_session_factory
from app.routing_providers import routing_request_deadline
from app.scheduler_settings import InvalidSchedulerPolicy, load_buffer_policy


_SEARCH_SECONDS = 15
_MAX_ROUTING_CALLS = 96
_MAX_SEARCH_EVENTS = 768
_T = TypeVar("_T")


def _remaining_seconds(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise AvailabilitySearchBudgetExceeded()
    return remaining


def availability_search_deadline() -> float:
    return monotonic() + _SEARCH_SECONDS


def availability_search_session(deadline: float) -> Session:
    _remaining_seconds(deadline)
    session = db.SessionLocal()

    @event.listens_for(session, "after_begin")
    def apply_query_timeouts(_session, _transaction, connection):
        @event.listens_for(connection, "before_cursor_execute")
        def set_timeouts(_connection, cursor, statement, _parameters, _context, _executemany):
            # A failed statement can leave the transaction aborted until the savepoint is rolled back.
            if statement.startswith("ROLLBACK TO SAVEPOINT "):
                return
            remaining_ms = max(1, int(_remaining_seconds(deadline) * 1000))
            cursor.execute(
                "SELECT set_config('statement_timeout', %s, true), set_config('lock_timeout', %s, true)",
                (f"{remaining_ms}ms", f"{min(remaining_ms, 500)}ms"),
            )

    return session


class _BoundedRouting(BaseRoutingProvider):
    def __init__(self, provider: BaseRoutingProvider, deadline: float | None):
        self.provider = provider
        self.deadline = availability_search_deadline() if deadline is None else deadline
        self.remaining = _MAX_ROUTING_CALLS

    def check_deadline(self) -> None:
        _remaining_seconds(self.deadline)

    def _call(self, operation: Callable[[], _T]) -> _T:
        self.check_deadline()
        if self.remaining == 0:
            raise AvailabilitySearchBudgetExceeded()
        self.remaining -= 1
        token = routing_request_deadline.set(self.deadline)
        cache_token = route_cache_session_factory.set(partial(availability_search_session, self.deadline))
        try:
            result = operation()
        except OperationalError as exc:
            if getattr(exc.orig, "sqlstate", None) in {"55P03", "57014"}:
                raise AvailabilitySearchBudgetExceeded() from None
            raise
        finally:
            route_cache_session_factory.reset(cache_token)
            routing_request_deadline.reset(token)
        self.check_deadline()
        return result

    def geocode(self, address: str) -> tuple[float, float]:
        return self._call(lambda: self.provider.geocode(address))

    def get_distance_and_travel_time(
        self,
        origin_coords: tuple[float, float],
        dest_coords: tuple[float, float],
        departure_time: datetime | None = None,
        traffic_mode: str = "none",
    ) -> tuple[float, int]:
        return self._call(lambda: self.provider.get_distance_and_travel_time(
            origin_coords, dest_coords, departure_time=departure_time, traffic_mode=traffic_mode,
        ))

    def estimate_route(
        self,
        origin_coords: tuple[float, float],
        dest_coords: tuple[float, float],
        departure_time: datetime | None = None,
        traffic_mode: str = "none",
    ) -> RouteEstimate:
        return self._call(lambda: self.provider.estimate_route(
            origin_coords, dest_coords, departure_time=departure_time, traffic_mode=traffic_mode,
        ))


@dataclass(frozen=True)
class _ExactSlotInputs:
    provider: ProviderConfiguration
    policy: BufferPolicy
    day: date
    events: tuple[dict, ...]
    excluded_appointment_id: str | None


@dataclass(frozen=True)
class AvailabilityRange:
    start_date: date
    end_date: date
    timezone: str
    location: LocationInfo
    slots: list[TimeSlotDTO]
    empty_reason: AvailabilityEmptyReason | None
    calendar_fence: GoogleCalendarAvailabilityFence | None
    session_factory: Callable[[], Session]
    exact_slot_inputs: _ExactSlotInputs | None = field(default=None, repr=False)


@dataclass(frozen=True)
class _WorkingDay:
    date: date
    working_window: tuple[datetime, datetime]
    client_windows: list[tuple[time, time]]


@dataclass(frozen=True)
class _SearchDay(_WorkingDay):
    calendar_window: tuple[datetime, datetime]
    events: list[dict]


def search_one_time_availability(
    instructor_id: str,
    criteria: OneTimeAvailabilityCriteria,
    *,
    client_address: str,
    is_instructor_facility: bool,
    build_calendar_source: Callable[[Callable[[], Session]], CalendarBusySource] | None,
    now: datetime | None = None,
    compatibility_day: bool = False,
    excluded_start: datetime | None = None,
    excluded_appointment_id: str | None = None,
    target_location: LocationInfo | None = None,
    requested_start: datetime | None = None,
    deadline: float | None = None,
) -> AvailabilityRange:
    routing = _BoundedRouting(tools.routing_provider, deadline)
    sessions = partial(availability_search_session, routing.deadline)
    source_handoff: list[CalendarBusySource | None] = []
    try:
        fence = None

        with sessions() as session:
            session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            provider = require_provider_setup(instructor_id, session=session)
            today = timezones.requested_local_date(now or datetime.now(timezones.UTC), provider.timezone)
            start_date = criteria.start_date or today
            end_date = criteria.end_date or today + timedelta(days=PILOT_AVAILABILITY_DAYS - 1)
            # Compatibility callers request the complete set of starts for a specific day.
            if compatibility_day:
                if criteria.start_date is None or start_date != end_date:
                    raise InvalidSchedulingRequest("Choose one date.")
            elif start_date < today or (end_date - today).days >= PILOT_AVAILABILITY_DAYS:
                raise InvalidSchedulingRequest("Choose dates within the next 14 days, including today.")
            working_days, empty_reason = _working_days(provider, criteria, (start_date, end_date), routing)
            if working_days and build_calendar_source is not None:
                fence = claim_google_calendar_availability_fence(sessions, instructor_id=instructor_id)
                check_current_google_calendar_availability_fence(session, fence=fence)
            days = _read_search_days(
                provider, working_days, routing, session, excluded_appointment_id=excluded_appointment_id,
            )
            routing.check_deadline()
            policy = load_buffer_policy(instructor_id, operation="availability", session=session) if days else None

        location = target_location if target_location is not None else tools.resolve_availability_location(
            provider, client_address, is_instructor_facility, routing=routing,
        )
        busy_periods: list[CalendarBusyInterval] = []
        if days and build_calendar_source is not None:
            source_handoff.append(build_calendar_source(sessions))
            busy_periods = _read_busy_periods(source_handoff, instructor_id, days, routing)
    except (InvalidSchedulerPolicy, OperationalError) as exc:
        database_error = exc.__cause__ if isinstance(exc, InvalidSchedulerPolicy) else exc
        if isinstance(database_error, OperationalError) and getattr(database_error.orig, "sqlstate", None) in {"55P03", "57014"}:
            raise AvailabilitySearchBudgetExceeded() from None
        raise
    finally:
        try: source_handoff.clear()
        except BaseException:
            source_handoff.clear()
            raise
        finally:
            try: build_calendar_source = None
            except BaseException:
                build_calendar_source = None
                raise

    slots: list[TimeSlotDTO] = []
    if policy is not None:
        earliest = None
        limit = None
        if not compatibility_day:
            earliest = timezones.ensure_aware_utc(now or datetime.now(timezones.UTC))
            limit = criteria.limit
        if requested_start is not None:
            requested_start = timezones.ensure_aware_utc(requested_start)
            limit = 1
        slots = _find_range_slots(
            provider, criteria, location, days, busy_periods, routing, policy,
            earliest=earliest, limit=limit, excluded_start=excluded_start, requested_start=requested_start,
        )

    exact_slot_inputs = None
    if requested_start is not None and start_date == end_date and slots and policy is not None:
        day = days[0]
        exact_slot_inputs = _ExactSlotInputs(provider, policy, day.date, tuple(day.events), excluded_appointment_id)

    routing.check_deadline()
    if fence is not None:
        revalidate_google_calendar_availability_fence(sessions, fence=fence)
    routing.check_deadline()
    return AvailabilityRange(
        start_date, end_date, provider.timezone, location,
        slots, None if slots else empty_reason, fence, sessions, exact_slot_inputs,
    )


@contextmanager
def availability_write_transaction(result: AvailabilityRange) -> Iterator[Session]:
    try:
        with result.session_factory() as session, session.begin():
            yield session
    except OperationalError as exc:
        if getattr(exc.orig, "sqlstate", None) in {"55P03", "57014"}:
            raise AvailabilitySearchBudgetExceeded() from None
        raise


def lock_provider_scheduling_configuration(session: Session, instructor_id: str) -> None:
    # Provider settings hold this row while replacing working hours.
    # Its foreign key lock also keeps a first-time scheduling policy insert behind this commit.
    session.query(InstructorDB.id).filter_by(id=instructor_id).with_for_update().one()
    session.query(ProviderWorkingHoursDB.weekday).filter_by(instructor_id=instructor_id).order_by(
        ProviderWorkingHoursDB.weekday,
    ).with_for_update(read=True).all()
    session.query(SchedulerSettingsDB.instructor_id).filter_by(
        instructor_id=instructor_id,
    ).with_for_update(read=True).one_or_none()


def exact_slot_inputs_are_current(
    session: Session,
    result: AvailabilityRange,
    *,
    excluded_appointment_id: str | None = None,
) -> bool:
    """Compare the exact slot's database inputs in the caller's write transaction."""
    inputs = result.exact_slot_inputs
    if inputs is None or inputs.excluded_appointment_id != excluded_appointment_id:
        return False

    instructor_id = inputs.provider.id
    event_ids = {item["id"] for item in inputs.events}
    # The transaction may have read these rows before it acquired its locks.
    cached_inputs = [
        row for (model, key, _), row in session.identity_map.items()
        if (
            (model in (InstructorDB, ProviderWorkingHoursDB) and key[0] == instructor_id)
            or (model is AppointmentDB and key[0] in event_ids)
        )
    ]
    pending_changes = session.dirty | session.deleted
    if any(row in pending_changes for row in cached_inputs):
        return False
    try:
        with session.no_autoflush:
            for row in cached_inputs:
                session.expire(row)
            provider = require_provider_setup(instructor_id, session=session)
            if provider != inputs.provider:
                return False
            policy = load_buffer_policy(instructor_id, operation="availability", session=session)
            if policy != inputs.policy:
                return False
            events = tools.routing_events_for_date(
                instructor_id, inputs.day, provider.timezone,
                excluded_appointment_id=excluded_appointment_id, session=session, limit=len(inputs.events) + 1,
            )
    except (ProviderNotFound, ProviderSetupIncomplete, InvalidSchedulerPolicy, SQLAlchemyError):
        return False
    return tuple(events) == inputs.events


def _find_range_slots(
    provider: ProviderConfiguration,
    criteria: OneTimeAvailabilityCriteria,
    location: LocationInfo,
    days: list[_SearchDay],
    busy_periods: list[CalendarBusyInterval],
    routing: _BoundedRouting,
    policy: BufferPolicy,
    *,
    earliest: datetime | None,
    limit: int | None,
    excluded_start: datetime | None,
    requested_start: datetime | None,
) -> list[TimeSlotDTO]:
    zone = timezones.get_zone(provider.timezone)
    slots: list[TimeSlotDTO] = []
    event_count = sum(len(day.events) for day in days)
    for day in days:
        routing.check_deadline()
        calendar_start, calendar_end = day.calendar_window
        snapshot = CalendarBusySnapshot("verified", normalize_busy_intervals(
            (
                period for period in busy_periods
                if period.start < calendar_end and period.end > calendar_start
            ),
            window_start=calendar_start, window_end=calendar_end,
        ))
        external_events = tools.external_busy_events_from_snapshot(snapshot, internal_events=day.events)
        event_count += len(external_events)
        if event_count > _MAX_SEARCH_EVENTS:
            raise AvailabilitySearchBudgetExceeded()
        slots.extend(tools.slots_for_working_day(
            provider, day.date, day.working_window, location, [*day.events, *external_events],
            policy=policy, duration_mins=criteria.duration_mins,
            routing=routing,
            slot_filter=lambda start, end: (
                (requested_start is None or start == requested_start)
                and start != excluded_start
                and (earliest is None or start >= earliest)
                and _fits_client_windows(start.astimezone(zone), end, day.client_windows)
            ),
            slot_limit=None if limit is None else limit - len(slots),
        ))
        if limit is not None and len(slots) == limit:
            break
    return slots


def _working_days(
    provider: ProviderConfiguration,
    criteria: OneTimeAvailabilityCriteria,
    date_range: tuple[date, date],
    routing: _BoundedRouting,
) -> tuple[list[_WorkingDay], AvailabilityEmptyReason]:
    days: list[_WorkingDay] = []
    has_working_day = False
    zone = timezones.get_zone(provider.timezone)
    start_date, end_date = date_range
    for offset in range((end_date - start_date).days + 1):
        routing.check_deadline()
        day = start_date + timedelta(days=offset)
        working = tools.working_window_utc(provider, day)
        if working is None:
            continue
        has_working_day = True
        work_start, work_end = (edge.astimezone(zone).time() for edge in working)
        windows = [
            (start, end)
            for start, end in _windows_for_weekday(criteria, PROVIDER_WEEKDAYS[day.weekday()])
            if start < work_end and end > work_start
        ]
        if criteria.windows and not windows:
            continue
        days.append(_WorkingDay(day, working, windows))
    if days:
        return days, "no_safe_slots"
    return [], "outside_client_windows" if has_working_day else "no_working_hours"


def _read_search_days(
    provider: ProviderConfiguration,
    working_days: list[_WorkingDay],
    routing: _BoundedRouting,
    session: Session,
    *,
    excluded_appointment_id: str | None = None,
) -> list[_SearchDay]:
    days: list[_SearchDay] = []
    remaining_events = _MAX_SEARCH_EVENTS
    for day in working_days:
        routing.check_deadline()
        events = tools.routing_events_for_date(
            provider.id, day.date, provider.timezone,
            excluded_appointment_id=excluded_appointment_id, session=session, limit=remaining_events + 1,
        )
        remaining_events -= len(events)
        if remaining_events < 0:
            raise AvailabilitySearchBudgetExceeded()
        days.append(_SearchDay(
            day.date, day.working_window, day.client_windows,
            tools.routing_calendar_window(*day.working_window, events), events,
        ))
    return days


def _read_busy_periods(
    source_handoff: list[CalendarBusySource | None],
    instructor_id: str,
    days: list[_SearchDay],
    routing: _BoundedRouting,
) -> list[CalendarBusyInterval]:
    start = min(day.calendar_window[0] for day in days)
    end = max(day.calendar_window[1] for day in days)
    periods: list[CalendarBusyInterval] = []
    while start < end:
        routing.check_deadline()
        # Adjacent routing anchors can extend beyond the 14 local search days.
        chunk_end = min(end, start + MAX_BUSY_QUERY_WINDOW)
        snapshot = tools.query_scheduling_calendar(
            source_handoff, instructor_id=instructor_id, window_start=start, window_end=chunk_end,
        )
        routing.check_deadline()
        periods.extend(snapshot.periods)
        if len(periods) > _MAX_SEARCH_EVENTS:
            raise AvailabilitySearchBudgetExceeded()
        start = chunk_end
    return periods


def _windows_for_weekday(
    criteria: OneTimeAvailabilityCriteria,
    weekday: str,
) -> list[tuple[time, time]]:
    windows = sorted(
        (time.fromisoformat(window.start_time), time.fromisoformat(window.end_time))
        for window in criteria.windows
        if weekday in window.days
    )
    merged: list[tuple[time, time]] = []
    for start, end in windows:
        if merged and start <= merged[-1][1]:
            previous_start, previous_end = merged[-1]
            merged[-1] = (previous_start, max(previous_end, end))
        else:
            merged.append((start, end))
    return merged


def _fits_client_windows(first: datetime, end_utc: datetime, windows: list[tuple[time, time]]) -> bool:
    if not windows:
        return True
    last = (end_utc - timedelta(microseconds=1)).astimezone(first.tzinfo)
    if first.date() != last.date():
        return False
    for start, end in windows:
        if not (start <= first.time() < end and start <= last.time() < end):
            continue
        if first.utcoffset() == last.utcoffset():
            return True
        # Across a clock change, both endpoints can fit while part of the lesson falls outside.
        first_utc = timezones.ensure_aware_utc(first)
        minutes = int((end_utc - first_utc).total_seconds() // 60)
        if all(
            start <= (first_utc + timedelta(minutes=minute)).astimezone(first.tzinfo).time() < end
            for minute in range(1, minutes)
        ):
            return True
    return False
