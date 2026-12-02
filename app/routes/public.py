from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial

from fastapi import APIRouter, Request, Response
from fastapi.responses import PlainTextResponse, RedirectResponse
from sqlalchemy.orm import Session
from starlette.datastructures import State

from app import db
from app.api_errors import CalendarAvailabilityUnavailable
from app.calendar_handoff import current_google_calendar_url
from app.api_schemas import (
    ClientInviteAvailabilityRequest,
    ClientInviteAvailabilityResponse,
    ClientInviteAvailabilityRangeRequest,
    ClientInviteAvailabilityRangeResponse,
    ClientInviteCalendarLinks,
    ClientInviteCompletion,
    ClientInviteEnvelopeResponse,
    ClientInviteIntake,
    ClientInviteAlternativeSelectionRequest,
    ClientInviteLessonRequestCreate,
    ClientInviteLessonRequestResponse,
    ErrorResponse,
    PublicAvailabilitySearchRequest,
    PublicAvailabilitySearchResponse,
    PublicInviteResponse,
    PublicLessonRequestCreate,
    PublicLessonRequestResponse,
    PublicRequestStatusResponse,
)
from app.client_invites import (
    complete_client_invite_intake,
    get_client_calendar_ics,
    get_client_calendar_links,
    get_client_invite_envelope,
    get_client_lesson_request_status,
    get_legacy_invite,
    get_legacy_request_status,
    request_client_invite_lesson_slot,
    request_legacy_lesson_at_start,
    search_client_invite_availability_range,
    search_client_invite_slots,
    search_legacy_public_availability,
    select_client_lesson_request_alternative,
    submit_client_invite_intake,
)
from app.dependencies import google_calendar_availability_source
from app.external_calendar import CalendarBusySource
from app.models import ProviderAccountDB
from app.public_tokens import (
    InviteContext,
    require_active_invite,
    resolve_invite,
)


router = APIRouter(prefix="/api/public", tags=["public"])


@router.get(
    "/invites/{token}",
    response_model=PublicInviteResponse,
    deprecated=True,
    description="Use GET /api/public/client-invites/{token} for the invite envelope.",
)
def read_invite(token: str) -> PublicInviteResponse:
    return get_legacy_invite(token)


@router.post(
    "/invites/{token}/availability",
    response_model=PublicAvailabilitySearchResponse,
    deprecated=True,
    description="Use POST /api/public/client-invites/{token}/availability/search to find appointment times.",
    responses={400: {"model": ErrorResponse, "description": "This search supports one-time appointments."}},
)
def find_invite_availability(
    token: str,
    request: PublicAvailabilitySearchRequest,
    http_request: Request,
) -> PublicAvailabilitySearchResponse:
    try:
        invite = resolve_invite(token)
        with _invite_calendar_builder(http_request.app.state, invite) as build:
            return search_legacy_public_availability(invite, request, build_calendar_source=build)
    finally:
        invite = build = None
        del token, request, http_request


@router.post(
    "/invites/{token}/requests",
    response_model=PublicLessonRequestResponse,
    deprecated=True,
    description="Use POST /api/public/client-invites/{token}/lesson-requests with an offered slot ID.",
    responses={400: {"model": ErrorResponse, "description": "Choose one appointment time."}},
)
def create_invite_lesson_request(
    token: str,
    request: PublicLessonRequestCreate,
) -> PublicLessonRequestResponse:
    return request_legacy_lesson_at_start(token, request)


@router.get(
    "/requests/{request_token}",
    response_model=PublicRequestStatusResponse,
    deprecated=True,
    description="Use GET /api/public/lesson-requests/{request_token} for the current request state.",
)
def read_request_status(request_token: str) -> PublicRequestStatusResponse:
    return get_legacy_request_status(request_token)


@router.get("/client-invites/{token}", response_model=ClientInviteEnvelopeResponse)
def read_client_invite(token: str) -> ClientInviteEnvelopeResponse:
    return get_client_invite_envelope(token)


@router.post("/client-invites/{token}/intake", response_model=ClientInviteEnvelopeResponse)
def submit_client_intake(token: str, intake: ClientInviteIntake) -> ClientInviteEnvelopeResponse:
    return submit_client_invite_intake(token, intake)


@router.post(
    "/client-invites/{token}/intake/complete",
    response_model=ClientInviteEnvelopeResponse,
    responses={
        400: {"model": ErrorResponse, "description": "The intake location or duration could not be used."},
        404: {"model": ErrorResponse, "description": "The invitation is unavailable."},
        409: {"model": ErrorResponse, "description": "The intake already completed or provider location is unavailable."},
        410: {"model": ErrorResponse, "description": "The invitation expired."},
        422: {"model": ErrorResponse, "description": "The client details or availability are invalid."},
        503: {"model": ErrorResponse, "description": "The intake could not be saved."},
    },
)
def complete_client_intake(token: str, intake: ClientInviteCompletion) -> ClientInviteEnvelopeResponse:
    return complete_client_invite_intake(token, intake)


@router.post(
    "/client-invites/{token}/slots",
    response_model=ClientInviteAvailabilityResponse,
    deprecated=True,
    description="Use POST /api/public/client-invites/{token}/availability/search to find appointment times.",
    responses={400: {"model": ErrorResponse, "description": "This search supports one-time appointments."}},
)
def find_client_invite_slots(
    token: str,
    request: ClientInviteAvailabilityRequest,
    http_request: Request,
) -> ClientInviteAvailabilityResponse:
    try:
        invite = resolve_invite(token)
        with _invite_calendar_builder(http_request.app.state, invite) as build:
            return search_client_invite_slots(invite, request, build_calendar_source=build)
    finally:
        invite = build = None
        del token, request, http_request


@router.post(
    "/client-invites/{token}/availability/search",
    response_model=ClientInviteAvailabilityRangeResponse,
    responses={
        400: {"model": ErrorResponse, "description": "The search dates, location or duration could not be used."},
        404: {"model": ErrorResponse, "description": "The invite could not be found."},
        409: {"model": ErrorResponse, "description": "Scheduling is temporarily unavailable."},
        410: {"model": ErrorResponse, "description": "The invite expired."},
        422: {"model": ErrorResponse, "description": "The search fields failed validation."},
        503: {"model": ErrorResponse, "description": "Availability could not be fully verified."},
    },
)
def find_client_invite_availability_range(
    token: str,
    request: ClientInviteAvailabilityRangeRequest,
    http_request: Request,
) -> ClientInviteAvailabilityRangeResponse:
    try:
        invite = resolve_invite(token)
        with _invite_calendar_builder(http_request.app.state, invite) as build:
            return search_client_invite_availability_range(invite, request, build_calendar_source=build)
    finally:
        invite = build = None
        del token, request, http_request


@contextmanager
def _invite_calendar_builder(
    state: State, invite: InviteContext
) -> Iterator[Callable[..., CalendarBusySource] | None]:
    permits = state.public_calendar_reads
    if not permits.acquire(blocking=False):
        raise CalendarAvailabilityUnavailable()
    try:
        with db.SessionLocal() as session:
            owner = session.query(ProviderAccountDB.id).filter_by(instructor_id=invite.instructor_id).scalar()
        # A legacy instructor without a provider account cannot have an external connection.
        yield partial(_calendar_source_for_active_invite, state, invite) if owner else None
    finally:
        permits.release()


def _calendar_source_for_active_invite(
    state: State, invite: InviteContext, sessions: Callable[[], Session]
) -> CalendarBusySource:
    try:
        with sessions() as session:
            require_active_invite(session, invite.token, instructor_id=invite.instructor_id)
        return google_calendar_availability_source(state, invite.instructor_id, sessions)
    finally:
        del state, invite


@router.post(
    "/client-invites/{token}/lesson-requests",
    response_model=ClientInviteLessonRequestResponse,
    responses={400: {"model": ErrorResponse, "description": "Choose one appointment time."}},
)
def create_client_invite_lesson_request(
    token: str,
    request: ClientInviteLessonRequestCreate,
) -> ClientInviteLessonRequestResponse:
    return request_client_invite_lesson_slot(token, request)


@router.get("/lesson-requests/{request_token}", response_model=ClientInviteLessonRequestResponse)
def read_client_lesson_request_status(request_token: str) -> ClientInviteLessonRequestResponse:
    return get_client_lesson_request_status(request_token)


@router.post(
    "/lesson-requests/{request_token}/select-alternative",
    response_model=ClientInviteLessonRequestResponse,
    responses={400: {"model": ErrorResponse, "description": "Choose one appointment time."}},
)
def select_client_lesson_alternative(
    request_token: str,
    request: ClientInviteAlternativeSelectionRequest,
) -> ClientInviteLessonRequestResponse:
    return select_client_lesson_request_alternative(request_token, request)


@router.get("/lesson-requests/{request_token}/calendar-links", response_model=ClientInviteCalendarLinks)
def read_client_calendar_links(request_token: str) -> ClientInviteCalendarLinks:
    return get_client_calendar_links(request_token)


@router.get("/lesson-requests/{request_token}/calendar/google", include_in_schema=False)
def open_client_google_calendar(request_token: str, dates: str) -> RedirectResponse:
    return RedirectResponse(current_google_calendar_url(get_client_calendar_links(request_token), dates), status_code=303)


@router.get("/calendar/{request_token}.ics", response_class=PlainTextResponse)
def read_client_calendar_ics(request_token: str) -> Response:
    return PlainTextResponse(
        get_client_calendar_ics(request_token),
        media_type="text/calendar",
        headers={
            "Content-Disposition": 'attachment; filename="swim-lessons.ics"',
            "Cache-Control": "private, no-store",
            "Referrer-Policy": "no-referrer",
        },
    )
