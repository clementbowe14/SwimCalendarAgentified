from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import math
import re
from threading import BoundedSemaphore
from typing import NoReturn, Optional
from urllib.parse import quote
import uuid

from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app import db, timezones, tools
from app.api_errors import (
    AlternativeSlotContextMismatch,
    AppointmentCancelled,
    ApiException,
    AvailabilitySearchBudgetExceeded,
    BlockerStale,
    CalendarAvailabilityUnavailable,
    CalendarLinksUnavailable,
    GeocodingFailed as GeocodingFailedApiError,
    IdempotencyConflict,
    InvalidSchedulingRequest,
    LessonRequestChanged,
    LessonRequestConfirmConflict,
    LessonRequestExpired,
    LessonRequestNotFound,
    ProviderSetupRequired,
    ResourceNotFound,
    RoutingConfigurationError,
    RoutingEstimateFailed as RoutingEstimateFailedApiError,
    RoutingProviderUnavailable as RoutingProviderUnavailableApiError,
    RoutingTimeout as RoutingTimeoutApiError,
    SchedulingConflict,
    SchedulingPolicyStale,
    SchedulingPolicyValidationError,
    UnsupportedRecurrence,
)
from app.api_schemas import (
    AppointmentResponse,
    AvailabilitySearchRequest,
    AvailabilitySearchResponse,
    BookLessonResponse,
    CoachAvailabilityRangeRequest,
    CoachAvailabilityRangeResponse,
    CoachAvailabilitySlotResponse,
    CoachBookLessonRequest,
    CoachBlockerScheduleItemResponse,
    CoachBlockerMutation,
    CoachBlockerResponse,
    CoachBlockerUpdate,
    CoachCalendarConnectionResponse,
    CoachClientAvailabilityWindowResponse,
    CoachClientListResponse,
    CoachClientLocationResponse,
    CoachClientProfileResponse,
    CoachClientResponse,
    CoachCommandCenterSnapshot,
    CoachEmailDeliveryResponse,
    CoachLessonRequestActionResponse,
    CoachLessonRequestAlternativeOption,
    CoachLessonRequestAlternativeOptionsResponse,
    CoachLessonRequestAlternativesRequest,
    CoachLessonRequestConfirmResponse,
    CoachLessonRequestConfirmRequest,
    CoachLessonRequestResponse,
    CoachLessonScheduleItemResponse,
    CoachScheduleItemResponse,
    CoachScheduleResponse,
    CoachSchedulerRules,
    CoachSchedulingPolicyResponse,
    CoachSchedulingPolicyUpdate,
    CoachTimeSlotResponse,
    CoachInstructorProfileResponse,
    CoachProviderLocationResponse,
    CoachProviderServiceResponse,
    CoachProviderSettingsResponse,
    CoachProviderSettingsUpdate,
    CoachProviderWorkingHours,
    InstructorProfileResponse,
    LocationResponse,
    OneTimeAvailabilityCriteria,
    TimeSlotResponse,
    ClientInviteCalendarLinks,
)
from app.availability_search import (
    AvailabilityRange,
    availability_search_deadline,
    availability_search_session,
    availability_write_transaction,
    exact_slot_inputs_are_current,
    lock_provider_scheduling_configuration,
    search_one_time_availability,
)
from app.calendar_connections import (
    CalendarConnectionOwnerNotFound,
    disconnect_google_calendar,
    get_google_calendar_connection_status,
)
from app.calendar_handoff import calendar_ics, calendar_links
from app.config import demo_data_access_enabled_from_env
from app.external_calendar import (
    CalendarBusySnapshot,
    CalendarBusySource,
    ExternalCalendarUnavailable,
    query_calendar_busy_snapshot,
)
from app.google_calendar_availability_fence import (
    GoogleCalendarAvailabilityFence,
    claim_google_calendar_availability_fence,
    lock_current_google_calendar_availability_fence,
)
from app.models import (
    AppointmentDB,
    InviteSlotOfferDB,
    InviteTokenDB,
    LessonRequestDB,
    LocationInfo,
    TimeSlotDTO,
)
from app.notifications import (
    alternatives_publication_replayed,
    coach_email_delivery_for_request,
    enqueue_alternatives,
    list_coach_email_deliveries,
)
from app.provider_settings import (
    ProviderConfiguration,
    ProviderLocation,
    ProviderNotFound,
    ProviderSetupIncomplete,
    WEEKDAY_NAMES,
    load_provider_configuration,
    require_provider_setup,
    save_provider_configuration,
    service_location_matches,
)
from app.public_tokens import (
    RANGE_SLOT_OFFER_PREFIX,
    SLOT_OFFER_TTL_MINUTES,
    is_range_slot_offer,
    legacy_slot_search_revision,
    require_active_lesson_request_invite,
    retire_alternative_offers,
    retire_request_search_offers,
)
from app.routing import (
    GeocodeFailed,
    RouteEstimateFailed,
    RoutingProviderNotConfigured,
    RoutingProviderUnavailable,
    RoutingTimeout,
)
from app.routing_cache import read_only_database_route_cache
from app.engine import BufferPolicy
from app.scheduler_settings import (
    load_buffer_policy,
    load_scheduler_rules,
    load_scheduler_settings_projection,
    load_scheduling_policy,
    save_scheduling_policy,
)


def get_instructor_profile(instructor_id: str) -> InstructorProfileResponse:
    instructor = db.get_instructor_info(instructor_id)
    if not instructor:
        raise ResourceNotFound("The instructor could not be found.")
    try:
        configuration = load_provider_configuration(instructor_id)
    except ProviderNotFound:
        raise ResourceNotFound("The instructor could not be found.")
    service_location = configuration.service_location
    first_enabled = next(
        (row for row in configuration.working_hours if row.enabled),
        None,
    )
    return InstructorProfileResponse(
        id=instructor.id,
        name=configuration.display_name,
        main_address=service_location.address if service_location else "",
        lat=service_location.lat if service_location else 0.0,
        lng=service_location.lng if service_location else 0.0,
        work_start_time=(first_enabled.start_time if first_enabled else None) or "",
        work_end_time=(first_enabled.end_time if first_enabled else None) or "",
        timezone=configuration.timezone,
    )


def get_coach_provider_settings(instructor_id: str) -> CoachProviderSettingsResponse:
    try:
        return _provider_settings_response(load_provider_configuration(instructor_id))
    except ProviderNotFound as exc:
        raise ResourceNotFound("The instructor could not be found.") from exc


def get_coach_google_calendar_connection_status(
    account_id: str,
) -> CoachCalendarConnectionResponse:
    try:
        with db.SessionLocal() as session:
            status = get_google_calendar_connection_status(
                session,
                account_id=account_id,
            )
    except CalendarConnectionOwnerNotFound as exc:
        raise ResourceNotFound("The provider could not be found.") from exc
    return CoachCalendarConnectionResponse.model_validate(status, from_attributes=True)


def disconnect_coach_google_calendar(account_id: str) -> CoachCalendarConnectionResponse:
    try:
        with db.SessionLocal.begin() as session:
            status = disconnect_google_calendar(session, account_id=account_id)
    except CalendarConnectionOwnerNotFound as exc:
        raise ResourceNotFound("The provider could not be found.") from exc
    return CoachCalendarConnectionResponse.model_validate(status, from_attributes=True)


def list_coach_clients(instructor_id: str) -> CoachClientListResponse:
    configuration = _client_read_provider_configuration(instructor_id)
    clients = db.list_client_profiles_for_instructor(instructor_id)
    return CoachClientListResponse(
        clients=[
            _client_profile_response(client, configuration)
            for client in clients
        ]
    )


def get_coach_client(
    instructor_id: str,
    client_id: str,
) -> CoachClientProfileResponse:
    configuration = _client_read_provider_configuration(instructor_id)
    client = db.get_client_profile_for_instructor(instructor_id, client_id)
    if client is None:
        raise ResourceNotFound("The client could not be found.")
    return _client_profile_response(client, configuration)


def _client_read_provider_configuration(
    instructor_id: str,
) -> ProviderConfiguration:
    try:
        return load_provider_configuration(instructor_id)
    except ProviderNotFound as exc:
        raise ResourceNotFound("The instructor could not be found.") from exc


def _client_profile_response(
    client: dict,
    configuration: ProviderConfiguration,
) -> CoachClientProfileResponse:
    client_location = _client_profile_location_response(client)
    effective_location = client_location
    if client["location_mode"] == "service_location":
        effective_location = _client_service_location_response(
            configuration.service_location
        )
    return CoachClientProfileResponse(
        id=client["id"],
        name=client["name"],
        phone=_optional_contact(client["phone"]),
        email=_optional_contact(client["email"]),
        notes=client["notes"],
        location_mode=client["location_mode"],
        client_location=client_location,
        effective_location=effective_location,
        default_duration_mins=client["default_duration_mins"],
        availability=_client_availability_response(client),
        revision=client["revision"],
    )


def _client_availability_response(client: dict) -> list[CoachClientAvailabilityWindowResponse]:
    return [
        CoachClientAvailabilityWindowResponse(
            id=window["id"],
            days=[
                weekday
                for index, weekday in enumerate(WEEKDAY_NAMES)
                if window["day_mask"] & (1 << index)
            ],
            start_time=window["start_time"].strftime("%H:%M"),
            end_time=window["end_time"].strftime("%H:%M"),
        )
        for window in client["availability"]
    ]


def _client_profile_location_response(
    client: dict,
) -> Optional[CoachClientLocationResponse]:
    if (
        client["default_location_address"] is None
        or client["default_lat"] is None
        or client["default_lng"] is None
    ):
        return None
    return CoachClientLocationResponse(
        address=client["default_location_address"],
        lat=client["default_lat"],
        lng=client["default_lng"],
    )


def _client_service_location_response(
    location: Optional[ProviderLocation],
) -> Optional[CoachClientLocationResponse]:
    if location is None:
        return None
    return CoachClientLocationResponse(
        address=location.address,
        lat=location.lat,
        lng=location.lng,
    )


def _optional_contact(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    normalized = value.strip()
    return normalized or None


def update_coach_provider_settings(
    instructor_id: str,
    request: CoachProviderSettingsUpdate,
) -> CoachProviderSettingsResponse:
    try:
        current = load_provider_configuration(instructor_id)
    except ProviderNotFound as exc:
        raise ResourceNotFound("The instructor could not be found.") from exc

    geocode_cache: dict[str, tuple[float, float]] = {}
    base_coords = _provider_location_coordinates(
        request.base_address,
        current.base_location,
        "base_address",
        geocode_cache,
    )
    service_coords = _provider_location_coordinates(
        request.service_address,
        current.service_location,
        "service_address",
        geocode_cache,
    )
    try:
        saved = save_provider_configuration(
            instructor_id,
            display_name=request.display_name,
            business_name=request.business_name,
            timezone_name=request.timezone,
            base_address=request.base_address,
            base_coords=base_coords,
            service_address=request.service_address,
            service_coords=service_coords,
            service_name=request.service_name,
            default_duration_mins=request.default_duration_mins,
            working_hours=request.working_hours,
        )
    except ProviderNotFound as exc:
        raise ResourceNotFound("The instructor could not be found.") from exc
    return _provider_settings_response(saved)


def _provider_settings_response(
    configuration: ProviderConfiguration,
) -> CoachProviderSettingsResponse:
    return CoachProviderSettingsResponse(
        id=configuration.id,
        display_name=configuration.display_name,
        business_name=configuration.business_name,
        timezone=configuration.timezone,
        base_location=_provider_location_response(configuration.base_location),
        service=CoachProviderServiceResponse(
            name=configuration.service_name,
            default_duration_mins=configuration.default_duration_mins,
            location=_provider_location_response(configuration.service_location),
        ),
        working_hours=[
            CoachProviderWorkingHours(**hours.__dict__)
            for hours in configuration.working_hours
        ],
        setup_complete=configuration.setup_complete,
        setup_missing_fields=list(configuration.setup_missing_fields),
    )


def _provider_location_response(
    location: Optional[ProviderLocation],
) -> Optional[CoachProviderLocationResponse]:
    if location is None:
        return None
    return CoachProviderLocationResponse(
        address=location.address,
        lat=location.lat,
        lng=location.lng,
    )


def _provider_location_coordinates(
    address: str,
    current: Optional[ProviderLocation],
    field: str,
    cache: dict[str, tuple[float, float]],
) -> tuple[float, float]:
    normalized = address.strip()
    if current is not None and normalized == current.address:
        return current.lat, current.lng
    cache_key = normalized.casefold()
    if cache_key in cache:
        return cache[cache_key]
    try:
        lat, lng = tools.routing_provider.geocode(normalized)
    except GeocodeFailed as exc:
        raise GeocodingFailedApiError({"field": field}) from exc
    except RoutingTimeout as exc:
        raise RoutingTimeoutApiError() from exc
    except RoutingProviderUnavailable as exc:
        raise RoutingProviderUnavailableApiError() from exc
    except RoutingProviderNotConfigured as exc:
        raise RoutingConfigurationError() from exc
    except RouteEstimateFailed as exc:
        raise RoutingEstimateFailedApiError() from exc
    if (
        not math.isfinite(lat)
        or not math.isfinite(lng)
        or not -90 <= lat <= 90
        or not -180 <= lng <= 180
    ):
        raise GeocodingFailedApiError({"field": field})
    cache[cache_key] = (lat, lng)
    return cache[cache_key]


def get_coach_command_center_snapshot(
    instructor_id: str,
    snapshot_date: date,
) -> CoachCommandCenterSnapshot:
    try:
        configuration = load_provider_configuration(instructor_id)
    except ProviderNotFound as exc:
        raise ResourceNotFound("The instructor could not be found.") from exc
    service_location = configuration.service_location
    first_enabled = next(
        (row for row in configuration.working_hours if row.enabled),
        None,
    )
    coach_instructor = CoachInstructorProfileResponse(
        id=configuration.id,
        name=configuration.display_name,
        main_address=service_location.address if service_location else "",
        lat=service_location.lat if service_location else 0.0,
        lng=service_location.lng if service_location else 0.0,
        work_start_time=(first_enabled.start_time if first_enabled else None) or "",
        work_end_time=(first_enabled.end_time if first_enabled else None) or "",
        timezone=configuration.timezone,
        business_name=configuration.presentation_business_name,
        base_location=_provider_location_response(configuration.base_location),
        service=CoachProviderServiceResponse(
            name=configuration.service_name,
            default_duration_mins=configuration.default_duration_mins,
            location=_provider_location_response(configuration.service_location),
        ),
        working_hours=[
            CoachProviderWorkingHours(**hours.__dict__)
            for hours in configuration.working_hours
        ],
        setup_complete=configuration.setup_complete,
        setup_missing_fields=list(configuration.setup_missing_fields),
    )
    clients = [
        _client_response(client, coach_instructor)
        for client in db.get_clients_for_instructor(instructor_id)
    ]
    schedule = [
        coach_schedule_item(appointment, service_address=coach_instructor.main_address)
        for appointment in db.get_local_appointments_for_date(
            instructor_id, snapshot_date.isoformat(), timezone_name=configuration.timezone
        )
    ]
    requests = [
        _coach_lesson_request_response(request)
        for request in db.get_pending_lesson_requests_for_instructor(instructor_id)
    ]
    rules, scheduling_policy = load_scheduler_settings_projection(
        instructor_id,
        operation="command_center_snapshot",
    )
    return CoachCommandCenterSnapshot(
        instructor=coach_instructor,
        date=snapshot_date,
        clients=clients,
        schedule=schedule,
        requests=requests,
        email_deliveries=list_coach_email_deliveries(instructor_id),
        rules=rules,
        scheduling_policy=scheduling_policy,
    )


def get_coach_scheduler_settings(instructor_id: str) -> CoachSchedulerRules:
    return load_scheduler_rules(instructor_id, operation="read_settings")


def get_coach_scheduling_policy(
    instructor_id: str,
) -> CoachSchedulingPolicyResponse:
    return load_scheduling_policy(instructor_id, operation="read_scheduling_policy")


def update_coach_scheduling_policy(
    instructor_id: str,
    update: CoachSchedulingPolicyUpdate,
) -> CoachSchedulingPolicyResponse:
    current = load_scheduling_policy(
        instructor_id,
        operation="update_scheduling_policy",
    )
    if update.expected_revision != current.revision:
        raise SchedulingPolicyStale()

    current_ids = [tier.id for tier in current.distance_buffer_tiers]
    update_ids = [tier.id for tier in update.distance_buffer_tiers]
    if update_ids != current_ids:
        raise SchedulingPolicyValidationError(
            "Distance buffer tier ids must exactly match the saved server order."
        )

    buffer_minutes_by_id = {
        tier.id: tier.buffer_mins for tier in update.distance_buffer_tiers
    }
    merged_tiers = [
        tier.model_copy(update={"buffer_mins": buffer_minutes_by_id[tier.id]})
        for tier in current.distance_buffer_tiers
    ]
    candidate = CoachSchedulingPolicyResponse(
        revision=current.revision,
        distance_buffers_enabled=update.distance_buffers_enabled,
        post_break_recovery_mins=update.post_break_recovery_mins,
        distance_buffer_tiers=merged_tiers,
    )
    saved = save_scheduling_policy(
        instructor_id,
        expected_revision=update.expected_revision,
        policy=candidate,
    )
    if saved is None:
        raise SchedulingPolicyStale()
    return saved


def get_coach_schedule(instructor_id: str, schedule_date: date) -> CoachScheduleResponse:
    instructor = get_instructor_profile(instructor_id)
    appointments = db.get_appointments_for_date(instructor_id, schedule_date.isoformat())
    return CoachScheduleResponse(
        instructor=instructor,
        date=schedule_date,
        appointments=[
            AppointmentResponse(
                id=appointment["id"],
                title=appointment["title"],
                start_time=appointment["start_time"],
                end_time=appointment["end_time"],
                location_address=appointment["location_address"],
                lat=appointment["lat"],
                lng=appointment["lng"],
                is_break=appointment["is_break"],
                blocker_kind=appointment["blocker_kind"],
                revision=appointment["revision"],
            )
            for appointment in appointments
        ],
    )


def get_coach_blockers(
    instructor_id: str,
    blocker_date: date,
) -> list[CoachBlockerResponse]:
    configuration = _blocker_provider_configuration(instructor_id)
    return [
        _blocker_response(row, configuration.timezone)
        for row in db.list_blockers_for_date(
            instructor_id,
            blocker_date.isoformat(),
            configuration.timezone,
        )
    ]


def create_coach_blocker(
    instructor_id: str,
    request: CoachBlockerMutation,
    idempotency_key: str,
) -> CoachBlockerResponse:
    replay = _blocker_creation_replay(instructor_id, idempotency_key, request)
    if replay is not None:
        return replay
    configuration = _blocker_provider_configuration(instructor_id)
    _require_blocker_timezone(request, configuration.timezone)
    start_time, end_time = _blocker_instants(request, configuration.timezone)
    address, lat, lng = _blocker_location(request)
    try:
        row = db.create_blocker(
            instructor_id,
            kind=request.kind,
            title=request.title,
            start_time=start_time,
            end_time=end_time,
            location_address=address,
            lat=lat,
            lng=lng,
            idempotency_key=idempotency_key,
            timezone_name=configuration.timezone,
        )
    except db.IdempotencyKeyConflictError as exc:
        replay = _blocker_creation_replay(instructor_id, idempotency_key, request)
        if replay is not None:
            return replay
        raise IdempotencyConflict() from exc
    except db.ScheduleConflictError as exc:
        raise SchedulingConflict(
            "That event overlaps another active schedule item."
        ) from exc
    return _blocker_response(
        row,
        row.get("creation_timezone", configuration.timezone),
    )


def _blocker_creation_replay(
    instructor_id: str,
    idempotency_key: str,
    request: CoachBlockerMutation,
) -> Optional[CoachBlockerResponse]:
    try:
        existing = db.get_blocker_creation_by_idempotency_key(
            instructor_id,
            idempotency_key,
        )
    except db.IdempotencyKeyConflictError as exc:
        raise IdempotencyConflict() from exc
    if existing is None:
        return None
    try:
        start_time, end_time = _blocker_instants(
            request,
            existing["creation_timezone"],
        )
    except ApiException as exc:
        raise IdempotencyConflict() from exc
    if not _blocker_request_matches_row(existing, request, start_time, end_time):
        raise IdempotencyConflict()
    return _blocker_response(existing, existing["creation_timezone"])


def update_coach_blocker(
    instructor_id: str,
    blocker_id: str,
    request: CoachBlockerUpdate,
) -> CoachBlockerResponse:
    configuration = _blocker_provider_configuration(instructor_id)
    existing = db.get_active_blocker(instructor_id, blocker_id)
    if existing is None:
        raise ResourceNotFound("The schedule event could not be found.")
    if existing["revision"] != request.expected_revision:
        raise BlockerStale()
    _require_blocker_timezone(request, configuration.timezone)
    start_time, end_time = _blocker_instants(request, configuration.timezone)
    address, lat, lng = _blocker_location(request)
    try:
        row = db.update_blocker(
            instructor_id,
            blocker_id,
            expected_revision=request.expected_revision,
            kind=request.kind,
            title=request.title,
            start_time=start_time,
            end_time=end_time,
            location_address=address,
            lat=lat,
            lng=lng,
            timezone_name=configuration.timezone,
        )
    except db.BlockerNotFoundError as exc:
        raise ResourceNotFound("The schedule event could not be found.") from exc
    except db.BlockerStaleError as exc:
        raise BlockerStale() from exc
    except db.ScheduleConflictError as exc:
        raise SchedulingConflict(
            "That event overlaps another active schedule item."
        ) from exc
    return _blocker_response(row, configuration.timezone)


def delete_coach_blocker(
    instructor_id: str,
    blocker_id: str,
    expected_revision: int,
) -> None:
    try:
        db.delete_blocker(
            instructor_id,
            blocker_id,
            expected_revision=expected_revision,
        )
    except db.BlockerNotFoundError as exc:
        raise ResourceNotFound("The schedule event could not be found.") from exc
    except db.BlockerStaleError as exc:
        raise BlockerStale() from exc


def _blocker_provider_configuration(instructor_id: str) -> ProviderConfiguration:
    try:
        configuration = load_provider_configuration(instructor_id)
    except ProviderNotFound as exc:
        raise ResourceNotFound("The instructor could not be found.") from exc
    try:
        timezones.get_zone(configuration.timezone)
    except timezones.InvalidTimezoneError as exc:
        raise ProviderSetupRequired(["timezone"]) from exc
    return configuration


def _require_blocker_timezone(request: CoachBlockerMutation, timezone_name: str) -> None:
    if request.expected_timezone is not None and request.expected_timezone != timezone_name:
        raise ApiException(
            "BLOCKER_TIMEZONE_CHANGED",
            "Your provider time zone changed. Reload Schedule before saving this event.",
            409,
        )


def _blocker_instants(
    request: CoachBlockerMutation,
    timezone_name: str,
) -> tuple[datetime, datetime]:
    start_time = _blocker_instant(
        request.date,
        request.start_time,
        timezone_name,
        "start_time",
    )
    end_time = _blocker_instant(
        request.date,
        request.end_time,
        timezone_name,
        "end_time",
    )
    if end_time <= start_time:
        raise ApiException(
            "VALIDATION_ERROR",
            "End time must be later than start time.",
            422,
            {"field": "end_time"},
        )
    return start_time, end_time


def _blocker_instant(
    blocker_date: date,
    value: str,
    timezone_name: str,
    field: str,
) -> datetime:
    try:
        return timezones.parse_local_date_time(blocker_date, value, timezone_name)
    except timezones.NonexistentLocalTimeError as exc:
        raise ApiException(
            "VALIDATION_ERROR",
            "That local time does not exist because of daylight saving time.",
            422,
            {"field": field, "reason": "nonexistent_local_time"},
        ) from exc
    except timezones.AmbiguousLocalTimeError as exc:
        raise ApiException(
            "VALIDATION_ERROR",
            "That local time occurs twice because of daylight saving time. Choose another time.",
            422,
            {"field": field, "reason": "ambiguous_local_time"},
        ) from exc


def _blocker_location(
    request: CoachBlockerMutation,
) -> tuple[Optional[str], Optional[float], Optional[float]]:
    if request.location_address is None:
        return None, None, None
    lat, lng = _provider_location_coordinates(
        request.location_address,
        None,
        "location_address",
        {},
    )
    return request.location_address, lat, lng


def _blocker_request_matches_row(
    row: dict,
    request: CoachBlockerMutation,
    start_time: datetime,
    end_time: datetime,
) -> bool:
    return (
        row["event_type"] == "block"
        and row["blocker_kind"] == request.kind
        and row["title"] == request.title
        and timezones.to_utc_storage(row["start_time"])
        == timezones.to_utc_storage(start_time)
        and timezones.to_utc_storage(row["end_time"])
        == timezones.to_utc_storage(end_time)
        and row["location_address"] == request.location_address
    )


def _blocker_response(
    row: dict,
    timezone_name: str,
) -> CoachBlockerResponse:
    location = None
    if (
        row["location_address"] is not None
        and row["lat"] is not None
        and row["lng"] is not None
    ):
        location = LocationResponse(
            address=row["location_address"],
            lat=row["lat"],
            lng=row["lng"],
            is_instructor_facility=False,
        )
    start_time = row["start_time"]
    end_time = row["end_time"]
    return CoachBlockerResponse(
        id=row["id"],
        kind=row["blocker_kind"] or "break",
        title=row["title"],
        start_time=start_time,
        end_time=end_time,
        local_date=start_time.date(),
        local_start_time=start_time.strftime("%H:%M"),
        local_end_time=end_time.strftime("%H:%M"),
        timezone=timezone_name,
        revision=row["revision"],
        location=location,
    )


def _client_response(client: dict, instructor: CoachInstructorProfileResponse) -> CoachClientResponse:
    service_location = instructor.service.location
    fallback_address = service_location.address if service_location else instructor.main_address
    fallback_lat = service_location.lat if service_location else instructor.lat
    fallback_lng = service_location.lng if service_location else instructor.lng
    address = client["default_location_address"] or fallback_address
    lat = client["default_lat"] if client["default_lat"] is not None else fallback_lat
    lng = client["default_lng"] if client["default_lng"] is not None else fallback_lng
    is_facility = (
        service_location is not None
        and address == service_location.address
        and lat == service_location.lat
        and lng == service_location.lng
    )
    return CoachClientResponse(
        id=client["id"],
        name=client["name"],
        phone=client["phone"] or "",
        email=client["email"] or "",
        default_location=LocationResponse(
            address=address,
            lat=lat,
            lng=lng,
            is_instructor_facility=is_facility,
        ),
        location_mode="instructor_facility" if is_facility else "client_home",
        lesson_duration_mins=45,
        history_summary="Loaded from client profile",
    )


def coach_schedule_item(
    appointment: dict,
    *,
    service_address: str | None,
) -> CoachScheduleItemResponse:
    is_blocker = appointment["event_type"] == "block"
    blocker_kind = appointment["blocker_kind"] or "break"
    has_location = (
        appointment["location_address"] is not None
        and appointment["lat"] is not None
        and appointment["lng"] is not None
    )
    is_facility = has_location and appointment["location_address"] == service_address
    title = appointment["title"]
    if not is_blocker:
        title = title.replace("Lesson with ", "", 1)
    location = None
    if has_location:
        location = LocationResponse(
            address=appointment["location_address"],
            lat=appointment["lat"],
            lng=appointment["lng"],
            is_instructor_facility=is_facility,
        )
    if is_blocker:
        return CoachBlockerScheduleItemResponse(
            id=appointment["id"],
            kind=blocker_kind,
            title=title,
            start_time=appointment["start_time"],
            end_time=appointment["end_time"],
            location=location,
            revision=appointment["revision"],
        )
    if location is None or appointment["client_id"] is None:
        raise RuntimeError("Active lessons require a client and complete location.")
    can_cancel = (
        appointment["event_type"] == "lesson"
        and appointment["status"] == "scheduled"
        and not appointment["is_break"]
    )
    return CoachLessonScheduleItemResponse(
        id=appointment["id"],
        kind="lesson",
        client_id=appointment["client_id"],
        title=title,
        start_time=appointment["start_time"],
        end_time=appointment["end_time"],
        location=location,
        status=_lesson_status(appointment["status"]),
        revision=appointment["revision"] if can_cancel else None,
    )


def _coach_lesson_request_response(request: dict) -> CoachLessonRequestResponse:
    timezone_name = _instructor_timezone(request["instructor_id"])
    location = LocationResponse(
        address=request["client_address"],
        lat=request["lat"],
        lng=request["lng"],
        is_instructor_facility=request["location_type"] == "facility",
    )
    return CoachLessonRequestResponse(
        id=request["request_token"],
        client_id=request["client_id"] or _client_id_from_name(request["client_name"]),
        client_name=request["client_name"],
        requested_slot=CoachTimeSlotResponse(
            id=_coach_requested_slot_id(request["request_token"], request["original_slot_offer_id"]),
            start_time=timezones.storage_to_local(request["slot_start"], timezone_name),
            end_time=timezones.storage_to_local(request["slot_end"], timezone_name),
            travel_time_mins=request["travel_time_mins"],
            buffer_mins=request["buffer_mins"],
            distance_miles=request["distance_miles"],
            target_location=location,
        ),
        source="client_invite",
        status=_request_status(request["status"], request.get("computed_expired", False)),
        risk="at_risk" if request.get("validation_failure_code") else "clear",
        submitted_at=request["created_at"],
        note="Client selected this time from an invite.",
        alternative_slots=[
            CoachTimeSlotResponse(
                id=offer["id"],
                start_time=timezones.storage_to_local(offer["slot_start"], timezone_name),
                end_time=timezones.storage_to_local(offer["slot_end"], timezone_name),
                travel_time_mins=offer["travel_time_mins"],
                buffer_mins=offer["buffer_mins"],
                distance_miles=offer["distance_miles"],
                target_location=LocationResponse(
                    address=offer["client_address"],
                    lat=offer["lat"],
                    lng=offer["lng"],
                    is_instructor_facility=offer["location_type"] == "facility",
                ),
            )
            for offer in request.get("alternative_slots", [])
        ],
    )


def _lesson_status(status: str) -> str:
    if status == "cancelled":
        return "canceled"
    if status == "rescheduled":
        return "rescheduled"
    return "scheduled"


def _request_status(status: str, computed_expired: bool = False) -> str:
    if computed_expired:
        return "expired"
    if status in {"accepted", "confirmed"}:
        return "approved"
    if status == "alternatives_sent":
        return "needs_alternatives"
    if status in {"declined", "cancelled"}:
        return "declined"
    return "pending"


def search_coach_availability(
    instructor_id: str,
    request: AvailabilitySearchRequest,
    *,
    calendar_busy_source: Optional[CalendarBusySource] = None,
) -> AvailabilitySearchResponse:
    try: slots = _find_slots(
            calendar_busy_source=(
                calendar_busy_source,
                (calendar_busy_source := None),
            )[0],
            instructor_id=instructor_id,
            requested_date=request.requested_date,
            client_address=request.client_address,
            is_instructor_facility=request.is_instructor_facility,
            duration_mins=request.duration_mins,
        )
    finally:
        try: calendar_busy_source = None
        except BaseException:
            calendar_busy_source = None
            raise
    return AvailabilitySearchResponse(
        status="PRESENTING",
        client_name=request.client_name,
        requested_date=request.requested_date,
        duration_mins=request.duration_mins,
        location=_resolve_location(instructor_id, request.client_address, request.is_instructor_facility),
        available_slots=[_slot_response(slot) for slot in slots],
    )


def search_coach_availability_range(
    instructor_id: str,
    request: CoachAvailabilityRangeRequest,
    *,
    build_calendar_source: Callable[[Callable[[], Session]], CalendarBusySource],
) -> CoachAvailabilityRangeResponse:
    try:
        result = _search_coach_one_time_availability(
            instructor_id, request,
            client_address=request.client_address or "",
            is_instructor_facility=request.is_instructor_facility,
            build_calendar_source=build_calendar_source,
        )
    finally:
        del build_calendar_source
    return CoachAvailabilityRangeResponse(
        start_date=request.start_date,
        end_date=request.end_date,
        duration_mins=request.duration_mins,
        timezone=result.timezone,
        location=LocationResponse(**result.location.model_dump()),
        available_slots=[
            CoachAvailabilitySlotResponse(**_slot_response(slot).model_dump(), evidence=slot.evidence)
            for slot in result.slots
        ],
        empty_reason=result.empty_reason,
    )


def _search_coach_one_time_availability(
    instructor_id: str,
    criteria: OneTimeAvailabilityCriteria,
    *,
    client_address: str,
    is_instructor_facility: bool,
    build_calendar_source: Callable[[Callable[[], Session]], CalendarBusySource],
    compatibility_day: bool = False,
    excluded_start: datetime | None = None,
    deadline: float | None = None,
    excluded_appointment_id: str | None = None,
    target_location: LocationInfo | None = None,
    requested_start: datetime | None = None,
) -> AvailabilityRange:
    try:
        return search_one_time_availability(
            instructor_id, criteria,
            client_address=client_address,
            is_instructor_facility=is_instructor_facility,
            build_calendar_source=build_calendar_source,
            compatibility_day=compatibility_day,
            excluded_start=excluded_start,
            deadline=deadline,
            excluded_appointment_id=excluded_appointment_id,
            target_location=target_location,
            requested_start=requested_start,
        )
    except ExternalCalendarUnavailable:
        pass
    except GeocodeFailed:
        raise GeocodingFailedApiError({"field": "client_address"}) from None
    except RoutingTimeout:
        raise RoutingTimeoutApiError() from None
    except RoutingProviderUnavailable:
        raise RoutingProviderUnavailableApiError() from None
    except RoutingProviderNotConfigured:
        raise RoutingConfigurationError() from None
    except RouteEstimateFailed:
        raise RoutingEstimateFailedApiError() from None
    except ProviderSetupIncomplete as exc:
        raise ProviderSetupRequired(list(exc.missing_fields)) from None
    except ProviderNotFound:
        raise ResourceNotFound("The instructor could not be found.") from None
    finally:
        del build_calendar_source
    raise CalendarAvailabilityUnavailable() from None


INSTRUCTOR_CALENDAR_TITLE = "Appointment"
INSTRUCTOR_CALENDAR_DESCRIPTION = "Confirmed appointment."


def get_coach_calendar_links(
    instructor_id: str,
    appointment_id: str,
) -> ClientInviteCalendarLinks:
    appointments = _load_coach_calendar_appointments(instructor_id, appointment_id)
    download_url = _coach_calendar_download_url(appointment_id)
    return calendar_links(
        appointment_id,
        appointments,
        download_url=download_url,
        title=INSTRUCTOR_CALENDAR_TITLE,
        description=INSTRUCTOR_CALENDAR_DESCRIPTION,
    )


def get_coach_calendar_ics(instructor_id: str, appointment_id: str) -> str:
    appointments = _load_coach_calendar_appointments(instructor_id, appointment_id)
    return calendar_ics(
        appointments,
        title=INSTRUCTOR_CALENDAR_TITLE,
        description=INSTRUCTOR_CALENDAR_DESCRIPTION,
    )


def _coach_calendar_download_url(appointment_id: str) -> str:
    encoded_id = quote(appointment_id, safe="")
    return f"/api/coach/appointments/{encoded_id}/calendar.ics"


def _load_coach_calendar_appointments(
    instructor_id: str,
    appointment_id: str,
) -> list[AppointmentDB]:
    session = db.SessionLocal()
    try:
        session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        anchor = (
            session.query(AppointmentDB)
            .filter(
                AppointmentDB.id == appointment_id,
                AppointmentDB.instructor_id == instructor_id,
            )
            .first()
        )
        if anchor is None:
            raise ResourceNotFound("The appointment could not be found.")

        is_lesson_anchor = anchor.event_type == "lesson" and not anchor.is_break
        if not is_lesson_anchor:
            raise CalendarLinksUnavailable()

        query = session.query(AppointmentDB).filter(
            AppointmentDB.instructor_id == instructor_id,
            AppointmentDB.event_type == "lesson",
            AppointmentDB.status == "scheduled",
            AppointmentDB.is_break.is_(False),
            AppointmentDB.cancelled_at.is_(None),
        )
        if anchor.request_id is None:
            query = query.filter(AppointmentDB.id == anchor.id)
        else:
            parent_query = session.query(LessonRequestDB).join(
                InviteTokenDB,
                LessonRequestDB.invite_token == InviteTokenDB.token,
            )
            if not demo_data_access_enabled_from_env():
                parent_query = parent_query.filter(InviteTokenDB.is_demo.is_(False))
            parent = (
                parent_query
                .filter(
                    LessonRequestDB.id == anchor.request_id,
                    LessonRequestDB.instructor_id == instructor_id,
                )
                .first()
            )
            if parent is None:
                raise ResourceNotFound("The appointment could not be found.")
            if parent.status != "confirmed":
                raise CalendarLinksUnavailable()
            query = query.filter(AppointmentDB.request_id == anchor.request_id)

        if anchor.status == "rescheduled":
            raise CalendarLinksUnavailable()
        appointments = query.order_by(
            AppointmentDB.start_time.asc(),
            AppointmentDB.calendar_uid.asc(),
        ).all()
        if not appointments:
            raise CalendarLinksUnavailable()
        for appointment in appointments:
            session.expunge(appointment)
        return appointments
    finally:
        session.close()


def _optional_coach_calendar_links(
    instructor_id: str,
    appointment_ids: list[str],
) -> Optional[ClientInviteCalendarLinks]:
    if not appointment_ids:
        return None
    try:
        return get_coach_calendar_links(instructor_id, appointment_ids[0])
    except Exception:
        # Calendar handoff is secondary to an already committed booking. Never
        # turn an artifact failure into a misleading persistence failure.
        return None


def book_coach_lesson(
    instructor_id: str,
    request: CoachBookLessonRequest,
    *,
    permits: BoundedSemaphore,
    build_calendar_source: Callable[[Callable[[], Session]], CalendarBusySource],
) -> BookLessonResponse:
    client_id = request.client_id or _client_id_from_name(request.client_name)
    try:
        provider = load_provider_configuration(instructor_id)
    except ProviderNotFound as exc:
        raise ResourceNotFound("The instructor could not be found.") from exc
    existing = _find_coach_booking_replay(instructor_id, request.idempotency_key)
    try:
        requested_start = _canonical_request_time(request.start_time, provider.timezone)
    except timezones.InvalidTimezoneError as exc:
        if existing is not None and _is_aware(request.start_time):
            requested_start = request.start_time
            _validate_coach_booking_replay(existing, instructor_id, client_id, request, requested_start)
            return _coach_booking_replay_response(existing, request, provider.timezone)
        raise ProviderSetupRequired(list(provider.setup_missing_fields)) from exc
    except (timezones.AmbiguousLocalTimeError, timezones.NonexistentLocalTimeError) as exc:
        raise InvalidSchedulingRequest("The requested local time is invalid for the instructor timezone.") from exc
    if existing:
        _validate_coach_booking_replay(existing, instructor_id, client_id, request, requested_start)
        return _coach_booking_replay_response(existing, request, provider.timezone)

    if not provider.setup_complete:
        raise ProviderSetupRequired(list(provider.setup_missing_fields))

    client_name = request.client_name
    client_address = request.client_address
    if request.client_id is not None:
        client = db.get_client_profile_for_instructor(instructor_id, client_id)
        if client is None:
            raise ResourceNotFound("The client could not be found.")
        client_address = client_address.strip()
        at_facility = client["location_mode"] == "service_location"
        saved_location = (
            _client_service_location_response(provider.service_location)
            if at_facility else _client_profile_location_response(client)
        )
        if (
            at_facility != request.is_instructor_facility
            or saved_location is None
            or saved_location.address.strip() != client_address
        ):
            raise SchedulingConflict("The saved client location changed. Find new times for this client.")
        client_name = client["name"]

    if not permits.acquire(blocking=False):
        raise AvailabilitySearchBudgetExceeded()
    try:
        day = timezones.requested_local_date(requested_start, provider.timezone)
        result = _search_coach_one_time_availability(
            instructor_id,
            OneTimeAvailabilityCriteria(start_date=day, end_date=day, duration_mins=request.duration_mins, limit=1),
            client_address=client_address,
            is_instructor_facility=request.is_instructor_facility,
            build_calendar_source=build_calendar_source,
            compatibility_day=True,
            requested_start=requested_start,
        )
        location = result.location
        if request.client_id is not None and location.address.strip() != client_address:
            raise SchedulingConflict("The saved client location changed. Find new times for this client.")

        start_storage = timezones.to_utc_storage(requested_start)
        with availability_write_transaction(result) as session:
            db.lock_provider_schedule_starts(
                session, instructor_id, result.timezone, start_storage,
            )
            existing = db.get_appointment_by_idempotency_key(instructor_id, request.idempotency_key, session=session)
            if existing:
                _validate_coach_booking_replay(existing, instructor_id, client_id, request, requested_start)
                if request.client_id is not None and (existing["lat"], existing["lng"]) != (location.lat, location.lng):
                    raise IdempotencyConflict()
            else:
                if not result.slots:
                    raise SchedulingConflict()
                if result.calendar_fence is not None:
                    lock_current_google_calendar_availability_fence(session, fence=result.calendar_fence)
                lock_provider_scheduling_configuration(session, instructor_id)
                if not exact_slot_inputs_are_current(session, result):
                    raise SchedulingConflict()
                appointment_id = db.save_appointment(
                    instructor_id=instructor_id, client_id=client_id, title=f"Lesson with {client_name}",
                    start_time=start_storage, end_time=start_storage + _duration_delta(request.duration_mins),
                    location_address=location.address, lat=location.lat, lng=location.lng,
                    idempotency_key=request.idempotency_key, client_profile_id=request.client_id,
                    record_client_selection=True,
                    match_location=request.client_id is not None, session=session,
                )
    except (
        AvailabilitySearchBudgetExceeded, CalendarAvailabilityUnavailable, ExternalCalendarUnavailable,
        RoutingEstimateFailedApiError, RoutingProviderUnavailableApiError, RoutingTimeoutApiError,
    ) as exc:
        existing = _find_coach_booking_replay(instructor_id, request.idempotency_key)
        if existing is not None:
            _validate_coach_booking_replay(existing, instructor_id, client_id, request, requested_start)
            return _coach_booking_replay_response(existing, request, provider.timezone)
        if isinstance(exc, ExternalCalendarUnavailable):
            _raise_calendar_availability_unavailable()
        raise
    except db.ScheduleConflictError as exc:
        raise SchedulingConflict() from exc
    except db.IdempotencyKeyConflictError as exc:
        raise IdempotencyConflict() from exc
    except ProviderSetupIncomplete as exc:
        raise ProviderSetupRequired(list(exc.missing_fields)) from exc
    finally:
        permits.release()
        del build_calendar_source
    if existing:
        return _coach_booking_replay_response(existing, request, result.timezone)
    local_start = timezones.aware_to_local(requested_start, result.timezone)
    return _coach_booking_response(
        instructor_id, appointment_id,
        f"Successfully booked swim lesson for {client_name} on {local_start.strftime('%b %d, %Y at %I:%M %p')}!",
    )


def _find_coach_booking_replay(instructor_id: str, idempotency_key: str | None) -> dict | None:
    try:
        return db.get_appointment_by_idempotency_key(instructor_id, idempotency_key)
    except db.IdempotencyKeyConflictError as exc:
        raise IdempotencyConflict() from exc


def _validate_coach_booking_replay(
    existing: dict,
    instructor_id: str,
    client_id: str,
    request: CoachBookLessonRequest,
    requested_start: datetime,
) -> None:
    requested_start_storage = timezones.to_utc_storage(requested_start)
    requested_end_storage = requested_start_storage + _duration_delta(request.duration_mins)
    if (
        existing["instructor_id"] != instructor_id
        or existing["client_id"] != client_id
        or (existing.get("client_selection_recorded") and existing["client_profile_id"] != request.client_id)
        or (
            request.client_id is not None
            and (existing["location_address"] or "").strip() != request.client_address.strip()
        )
        or timezones.to_utc_storage(existing["start_time"]) != requested_start_storage
        or timezones.to_utc_storage(existing["end_time"]) != requested_end_storage
    ):
        raise IdempotencyConflict()


def _coach_booking_replay_response(
    existing: dict,
    request: CoachBookLessonRequest,
    timezone_name: str,
) -> BookLessonResponse:
    readable_start, used_authoritative_timezone = _stored_time_for_response(
        existing["start_time"],
        timezone_name,
    )
    timezone_suffix = "" if used_authoritative_timezone else " UTC"
    client_name = (
        existing["title"].removeprefix("Lesson with ")
        if request.client_id is not None
        else request.client_name
    )
    return _coach_booking_response(
        existing["instructor_id"],
        existing["id"],
        (
            f"Successfully booked swim lesson for {client_name} on "
            f"{readable_start.strftime('%b %d, %Y at %I:%M %p')}"
            f"{timezone_suffix}!"
        ),
    )


def _coach_booking_response(instructor_id: str, appointment_id: str, message: str) -> BookLessonResponse:
    links = _optional_coach_calendar_links(instructor_id, [appointment_id])
    with db.SessionLocal() as session:
        status = session.query(AppointmentDB.status).filter_by(
            id=appointment_id, instructor_id=instructor_id,
        ).scalar()
    cancelled = status == "cancelled"
    rescheduled = status == "rescheduled"
    if cancelled:
        message = "This appointment has been cancelled."
    if rescheduled:
        message = "This appointment was rescheduled. Check Schedule for the new time."
    return BookLessonResponse(
        success=True,
        appointment_id=appointment_id,
        message=message,
        calendar_links=None if cancelled or rescheduled else links,
        appointment_cancelled=cancelled,
        appointment_rescheduled=rescheduled,
    )


def approve_coach_lesson_request(
    instructor_id: str,
    request_token: str,
    *,
    build_calendar_source: Callable[[], CalendarBusySource] | None = None,
) -> CoachLessonRequestActionResponse:
    confirmation = confirm_coach_lesson_request(
        instructor_id,
        request_token,
        CoachLessonRequestConfirmRequest(),
        build_calendar_source=build_calendar_source,
    )
    return CoachLessonRequestActionResponse(
        id=confirmation.id,
        status="approved",
        appointment_id=confirmation.appointment_id,
        message=confirmation.message,
    )


def confirm_coach_lesson_request(
    instructor_id: str,
    request_token: str,
    request: CoachLessonRequestConfirmRequest,
    *,
    build_calendar_source: Callable[[], CalendarBusySource] | None = None,
) -> CoachLessonRequestConfirmResponse:
    calendar = None
    calendar_check_failed = False
    if build_calendar_source is not None:
        try:
            calendar = _prepare_confirmation_calendar(
                instructor_id, request_token, request, build_calendar_source
            )
        except CalendarAvailabilityUnavailable:
            calendar_check_failed = True
    session = db.SessionLocal()
    try:
        lesson_request = _load_request_for_confirmation(session, instructor_id, request_token, lock=True)
        _require_current_confirmation_slot(lesson_request, request.expected_requested_slot_id)

        existing_appointments = _appointments_for_request(
            session,
            instructor_id,
            lesson_request.id,
        )
        if lesson_request.status == "confirmed" or existing_appointments:
            appointment_ids = [appointment.id for appointment in existing_appointments]
            if not _confirmed_slot_matches(lesson_request, request.slot_id):
                raise LessonRequestConfirmConflict()
            return _lesson_request_confirmation_response(
                lesson_request,
                appointment_ids,
                calendar_links=_optional_coach_calendar_links(instructor_id, appointment_ids),
                email_delivery=coach_email_delivery_for_request(
                    session,
                    instructor_id,
                    lesson_request.id,
                ),
            )
        if lesson_request.status not in {"pending", "alternatives_sent"}:
            raise InvalidSchedulingRequest("Only pending lesson requests can be confirmed.")
        _require_one_time_booking(lesson_request.recurrence)
        if calendar_check_failed:
            _raise_calendar_availability_unavailable()

        _require_coach_provider_setup(lesson_request.instructor_id)
        confirmed_alternative = _resolve_confirm_offer(session, lesson_request, request.slot_id)
        # An omitted slot confirms the persisted request time.
        if request.slot_id is not None and confirmed_alternative is not None:
            _apply_offer_to_request(lesson_request, confirmed_alternative)
        _acquire_confirmation_locks(session, lesson_request.instructor_id, lesson_request.slot_start)

        policy = load_buffer_policy(instructor_id, operation="confirm_lesson_request")
        try:
            try:
                _validate_current_facility_request(lesson_request)
                location = _validate_confirmation_slot(lesson_request, policy, calendar_busy_source=calendar)
            except SchedulingConflict:
                _lock_confirmation_calendar(session, calendar)
                raise
            # Availability writes already lock the invite before the calendar account.
            invite = require_active_lesson_request_invite(session, lesson_request, lock=True)
            _lock_confirmation_calendar(session, calendar)
            if (
                confirmed_alternative is not None
                and is_range_slot_offer(confirmed_alternative.id)
                and lesson_request.slot_start <= datetime.utcnow()
            ):
                raise SchedulingConflict("The selected time has already started. Offer new times.")
            lesson_request.lat, lesson_request.lng = location.lat, location.lng
            appointment = _insert_confirmation_appointment(session, lesson_request)
            # Force database overlap and integrity checks while they can still
            # be translated into the canonical scheduling-conflict contract.
            session.flush()
        except SchedulingConflict:
            session.rollback()
            _persist_validation_failure(
                lesson_request.id,
                "SLOT_CONFLICT",
                {"request_token": request_token},
            )
            raise
        except IntegrityError as exc:
            session.rollback()
            _persist_validation_failure(
                lesson_request.id,
                "SLOT_CONFLICT",
                {"request_token": request_token},
            )
            raise SchedulingConflict() from exc

        now = datetime.utcnow()
        lesson_request.status = "confirmed"
        lesson_request.confirmed_at = now
        lesson_request.confirmed_slot_offer_id = (
            confirmed_alternative.id if confirmed_alternative is not None else None
        )
        lesson_request.validation_failure_code = None
        lesson_request.validation_failure_details = None
        lesson_request.validation_failed_at = None
        lesson_request.updated_at = now
        from app.notifications import enqueue_confirmation
        enqueue_confirmation(session, lesson_request, [appointment])
        email_delivery = coach_email_delivery_for_request(
            session,
            instructor_id,
            lesson_request.id,
        )
        commit_time = datetime.utcnow()
        if min(lesson_request.expires_at, invite.expires_at) <= commit_time:
            raise LessonRequestExpired()
        if (
            confirmed_alternative is not None
            and not lesson_request.alternative_selected_by_client
            and min(confirmed_alternative.expires_at, confirmed_alternative.slot_start) <= commit_time
        ):
            raise InvalidSchedulingRequest("The selected confirmation slot is not valid for this request.")
        session.commit()
        appointment_ids = [appointment.id]
        return _lesson_request_confirmation_response(
            lesson_request,
            appointment_ids,
            calendar_links=_optional_coach_calendar_links(instructor_id, appointment_ids),
            email_delivery=email_delivery,
        )
    finally:
        calendar = None
        session.close()


@dataclass(frozen=True, repr=False)
class _ConfirmationCalendar:
    instructor_id: str
    snapshots: dict[tuple[datetime, datetime], CalendarBusySnapshot]
    fence: GoogleCalendarAvailabilityFence | None = None

    def query_busy_periods(
        self, *, instructor_id: str, window_start: datetime, window_end: datetime
    ) -> CalendarBusySnapshot:
        if instructor_id == self.instructor_id:
            for (start, end), snapshot in self.snapshots.items():
                if start <= window_start and window_end <= end:
                    return snapshot
        raise ExternalCalendarUnavailable("provider_unavailable")


def _lock_confirmation_calendar(session, calendar: _ConfirmationCalendar | None) -> None:
    if calendar is not None and calendar.fence is not None:
        try:
            lock_current_google_calendar_availability_fence(session, fence=calendar.fence)
        except ExternalCalendarUnavailable:
            calendar = None
        else:
            return
        _raise_calendar_availability_unavailable()


def _prepare_confirmation_calendar(
    instructor_id: str,
    request_token: str,
    request: CoachLessonRequestConfirmRequest,
    build_calendar_source: Callable[[], CalendarBusySource],
) -> _ConfirmationCalendar:
    with db.SessionLocal() as session:
        lesson_request = _load_request_for_confirmation(session, instructor_id, request_token)
        _require_current_confirmation_slot(lesson_request, request.expected_requested_slot_id)
        if lesson_request.status == "confirmed" or _appointments_for_request(
            session, instructor_id, lesson_request.id
        ):
            return _ConfirmationCalendar(instructor_id, {})
        if lesson_request.status not in {"pending", "alternatives_sent"}:
            raise InvalidSchedulingRequest("Only pending lesson requests can be confirmed.")
        _require_one_time_booking(lesson_request.recurrence)
        provider = _require_coach_provider_setup(instructor_id)
        offer = _resolve_confirm_offer(session, lesson_request, request.slot_id)
        slot_start = lesson_request.slot_start
        if request.slot_id is not None and offer is not None:
            slot_start = offer.slot_start
        local_date = timezones.storage_to_local(slot_start, provider.timezone).date()
        windows = _calendar_windows_for_dates(session, provider, {local_date})
    return _read_confirmation_calendar(instructor_id, windows, build_calendar_source)


def _calendar_windows_for_dates(
    session: Session, provider: ProviderConfiguration, dates: set[date],
) -> set[tuple[datetime, datetime]]:
    windows = set()
    for local_date in dates:
        working = tools.working_window_utc(provider, local_date)
        if working is not None:
            events = tools.routing_events_for_date(provider.id, local_date, provider.timezone, session=session)
            windows.add(tools.routing_calendar_window(*working, events))
    return windows


def _read_confirmation_calendar(
    instructor_id: str,
    windows: set[tuple[datetime, datetime]],
    build_calendar_source: Callable[[], CalendarBusySource],
    *,
    session_factory: Callable[[], Session] | None = None,
) -> _ConfirmationCalendar:
    if not windows:
        return _ConfirmationCalendar(instructor_id, {})
    try:
        sessions = session_factory if session_factory is not None else db.SessionLocal
        fence = claim_google_calendar_availability_fence(sessions, instructor_id=instructor_id)
        source = build_calendar_source()
        snapshots = {
            (start, end): query_calendar_busy_snapshot(
                source, instructor_id=instructor_id, window_start=start, window_end=end
            )
            for start, end in sorted(windows)
        }
    except ExternalCalendarUnavailable:
        pass
    else:
        return _ConfirmationCalendar(instructor_id, snapshots, fence)
    finally:
        source = None
        del build_calendar_source
    _raise_calendar_availability_unavailable()


def search_coach_lesson_request_alternatives(
    instructor_id: str,
    request_token: str,
    *,
    build_calendar_source: Callable[[Callable[[], Session]], CalendarBusySource],
) -> CoachLessonRequestAlternativeOptionsResponse:
    try:
        deadline = availability_search_deadline()
        with availability_search_session(deadline) as session:
            lesson_request = _load_request_for_alternatives(session, instructor_id, request_token)
            invite = require_active_lesson_request_invite(session, lesson_request)
            _require_one_time_booking(lesson_request.recurrence)
            windows = _request_client_availability(session, lesson_request, invite.client_id)
            try:
                criteria = OneTimeAvailabilityCriteria(
                    duration_mins=lesson_request.duration_mins, windows=windows if windows is not None else [],
                )
            except ValidationError:
                raise InvalidSchedulingRequest(
                    "The saved duration or availability cannot be used to find new times."
                ) from None
            snapshot_updated_at = lesson_request.updated_at
            at_facility = lesson_request.location_type == "facility"
            result_address = lesson_request.client_address
            excluded_start = timezones.storage_to_aware_utc(lesson_request.slot_start)
        result = _search_coach_one_time_availability(
            instructor_id, criteria,
            client_address=result_address,
            is_instructor_facility=at_facility,
            build_calendar_source=build_calendar_source,
            excluded_start=excluded_start,
            deadline=deadline,
        )
        slots = _save_alternative_candidates(instructor_id, request_token, snapshot_updated_at, windows, result)
    except ExternalCalendarUnavailable:
        pass
    except OperationalError as exc:
        if getattr(exc.orig, "sqlstate", None) in {"55P03", "57014"}:
            raise AvailabilitySearchBudgetExceeded() from None
        raise
    else:
        return CoachLessonRequestAlternativeOptionsResponse(
            id=request_token, timezone=result.timezone, client_availability_known=windows is not None, slots=slots,
        )
    finally:
        del build_calendar_source
    raise CalendarAvailabilityUnavailable() from None


def _request_client_availability(
    session: Session, lesson_request: LessonRequestDB, invite_client_id: str | None, *, lock: bool = False,
) -> list[dict] | None:
    windows = lesson_request.client_availability_windows
    client_id = lesson_request.client_id or invite_client_id
    if windows is None and client_id is not None:
        client = db.get_client_profile_for_instructor(
            lesson_request.instructor_id, client_id, session=session, lock=lock,
        )
        if client is not None and client["availability"]:
            windows = [window.model_dump(exclude={"id"}) for window in _client_availability_response(client)]
    return windows


def _save_alternative_candidates(
    instructor_id: str,
    request_token: str,
    snapshot_updated_at: datetime,
    windows: list[dict] | None,
    result: AvailabilityRange,
) -> list[CoachLessonRequestAlternativeOption]:
    location = LocationResponse(**result.location.model_dump())
    candidates = []
    with result.session_factory() as session:
        lesson_request = _load_request_for_alternatives(session, instructor_id, request_token, lock=True)
        if lesson_request.updated_at != snapshot_updated_at:
            raise SchedulingConflict("The request changed. Refresh it and find new times.")
        invite = require_active_lesson_request_invite(session, lesson_request, lock=True)
        _require_one_time_booking(lesson_request.recurrence)
        if _request_client_availability(session, lesson_request, invite.client_id, lock=True) != windows:
            raise _client_availability_changed()
        if location.is_instructor_facility and (
            location.address != lesson_request.client_address.strip()
            or not math.isclose(location.lat, lesson_request.lat, abs_tol=0.000001)
            or not math.isclose(location.lng, lesson_request.lng, abs_tol=0.000001)
        ):
            raise SchedulingConflict("The provider service location changed. Review this request before offering new times.")
        now = datetime.utcnow()
        expires_at = min(invite.expires_at, lesson_request.expires_at, now + timedelta(minutes=SLOT_OFFER_TTL_MINUTES))
        if expires_at <= now:
            raise LessonRequestExpired()
        retire_request_search_offers(session, lesson_request, now)
        for slot in result.slots:
            candidate_id = f"candidate_{uuid.uuid4().hex}"
            session.add(InviteSlotOfferDB(
                id=candidate_id,
                invite_token=lesson_request.invite_token,
                instructor_id=instructor_id,
                client_name=lesson_request.client_name,
                client_address=lesson_request.client_address,
                client_availability_windows=windows,
                requested_date=slot.start_time.date(),
                slot_start=timezones.to_utc_storage(slot.start_time),
                slot_end=timezones.to_utc_storage(slot.end_time),
                duration_mins=lesson_request.duration_mins,
                location_type=lesson_request.location_type,
                location_address=location.address,
                lat=location.lat,
                lng=location.lng,
                travel_time_mins=slot.travel_time_mins,
                buffer_mins=slot.buffer_mins,
                distance_miles=slot.distance_miles,
                lesson_request_id=lesson_request.id,
                offer_kind="search",
                expires_at=expires_at,
            ))
            candidates.append(CoachLessonRequestAlternativeOption(
                id=candidate_id,
                start_time=slot.start_time,
                end_time=slot.end_time,
                travel_time_mins=slot.travel_time_mins,
                buffer_mins=slot.buffer_mins,
                distance_miles=slot.distance_miles,
                target_location=location,
                evidence=slot.evidence,
            ))
        if result.calendar_fence is not None:
            lock_current_google_calendar_availability_fence(session, fence=result.calendar_fence)
        session.commit()
    return candidates


def request_alternatives_for_coach_lesson_request(
    instructor_id: str,
    request_token: str,
    request: CoachLessonRequestAlternativesRequest,
    *,
    build_calendar_source: Callable[[], CalendarBusySource] | None = None,
    session_factory: Callable[[], Session] | None = None,
) -> CoachLessonRequestActionResponse:
    sessions = session_factory if session_factory is not None else db.SessionLocal
    preflight_failure = None
    try:
        calendar = _prepare_alternative_publish_calendar(
            instructor_id, request_token, request, build_calendar_source, session_factory=sessions,
        )
    except (AlternativeSlotContextMismatch, CalendarAvailabilityUnavailable) as failure:
        # A concurrent retry can commit while this preflight is in progress.
        preflight_failure = type(failure)
        calendar = None
    finally:
        del build_calendar_source
    try:
        with sessions() as session, session.begin():
            lesson_request = _load_request_for_alternatives(session, instructor_id, request_token, lock=True)
            invite = require_active_lesson_request_invite(session, lesson_request, lock=True)
            _require_one_time_booking(lesson_request.recurrence)
            if not alternatives_publication_replayed(
                session, lesson_request, request.slot_ids, request.message, request.search_revision,
            ):
                if preflight_failure is not None:
                    raise preflight_failure()
                provider = _require_coach_provider_setup(lesson_request.instructor_id, session=session)
                policy = load_buffer_policy(
                    lesson_request.instructor_id,
                    operation="send_lesson_request_alternatives",
                    session=session,
                )
                with read_only_database_route_cache(session=session):
                    now, search_revision = _promote_alternative_offers(
                        session, lesson_request, invite, request, provider, policy, calendar,
                    )
                lesson_request.status = "alternatives_sent"
                lesson_request.alternatives_sent_at = now
                lesson_request.validation_failure_code = None
                lesson_request.validation_failure_details = None
                lesson_request.validation_failed_at = None
                lesson_request.updated_at = now
                enqueue_alternatives(
                    session, lesson_request, request.slot_ids, request.message,
                    revision=now, legacy_search_revision=search_revision,
                )
    finally:
        calendar = None
    return CoachLessonRequestActionResponse(
        id=request_token,
        status="needs_alternatives",
        appointment_id=None,
        message="Client should choose new lesson times.",
    )


def _prepare_alternative_publish_calendar(
    instructor_id: str,
    request_token: str,
    publication: CoachLessonRequestAlternativesRequest,
    build_calendar_source: Callable[[], CalendarBusySource] | None,
    *,
    session_factory: Callable[[], Session],
) -> _ConfirmationCalendar | None:
    try:
        with session_factory() as session:
            session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            lesson_request = _load_request_for_alternatives(session, instructor_id, request_token)
            invite = require_active_lesson_request_invite(session, lesson_request)
            _require_one_time_booking(lesson_request.recurrence)
            if alternatives_publication_replayed(
                session, lesson_request, publication.slot_ids, publication.message, publication.search_revision,
            ):
                return None
            provider = _require_coach_provider_setup(instructor_id, session=session)
            offers, _ = _load_alternative_candidates(session, lesson_request, publication)
            # Legacy same-day offers keep their previous behavior.
            if not any(offer.lesson_request_id is not None for offer in offers):
                return None
            _validate_candidate_windows(session, lesson_request, invite.client_id, offers)
            windows = _calendar_windows_for_dates(session, provider, {offer.requested_date for offer in offers})
        if build_calendar_source is None:
            raise CalendarAvailabilityUnavailable()
        return _read_confirmation_calendar(
            instructor_id, windows, build_calendar_source, session_factory=session_factory,
        )
    finally:
        del build_calendar_source


def decline_coach_lesson_request(
    instructor_id: str,
    request_token: str,
) -> CoachLessonRequestActionResponse:
    session = db.SessionLocal()
    try:
        lesson_request = _query_coach_lesson_request(session, instructor_id, request_token).with_for_update(
            of=LessonRequestDB,
        ).first()
        if lesson_request is None:
            raise LessonRequestNotFound()
        if _is_request_expired(lesson_request):
            raise LessonRequestExpired()
        if lesson_request.status == "confirmed" or _appointments_for_request(
            session,
            instructor_id,
            lesson_request.id,
        ):
            raise InvalidSchedulingRequest("Confirmed lesson requests cannot be declined.")
        lesson_request.status = "declined"
        lesson_request.declined_at = datetime.utcnow()
        lesson_request.updated_at = datetime.utcnow()
        session.commit()
        return CoachLessonRequestActionResponse(
            id=lesson_request.request_token,
            status="declined",
            appointment_id=None,
            message="Lesson request was declined.",
        )
    finally:
        session.close()


def _query_coach_lesson_request(session, instructor_id: str, request_token: str):
    query = session.query(LessonRequestDB).join(
        InviteTokenDB,
        LessonRequestDB.invite_token == InviteTokenDB.token,
    )
    if not demo_data_access_enabled_from_env():
        query = query.filter(InviteTokenDB.is_demo.is_(False))
    return query.filter(
        LessonRequestDB.instructor_id == instructor_id,
        LessonRequestDB.request_token == request_token,
    )


def _load_request_for_confirmation(
    session, instructor_id: str, request_token: str, *, lock: bool = False
) -> LessonRequestDB:
    query = _query_coach_lesson_request(session, instructor_id, request_token)
    lesson_request = (query.with_for_update(of=LessonRequestDB) if lock else query).first()
    if lesson_request is None:
        raise LessonRequestNotFound()
    if lesson_request.status == "cancelled":
        raise AppointmentCancelled()
    if _is_request_expired(lesson_request):
        raise LessonRequestExpired()
    return lesson_request


def _load_request_for_alternatives(
    session: Session, instructor_id: str, request_token: str, *, lock: bool = False,
) -> LessonRequestDB:
    lesson_request = _load_request_for_confirmation(session, instructor_id, request_token, lock=lock)
    if lesson_request.status not in {"pending", "alternatives_sent"} or _appointments_for_request(
        session, instructor_id, lesson_request.id,
    ):
        raise InvalidSchedulingRequest("Only pending requests can be offered new times.")
    return lesson_request


def _appointments_for_request(
    session,
    instructor_id: str,
    request_id: str,
) -> list[AppointmentDB]:
    return (
        session.query(AppointmentDB)
        .filter_by(instructor_id=instructor_id, request_id=request_id)
        .filter(AppointmentDB.status != "rescheduled")
        .order_by(AppointmentDB.start_time.asc())
        .all()
    )


def _lesson_request_confirmation_response(
    lesson_request: LessonRequestDB,
    appointment_ids: list[str],
    *,
    calendar_links: Optional[ClientInviteCalendarLinks] = None,
    email_delivery: Optional[CoachEmailDeliveryResponse] = None,
) -> CoachLessonRequestConfirmResponse:
    return CoachLessonRequestConfirmResponse(
        id=lesson_request.request_token,
        status="confirmed",
        appointment_id=appointment_ids[0] if appointment_ids else None,
        appointment_ids=appointment_ids,
        message="Lesson request is confirmed.",
        calendar_links=calendar_links,
        email_delivery=email_delivery,
    )


def _is_request_expired(lesson_request: LessonRequestDB) -> bool:
    return lesson_request.status not in {"confirmed"} and lesson_request.expires_at <= datetime.utcnow()


def _require_one_time_booking(recurrence: str) -> None:
    if recurrence != "single":
        raise UnsupportedRecurrence()


def _instructor_timezone(instructor_id: str) -> str:
    instructor = db.get_instructor_info(instructor_id)
    if instructor is None or not instructor.timezone or not instructor.timezone.strip():
        return "UTC"
    try:
        return timezones.get_zone(instructor.timezone if instructor else None).key
    except timezones.InvalidTimezoneError:
        # Read-only responses still need to expose committed instants when a
        # legacy row contains an invalid zone. UTC is an explicit, truthful
        # representation; using the product default would imply provider intent.
        return "UTC"


def _coach_requested_slot_id(request_token: str, original_offer_id: str | None) -> str:
    return original_offer_id or f"slot_{request_token}"


def _require_current_confirmation_slot(request: LessonRequestDB, expected_slot_id: str | None) -> None:
    if expected_slot_id is not None and (
        request.status not in {"pending", "confirmed"}
        or _coach_requested_slot_id(request.request_token, request.original_slot_offer_id) != expected_slot_id
    ):
        raise LessonRequestChanged()


def _confirmed_slot_matches(lesson_request: LessonRequestDB, slot_id: Optional[str]) -> bool:
    if slot_id is None:
        return True
    return lesson_request.confirmed_slot_offer_id == slot_id


def _resolve_confirm_offer(
    session,
    lesson_request: LessonRequestDB,
    slot_id: Optional[str],
) -> Optional[InviteSlotOfferDB]:
    offer_id = lesson_request.original_slot_offer_id if slot_id is None else slot_id
    if offer_id is None:
        return None
    query = session.query(InviteSlotOfferDB).filter(
        InviteSlotOfferDB.id == offer_id,
        InviteSlotOfferDB.lesson_request_id == lesson_request.id,
        InviteSlotOfferDB.invite_token == lesson_request.invite_token,
        InviteSlotOfferDB.instructor_id == lesson_request.instructor_id,
        InviteSlotOfferDB.offer_kind == "alternative",
    )
    if slot_id is not None:
        query = query.filter(
            (
                InviteSlotOfferDB.notified_at.is_not(None)
                & (lesson_request.status == "alternatives_sent")
                & (InviteSlotOfferDB.notified_at == lesson_request.alternatives_sent_at)
                & (InviteSlotOfferDB.expires_at > datetime.utcnow())
            )
            | (
                (InviteSlotOfferDB.id == lesson_request.original_slot_offer_id)
                & (lesson_request.status in {"pending", "alternatives_sent"})
            )
        )
    offer = query.first()
    if offer is None and slot_id is not None:
        raise InvalidSchedulingRequest("The selected confirmation slot is not valid for this request.")
    if offer is not None:
        _require_one_time_booking(offer.recurrence)
    return offer


def _apply_offer_to_request(lesson_request: LessonRequestDB, offer: InviteSlotOfferDB) -> None:
    if lesson_request.original_slot_offer_id != offer.id:
        lesson_request.alternative_selected_by_client = False
    if is_range_slot_offer(offer.id):
        lesson_request.lat, lesson_request.lng = offer.lat, offer.lng
    lesson_request.slot_start = offer.slot_start
    lesson_request.slot_end = offer.slot_end
    lesson_request.requested_date = offer.requested_date
    lesson_request.travel_time_mins = offer.travel_time_mins
    lesson_request.buffer_mins = offer.buffer_mins
    lesson_request.distance_miles = offer.distance_miles
    lesson_request.original_slot_offer_id = offer.id


def _acquire_confirmation_locks(
    session,
    instructor_id: str,
    slot_start: datetime,
) -> None:
    if session.bind is None or session.bind.dialect.name != "postgresql":
        return
    db.lock_provider_schedule_starts(session, instructor_id, _instructor_timezone(instructor_id), slot_start)


def _validate_confirmation_slot(
    lesson_request: LessonRequestDB,
    buffer_policy: BufferPolicy,
    *,
    calendar_busy_source: CalendarBusySource | None = None,
) -> LocationInfo:
    try:
        timezone_name = _instructor_timezone(lesson_request.instructor_id)
        at_facility = lesson_request.location_type == "facility"
        if at_facility or is_range_slot_offer(lesson_request.original_slot_offer_id):
            location = LocationInfo(
                address=lesson_request.client_address, lat=lesson_request.lat, lng=lesson_request.lng,
                is_instructor_facility=at_facility,
            )
        else:
            resolved = _resolve_location(lesson_request.instructor_id, lesson_request.client_address, False)
            location = LocationInfo(**resolved.model_dump())
        requested_start = timezones.storage_to_aware_utc(lesson_request.slot_start)
        _require_available_start(
            instructor_id=lesson_request.instructor_id,
            requested_date=timezones.requested_local_date(requested_start, timezone_name),
            client_address=lesson_request.client_address,
            is_instructor_facility=at_facility,
            duration_mins=lesson_request.duration_mins,
            requested_start=requested_start,
            requested_end=timezones.storage_to_aware_utc(lesson_request.slot_end),
            buffer_policy=buffer_policy,
            calendar_busy_source=calendar_busy_source,
            target_location=location,
        )
        return location
    finally:
        calendar_busy_source = None


def _validate_current_facility_request(lesson_request: LessonRequestDB) -> None:
    if lesson_request.location_type != "facility":
        return
    try:
        provider = require_provider_setup(lesson_request.instructor_id)
    except ProviderNotFound as exc:
        raise ResourceNotFound("The instructor could not be found.") from exc
    except ProviderSetupIncomplete as exc:
        raise ProviderSetupRequired(list(exc.missing_fields)) from exc
    if not service_location_matches(
        provider,
        address=lesson_request.client_address,
        lat=lesson_request.lat,
        lng=lesson_request.lng,
    ):
        raise SchedulingConflict(
            "The provider service location changed. Send the client new times."
        )


def _require_coach_provider_setup(
    instructor_id: str, *, session: Session | None = None,
) -> ProviderConfiguration:
    try:
        return require_provider_setup(instructor_id, session=session)
    except ProviderNotFound as exc:
        raise ResourceNotFound("The instructor could not be found.") from exc
    except ProviderSetupIncomplete as exc:
        raise ProviderSetupRequired(list(exc.missing_fields)) from exc


def _insert_confirmation_appointment(
    session,
    lesson_request: LessonRequestDB,
) -> AppointmentDB:
    conflict = (
        session.query(AppointmentDB)
        .filter(
            AppointmentDB.instructor_id == lesson_request.instructor_id,
            AppointmentDB.status.in_(db.ACTIVE_APPOINTMENT_STATUSES),
            AppointmentDB.cancelled_at.is_(None),
            AppointmentDB.start_time < lesson_request.slot_end,
            AppointmentDB.end_time > lesson_request.slot_start,
        )
        .first()
    )
    if conflict is not None:
        raise SchedulingConflict()
    appointment = AppointmentDB(
        id=f"app_{uuid.uuid4().hex[:8]}",
        instructor_id=lesson_request.instructor_id,
        client_id=lesson_request.client_id or _client_id_from_name(lesson_request.client_name),
        request_id=lesson_request.id,
        title=f"Lesson with {lesson_request.client_name}",
        start_time=lesson_request.slot_start,
        end_time=lesson_request.slot_end,
        location_address=lesson_request.client_address,
        lat=lesson_request.lat,
        lng=lesson_request.lng,
        is_break=False,
        event_type="lesson",
        status="scheduled",
        idempotency_key=f"lesson-request-confirm:{lesson_request.id}:0",
    )
    session.add(appointment)
    return appointment


def _persist_validation_failure(
    request_id: str,
    code: str,
    details: dict,
) -> None:
    session = db.SessionLocal()
    try:
        lesson_request = session.query(LessonRequestDB).filter_by(id=request_id).first()
        if lesson_request is None:
            return
        lesson_request.validation_failure_code = code
        lesson_request.validation_failure_details = details
        lesson_request.validation_failed_at = datetime.utcnow()
        lesson_request.updated_at = datetime.utcnow()
        session.commit()
    finally:
        session.close()


def _promote_alternative_offers(
    session: Session,
    lesson_request: LessonRequestDB,
    invite: InviteTokenDB,
    request: CoachLessonRequestAlternativesRequest,
    provider: ProviderConfiguration,
    buffer_policy: BufferPolicy,
    calendar: _ConfirmationCalendar | None,
) -> tuple[datetime, str | None]:
    offers, search_revision = _load_alternative_candidates(session, lesson_request, request)
    if calendar is None and any(offer.lesson_request_id is not None for offer in offers):
        raise CalendarAvailabilityUnavailable()
    for offer in offers:
        _validate_alternative_offer(offer, provider, buffer_policy, calendar=calendar, session=session)
    _validate_candidate_windows(session, lesson_request, invite.client_id, offers, lock=True)
    _lock_confirmation_calendar(session, calendar)
    now = datetime.utcnow()
    if lesson_request.alternatives_sent_at is not None:
        now = max(now, lesson_request.alternatives_sent_at + timedelta(microseconds=1))
    expires_at = min(invite.expires_at, lesson_request.expires_at)
    if expires_at <= now:
        raise LessonRequestExpired()
    if any(
        min(offer.expires_at, offer.slot_start) <= now
        for offer in offers
    ):
        raise AlternativeSlotContextMismatch()
    retire_alternative_offers(session, lesson_request, now)
    for offer in offers:
        request_bound = offer.lesson_request_id is not None
        # Request-bound options were produced with authoritative coordinates.
        slot_prefix = RANGE_SLOT_OFFER_PREFIX if request_bound else ""
        session.add(InviteSlotOfferDB(
            id=f"{slot_prefix}alt_{uuid.uuid4().hex}",
            invite_token=offer.invite_token,
            instructor_id=offer.instructor_id,
            client_name=offer.client_name,
            client_address=offer.client_address,
            requested_date=offer.requested_date,
            slot_start=offer.slot_start,
            slot_end=offer.slot_end,
            duration_mins=offer.duration_mins,
            location_type=offer.location_type,
            location_address=offer.location_address,
            lat=offer.lat,
            lng=offer.lng,
            travel_time_mins=offer.travel_time_mins,
            buffer_mins=offer.buffer_mins,
            distance_miles=offer.distance_miles,
            lesson_request_id=lesson_request.id,
            offer_kind="alternative",
            message=request.message,
            notified_at=now,
            expires_at=min(expires_at, offer.slot_start),
        ))
    return now, search_revision


def _load_alternative_candidates(
    session: Session, lesson_request: LessonRequestDB, publication: CoachLessonRequestAlternativesRequest,
) -> tuple[list[InviteSlotOfferDB], str | None]:
    slot_ids = publication.slot_ids
    offers = session.query(InviteSlotOfferDB).filter(
        InviteSlotOfferDB.id.in_(slot_ids),
        InviteSlotOfferDB.invite_token == lesson_request.invite_token,
        InviteSlotOfferDB.instructor_id == lesson_request.instructor_id,
        InviteSlotOfferDB.offer_kind == "search",
        (
            (InviteSlotOfferDB.lesson_request_id == lesson_request.id)
            | InviteSlotOfferDB.lesson_request_id.is_(None)
        ),
        InviteSlotOfferDB.expires_at > datetime.utcnow(),
    ).all()
    if len(offers) != len(slot_ids) or any(
        not _offer_matches_request_context(offer, lesson_request) for offer in offers
    ):
        raise AlternativeSlotContextMismatch()
    # Bind the receipt to the source rows even when an older caller omits the revision.
    search_revision = None
    searched_at = offers[0].updated_at
    if all(offer.lesson_request_id is None and offer.updated_at == searched_at for offer in offers):
        search_revision = legacy_slot_search_revision(lesson_request.invite_token, searched_at)
    if publication.search_revision is not None and publication.search_revision != search_revision:
        raise AlternativeSlotContextMismatch()
    starts = {offer.slot_start for offer in offers}
    if len(starts) != len(offers) or lesson_request.slot_start in starts:
        raise AlternativeSlotContextMismatch()
    for offer in offers:
        _require_one_time_booking(offer.recurrence)
    return sorted(offers, key=lambda offer: offer.slot_start), search_revision


def _validate_candidate_windows(
    session: Session,
    lesson_request: LessonRequestDB,
    invite_client_id: str | None,
    offers: list[InviteSlotOfferDB],
    *,
    lock: bool = False,
) -> None:
    candidates = [offer for offer in offers if offer.lesson_request_id is not None]
    if not candidates:
        return
    windows = _request_client_availability(session, lesson_request, invite_client_id, lock=lock)
    if any(offer.client_availability_windows != windows for offer in candidates):
        raise _client_availability_changed()


def _client_availability_changed() -> SchedulingConflict:
    return SchedulingConflict("The client's availability changed. Find current times and try again.")


def _validate_alternative_offer(
    offer: InviteSlotOfferDB,
    provider: ProviderConfiguration,
    buffer_policy: BufferPolicy,
    *,
    calendar: _ConfirmationCalendar | None,
    session: Session,
) -> None:
    if offer.location_type == "facility" and not service_location_matches(
        provider,
        address=offer.location_address,
        lat=offer.lat,
        lng=offer.lng,
    ):
        raise SchedulingConflict(
            "The provider service location changed. Find current times and try again."
        )
    requested_start = timezones.storage_to_local(offer.slot_start, provider.timezone)
    if requested_start.date() != offer.requested_date or (
        offer.lesson_request_id is not None and offer.slot_start <= datetime.utcnow()
    ):
        raise SchedulingConflict(
            "The selected time changed or passed. Find current times and try again."
        )
    location = None
    if offer.lesson_request_id is not None:
        location = LocationInfo(
            address=offer.location_address, lat=offer.lat, lng=offer.lng,
            is_instructor_facility=offer.location_type == "facility",
        )
    _require_available_start(
        instructor_id=offer.instructor_id,
        requested_date=offer.requested_date,
        client_address=offer.client_address,
        is_instructor_facility=offer.location_type == "facility",
        duration_mins=offer.duration_mins,
        requested_start=requested_start,
        buffer_policy=buffer_policy,
        requested_end=timezones.storage_to_aware_utc(offer.slot_end) if location is not None else None,
        calendar_busy_source=calendar,
        target_location=location,
        session=session,
    )


def _offer_matches_request_context(offer: InviteSlotOfferDB, lesson_request: LessonRequestDB) -> bool:
    return (
        offer.invite_token == lesson_request.invite_token
        and offer.instructor_id == lesson_request.instructor_id
        and offer.client_name == lesson_request.client_name
        and offer.client_address == lesson_request.client_address
        and offer.location_type == lesson_request.location_type
        and offer.location_address == lesson_request.client_address
        and offer.duration_mins == lesson_request.duration_mins
        and (
            offer.lesson_request_id == lesson_request.id
            or (
                offer.lesson_request_id is None
                and not is_range_slot_offer(offer.id)
                and abs(offer.lat - lesson_request.lat) < 0.000001
                and abs(offer.lng - lesson_request.lng) < 0.000001
                and offer.requested_date == lesson_request.requested_date
            )
        )
    )


def _load_coach_lesson_request(
    instructor_id: str,
    request_token: str,
) -> tuple[LessonRequestDB, Optional[AppointmentDB]]:
    session = db.SessionLocal()
    try:
        lesson_request = (
            session.query(LessonRequestDB)
            .filter(
                LessonRequestDB.instructor_id == instructor_id,
                LessonRequestDB.request_token == request_token,
            )
            .first()
        )
        if lesson_request is None:
            raise LessonRequestNotFound()
        appointment = session.query(AppointmentDB).filter_by(request_id=lesson_request.id).first()
        session.expunge(lesson_request)
        if appointment is not None:
            session.expunge(appointment)
        return lesson_request, appointment
    finally:
        session.close()


def _mark_lesson_request_status(request_id: str, status: str) -> None:
    session = db.SessionLocal()
    try:
        lesson_request = session.query(LessonRequestDB).filter_by(id=request_id).one()
        lesson_request.status = status
        lesson_request.updated_at = datetime.utcnow()
        session.commit()
    finally:
        session.close()


def _find_slots(
    instructor_id: str,
    requested_date: date,
    client_address: str,
    is_instructor_facility: bool,
    duration_mins: int,
    buffer_policy: Optional[BufferPolicy] = None,
    *,
    calendar_busy_source: Optional[CalendarBusySource] = None,
    requested_start: datetime | None = None,
    target_location: LocationInfo | None = None,
    session: Session | None = None,
) -> list[TimeSlotDTO]:
    try: control_kind = None; system_exit_code = None; cleanup_failure = False; return _find_slots_evaluated(
            calendar_busy_source=(
                calendar_busy_source,
                (calendar_busy_source := None),
            )[0],
            instructor_id=instructor_id,
            requested_date=requested_date,
            client_address=client_address,
            is_instructor_facility=is_instructor_facility,
            duration_mins=duration_mins,
            buffer_policy=buffer_policy,
            requested_start=requested_start,
            target_location=target_location,
            session=session,
        )
    except asyncio.CancelledError:
        control_kind = "cancelled"
        system_exit_code = None
        cleanup_failure = False
    except KeyboardInterrupt:
        control_kind = "keyboard_interrupt"
        system_exit_code = None
        cleanup_failure = False
    except SystemExit as interrupted:
        try:
            control_kind = "system_exit"
            cleanup_failure = False
            system_exit_code = (
                interrupted.code
                if type(interrupted) is SystemExit
                and (
                    type(interrupted.code) is int
                    or interrupted.code is None
                )
                else 1
            )
            interrupted = None
        except BaseException as cleanup_raised:
            interrupted = None
            if isinstance(cleanup_raised, asyncio.CancelledError):
                control_kind = "cancelled"
                system_exit_code = None
                cleanup_failure = False
            elif isinstance(cleanup_raised, KeyboardInterrupt):
                control_kind = "keyboard_interrupt"
                system_exit_code = None
                cleanup_failure = False
            elif isinstance(cleanup_raised, SystemExit):
                control_kind = "system_exit"
                cleanup_failure = False
                system_exit_code = (
                    cleanup_raised.code
                    if type(cleanup_raised) is SystemExit
                    and (
                        type(cleanup_raised.code) is int
                        or cleanup_raised.code is None
                    )
                    else 1
                )
            elif isinstance(cleanup_raised, GeneratorExit):
                control_kind = "generator_exit"
                system_exit_code = None
                cleanup_failure = False
            else:
                control_kind = None
                system_exit_code = None
                cleanup_failure = True
            cleanup_raised = None
    except GeneratorExit:
        control_kind = "generator_exit"
        system_exit_code = None
        cleanup_failure = False
    finally:
        try: calendar_busy_source = None
        except BaseException:
            calendar_busy_source = None
            raise
    if cleanup_failure:
        _raise_calendar_cleanup_failure()
    _raise_calendar_control(
        control_kind,
        system_exit_code=system_exit_code,
    )


def _find_slots_evaluated(
    instructor_id: str,
    requested_date: date,
    client_address: str,
    is_instructor_facility: bool,
    duration_mins: int,
    buffer_policy: Optional[BufferPolicy] = None,
    *,
    calendar_busy_source: Optional[CalendarBusySource] = None,
    requested_start: datetime | None = None,
    target_location: LocationInfo | None = None,
    session: Session | None = None,
) -> list[TimeSlotDTO]:
    try: calendar_failure = False; return tools.find_available_swim_slots(
            calendar_busy_source=(
                calendar_busy_source,
                (calendar_busy_source := None),
            )[0],
            instructor_id=instructor_id,
            date_str=requested_date.isoformat(),
            client_address=client_address,
            is_instructor_facility=is_instructor_facility,
            duration_mins=duration_mins,
            buffer_policy=buffer_policy,
            requested_start=requested_start,
            target_location=target_location,
            session=session,
        )
    except ExternalCalendarUnavailable:
        try: calendar_failure = True
        except BaseException as interrupted:
            interrupted.__cause__ = None
            interrupted.__context__ = None
            interrupted.__suppress_context__ = True
            raise
    except GeocodeFailed as exc:
        raise GeocodingFailedApiError({"field": "client_address"}) from exc
    except RoutingTimeout as exc:
        raise RoutingTimeoutApiError() from exc
    except RoutingProviderUnavailable as exc:
        raise RoutingProviderUnavailableApiError() from exc
    except RoutingProviderNotConfigured as exc:
        raise RoutingConfigurationError() from exc
    except RouteEstimateFailed as exc:
        raise RoutingEstimateFailedApiError() from exc
    except ProviderSetupIncomplete as exc:
        raise ProviderSetupRequired(list(exc.missing_fields)) from exc
    except ValueError as exc:
        message = str(exc)
        if "not found" in message.lower():
            raise ResourceNotFound("The instructor could not be found.") from exc
        raise InvalidSchedulingRequest("The scheduling request could not be evaluated.") from exc
    finally:
        try: calendar_busy_source = None
        except (
            asyncio.CancelledError,
            KeyboardInterrupt,
            SystemExit,
            GeneratorExit,
        ):
            calendar_busy_source = None
            raise
        except BaseException:
            calendar_busy_source = None
            _raise_calendar_cleanup_failure()
    if calendar_failure:
        _raise_calendar_availability_unavailable()
    raise RuntimeError("Calendar availability error mapping is invalid.")


def _raise_calendar_control(
    kind: str,
    *,
    system_exit_code: int | None,
) -> NoReturn:
    if kind == "cancelled":
        error: BaseException = asyncio.CancelledError()
    elif kind == "keyboard_interrupt":
        error = KeyboardInterrupt()
    elif kind == "system_exit":
        error = SystemExit(system_exit_code)
    else:
        error = GeneratorExit()
    error.__cause__ = None
    error.__context__ = None
    error.__suppress_context__ = True
    error.__traceback__ = None
    try:
        raise error.with_traceback(None) from None
    except BaseException as raised:
        raised.__cause__ = None
        raised.__context__ = None
        raised.__suppress_context__ = True
        raise


def _raise_calendar_cleanup_failure() -> NoReturn:
    error = RuntimeError("Calendar availability control cleanup failed.")
    error.__cause__ = None
    error.__context__ = None
    error.__suppress_context__ = True
    error.__traceback__ = None
    try:
        raise error.with_traceback(None) from None
    except RuntimeError as raised:
        raised.__cause__ = None
        raised.__context__ = None
        raised.__suppress_context__ = True
        raise


def _raise_calendar_availability_unavailable() -> NoReturn:
    error = CalendarAvailabilityUnavailable()
    error.__cause__ = None
    error.__context__ = None
    error.__suppress_context__ = True
    error.__traceback__ = None
    try:
        raise error.with_traceback(None) from None
    except CalendarAvailabilityUnavailable as raised:
        raised.__cause__ = None
        raised.__context__ = None
        raised.__suppress_context__ = True
        raise


def _require_available_start(
    instructor_id: str,
    requested_date: date,
    client_address: str,
    is_instructor_facility: bool,
    duration_mins: int,
    requested_start: datetime,
    buffer_policy: Optional[BufferPolicy] = None,
    *,
    requested_end: datetime | None = None,
    calendar_busy_source: CalendarBusySource | None = None,
    target_location: LocationInfo | None = None,
    session: Session | None = None,
) -> TimeSlotDTO:
    try:
        slots = _find_slots(
            instructor_id=instructor_id,
            requested_date=requested_date,
            client_address=client_address,
            is_instructor_facility=is_instructor_facility,
            duration_mins=duration_mins,
            buffer_policy=buffer_policy,
            calendar_busy_source=calendar_busy_source,
            requested_start=requested_start if target_location is not None else None,
            target_location=target_location,
            session=session,
        )
    finally:
        calendar_busy_source = None
    requested_storage = timezones.to_utc_storage(requested_start)
    end_storage = timezones.to_utc_storage(requested_end) if requested_end is not None else None
    for slot in slots:
        if timezones.to_utc_storage(slot.start_time) == requested_storage and (
            end_storage is None or timezones.to_utc_storage(slot.end_time) == end_storage
        ):
            return slot
    raise SchedulingConflict(
        details={
            "requested_start": requested_start.isoformat(),
            "requested_date": requested_date.isoformat(),
        }
    )


def _resolve_location(
    instructor_id: str,
    client_address: str,
    is_instructor_facility: bool,
) -> LocationResponse:
    try:
        configuration = load_provider_configuration(instructor_id)
    except ProviderNotFound:
        raise ResourceNotFound("The instructor could not be found.")
    if is_instructor_facility:
        if configuration.service_location is None:
            raise ProviderSetupRequired(
                list(configuration.setup_missing_fields),
            )
        return LocationResponse(
            address=configuration.service_location.address,
            lat=configuration.service_location.lat,
            lng=configuration.service_location.lng,
            is_instructor_facility=True,
        )
    try:
        lat, lng = tools.routing_provider.geocode(client_address)
    except GeocodeFailed as exc:
        raise GeocodingFailedApiError({"field": "client_address"}) from exc
    except RoutingTimeout as exc:
        raise RoutingTimeoutApiError() from exc
    except RoutingProviderUnavailable as exc:
        raise RoutingProviderUnavailableApiError() from exc
    except RoutingProviderNotConfigured as exc:
        raise RoutingConfigurationError() from exc
    except RouteEstimateFailed as exc:
        raise RoutingEstimateFailedApiError() from exc
    return LocationResponse(
        address=client_address,
        lat=lat,
        lng=lng,
        is_instructor_facility=False,
    )


def _slot_response(slot: TimeSlotDTO) -> TimeSlotResponse:
    return TimeSlotResponse(
        start_iso=slot.start_time,
        end_iso=slot.end_time,
        display=slot.format_display(),
        travel_time_mins=slot.travel_time_mins,
        buffer_mins=slot.buffer_mins,
        distance_miles=slot.distance_miles,
    )


def _client_id_from_name(client_name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", client_name.strip().lower()).strip("_")
    return f"client_{slug or 'guest'}"


def _duration_delta(duration_mins: int) -> timedelta:
    return timedelta(minutes=duration_mins)


def _is_aware(value: datetime) -> bool:
    return value.tzinfo is not None and value.utcoffset() is not None


def _stored_time_for_response(
    value: datetime,
    timezone_name: str,
) -> tuple[datetime, bool]:
    try:
        zone = _authoritative_zone(timezone_name)
        return timezones.storage_to_aware_utc(value).astimezone(zone), True
    except timezones.InvalidTimezoneError:
        return timezones.storage_to_aware_utc(value), False


def _authoritative_zone(timezone_name: str):
    if not timezone_name or not timezone_name.strip():
        raise timezones.InvalidTimezoneError("Provider timezone is blank.")
    return timezones.get_zone(timezone_name)


def _canonical_request_time(value: datetime, timezone_name: str) -> datetime:
    if not _is_aware(value):
        _authoritative_zone(timezone_name)
        return timezones.validate_local_datetime(value, timezone_name)
    return value.astimezone(_authoritative_zone(timezone_name))
