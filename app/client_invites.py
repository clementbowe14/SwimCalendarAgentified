import asyncio
import datetime
import hashlib
import json
from collections.abc import Callable, Iterator
from math import ceil
from threading import BoundedSemaphore
from typing import Optional
from uuid import uuid4

from pydantic import ValidationError
from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError
from sqlalchemy.orm import Query, Session

from app import db, timezones, tools
from app.calendar_handoff import calendar_ics, calendar_links
from app.notifications import public_notifications
from app.api_errors import (
    AlternativeSelectionConflict,
    ApiException,
    AvailabilitySearchBudgetExceeded,
    CalendarAvailabilityUnavailable,
    CalendarLinksUnavailable,
    GeocodingFailed as GeocodingFailedApiError,
    IdempotencyConflict,
    InvalidSchedulingRequest,
    InviteNotFound,
    LessonRequestExpired,
    ProviderSetupRequired,
    ResourceNotFound,
    RoutingConfigurationError,
    RoutingEstimateFailed as RoutingEstimateFailedApiError,
    RoutingProviderUnavailable as RoutingProviderUnavailableApiError,
    RoutingTimeout as RoutingTimeoutApiError,
    SchedulingConflict,
    SlotOfferNotFound,
)
from app.external_calendar import CalendarBusySource, ExternalCalendarUnavailable
from app.google_calendar_availability_fence import (
    GoogleCalendarAvailabilityFence,
    lock_current_google_calendar_availability_fence,
)
from app.google_calendar_busy_source_factory import _classify_direct_control_exception, _raise_control_exception
from app.api_schemas import (
    PROVIDER_WEEKDAYS,
    ClientInviteAvailabilityRequest,
    ClientInviteAvailabilityResponse,
    ClientInviteAvailabilityRangeRequest,
    ClientInviteAvailabilityRangeResponse,
    ClientInviteAvailabilityWindow,
    ClientInviteCalendarLinks,
    ClientInviteCompletedPreferences,
    ClientInviteCompletion,
    ClientInviteEnvelopeResponse,
    ClientInviteExpiredSlot,
    ClientInviteIntake,
    ClientInviteIntakeResponse,
    ClientInviteLessonConfirmation,
    ClientInviteAlternativeSelectionRequest,
    ClientInviteLessonRequestCreate,
    ClientInviteLessonRequestResponse,
    ClientInviteRequestStatus,
    ClientInviteLocation,
    ClientInviteSlot,
    ClientInviteUnavailableWindow,
    CoachClientLocationResponse,
    PublicAppointmentAddress,
    PublicAvailabilitySearchRequest,
    PublicAvailabilitySearchResponse,
    PublicClientInviteLocation,
    PublicInviteResponse,
    PublicLessonRequestCreate,
    PublicLessonRequestResponse,
    PublicRequestStatusResponse,
    PublicTimeSlotResponse,
)
from app.availability_search import (
    AvailabilityRange, availability_search_deadline, availability_search_session, search_one_time_availability,
)
from app.models import (
    AppointmentDB, ClientAvailabilityWindowDB, ClientDB, InviteIntakeDB, InviteSlotOfferDB,
    InviteTokenDB, LessonRequestDB, LocationInfo, TimeSlotDTO,
)
from app.provider_settings import (
    ProviderConfiguration,
    ProviderNotFound,
    ProviderSetupIncomplete,
    load_provider_configuration,
    require_provider_setup,
    service_location_matches,
)
from app.public_tokens import (
    RANGE_SLOT_OFFER_PREFIX,
    SLOT_OFFER_TTL_MINUTES,
    InviteContext,
    LessonRequestRecord,
    create_lesson_request,
    find_client_slot_request_replay,
    invite_context,
    is_range_slot_offer,
    require_active_invite,
    require_active_lesson_request_invite,
    require_active_search_offer,
    require_public_lesson_request,
    require_unprovisioned_invite_instructor,
    resolve_invite,
    resolve_lesson_request_by_idempotency_key,
    retire_alternative_offers,
)
from app.routing import (
    GeocodeFailed,
    RouteEstimateFailed,
    RoutingProviderNotConfigured,
    RoutingProviderUnavailable,
    RoutingTimeout,
)
from app.engine import BufferPolicy
from app.scheduler_settings import load_buffer_policy
from app.routing_cache import read_only_database_route_cache
from app.routing_providers import routing_request_deadline


WEEKLY_OCCURRENCE_COUNT = 4
WEEKDAY_ABBREVIATIONS = {day[:3]: day for day in PROVIDER_WEEKDAYS}
HOME_POOL_ADDRESS_PROMPT = "Enter home pool address"
_INTAKE_GEOCODING_SLOTS = BoundedSemaphore(4)
_CalendarSourceBuilder = Callable[[Callable[[], Session]], CalendarBusySource]
_CONTROL_EXCEPTIONS = (asyncio.CancelledError, KeyboardInterrupt, SystemExit, GeneratorExit)


def get_client_invite_envelope(invite_token: str) -> ClientInviteEnvelopeResponse:
    invite = resolve_invite(invite_token)
    return _envelope_response(invite, *_load_or_default_intake(invite))


def get_legacy_invite(invite_token: str) -> PublicInviteResponse:
    invite = resolve_invite(invite_token)
    return PublicInviteResponse(
        invite_token=invite.token,
        instructor_name=invite.instructor_name,
        business_name=invite.business_name,
        location_label=invite.location_label,
        service_name=invite.service_name,
        service_location=_public_service_location(invite),
        preferred_duration_mins=invite.preferred_duration_mins,
        allowed_durations_mins=list(invite.allowed_durations_mins),
        expires_at=invite.expires_at,
    )


def submit_client_invite_intake(
    invite_token: str,
    intake: ClientInviteIntake,
) -> ClientInviteEnvelopeResponse:
    invite = resolve_invite(invite_token)
    intake = _project_authoritative_facility_intake(invite, intake)
    if (
        intake.location_type == "home"
        and intake.location.address.strip().casefold()
        == HOME_POOL_ADDRESS_PROMPT.casefold()
    ):
        raise InvalidSchedulingRequest("Enter a home pool address.")
    with db.SessionLocal.begin() as session:
        link = require_active_invite(session, invite.token, instructor_id=invite.instructor_id, lock=True)
        existing = _find_intake(session, invite.token)
        if existing is not None and existing.completion is not None:
            _linked_intake_client(session, link, lock=False)
            return _saved_intake_envelope(invite, existing)
        existing = _store_intake(session, invite.token, existing, intake)
        session.flush()
        # The intake write may have waited on a row lock while the invite expired.
        require_active_invite(session, invite.token, instructor_id=invite.instructor_id)
        public_intake = _intake_response(existing)
    return _envelope_response(invite, public_intake)


def complete_client_invite_intake(
    token: str, request: ClientInviteCompletion,
) -> ClientInviteEnvelopeResponse:
    fingerprint = hashlib.sha256(json.dumps(
        request.model_dump(mode="json"), sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest()
    deadline = availability_search_deadline()
    try:
        with availability_search_session(deadline) as session:
            invite = require_active_invite(session, token)
            _linked_intake_client(session, invite, lock=False)
            current = invite_context(session, invite)
            prior = _find_intake(session, token)
            if prior is not None and prior.completion is not None:
                return _saved_intake_envelope(current, prior, fingerprint)
            _require_completion_settings(current, request)

        # A routing request can wait on the network. Take write locks after it returns.
        client_location = None
        if request.client_location is not None:
            client_location = _geocode_intake_address(request.client_location.address, deadline)

        with availability_search_session(deadline) as session, session.begin():
            invite = require_active_invite(session, token, instructor_id=current.instructor_id, lock=True)
            client = _linked_intake_client(session, invite, lock=True)
            current = invite_context(session, invite)
            prior = _find_intake(session, token)
            if prior is not None and prior.completion is not None:
                return _saved_intake_envelope(current, prior, fingerprint)
            _require_completion_settings(current, request)
            if client is None:
                client = ClientDB(id=f"client_{uuid4().hex}", instructor_id=invite.instructor_id, revision=1)
                session.add(client)
                invite.client = client
            else:
                client.revision += 1
            client.name = request.name
            client.phone = request.phone
            client.email = request.email
            client.notes = request.notes
            client.location_mode = request.location_mode
            client.default_location_address = client_location.address if client_location else None
            client.default_lat = client_location.lat if client_location else None
            client.default_lng = client_location.lng if client_location else None
            client.default_duration_mins = request.default_duration_mins
            client.availability_windows = [
                ClientAvailabilityWindowDB(
                    id=f"window_{uuid4().hex}",
                    instructor_id=invite.instructor_id,
                    day_mask=sum(1 << PROVIDER_WEEKDAYS.index(day) for day in window.days),
                    start_time=datetime.time.fromisoformat(window.start_time),
                    end_time=datetime.time.fromisoformat(window.end_time),
                    position=position,
                )
                for position, window in enumerate(request.availability)
            ]

            at_service = client_location is None
            location = current.service_location if at_service else client_location
            assert location is not None  # The settings check requires a provider location in service mode.
            saved = _store_intake(session, token, prior, ClientInviteIntake(
                client_name=request.name,
                phone=request.phone or "",
                email=request.email or "",
                notes=request.notes,
                location_type="facility" if at_service else "home",
                location=ClientInviteLocation(
                    address=location.address,
                    lat=location.lat,
                    lng=location.lng,
                    is_instructor_facility=at_service,
                ),
            ))
            saved.completion = {
                "fingerprint": fingerprint,
                "phone": request.phone,
                "email": request.email,
                "preferences": ClientInviteCompletedPreferences(
                    duration_mins=request.default_duration_mins,
                    windows=request.availability,
                ).model_dump(mode="json"),
            }
            session.flush()
            # A profile or availability row can block the flush past the invite expiry.
            require_active_invite(session, token, instructor_id=invite.instructor_id)
            return _saved_intake_envelope(current, saved)
    except (SQLAlchemyError, AvailabilitySearchBudgetExceeded):
        raise ApiException("INTAKE_UNAVAILABLE", "We couldn’t save these details. Try again.", 503) from None


def _require_completion_settings(invite: InviteContext, request: ClientInviteCompletion) -> None:
    if request.default_duration_mins not in invite.allowed_durations_mins:
        raise InvalidSchedulingRequest("Choose one of the available session lengths.")
    if request.location_mode == "service_location" and invite.service_location is None:
        raise ProviderSetupRequired(public=True)


def _geocode_intake_address(address: str, deadline: float) -> CoachClientLocationResponse:
    if address.casefold() == HOME_POOL_ADDRESS_PROMPT.casefold():
        raise InvalidSchedulingRequest("Enter an appointment address.")
    if not _INTAKE_GEOCODING_SLOTS.acquire(blocking=False):
        raise RoutingProviderUnavailableApiError()
    deadline_token = routing_request_deadline.set(deadline)
    try:
        lat, lng = tools.routing_provider.geocode(address)
        return CoachClientLocationResponse(address=address, lat=lat, lng=lng)
    except (GeocodeFailed, ValidationError):
        raise GeocodingFailedApiError({"field": "client_location.address"}) from None
    except RoutingProviderNotConfigured:
        raise RoutingConfigurationError() from None
    except RoutingTimeout:
        raise RoutingTimeoutApiError() from None
    except (RoutingProviderUnavailable, RouteEstimateFailed):
        raise RoutingProviderUnavailableApiError() from None
    finally:
        routing_request_deadline.reset(deadline_token)
        _INTAKE_GEOCODING_SLOTS.release()


def _linked_intake_client(session: Session, invite: InviteTokenDB, *, lock: bool) -> ClientDB | None:
    if invite.client_id is None:
        return None
    query = session.query(ClientDB).filter_by(
        id=invite.client_id, instructor_id=invite.instructor_id, status="active",
    )
    client = (query.with_for_update(of=ClientDB, key_share=True) if lock else query).one_or_none()
    if client is None:
        raise InviteNotFound()
    return client


def _find_intake(session: Session, token: str) -> InviteIntakeDB | None:
    return session.query(InviteIntakeDB).filter_by(invite_token=token).one_or_none()


def _store_intake(
    session: Session, token: str, saved: InviteIntakeDB | None, intake: ClientInviteIntake,
) -> InviteIntakeDB:
    if saved is None:
        saved = InviteIntakeDB(id=_intake_id(token), invite_token=token)
        session.add(saved)
    saved.client_name = intake.client_name
    saved.guardian_phone = intake.phone
    saved.guardian_email = intake.email
    saved.notes = intake.notes
    saved.location_type = intake.location_type
    saved.location_address = intake.location.address
    saved.lat = intake.location.lat
    saved.lng = intake.location.lng
    saved.is_instructor_facility = intake.location.is_instructor_facility
    saved.updated_at = datetime.datetime.utcnow()
    return saved


def _saved_intake_envelope(
    invite: InviteContext, intake: InviteIntakeDB, fingerprint: str | None = None,
) -> ClientInviteEnvelopeResponse:
    if fingerprint is not None and intake.completion["fingerprint"] != fingerprint:
        raise ApiException("INTAKE_ALREADY_COMPLETED", "These details have already been saved.", 409)
    return _envelope_response(invite, _intake_response(intake), _completed_preferences(intake))


def search_client_invite_slots(
    invite: InviteContext,
    request: ClientInviteAvailabilityRequest,
    *,
    build_calendar_source: _CalendarSourceBuilder | None,
) -> ClientInviteAvailabilityResponse:
    try:
        address = request.location.address
        windows = _normalize_compatibility_windows(request.windows)
        criteria = _single_day_search_request(
            request.client_name, request.requested_date, request.duration_mins, address,
            is_facility=request.location.is_instructor_facility or address.casefold() == "facility",
            windows=windows,
        )
        if request.windows and not windows:
            _require_public_provider_setup(invite.instructor_id)
            _recheck_search_scope(invite, db.SessionLocal, unprovisioned=build_calendar_source is None)
            slots = []
        else:
            _, slots = _search_invite_availability(
                invite, criteria, build_calendar_source=build_calendar_source, single_day_request=request,
            )
    finally:
        try:
            build_calendar_source = None
        except BaseException:
            build_calendar_source = None
            raise
    return ClientInviteAvailabilityResponse(
        status="PRESENTING",
        dialogue_response="Here are the appointment times available to request.",
        slots=slots,
        unavailable_windows=_unavailable_windows(request, slots),
    )


def search_legacy_public_availability(
    invite: InviteContext,
    request: PublicAvailabilitySearchRequest,
    *,
    build_calendar_source: _CalendarSourceBuilder | None,
) -> PublicAvailabilitySearchResponse:
    is_facility = request.location_type == "facility"
    try:
        criteria = _single_day_search_request(
            request.client_name, request.requested_date, request.duration_mins, request.client_address,
            is_facility=is_facility,
            windows=[],
        )
        result, _ = _search_invite_availability(
            invite, criteria, build_calendar_source=build_calendar_source, issue_offers=False,
        )
    finally:
        try:
            build_calendar_source = None
        except BaseException:
            build_calendar_source = None
            raise
    return PublicAvailabilitySearchResponse(
        status="PRESENTING",
        requested_date=result.start_date,
        duration_mins=request.duration_mins,
        location_label=result.location.address if is_facility else "Client pool",
        available_slots=[_legacy_slot_response(slot.start_time, slot.end_time) for slot in result.slots],
    )


def _normalize_compatibility_windows(windows: list[ClientInviteAvailabilityWindow]) -> list[dict]:
    normalized = []
    try:
        for window in windows:
            if not window.days:
                continue
            days = {day.casefold() for day in window.days}
            start_hour, start_minute = map(int, window.start_time.split(":"))
            end_hour, end_minute = map(int, window.end_time.split(":"))
            normalized.append({
                "days": sorted({WEEKDAY_ABBREVIATIONS.get(day, day) for day in days}),
                "start_time": datetime.time(start_hour, start_minute).isoformat(timespec="minutes"),
                "end_time": datetime.time(end_hour, end_minute).isoformat(timespec="minutes"),
            })
    except ValueError:
        raise InvalidSchedulingRequest("Check the availability search fields.", details={"field": "windows"}) from None
    return normalized


def _single_day_search_request(
    client_name: str,
    day: datetime.date,
    duration_mins: int,
    address: str,
    *,
    is_facility: bool,
    windows: list[dict],
) -> ClientInviteAvailabilityRangeRequest:
    try:
        return ClientInviteAvailabilityRangeRequest.model_validate({
            "client_name": client_name,
            "start_date": day,
            "end_date": day,
            "duration_mins": duration_mins,
            "client_address": address,
            "is_instructor_facility": is_facility,
            "windows": windows,
        })
    except ValidationError as exc:
        field = "windows" if exc.errors(include_input=False)[0]["loc"][:1] == ("windows",) else "client_address"
    raise InvalidSchedulingRequest("Check the availability search fields.", details={"field": field}) from None


def search_client_invite_availability_range(
    invite: InviteContext,
    request: ClientInviteAvailabilityRangeRequest,
    *,
    build_calendar_source: _CalendarSourceBuilder | None,
) -> ClientInviteAvailabilityRangeResponse:
    try:
        result, slots = _search_invite_availability(invite, request, build_calendar_source=build_calendar_source)
    finally:
        try:
            build_calendar_source = None
        except BaseException:
            build_calendar_source = None
            raise
    return ClientInviteAvailabilityRangeResponse(
        start_date=result.start_date, end_date=result.end_date, duration_mins=request.duration_mins,
        slots=slots,
    )


def _search_invite_availability(
    invite: InviteContext,
    request: ClientInviteAvailabilityRangeRequest,
    *,
    build_calendar_source: _CalendarSourceBuilder | None,
    single_day_request: ClientInviteAvailabilityRequest | None = None,
    issue_offers: bool = True,
) -> tuple[AvailabilityRange, list[ClientInviteSlot]]:
    try:
        try:
            return _evaluate_invite_availability(
                invite, request, build_calendar_source=build_calendar_source,
                single_day_request=single_day_request, issue_offers=issue_offers,
            )
        finally:
            try: build_calendar_source = None
            except BaseException:
                build_calendar_source = None
                raise
    except _CONTROL_EXCEPTIONS as interrupted:
        if interrupted.__cause__ is None and interrupted.__context__ is None and not interrupted.args:
            raise
        control, exit_code = _classify_direct_control_exception(interrupted)
    _raise_control_exception(control, system_exit_code=exit_code)


def _evaluate_invite_availability(
    invite: InviteContext,
    request: ClientInviteAvailabilityRangeRequest,
    *,
    build_calendar_source: _CalendarSourceBuilder | None,
    single_day_request: ClientInviteAvailabilityRequest | None = None,
    issue_offers: bool = True,
) -> tuple[AvailabilityRange, list[ClientInviteSlot]]:
    compatibility_day = single_day_request is not None or not issue_offers
    try:
        if not compatibility_day and request.duration_mins not in invite.allowed_durations_mins:
            raise InvalidSchedulingRequest("Choose one of the available appointment lengths.")
        result = search_one_time_availability(
            invite.instructor_id, request,
            client_address=request.client_address or "",
            is_instructor_facility=request.is_instructor_facility,
            build_calendar_source=build_calendar_source,
            compatibility_day=compatibility_day,
        )
        if not issue_offers or not result.slots:
            _recheck_search_scope(
                invite, result.session_factory,
                unprovisioned=compatibility_day and build_calendar_source is None,
            )
            return result, []

        location = ClientInviteLocation(**result.location.model_dump())
        if single_day_request is not None:
            # Older offer IDs depend on the original location input. The row uses the resolved location.
            persisted_request = single_day_request.model_copy(update={"recurrence": "single"})
        else:
            persisted_request = ClientInviteAvailabilityRequest(
                client_name=request.client_name,
                location=location,
                requested_date=result.start_date,
                duration_mins=request.duration_mins,
            )
        # Legacy offer IDs stay stable. Range offer IDs also identify the client's
        # availability so a later search can't change the meaning of an older result.
        windows = None
        # The client uses an explicit empty list for "Any available time".
        if not compatibility_day and "windows" in request.model_fields_set:
            windows = [window.model_dump(mode="json") for window in request.windows]
        offers = []
        for slot in result.slots:
            offer_request = persisted_request.model_copy(update={"requested_date": slot.start_time.date()})
            offer = _shape_slot(
                invite, offer_request, location, slot, result.timezone,
                one_time_range=not compatibility_day, windows=windows,
            )
            offers.append((offer_request, slot, offer))
        _save_slot_offers(
            invite, location, request.is_instructor_facility, offers, result.calendar_fence,
            windows=windows, session_factory=result.session_factory,
        )
        return result, [offer for _, _, offer in offers]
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
    except (ProviderSetupIncomplete, ProviderNotFound):
        raise ProviderSetupRequired(public=True) from None
    except OperationalError as exc:
        if getattr(exc.orig, "sqlstate", None) in {"55P03", "57014"}:
            raise AvailabilitySearchBudgetExceeded() from None
        raise
    finally:
        try:
            build_calendar_source = None
        except BaseException:
            build_calendar_source = None
            raise
    raise CalendarAvailabilityUnavailable() from None


def _recheck_search_scope(
    invite: InviteContext, sessions: Callable[[], Session], *, unprovisioned: bool,
) -> None:
    with sessions() as session:
        if unprovisioned:
            require_unprovisioned_invite_instructor(session, invite.instructor_id)
        require_active_invite(session, invite.token, instructor_id=invite.instructor_id)


def request_client_invite_lesson_slot(
    invite_token: str,
    request: ClientInviteLessonRequestCreate,
) -> ClientInviteLessonRequestResponse:
    slot_id = request.slot_id
    idempotency_key = request.idempotency_key or f"public-slot:{invite_token}:{slot_id}"
    with db.SessionLocal() as session:
        link = require_active_invite(session, invite_token)
        record = find_client_slot_request_replay(session, link, idempotency_key, slot_id)
        if record is None:
            invite = invite_context(session, link)

    if record is None:
        try:
            record = _create_client_invite_slot_request(invite, slot_id, idempotency_key)
        except ApiException:
            # Another submission may have committed during validation and changed the slot's availability.
            with db.SessionLocal() as session:
                link = require_active_invite(session, invite.token, instructor_id=invite.instructor_id)
                record = find_client_slot_request_replay(session, link, idempotency_key, slot_id)
            if record is None:
                raise

    return _lesson_request_response(record.request_token, active_invite_token=invite_token)


def _create_client_invite_slot_request(
    invite: InviteContext, slot_id: str, idempotency_key: str,
) -> LessonRequestRecord:
    with db.SessionLocal() as session:
        offer = require_active_search_offer(session, invite.token, invite.instructor_id, slot_id)
        if offer.recurrence == "weekly" and not offer.recurrence_available:
            raise InvalidSchedulingRequest("The selected lesson time is not available for weekly booking.")
        # Authorize the offer before checking the global key. A committed conflict
        # takes precedence over revalidating the caller's current availability.
        committed_key = session.query(LessonRequestDB.id).filter_by(idempotency_key=idempotency_key).first()
        if committed_key is not None:
            raise IdempotencyConflict()
        session.expunge(offer)

    provider = _require_public_provider_setup(offer.instructor_id)
    _validate_current_facility_offer(offer, provider)
    policy = load_buffer_policy(invite.instructor_id, operation="client_invite_request_creation")
    location = _validate_offer_occurrences(offer, policy, provider)
    slot = TimeSlotDTO(
        start_time=offer.slot_start,
        end_time=offer.slot_end,
        travel_time_mins=offer.travel_time_mins,
        buffer_mins=offer.buffer_mins,
        distance_miles=offer.distance_miles,
    )
    return _create_request_for_slot(
        invite, slot, location,
        client_name=offer.client_name,
        requested_date=offer.requested_date,
        duration_mins=offer.duration_mins,
        idempotency_key=idempotency_key,
        offer=offer,
    )


def request_legacy_lesson_at_start(
    invite_token: str,
    request: PublicLessonRequestCreate,
) -> PublicLessonRequestResponse:
    invite = resolve_invite(invite_token)
    try:
        provider = load_provider_configuration(invite.instructor_id)
    except ProviderNotFound:
        raise ResourceNotFound("The instructor could not be found.") from None
    existing = resolve_lesson_request_by_idempotency_key(request.idempotency_key)
    response_timezone = provider.timezone
    uses_fallback_timezone = False
    try:
        if not provider.timezone or not provider.timezone.strip():
            raise timezones.InvalidTimezoneError("Provider timezone is blank.")
        requested_start = timezones.validate_local_datetime(request.slot_start, provider.timezone)
        requested_date = requested_start.date()
    except timezones.InvalidTimezoneError:
        if existing is None or request.slot_start.utcoffset() is None:
            raise ProviderSetupRequired(public=True) from None
        requested_start = request.slot_start
        requested_date = request.requested_date
        response_timezone = "UTC"
        uses_fallback_timezone = True
    except (timezones.AmbiguousLocalTimeError, timezones.NonexistentLocalTimeError):
        raise InvalidSchedulingRequest("The requested local time is invalid for the instructor timezone.") from None

    notifications = []
    if existing is not None:
        _validate_legacy_request_replay(existing, invite, request, requested_start, requested_date)
        record = existing
        with db.SessionLocal() as session:
            notifications = public_notifications(session, record.id)
    else:
        if not provider.setup_complete:
            raise ProviderSetupRequired(public=True)
        policy = load_buffer_policy(invite.instructor_id, operation="public_request_creation")
        conflict_details = {
            "requested_start": requested_start.isoformat(),
            "requested_date": requested_date.isoformat(),
        }
        if tools.working_window_utc(provider, requested_date) is None:
            raise SchedulingConflict(details=conflict_details)
        location, slot = _revalidate_requested_start(
            provider,
            requested_start,
            request.duration_mins,
            policy,
            address=request.client_address,
            at_facility=request.location_type == "facility",
        )
        if slot is None:
            raise SchedulingConflict(details=conflict_details)
        record = _create_request_for_slot(
            invite, slot, location,
            client_name=request.client_name,
            requested_date=requested_date,
            duration_mins=request.duration_mins,
            idempotency_key=request.idempotency_key,
        )

    return PublicLessonRequestResponse(
        notifications=notifications,
        request_token=record.request_token,
        status="pending",
        selected_slot=_legacy_slot_response(
            timezones.storage_to_local(record.selected_slot_start, response_timezone),
            timezones.storage_to_local(record.selected_slot_end, response_timezone),
            timezone_label="UTC" if uses_fallback_timezone else None,
        ),
        message="Your lesson request was sent to the instructor for confirmation.",
    )


def _validate_legacy_request_replay(
    existing: LessonRequestRecord,
    invite: InviteContext,
    request: PublicLessonRequestCreate,
    requested_start: datetime.datetime,
    requested_date: datetime.date,
) -> None:
    if (
        existing.invite_token != invite.token
        or existing.instructor_id != invite.instructor_id
        or existing.client_name != request.client_name
        or (request.location_type != "facility" and existing.client_address != request.client_address)
        or existing.requested_date != requested_date
        or timezones.to_utc_storage(existing.selected_slot_start) != timezones.to_utc_storage(requested_start)
        or existing.duration_mins != request.duration_mins
        or existing.location_type != request.location_type
    ):
        raise IdempotencyConflict()


def _create_request_for_slot(
    invite: InviteContext,
    slot: TimeSlotDTO,
    location: LocationInfo,
    *,
    client_name: str,
    requested_date: datetime.date,
    duration_mins: int,
    idempotency_key: str | None,
    offer: InviteSlotOfferDB | None = None,
) -> LessonRequestRecord:
    try:
        return create_lesson_request(
            invite_token=invite.token,
            instructor_id=invite.instructor_id,
            client_name=client_name,
            client_address=location.address,
            requested_date=requested_date,
            selected_slot_start=slot.start_time,
            selected_slot_end=slot.end_time,
            duration_mins=duration_mins,
            travel_time_mins=slot.travel_time_mins,
            buffer_mins=slot.buffer_mins,
            distance_miles=slot.distance_miles,
            location_type="facility" if location.is_instructor_facility else "home",
            lat=location.lat,
            lng=location.lng,
            idempotency_key=idempotency_key,
            recurrence=offer.recurrence if offer is not None else "single",
            recurrence_count=offer.recurrence_count if offer is not None else 1,
            original_slot_offer_id=offer.id if offer is not None else None,
        )
    except db.IdempotencyKeyConflictError:
        raise IdempotencyConflict() from None


def get_client_lesson_request_status(request_token: str) -> ClientInviteLessonRequestResponse:
    return _lesson_request_response(request_token)


def get_legacy_request_status(request_token: str) -> PublicRequestStatusResponse:
    with db.SessionLocal() as session:
        session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        now = datetime.datetime.utcnow()
        request = require_public_lesson_request(session, request_token)
        offers = _current_alternative_offers(session, request, now)
        occurrences = _request_occurrences(session, request)
        status = _public_request_status(request, occurrences, has_alternatives=bool(offers), now=now)
        messages = {
            "requested": "Your request is pending confirmation. Someone else may book this time.",
            "confirmed": "Your provider confirmed the appointment.",
            "needs_new_times": "Your provider offered different appointment times.",
            "awaiting_alternatives": "Your request is waiting for new appointment times.",
            "declined": "Your provider declined this request. You can request a different time.",
            "cancelled": "Your provider cancelled this appointment. You can request a new appointment.",
            "expired": "This request expired before confirmation. You can request another time.",
        }
        return PublicRequestStatusResponse(
            request_token=request.request_token,
            status="pending" if status == "requested" else status,
            message=messages[status],
            notifications=public_notifications(session, request.id),
        )


def select_client_lesson_request_alternative(
    request_token: str,
    request: ClientInviteAlternativeSelectionRequest,
) -> ClientInviteLessonRequestResponse:
    _select_lesson_request_alternative(request_token, request.slot_id)
    return _lesson_request_response(request_token)


def _select_lesson_request_alternative(request_token: str, slot_id: str) -> None:
    selection = _read_alternative_selection(request_token, slot_id)
    if selection is None:
        return
    lesson_request, offer = selection

    # Routing and scheduler reads can use other connections. Release the first
    # read before verifying the time, then recheck the batch under the write lock.
    try:
        provider = _require_public_provider_setup(lesson_request.instructor_id)
        _validate_current_facility_offer(offer, provider)
        policy = load_buffer_policy(lesson_request.instructor_id, operation="client_invite_alternative_selection")
        with read_only_database_route_cache():
            location = _validate_offer_occurrences(offer, policy, provider)
    except ApiException:
        # Another attempt may have selected and even booked this time during verification.
        if _read_alternative_selection(request_token, slot_id) is None:
            return
        raise

    with db.SessionLocal.begin() as session:
        selection = _load_alternative_selection(session, request_token, slot_id, lock=True)
        if selection is None:
            return
        lesson_request, offer = selection
        invite = require_active_lesson_request_invite(session, lesson_request, lock=True)
        now = datetime.datetime.utcnow()
        if lesson_request.expires_at <= now:
            raise LessonRequestExpired()
        if min(offer.expires_at, offer.slot_start) <= now:
            raise AlternativeSelectionConflict()
        retire_alternative_offers(session, lesson_request, now)
        lesson_request.slot_start = offer.slot_start
        lesson_request.slot_end = offer.slot_end
        lesson_request.requested_date = offer.requested_date
        lesson_request.travel_time_mins = offer.travel_time_mins
        lesson_request.buffer_mins = offer.buffer_mins
        lesson_request.distance_miles = offer.distance_miles
        lesson_request.client_address = location.address
        lesson_request.lat, lesson_request.lng = location.lat, location.lng
        lesson_request.original_slot_offer_id = offer.id
        lesson_request.confirmed_slot_offer_id = None
        lesson_request.alternative_selected_by_client = True
        lesson_request.status = "pending"
        lesson_request.validation_failure_code = None
        lesson_request.validation_failure_details = None
        lesson_request.validation_failed_at = None
        lesson_request.expires_at = min(
            now + datetime.timedelta(hours=24),
            invite.expires_at,
        )
        lesson_request.updated_at = now


def _read_alternative_selection(
    request_token: str, slot_id: str,
) -> tuple[LessonRequestDB, InviteSlotOfferDB] | None:
    with db.SessionLocal() as session:
        session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        selection = _load_alternative_selection(session, request_token, slot_id)
        if selection is not None:
            require_active_lesson_request_invite(session, selection[0])
        return selection


def _load_alternative_selection(
    session: Session, request_token: str, slot_id: str, *, lock: bool = False,
) -> tuple[LessonRequestDB, InviteSlotOfferDB] | None:
    lesson_request = require_public_lesson_request(session, request_token, lock=lock)
    offer = session.query(InviteSlotOfferDB).filter_by(
        id=slot_id,
        lesson_request_id=lesson_request.id,
        invite_token=lesson_request.invite_token,
        instructor_id=lesson_request.instructor_id,
        offer_kind="alternative",
    ).first()
    if offer is None:
        raise SlotOfferNotFound()
    if (
        lesson_request.alternative_selected_by_client
        and lesson_request.original_slot_offer_id == offer.id
        and lesson_request.status in {"pending", "alternatives_sent", "confirmed"}
    ):
        return None
    if _is_expired(lesson_request):
        raise LessonRequestExpired()
    if lesson_request.status == "confirmed" and not lesson_request.alternative_selected_by_client:
        raise InvalidSchedulingRequest("Confirmed lesson requests cannot select another time.")
    if (
        lesson_request.status != "alternatives_sent"
        or offer.notified_at is None
        or offer.notified_at != lesson_request.alternatives_sent_at
        or min(offer.expires_at, offer.slot_start) <= datetime.datetime.utcnow()
        or session.query(AppointmentDB.id).filter_by(
            request_id=lesson_request.id, instructor_id=lesson_request.instructor_id,
        ).first() is not None
    ):
        raise AlternativeSelectionConflict()
    return lesson_request, offer


def get_client_calendar_links(request_token: str) -> ClientInviteCalendarLinks:
    request, appointments = _load_request_and_appointments(request_token)
    return calendar_links(request.request_token, appointments)


def get_client_calendar_ics(request_token: str) -> str:
    request, appointments = _load_request_and_appointments(request_token)
    if not appointments:
        raise CalendarLinksUnavailable()
    return calendar_ics(appointments)


def _revalidate_requested_start(
    provider: ProviderConfiguration,
    requested_start: datetime.datetime,
    duration_mins: int,
    policy: BufferPolicy,
    *,
    address: str,
    at_facility: bool,
    location: LocationInfo | None = None,
) -> tuple[LocationInfo, TimeSlotDTO | None]:
    try:
        location = location or tools.resolve_availability_location(provider, address, at_facility)
        slots = tools.find_available_swim_slots(
            instructor_id=provider.id,
            date_str=requested_start.date().isoformat(),
            client_address=location.address,
            is_instructor_facility=at_facility,
            duration_mins=duration_mins,
            buffer_policy=policy,
            requested_start=requested_start,
            target_location=location,
        )
        instant = timezones.to_utc_storage(requested_start)
        return location, next((slot for slot in slots if timezones.to_utc_storage(slot.start_time) == instant), None)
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
    except ProviderSetupIncomplete:
        raise ProviderSetupRequired(public=True) from None
    except ValueError as exc:
        message = str(exc)
        if "not found" in message.lower():
            raise ResourceNotFound("The instructor could not be found.") from None
        raise InvalidSchedulingRequest("The scheduling request could not be evaluated.") from None
    raise CalendarAvailabilityUnavailable() from None


def _validate_offer_occurrences(
    offer: InviteSlotOfferDB,
    buffer_policy: BufferPolicy,
    provider: ProviderConfiguration,
) -> LocationInfo:
    at_facility = offer.location_type == "facility"
    location = None
    if at_facility or is_range_slot_offer(offer.id):
        location = LocationInfo(
            address=offer.location_address, lat=offer.lat, lng=offer.lng, is_instructor_facility=at_facility,
        )
    for occurrence in _offer_occurrence_starts(offer, provider.timezone):
        location, slot = _revalidate_requested_start(
            provider, occurrence, offer.duration_mins, buffer_policy,
            address=offer.location_address, at_facility=at_facility, location=location,
        )
        if slot is None:
            raise InvalidSchedulingRequest("The selected lesson time is no longer available.")
    assert location is not None
    return location


def _offer_occurrence_starts(
    offer: InviteSlotOfferDB, timezone_name: str,
) -> Iterator[datetime.datetime]:
    base_local = timezones.storage_to_local(offer.slot_start, timezone_name)
    if base_local.date() != offer.requested_date:
        raise InvalidSchedulingRequest("The selected lesson time is no longer available.")
    if offer.recurrence != "weekly":
        yield base_local
        return

    for index in range(offer.recurrence_count):
        local_label = base_local.replace(tzinfo=None) + datetime.timedelta(weeks=index)
        try:
            yield timezones.validate_local_datetime(local_label, timezone_name)
        except (timezones.AmbiguousLocalTimeError, timezones.NonexistentLocalTimeError) as exc:
            raise InvalidSchedulingRequest("The selected lesson time is no longer available.") from exc


def _validate_current_facility_offer(
    offer: InviteSlotOfferDB,
    provider: ProviderConfiguration,
) -> None:
    if offer.location_type != "facility":
        return
    if not service_location_matches(
        provider,
        address=offer.location_address,
        lat=offer.lat,
        lng=offer.lng,
    ):
        raise InvalidSchedulingRequest("The selected lesson time is no longer available.")


def _require_public_provider_setup(instructor_id: str) -> ProviderConfiguration:
    try:
        return require_provider_setup(instructor_id)
    except ProviderNotFound as exc:
        raise ResourceNotFound("The instructor could not be found.") from exc
    except ProviderSetupIncomplete as exc:
        raise ProviderSetupRequired(public=True) from exc


def _load_or_default_intake(
    invite: InviteContext,
) -> tuple[ClientInviteIntakeResponse, ClientInviteCompletedPreferences | None]:
    with db.SessionLocal() as session:
        link = require_active_invite(session, invite.token, instructor_id=invite.instructor_id)
        intake = _find_intake(session, invite.token)
        if intake is not None:
            if intake.completion is not None:
                _linked_intake_client(session, link, lock=False)
            return _intake_response(intake), _completed_preferences(intake)
    return ClientInviteIntakeResponse(
        client_name="",
        location=PublicClientInviteLocation(address=HOME_POOL_ADDRESS_PROMPT),
    ), None


def _completed_preferences(intake: InviteIntakeDB) -> ClientInviteCompletedPreferences | None:
    if intake.completion is None:
        return None
    return ClientInviteCompletedPreferences.model_validate(intake.completion["preferences"])


def _envelope_response(
    invite: InviteContext,
    intake: ClientInviteIntakeResponse,
    completed_preferences: ClientInviteCompletedPreferences | None = None,
) -> ClientInviteEnvelopeResponse:
    if intake.location_type == "facility" or intake.location.is_instructor_facility:
        intake = intake.model_copy(update={
            "location_type": "facility",
            "location": PublicClientInviteLocation(
                address=_invite_facility_address(invite), is_instructor_facility=True,
            ),
        })
    return ClientInviteEnvelopeResponse(
        invite_token=invite.token,
        instructor_name=invite.instructor_name,
        business_name=invite.business_name,
        service_name=invite.service_name,
        service_location=_public_service_location(invite),
        expires_at_iso=invite.expires_at,
        intake=intake,
        completed_preferences=completed_preferences,
        preferred_duration_mins=invite.preferred_duration_mins,
        allowed_durations_mins=list(invite.allowed_durations_mins),
    )


def _public_service_location(invite: InviteContext) -> PublicAppointmentAddress | None:
    service = invite.service_location
    if service is None:
        return None
    return PublicAppointmentAddress(address=service.address)


def _invite_facility_address(invite: InviteContext) -> str:
    return invite.service_location.address if invite.service_location is not None else invite.location_label


def _project_authoritative_facility_intake(
    invite: InviteContext,
    intake: ClientInviteIntake,
) -> ClientInviteIntake:
    if intake.location_type != "facility" and not intake.location.is_instructor_facility:
        return intake
    service_location = invite.service_location
    return intake.model_copy(
        update={
            "location_type": "facility",
            "location": ClientInviteLocation(
                address=_invite_facility_address(invite),
                lat=service_location.lat if service_location is not None else None,
                lng=service_location.lng if service_location is not None else None,
                is_instructor_facility=True,
            ),
        }
    )


def _intake_response(intake: InviteIntakeDB) -> ClientInviteIntakeResponse:
    phone, email = intake.guardian_phone, intake.guardian_email
    if intake.completion is not None:
        # Delivery corrections update the private contact, while the invite keeps the submitted values.
        phone, email = intake.completion.get("phone"), intake.completion.get("email")
    return ClientInviteIntakeResponse(
        client_name=intake.client_name,
        phone=phone or "",
        email=email or "",
        notes=intake.notes or "",
        location_type=intake.location_type,
        location=PublicClientInviteLocation(
            address=intake.location_address,
            is_instructor_facility=intake.is_instructor_facility,
        ),
    )


def _shape_slot(
    invite: InviteContext,
    request: ClientInviteAvailabilityRequest,
    location: ClientInviteLocation,
    slot: TimeSlotDTO,
    timezone_name: str,
    *,
    one_time_range: bool,
    windows: list[dict] | None = None,
) -> ClientInviteSlot:
    local_start = timezones.aware_to_local(slot.start_time, timezone_name)
    local_end = timezones.aware_to_local(slot.end_time, timezone_name)
    slot_id = _slot_id(
        invite.token, request, slot.start_time,
        range_location=location if one_time_range else None, windows=windows,
    )
    return ClientInviteSlot(
        id=slot_id,
        start_iso=local_start,
        end_iso=local_end,
        display=_display_slot(local_start, timezone_label=local_start.tzname() if one_time_range else None),
        duration_mins=request.duration_mins,
        location_address=location.address,
    )


def _save_slot_offers(
    invite: InviteContext,
    location: ClientInviteLocation,
    is_facility: bool,
    offers: list[tuple[ClientInviteAvailabilityRequest, TimeSlotDTO, ClientInviteSlot]],
    fence: GoogleCalendarAvailabilityFence | None,
    *,
    windows: list[dict] | None,
    session_factory: Callable[[], Session] | None = None,
) -> None:
    with (session_factory or db.SessionLocal)() as session:
        for attempt in range(2):
            try:
                with session.begin():
                    require_active_invite(session, invite.token, instructor_id=invite.instructor_id, lock=True)
                    if fence is None:
                        require_unprovisioned_invite_instructor(session, invite.instructor_id)
                    for request, slot, shaped in offers:
                        _upsert_slot_offer(session, invite, request, location, slot, shaped, is_facility, windows)
                    if fence is not None:
                        session.flush()
                        lock_current_google_calendar_availability_fence(session, fence=fence)
                    require_active_invite(session, invite.token, instructor_id=invite.instructor_id)
                return
            except IntegrityError:
                if attempt:
                    raise


def _upsert_slot_offer(
    session,
    invite: InviteContext,
    request: ClientInviteAvailabilityRequest,
    location: ClientInviteLocation,
    slot: TimeSlotDTO,
    shaped: ClientInviteSlot,
    is_facility: bool,
    windows: list[dict] | None,
) -> None:
    existing = session.query(InviteSlotOfferDB).filter_by(id=shaped.id).first()
    if existing is None:
        existing = InviteSlotOfferDB(id=shaped.id)
        session.add(existing)
    existing.invite_token = invite.token
    existing.instructor_id = invite.instructor_id
    existing.client_name = request.client_name
    existing.client_address = location.address
    existing.client_availability_windows = windows
    existing.requested_date = request.requested_date
    existing.slot_start = timezones.to_utc_storage(slot.start_time)
    existing.slot_end = timezones.to_utc_storage(slot.end_time)
    existing.duration_mins = request.duration_mins
    existing.location_type = "facility" if is_facility else "home"
    existing.location_address = location.address
    existing.lat = location.lat or 0.0
    existing.lng = location.lng or 0.0
    existing.travel_time_mins = slot.travel_time_mins
    existing.buffer_mins = slot.buffer_mins
    existing.distance_miles = slot.distance_miles
    existing.recurrence = request.recurrence
    existing.recurrence_count = WEEKLY_OCCURRENCE_COUNT if request.recurrence == "weekly" else 1
    existing.recurrence_available = not is_range_slot_offer(shaped.id)
    existing.lesson_request_id = None
    existing.offer_kind = "search"
    existing.message = None
    existing.notified_at = None
    existing.expires_at = datetime.datetime.utcnow() + datetime.timedelta(minutes=SLOT_OFFER_TTL_MINUTES)
    existing.updated_at = datetime.datetime.utcnow()


def _lesson_request_response(
    request_token: str, *, active_invite_token: str | None = None,
) -> ClientInviteLessonRequestResponse:
    with db.SessionLocal() as session:
        # Read the parent and its options from the same committed batch.
        session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        now = datetime.datetime.utcnow()
        invite = require_active_invite(session, active_invite_token) if active_invite_token is not None else None
        request = require_public_lesson_request(session, request_token)
        if invite is not None and (request.invite_token, request.instructor_id) != (invite.token, invite.instructor_id):
            raise InviteNotFound()
        offers = _current_alternative_offers(session, request, now)
        occurrences = _request_occurrences(session, request)
        status = _public_request_status(request, occurrences, has_alternatives=bool(offers), now=now)
        if status == "expired":
            return ClientInviteLessonRequestResponse(
                id=request.request_token,
                status=status,
                slot=ClientInviteExpiredSlot(display="Time unavailable"),
                requested_at_iso=None,
            )
        refresh_in_ms = None
        if status in {"requested", "needs_new_times", "awaiting_alternatives"}:
            deadline = min(
                request.expires_at,
                request.invite.expires_at,
                *(min(offer.expires_at, offer.slot_start) for offer in offers),
            )
            refresh_in_ms = ceil((deadline - now).total_seconds() * 1000)
        notifications = public_notifications(session, request.id)
    appointments = _active_request_occurrences(occurrences)
    timezone_name, uses_authoritative_timezone = _instructor_response_timezone(
        request.instructor_id
    )
    local_start = timezones.storage_to_local(request.slot_start, timezone_name)
    local_end = timezones.storage_to_local(request.slot_end, timezone_name)
    slot = ClientInviteSlot(
        id=request.original_slot_offer_id or _slot_id_from_request(request),
        start_iso=local_start,
        end_iso=local_end,
        display=_display_slot(
            local_start,
            timezone_label=None if uses_authoritative_timezone else "UTC",
        ),
        duration_mins=request.duration_mins,
        location_address=request.client_address,
    )
    confirmation = _confirmation_response(request, appointments) if appointments else None
    return ClientInviteLessonRequestResponse(
        id=request.request_token,
        slot=slot,
        status=status,
        requested_at_iso=request.created_at,
        refresh_in_ms=refresh_in_ms,
        alternative_slots=[
            _offer_slot_response(
                offer, timezone_name, timezone_label=None if uses_authoritative_timezone else "UTC",
            )
            for offer in offers
        ],
        confirmation=confirmation,
        notifications=notifications,
    )


def _load_request_and_appointments(request_token: str) -> tuple[LessonRequestDB, list[AppointmentDB]]:
    with db.SessionLocal() as session:
        session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        request = require_public_lesson_request(session, request_token)
        return request, _active_request_occurrences(_request_occurrences(session, request))


def _request_occurrences(session: Session, request: LessonRequestDB) -> list[AppointmentDB]:
    if request.status != "confirmed":
        return []
    return (
        session.query(AppointmentDB)
        .filter_by(request_id=request.id, instructor_id=request.instructor_id,
                   event_type="lesson", is_break=False)
        .order_by(AppointmentDB.start_time.asc(), AppointmentDB.calendar_uid.asc())
        .all()
    )


def _active_request_occurrences(appointments: list[AppointmentDB]) -> list[AppointmentDB]:
    return [a for a in appointments if a.status == "scheduled" and a.cancelled_at is None]


def _confirmation_response(
    request: LessonRequestDB,
    appointments: list[AppointmentDB],
) -> ClientInviteLessonConfirmation:
    first = appointments[0]
    links = calendar_links(request.request_token, appointments)
    timezone_name, uses_authoritative_timezone = _instructor_response_timezone(
        request.instructor_id
    )
    local_start = timezones.storage_to_local(first.start_time, timezone_name)
    timezone_label = None if uses_authoritative_timezone else "UTC"
    return ClientInviteLessonConfirmation(
        appointment_id=request.request_token,
        appointment_ids=[
            request.request_token if len(appointments) == 1 else f"{request.request_token}-{index + 1}"
            for index, _ in enumerate(appointments)
        ],
        message=(
            "Your appointment is confirmed for "
            f"{_display_slot(local_start, timezone_label=timezone_label)}."
        ),
        confirmed_at_iso=first.created_at,
        calendar_links=links,
    )


def _unavailable_windows(
    request: ClientInviteAvailabilityRequest,
    slots: list[ClientInviteSlot],
) -> list[ClientInviteUnavailableWindow]:
    if slots:
        return []
    return [
        ClientInviteUnavailableWindow(
            id=window.id,
            label=f"{', '.join(window.days)} {window.start_time}-{window.end_time}",
        )
        for window in request.windows
    ]


def _slot_id(
    invite_token: str,
    request: ClientInviteAvailabilityRequest,
    slot_start: datetime.datetime,
    *,
    range_location: ClientInviteLocation | None = None,
    windows: list[dict] | None = None,
) -> str:
    fields = [
        invite_token,
        request.client_name.strip().lower(),
        request.location.address.strip().lower(),
        request.requested_date.isoformat(),
        timezones.canonical_instant_text(slot_start),
        str(request.duration_mins),
        request.recurrence,
        str(WEEKLY_OCCURRENCE_COUNT if request.recurrence == "weekly" else 1),
    ]
    if range_location is None:
        raw = "|".join(fields)
        prefix = "slot_"
    else:
        mode = "facility" if range_location.is_instructor_facility else "home"
        raw = json.dumps(
            [*fields, mode, range_location.lat, range_location.lng, windows],
            separators=(",", ":"),
        )
        prefix = RANGE_SLOT_OFFER_PREFIX
    return f"{prefix}{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]}"


def _slot_id_from_request(request: LessonRequestDB) -> str:
    raw = "|".join(
        [
            request.invite_token,
            request.client_name.strip().lower(),
            request.client_address.strip().lower(),
            request.requested_date.isoformat(),
            timezones.canonical_instant_text(request.slot_start),
            str(request.duration_mins),
            request.recurrence,
            str(request.recurrence_count),
        ]
    )
    return f"slot_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]}"


def _intake_id(invite_token: str) -> str:
    return f"intake_{hashlib.sha256(invite_token.encode('utf-8')).hexdigest()[:12]}"


def _display_slot(
    start_time: datetime.datetime,
    *,
    timezone_label: Optional[str] = None,
) -> str:
    hour = start_time.strftime("%I").lstrip("0") or "12"
    suffix = f" {timezone_label}" if timezone_label else ""
    return (
        f"{start_time.strftime('%a, %b')} {start_time.day} at "
        f"{hour}:{start_time.strftime('%M %p')}{suffix}"
    )


def _legacy_slot_response(
    start: datetime.datetime,
    end: datetime.datetime,
    *,
    timezone_label: str | None = None,
) -> PublicTimeSlotResponse:
    timezone_suffix = f" {timezone_label}" if timezone_label else ""
    return PublicTimeSlotResponse(
        start_iso=start,
        end_iso=end,
        display=f"{start:%I:%M %p} - {end:%I:%M %p}{timezone_suffix}",
    )


def _instructor_response_timezone(instructor_id: str) -> tuple[str, bool]:
    instructor = db.get_instructor_info(instructor_id)
    if instructor is None or not instructor.timezone or not instructor.timezone.strip():
        return "UTC", False
    try:
        return timezones.get_zone(instructor.timezone if instructor else None).key, True
    except timezones.InvalidTimezoneError:
        # Existing requests remain readable even while setup is incomplete.
        # UTC preserves their exact instants without inventing a provider zone.
        return "UTC", False


def _public_request_status(
    request: LessonRequestDB, occurrences: list[AppointmentDB], *, has_alternatives: bool,
    now: datetime.datetime,
) -> ClientInviteRequestStatus:
    if request.status == "declined":
        return "declined"
    if request.status == "cancelled":
        return "cancelled"
    if request.status == "confirmed":
        if occurrences and all(a.status == "cancelled" or a.cancelled_at is not None for a in occurrences):
            return "cancelled"
        return "confirmed"
    if _is_expired(request, now=now) or request.invite.expires_at <= now:
        return "expired"
    if request.status == "accepted":
        return "confirmed"
    if request.status == "alternatives_sent":
        return "needs_new_times" if has_alternatives else "awaiting_alternatives"
    return "requested"


def _current_alternative_offers(
    session: Session, request: LessonRequestDB, now: datetime.datetime,
) -> list[InviteSlotOfferDB]:
    if (
        request.status != "alternatives_sent"
        or request.alternatives_sent_at is None
        or request.expires_at <= now
        or request.invite.expires_at <= now
    ):
        return []
    active_appointments = session.query(AppointmentDB.id).filter(
        AppointmentDB.instructor_id == request.instructor_id,
        AppointmentDB.status.in_(db.ACTIVE_APPOINTMENT_STATUSES),
        AppointmentDB.cancelled_at.is_(None),
    )
    overlapping_appointment = active_appointments.filter(
        AppointmentDB.start_time < InviteSlotOfferDB.slot_end,
        AppointmentDB.end_time > InviteSlotOfferDB.slot_start,
    ).exists()
    offers = (
        session.query(InviteSlotOfferDB)
        .filter_by(
            lesson_request_id=request.id,
            invite_token=request.invite_token,
            instructor_id=request.instructor_id,
            offer_kind="alternative",
        )
        .filter(
            InviteSlotOfferDB.expires_at > now,
            InviteSlotOfferDB.slot_start > now,
            InviteSlotOfferDB.notified_at == request.alternatives_sent_at,
            ~overlapping_appointment,
        )
        .order_by(InviteSlotOfferDB.slot_start.asc())
        .all()
    )
    if not any(offer.recurrence == "weekly" for offer in offers):
        return offers

    timezone_name = request.invite.instructor.timezone
    return [
        offer for offer in offers
        if offer.recurrence != "weekly" or _weekly_offer_has_open_occurrences(offer, timezone_name, active_appointments)
    ]


def _weekly_offer_has_open_occurrences(
    offer: InviteSlotOfferDB, timezone_name: str | None, active_appointments: Query,
) -> bool:
    if not timezone_name:
        return False
    try:
        starts = [timezones.to_utc_storage(start) for start in _offer_occurrence_starts(offer, timezone_name)]
    except (InvalidSchedulingRequest, timezones.InvalidTimezoneError):
        return False

    duration = datetime.timedelta(minutes=offer.duration_mins)
    return bool(starts) and active_appointments.filter(
        or_(*(and_(AppointmentDB.start_time < start + duration, AppointmentDB.end_time > start) for start in starts))
    ).first() is None


def _offer_slot_response(
    offer: InviteSlotOfferDB,
    timezone_name: str,
    *,
    timezone_label: Optional[str] = None,
) -> ClientInviteSlot:
    local_start = timezones.storage_to_local(offer.slot_start, timezone_name)
    local_end = timezones.storage_to_local(offer.slot_end, timezone_name)
    return ClientInviteSlot(
        id=offer.id,
        start_iso=local_start,
        end_iso=local_end,
        display=_display_slot(local_start, timezone_label=timezone_label),
        duration_mins=offer.duration_mins,
        location_address=offer.location_address,
    )


def _is_expired(request: LessonRequestDB, *, now: datetime.datetime | None = None) -> bool:
    return request.status != "confirmed" and request.expires_at <= (now or datetime.datetime.utcnow())
