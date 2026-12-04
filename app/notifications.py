"""Transactional notification ledger and explicitly invoked provider processing."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
from typing import Literal, Protocol, TYPE_CHECKING
from uuid import uuid4

from email_validator import EmailNotValidError, validate_email
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app import db, timezones
from app.api_errors import (
    ApiException,
    CalendarLinksUnavailable,
    IdempotencyConflict,
    InviteExpired,
    InviteLinkUnavailable,
    InviteNotFound,
    SchedulingConflict,
)
from app.calendar_handoff import calendar_ics, calendar_links
from app.client_invite_links import client_email_link, client_invite_origin, client_invite_share_url, client_request_status_url
from app.config import demo_data_access_enabled_from_env
from app.models import (
    AppointmentDB,
    ClientDB,
    InstructorDB,
    InviteIntakeDB,
    InviteSlotOfferDB,
    InviteTokenDB,
    LessonRequestDB,
    NotificationEventDB,
)
from app.public_tokens import current_alternative_offers

if TYPE_CHECKING:
    from app.api_schemas import CoachEmailDeliveryResponse, NotificationStatus


def utcnow():
    return datetime.now(timezone.utc)


KNOWN_RESEND_FAILURES = {"provider_retryable", "provider_permanent", "attempts_exhausted"}
MISSING_RECIPIENT_FAILURES = {"invalid_recipient", "missing_recipient"}
_EMAIL_UNSUBMITTED = "email_unsubmitted"
_EMAIL_FINGERPRINT = "email_payload_fingerprint"
_INVITE_RECIPIENT_CLIENT_ID = "invite_recipient_client_id"
_INVITE_RECIPIENT_CLIENT_REVISION = "invite_recipient_client_revision"
FAILURE_ISSUES = {
    "invalid_recipient": "invalid_address",
    "missing_recipient": "missing_address",
    "recipient_changed": "address_changed",
    "provider_retryable": "temporary_failure",
    "provider_permanent": "permanent_failure",
    "outcome_unknown": "delivery_uncertain",
    "attempts_exhausted": "retries_exhausted",
}


def _email_recipient(raw: str | None) -> str | None:
    raw = raw.strip() if raw else None
    if not raw:
        return None
    try:
        return validate_email(raw, check_deliverability=False).normalized
    except EmailNotValidError:
        return None


def _prepare_email(event: NotificationEventDB, raw: str | None, context: dict) -> None:
    recipient = _email_recipient(raw)
    event.recipient = recipient
    event.status = "queued" if recipient else "skipped"
    event.next_attempt_at = utcnow() if recipient else None
    event.failure_code = None if recipient else ("invalid_recipient" if raw and raw.strip() else "missing_recipient")
    event.template_context = _unsubmitted_email_context(context)


def _enqueue_email(
    session, invite_token, instructor_id, kind, logical_key, context, request_id=None,
    *, invite_client_id: str | None = None,
):
    intake = session.query(InviteIntakeDB).filter_by(invite_token=invite_token).first()
    raw = intake.guardian_email if intake is not None else None
    if intake is None and invite_client_id is not None:
        invite_client = session.query(ClientDB).filter_by(
            id=invite_client_id, instructor_id=instructor_id, status="active",
        ).one_or_none()
        if invite_client is None:
            raise InviteNotFound()
        raw = invite_client.email
        context = {
            **context,
            _INVITE_RECIPIENT_CLIENT_ID: invite_client.id,
            _INVITE_RECIPIENT_CLIENT_REVISION: invite_client.revision,
        }
    event = NotificationEventDB(
        instructor_id=instructor_id, invite_token=invite_token, request_id=request_id,
        kind=kind, channel="email", logical_key=logical_key,
    )
    _prepare_email(event, raw, context)
    session.add(event)
    session.flush()
    return event


def _provider_template_context(provider: InstructorDB) -> dict:
    return {
        "title": (provider.service_name or "").strip() or "Appointment",
        "provider_name": (provider.business_name or "").strip() or provider.name,
        "timezone": provider.timezone,
    }


def enqueue_confirmation(session, lesson_request, appointments):
    appointments = sorted(appointments, key=lambda a: timezones.storage_to_aware_utc(a.start_time))
    context = _provider_template_context(lesson_request.instructor)
    context["address"] = appointments[0].location_address if appointments else lesson_request.client_address
    context["occurrences"] = [
        {
            "start_iso": timezones.storage_to_aware_utc(a.start_time).isoformat(),
            "end_iso": timezones.storage_to_aware_utc(a.end_time).isoformat(),
        }
        for a in appointments
    ]
    title = context["title"]
    description = "Confirmed appointment."
    try:
        google = calendar_links(
            lesson_request.request_token, appointments, title=title, description=description,
        ).google
        ics = calendar_ics(appointments, title=title, description=description)
    except CalendarLinksUnavailable:
        pass
    else:
        context.update(google_calendar_url=google, ics=ics)
    try:
        origin = client_invite_origin()
    except InviteLinkUnavailable:
        pass
    else:
        context["request_status_url"] = client_request_status_url(origin, lesson_request.request_token)
    _enqueue_email(
        session, lesson_request.invite_token, lesson_request.instructor_id,
        "confirmation", f"confirmation:{lesson_request.id}", context, lesson_request.id,
    )


def _alternative_publication_fingerprint(slot_ids: list[str], message: str | None) -> str:
    return hashlib.sha256(json.dumps([sorted(slot_ids), message]).encode()).hexdigest()


def _alternative_revision_matches(event: NotificationEventDB, request: LessonRequestDB) -> bool:
    sent_at = request.alternatives_sent_at
    return (
        request.status == "alternatives_sent"
        and sent_at is not None
        and _event_context(event).get("alternatives_revision") == sent_at.isoformat()
    )


def alternatives_publication_replayed(
    session: Session, request: LessonRequestDB, slot_ids: list[str], message: str | None,
) -> bool:
    event = session.query(NotificationEventDB).filter_by(
        request_id=request.id, instructor_id=request.instructor_id, invite_token=request.invite_token,
        kind="alternatives", channel="email",
    ).filter(
        NotificationEventDB.template_context["publication_fingerprint"].as_string()
        == _alternative_publication_fingerprint(slot_ids, message),
    ).order_by(NotificationEventDB.template_context["alternatives_revision"].as_string().desc()).first()
    if event is None:
        return False
    if _alternative_revision_matches(event, request):
        if current_alternative_offers(session, request, timezones.to_utc_storage(utcnow())):
            return True
    elif _legacy_candidates_refreshed(session, request, slot_ids):
        return False
    raise SchedulingConflict("Those options changed or expired. Refresh the request and find current times.")


def _legacy_candidates_refreshed(session: Session, request: LessonRequestDB, slot_ids: list[str]) -> bool:
    # A legacy availability search renews its stable slot IDs. Require all
    # selected candidates to have been refreshed after the latest publication.
    if request.alternatives_sent_at is None:
        return False
    refreshed = session.query(InviteSlotOfferDB.id).filter_by(
        instructor_id=request.instructor_id, invite_token=request.invite_token,
        offer_kind="search", lesson_request_id=None,
    ).filter(
        InviteSlotOfferDB.id.in_(slot_ids),
        InviteSlotOfferDB.updated_at > request.alternatives_sent_at,
    ).count()
    return refreshed == len(slot_ids)


def _alternative_status_link(request_token: str) -> str | None:
    try:
        return client_request_status_url(client_invite_origin(), request_token)
    except InviteLinkUnavailable:
        return None


def enqueue_alternatives(
    session: Session, request: LessonRequestDB, slot_ids: list[str], message: str | None, *, revision: datetime,
) -> None:
    """Stage the current publication's notice on the command session."""
    event = NotificationEventDB(
        instructor_id=request.instructor_id, invite_token=request.invite_token, request_id=request.id,
        kind="alternatives", channel="email", logical_key=f"alternatives:{request.id}:{revision.isoformat()}",
    )
    with session.no_autoflush:
        graph = _load_source_graph(session, event, for_update=False)
        provider = _provider_template_context(request.instructor)
    client = _request_bound_active_client(graph)
    link = _alternative_status_link(request.request_token) if client is not None else None
    _prepare_email(event, client.email if client is not None else None, {
        "provider_name": provider["provider_name"],
        "title": provider["title"],
        "request_status_url": link,
        "alternatives_revision": revision.isoformat(),
        "publication_fingerprint": _alternative_publication_fingerprint(slot_ids, message),
        "alternatives_client_id": client.id if client is not None else None,
    })
    if link is None:
        event.status = "skipped"
        event.next_attempt_at = None
        event.failure_code = "source_inactive"
    session.add(event)


def enqueue_appointment_change(
    session: Session,
    appointment: AppointmentDB,
    request: LessonRequestDB | None,
    *,
    replacement: AppointmentDB | None = None,
) -> None:
    """Persist the email in the appointment transaction for dispatch after commit."""
    kind = "rescheduled" if replacement is not None else "cancelled"
    event = NotificationEventDB(
        instructor_id=appointment.instructor_id,
        invite_token=request.invite_token if request is not None else None,
        request_id=request.id if request is not None else None,
        appointment_id=appointment.id,
        appointment_revision=appointment.revision,
        kind=kind,
        channel="email",
        logical_key=f"appointment:{appointment.id}:revision:{appointment.revision}",
    )
    # These reads use the command's identity map and leave the flush to its transaction.
    with session.no_autoflush:
        graph = _load_source_graph(session, event, for_update=False)
        instructor = session.get(InstructorDB, appointment.instructor_id)
    subject = replacement if replacement is not None else appointment
    context = _provider_template_context(instructor)
    context.update(
        address=subject.location_address,
        occurrences=[{
            "start_iso": timezones.storage_to_aware_utc(subject.start_time).isoformat(),
            "end_iso": timezones.storage_to_aware_utc(subject.end_time).isoformat(),
        }],
    )
    if replacement is not None:
        title = context["title"]
        description = "Rescheduled appointment."
        try:
            google = calendar_links(replacement.id, [replacement], title=title, description=description).google
            ics = calendar_ics([replacement], title=title, description=description)
        except CalendarLinksUnavailable:
            # Legacy values that cannot be encoded as calendar text still allow the change notice.
            pass
        else:
            context.update(google_calendar_url=google, ics=ics)
    _prepare_email(event, _linked_client_contact(graph), context)
    session.add(event)


def _email_statuses(events):
    from app.api_schemas import NotificationStatus
    return [
        NotificationStatus(kind=event.kind, channel="email", status=event.status, updated_at=event.updated_at)
        for event in sorted(events, key=lambda event: event.created_at)
        if event.channel == "email"
    ]


def public_notifications(session, request_id):
    email_events = session.query(NotificationEventDB).filter_by(
        request_id=request_id, kind="confirmation", channel="email",
    ).all()
    return _email_statuses(email_events)


def _invite_context(invite_token, provider: InstructorDB):
    try:
        origin = client_invite_origin()
    except InviteLinkUnavailable:
        raise ApiException(
            "NOTIFICATION_CONFIGURATION_ERROR", "The client invitation origin is not configured.", 503,
        ) from None
    context = _provider_template_context(provider)
    context["invite_url"] = client_invite_share_url(origin, invite_token)
    return context


@dataclass(frozen=True)
class CoachInviteNotificationResult:
    notifications: list["NotificationStatus"]
    email_delivery: "CoachEmailDeliveryResponse | None"


def enqueue_invite_for_coach(instructor_id, invite_token, idempotency_key):
    logical_key = "invite:" + hashlib.sha256(json.dumps([instructor_id, "invite", idempotency_key]).encode()).hexdigest()
    with db.SessionLocal() as session:
        provider = session.query(InstructorDB).filter_by(id=instructor_id).with_for_update().first()
        invite = session.query(InviteTokenDB).filter_by(token=invite_token, instructor_id=instructor_id).first()
        if (
            invite is None
            or (invite.is_demo and not demo_data_access_enabled_from_env())
            or invite.revoked_at is not None
        ):
            raise InviteNotFound()
        if invite.expires_at <= datetime.utcnow():
            raise InviteExpired()
        events = session.query(NotificationEventDB).filter_by(instructor_id=instructor_id, logical_key=logical_key).all()
        if events and any(e.invite_token != invite_token for e in events):
            raise IdempotencyConflict()
        if not events:
            events = [_enqueue_email(
                session, invite_token, instructor_id, "invite", logical_key, _invite_context(invite_token, provider),
                invite_client_id=invite.client_id,
            )]
        result = CoachInviteNotificationResult(
            notifications=_email_statuses(events),
            email_delivery=_project_email_event(
                session,
                next((event for event in events if event.channel == "email"), None),
            ),
        )
        session.commit()
        return result


def enqueue_invite(instructor_id, invite_token, idempotency_key):
    return enqueue_invite_for_coach(instructor_id, invite_token, idempotency_key).notifications


@dataclass(frozen=True)
class _DeliverySourceGraph:
    invite: InviteTokenDB | None
    intake: InviteIntakeDB | None
    lesson_request: LessonRequestDB | None
    appointments: list[AppointmentDB]
    client: ClientDB | None
    client_link_valid: bool


def list_coach_email_deliveries(instructor_id: str) -> list["CoachEmailDeliveryResponse"]:
    with db.SessionLocal() as session:
        events = (
            _visible_notification_events(session)
            .filter(
                NotificationEventDB.instructor_id == instructor_id,
                NotificationEventDB.channel == "email",
            )
            .order_by(NotificationEventDB.updated_at.desc(), NotificationEventDB.id.desc())
            .all()
        )
        return [_project_email_event(session, event) for event in events]


def coach_email_delivery_for_request(
    session,
    instructor_id: str,
    request_id: str,
) -> "CoachEmailDeliveryResponse | None":
    event = (
        _visible_notification_events(session)
        .filter(
            NotificationEventDB.instructor_id == instructor_id,
            NotificationEventDB.request_id == request_id,
            NotificationEventDB.kind == "confirmation",
            NotificationEventDB.channel == "email",
        )
        .order_by(NotificationEventDB.created_at.desc(), NotificationEventDB.id.desc())
        .first()
    )
    return _project_email_event(session, event)


def resend_coach_email_delivery(
    instructor_id: str,
    delivery_id: str,
) -> "CoachEmailDeliveryResponse":
    with db.SessionLocal() as session:
        event = _lock_email_event(session, instructor_id, delivery_id)
        graph = _load_source_graph(session, event, for_update=True)
        source_state = _source_state(session, event, graph)
        if source_state != "active" or not graph.client_link_valid:
            raise _delivery_conflict()

        if event.status == "queued" and not (_has_email_fingerprint(event) or _email_was_never_submitted(event)):
            raise _delivery_conflict()
        if event.status in {"queued", "processing", "accepted", "delivered"}:
            return _coach_delivery_response(event, graph, source_state)
        if not _can_retry_email(event, graph):
            raise _delivery_conflict()

        # Keep evidence of a prior submission when resetting the retry counter.
        _requeue_email(event, failure_code="manual_resend")
        session.flush()
        response = _coach_delivery_response(event, graph, source_state)
        session.commit()
        return response


def correct_coach_email_delivery_contact(
    instructor_id: str,
    delivery_id: str,
    email: str,
) -> "CoachEmailDeliveryResponse":
    normalized = _email_recipient(email)
    if normalized is None:
        raise ApiException("INVALID_EMAIL_ADDRESS", "Enter a valid email address.", 422)

    with db.SessionLocal() as session:
        event = _lock_email_event(session, instructor_id, delivery_id)
        graph = _load_source_graph(session, event, for_update=True)
        source_state = _source_state(session, event, graph)
        if (
            source_state != "active"
            or not graph.client_link_valid
            or not _delivery_contact_is_editable(event, graph)
        ):
            raise _delivery_conflict()

        if event.status == "queued" and event.recipient == normalized and _email_was_never_submitted(event):
            return _coach_delivery_response(event, graph, source_state)
        if not _can_edit_email_recipient(event):
            raise _delivery_conflict()

        event.recipient = normalized
        _requeue_email(event)
        context = _unsubmitted_email_context(_event_context(event))
        uses_saved_client = _INVITE_RECIPIENT_CLIENT_ID in context
        if graph.intake is not None and not uses_saved_client:
            graph.intake.guardian_email = normalized
            graph.intake.updated_at = datetime.utcnow()
        if graph.lesson_request is not None:
            graph.lesson_request.client_email = normalized
            graph.lesson_request.updated_at = datetime.utcnow()
        if graph.client is not None:
            if graph.client.email != normalized:
                graph.client.revision += 1
            graph.client.email = normalized
            graph.client.updated_at = datetime.utcnow()
            if uses_saved_client:
                context[_INVITE_RECIPIENT_CLIENT_REVISION] = graph.client.revision
        event.template_context = context

        session.flush()
        response = _coach_delivery_response(event, graph, source_state)
        session.commit()
        return response


def _requeue_email(event: NotificationEventDB, *, failure_code: str | None = None) -> None:
    now = utcnow()
    event.status = "queued"
    event.attempt_count = 0
    event.next_attempt_at = now
    event.lease_expires_at = None
    event.attempt_token = None
    event.failure_code = failure_code
    event.provider_message_id = None
    event.updated_at = now


def restore_verified_unsent_email(delivery_id: str) -> bool:
    """Restore a legacy first send after an operator verifies its history."""
    with db.SessionLocal.begin() as session:
        event = (
            _visible_notification_events(session)
            .filter(NotificationEventDB.id == delivery_id, NotificationEventDB.channel == "email")
            .with_for_update(of=NotificationEventDB)
            .one_or_none()
        )
        if (
            event is None or event.kind not in {"invite", "confirmation"}
            or event.status != "failed" or event.failure_code != "payload_unverified"
            or event.attempt_count or event.provider_message_id
            or _EMAIL_FINGERPRINT in _event_context(event)
        ):
            return False
        graph = _load_source_graph(session, event, for_update=True)
        if (
            _source_state(session, event, graph) != "active"
            or not graph.client_link_valid
            or not _email_recipient_is_current(event, graph)
        ):
            return False
        _requeue_email(event)
        event.template_context = _unsubmitted_email_context(_event_context(event))
        return True


def _lock_email_event(session, instructor_id: str, delivery_id: str) -> NotificationEventDB:
    event = (
        _visible_notification_events(session)
        .filter(
            NotificationEventDB.id == delivery_id,
            NotificationEventDB.instructor_id == instructor_id,
            NotificationEventDB.channel == "email",
        )
        .with_for_update(of=NotificationEventDB)
        .first()
    )
    if event is None:
        raise ApiException("EMAIL_DELIVERY_NOT_FOUND", "The email delivery could not be found.", 404)
    return event


def _load_source_graph(
    session,
    event: NotificationEventDB,
    *,
    for_update: bool,
) -> _DeliverySourceGraph:
    # Request writers lock the request before the invite, including before notification inserts.
    lesson_request = None
    if event.request_id is not None:
        lesson_request = _first(
            session.query(LessonRequestDB).filter_by(
                id=event.request_id,
                invite_token=event.invite_token,
                instructor_id=event.instructor_id,
            ),
            for_update,
        )

    invite = None
    if event.invite_token is not None:
        invite_query = session.query(InviteTokenDB).filter_by(
            token=event.invite_token, instructor_id=event.instructor_id,
        )
        # Serialize invite edits while allowing an outbox insert's foreign-key check.
        invite = (invite_query.with_for_update(key_share=True) if for_update else invite_query).first()

    intake = None
    if invite is not None:
        intake = _first(
            session.query(InviteIntakeDB).filter_by(invite_token=invite.token),
            for_update,
        )

    appointments: list[AppointmentDB] = []
    if event.appointment_id is not None or lesson_request is not None:
        appointment_query = session.query(AppointmentDB).filter_by(
            request_id=event.request_id, instructor_id=event.instructor_id,
        ).order_by(AppointmentDB.id.asc())
        if event.appointment_id is not None:
            appointment_query = appointment_query.filter(or_(
                AppointmentDB.id == event.appointment_id,
                AppointmentDB.replaces_appointment_id == event.appointment_id,
            ))
        if for_update:
            appointment_query = appointment_query.with_for_update()
        appointments = appointment_query.all()

    invite_client_id = invite.client_id if invite is not None else None
    request_client_id = lesson_request.client_id if lesson_request is not None else None
    client_link_valid = not (
        invite_client_id is not None
        and request_client_id is not None
        and invite_client_id != request_client_id
    )
    client_id = request_client_id or invite_client_id
    if event.appointment_id is not None:
        original = next((item for item in appointments if item.id == event.appointment_id), None)
        if event.request_id is None and original is not None:
            client_id = original.client_profile_id
        elif request_client_id is not None and original is not None and original.client_id != request_client_id:
            client_link_valid = False
        elif request_client_id is None and invite_client_id is not None:
            # A legacy appointment can predate the profile created through this same invite.
            client_link_valid = intake is not None and intake.completion is not None
    client = None
    if client_link_valid and client_id is not None:
        client = _first(
            session.query(ClientDB).filter_by(
                id=client_id,
                instructor_id=event.instructor_id,
            ),
            for_update,
        )
        client_link_valid = client is not None

    return _DeliverySourceGraph(
        invite=invite,
        intake=intake,
        lesson_request=lesson_request,
        appointments=appointments,
        client=client,
        client_link_valid=client_link_valid,
    )


def _linked_client_contact(graph: _DeliverySourceGraph) -> str | None:
    if not graph.client_link_valid:
        return None
    if graph.client is not None:
        return graph.client.email
    if graph.intake is not None:
        return graph.intake.guardian_email
    return graph.lesson_request.client_email if graph.lesson_request is not None else None


def _request_bound_active_client(graph: _DeliverySourceGraph) -> ClientDB | None:
    # A reusable invite's intake or linked profile can change after an older
    # unlinked request is created. Only the request's own profile can receive its link.
    request, client = graph.lesson_request, graph.client
    if (
        request is None or client is None or not graph.client_link_valid
        or client.id != request.client_id or client.status != "active"
    ):
        return None
    return client


def _first(query, for_update: bool):
    return (query.with_for_update() if for_update else query).first()


def _project_email_event(session, event) -> "CoachEmailDeliveryResponse | None":
    if event is None:
        return None
    graph = _load_source_graph(session, event, for_update=False)
    return _coach_delivery_response(event, graph, _source_state(session, event, graph))


def _coach_delivery_response(
    event: NotificationEventDB,
    graph: _DeliverySourceGraph,
    source_state: str,
) -> "CoachEmailDeliveryResponse":
    from app.api_schemas import CoachEmailDeliveryResponse

    active = source_state == "active" and graph.client_link_valid
    can_resend = active and _can_retry_email(event, graph)
    can_edit_contact = (
        active
        and _delivery_contact_is_editable(event, graph)
        and _can_edit_email_recipient(event)
    )
    client_name = "Client"
    if graph.lesson_request is not None:
        client_name = graph.lesson_request.client_name
    elif _INVITE_RECIPIENT_CLIENT_ID in _event_context(event) and graph.client is not None:
        client_name = graph.client.name
    elif graph.intake is not None:
        client_name = graph.intake.client_name
    elif event.appointment_id is not None and graph.client is not None:
        client_name = graph.client.name
    updated_at = event.updated_at
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    return CoachEmailDeliveryResponse(
        id=event.id,
        kind=event.kind,
        status=event.status,
        updated_at=updated_at,
        client_id=graph.client.id if graph.client is not None else None,
        client_name=client_name,
        request_token=(
            graph.lesson_request.request_token
            if graph.lesson_request is not None
            else None
        ),
        issue=FAILURE_ISSUES.get(event.failure_code),
        source_state=source_state,
        can_resend=can_resend,
        can_edit_contact=can_edit_contact,
    )


def _source_state(
    session: Session,
    event: NotificationEventDB,
    graph: _DeliverySourceGraph,
    *,
    now: datetime | None = None,
) -> str:
    now = now or utcnow()
    if event.kind == "invite":
        invite = graph.invite
        context = event.template_context if isinstance(event.template_context, dict) else {}
        if (
            invite is None
            or invite.revoked_at is not None
            or invite.expires_at <= timezones.to_utc_storage(now)
            or client_email_link(context.get("invite_url"), token_field="invite_token") is None
            or (
                _INVITE_RECIPIENT_CLIENT_ID in context
                and (
                    graph.client is None
                    or graph.client.id != context[_INVITE_RECIPIENT_CLIENT_ID]
                    or graph.client.status != "active"
                )
            )
        ):
            return "invite_inactive"
        return "active"
    if event.kind == "alternatives":
        active = _alternatives_source_is_active(session, event, graph, now=now)
        return "active" if active else "alternatives_inactive"
    if event.appointment_id is not None:
        return "active" if _appointment_change_source_is_active(event, graph, now=now) else "appointment_inactive"
    if any(
        timezones.storage_to_aware_utc(appointment.end_time) <= now for appointment in graph.appointments
    ):
        return "appointment_inactive"
    return "active" if _confirmation_source_is_active(event, graph) else "appointment_inactive"


def _alternatives_source_is_active(
    session: Session, event: NotificationEventDB, graph: _DeliverySourceGraph, *, now: datetime,
) -> bool:
    request = graph.lesson_request
    client = _request_bound_active_client(graph)
    context = _event_context(event)
    if (
        request is None or graph.invite is None or graph.appointments or client is None
        or not _alternative_revision_matches(event, request)
        or context.get("alternatives_client_id") != client.id
    ):
        return False
    link = _alternative_status_link(request.request_token)
    return (
        link is not None
        and context.get("request_status_url") == link
        and bool(current_alternative_offers(session, request, timezones.to_utc_storage(now)))
    )


def _appointment_change_source_is_active(
    event: NotificationEventDB,
    graph: _DeliverySourceGraph,
    *,
    now: datetime,
) -> bool:
    original = next((item for item in graph.appointments if item.id == event.appointment_id), None)
    if (
        original is None or original.event_type != "lesson" or original.is_break
        or original.revision != event.appointment_revision or original.status != event.kind
        or (event.request_id is not None and graph.lesson_request is None)
    ):
        return False
    if event.kind == "cancelled":
        return original.cancelled_at is not None and _appointment_snapshot_matches(event, original)
    if graph.lesson_request is not None and graph.lesson_request.status != "confirmed":
        return False
    replacement = next((item for item in graph.appointments if item.replaces_appointment_id == original.id), None)
    return (
        replacement is not None and replacement.status == "scheduled" and replacement.event_type == "lesson"
        and not replacement.is_break and replacement.cancelled_at is None
        and timezones.storage_to_aware_utc(replacement.end_time) > now
        and replacement.client_id == original.client_id
        and replacement.client_profile_id == original.client_profile_id
        and _appointment_snapshot_matches(event, replacement)
    )


def _appointment_snapshot_matches(event: NotificationEventDB, appointment: AppointmentDB) -> bool:
    context = event.template_context
    if not isinstance(context, dict) or context.get("address") != appointment.location_address:
        return False
    return parse_occurrences(context.get("occurrences")) == [(
        timezones.storage_to_aware_utc(appointment.start_time),
        timezones.storage_to_aware_utc(appointment.end_time),
    )]


def _delivery_contact_is_editable(event: NotificationEventDB, graph: _DeliverySourceGraph) -> bool:
    if event.kind == "alternatives":
        return False
    context = _event_context(event)
    if _INVITE_RECIPIENT_CLIENT_ID in context:
        # A queued invite cannot use contact recovery to overwrite a newer profile.
        return graph.client is not None and graph.client.revision == context.get(_INVITE_RECIPIENT_CLIENT_REVISION)
    return graph.intake is not None or (event.appointment_id is not None and graph.client is not None)


def _confirmation_source_is_active(
    event: NotificationEventDB,
    graph: _DeliverySourceGraph,
) -> bool:
    lesson_request = graph.lesson_request
    if (
        lesson_request is None or lesson_request.status != "confirmed"
        or graph.invite is None or graph.invite.revoked_at is not None
    ):
        return False
    context = event.template_context if isinstance(event.template_context, dict) else {}
    expected = parse_occurrences(context.get("occurrences"))
    address = context.get("address")
    if not isinstance(address, str) or not expected or len(expected) != len(graph.appointments):
        return False
    if any(
        appointment.status != "scheduled"
        or appointment.cancelled_at is not None
        or appointment.event_type != "lesson"
        or appointment.is_break
        or appointment.location_address != address
        for appointment in graph.appointments
    ):
        return False
    actual = sorted(
        (
            timezones.storage_to_aware_utc(appointment.start_time),
            timezones.storage_to_aware_utc(appointment.end_time),
        )
        for appointment in graph.appointments
    )
    return actual == expected


def parse_occurrences(value: object) -> list[tuple[datetime, datetime]]:
    """Return the complete occurrence snapshot as sorted UTC ranges, or an empty list."""
    if not isinstance(value, list):
        return []
    occurrences = []
    for item in value:
        if not isinstance(item, dict):
            return []
        try:
            start = timezones.storage_to_aware_utc(datetime.fromisoformat(item["start_iso"]))
            end = timezones.storage_to_aware_utc(datetime.fromisoformat(item["end_iso"]))
        except (KeyError, TypeError, ValueError, OverflowError):
            return []
        if end <= start:
            return []
        occurrences.append((start, end))
    return sorted(occurrences)


def _delivery_conflict() -> ApiException:
    return ApiException(
        "EMAIL_DELIVERY_NOT_ACTIONABLE",
        "The email delivery is no longer actionable.",
        409,
    )


def _email_recipient_is_current(event: NotificationEventDB, graph: _DeliverySourceGraph) -> bool:
    if event.kind == "alternatives":
        client = _request_bound_active_client(graph)
        raw = client.email if client is not None else None
    elif event.appointment_id is not None:
        raw = _linked_client_contact(graph)
    elif _INVITE_RECIPIENT_CLIENT_ID in _event_context(event):
        raw = graph.client.email if graph.client is not None else None
    else:
        raw = graph.intake.guardian_email if graph.intake is not None else None
    return bool(event.recipient and _email_recipient(raw) == event.recipient)


def _event_context(event: NotificationEventDB) -> dict:
    return event.template_context if isinstance(event.template_context, dict) else {}


def _unsubmitted_email_context(context: dict) -> dict:
    return {**context, _EMAIL_UNSUBMITTED: True}


def _has_email_fingerprint(event: NotificationEventDB) -> bool:
    fingerprint = _event_context(event).get(_EMAIL_FINGERPRINT)
    return isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{64}", fingerprint) is not None


def _email_was_never_submitted(event: NotificationEventDB) -> bool:
    context = _event_context(event)
    if event.attempt_count or event.provider_message_id or _EMAIL_FINGERPRINT in context:
        return False
    if context.get(_EMAIL_UNSUBMITTED) is True:
        return True
    # Old producers set the first due time before insertion. Manual requeues
    # and contact corrections wrote the exact same value to due and updated time.
    return (
        event.status == "queued"
        and event.failure_code is None
        and event.next_attempt_at is not None
        and event.next_attempt_at <= event.created_at
        and event.next_attempt_at != event.updated_at
    )


def _can_retry_email(event: NotificationEventDB, graph: _DeliverySourceGraph) -> bool:
    return (
        event.status == "failed"
        and event.failure_code in KNOWN_RESEND_FAILURES
        and _has_email_fingerprint(event)
        and _email_recipient_is_current(event, graph)
    )


def _can_edit_email_recipient(event: NotificationEventDB) -> bool:
    if event.status != "skipped" or event.attempt_count or _EMAIL_FINGERPRINT in _event_context(event):
        return False
    if event.failure_code in MISSING_RECIPIENT_FAILURES:
        return not event.recipient and not event.provider_message_id
    return event.failure_code == "recipient_changed" and _email_was_never_submitted(event)


@dataclass(frozen=True)
class NotificationMessage:
    kind: str
    channel: str
    recipient: str
    template_version: str
    context: dict


@dataclass(frozen=True)
class ProviderResult:
    outcome: Literal["accepted", "delivered", "retryable_failure", "permanent_failure", "unknown"]
    provider_message_id: str | None = None


class NotificationProvider(Protocol):
    """Adapters must enforce timeout_seconds on their transport, including retries."""
    supports_idempotent_send: bool
    timeout_seconds: float

    def send(self, message: NotificationMessage, idempotency_key: str) -> ProviderResult: ...


@dataclass(frozen=True)
class Claim:
    event_id: str
    attempt_token: str
    message: NotificationMessage


def _bind_email_payload(event: NotificationEventDB, provider: NotificationProvider, message: NotificationMessage) -> str | None:
    context = _event_context(event)
    original = context.get(_EMAIL_FINGERPRINT)
    fingerprint_for = getattr(provider, "payload_fingerprint", None)
    if fingerprint_for is not None and original is None and not _email_was_never_submitted(event):
        if event.failure_code == "manual_resend" or event.failure_code in KNOWN_RESEND_FAILURES:
            return "payload_retry_unverified"
        return "payload_unverified"
    fingerprint = fingerprint_for(message) if fingerprint_for is not None else None
    if original is not None:
        return None if fingerprint == original else "payload_changed"

    submitted_context = {key: value for key, value in context.items() if key != _EMAIL_UNSUBMITTED}
    if fingerprint is not None:
        submitted_context[_EMAIL_FINGERPRINT] = fingerprint
    if submitted_context != context:
        event.template_context = submitted_context
    return None


def claim_due(session_factory, provider, now=None, *, channel: Literal["email"] | None = None):
    if provider is None or channel not in (None, "email"):
        return None
    due_at = now or utcnow()
    with session_factory() as session:
        query = _visible_notification_events(session).filter(NotificationEventDB.channel == "email")
        event = query.filter(or_(
            and_(NotificationEventDB.status == "queued", or_(
                NotificationEventDB.next_attempt_at.is_(None), NotificationEventDB.next_attempt_at <= due_at)),
            and_(NotificationEventDB.status == "processing", NotificationEventDB.lease_expires_at <= due_at),
        )).order_by(NotificationEventDB.created_at, NotificationEventDB.id).with_for_update(
            of=NotificationEventDB,
            skip_locked=True,
        ).first()
        if event is None:
            return None
        if event.attempt_count >= 5 or (event.status == "processing" and not provider.supports_idempotent_send):
            event.failure_code = "outcome_unknown" if event.status == "processing" else "attempts_exhausted"
            event.status = "failed"
            event.lease_expires_at = None
            event.attempt_token = None
            event.updated_at = due_at
            session.commit()
            return None
        if event.status == "processing":
            event.status = "queued"
            event.failure_code = "outcome_unknown"
            event.next_attempt_at = due_at + timedelta(seconds=60 * 2 ** (event.attempt_count - 1))
            event.lease_expires_at = None
            event.attempt_token = None
            event.updated_at = due_at
            session.commit()
            return None
        graph = _load_source_graph(session, event, for_update=True)
        claimed_at = now or utcnow()
        active = _source_state(session, event, graph, now=claimed_at) == "active" and graph.client_link_valid
        if not active or not _email_recipient_is_current(event, graph):
            # Retain uncertainty about any earlier provider call.
            if event.failure_code == "outcome_unknown":
                event.status = "failed"
            else:
                unsubmitted = _email_was_never_submitted(event)
                event.status = "skipped"
                if active and unsubmitted:
                    event.failure_code = "recipient_changed"
                    event.template_context = _unsubmitted_email_context(_event_context(event))
                else:
                    event.failure_code = "source_inactive"
            event.next_attempt_at = None
            event.lease_expires_at = None
            event.attempt_token = None
            event.updated_at = claimed_at
            session.commit()
            return None
        message = NotificationMessage(
            event.kind, event.channel, event.recipient, event.template_version, event.template_context,
        )
        payload_failure = _bind_email_payload(event, provider, message)
        if payload_failure is not None:
            event.status = "failed"
            if event.failure_code != "outcome_unknown":
                event.failure_code = payload_failure
            event.next_attempt_at = None
            event.lease_expires_at = None
            event.attempt_token = None
            event.updated_at = claimed_at
            session.commit()
            return None
        event.status = "processing"
        event.attempt_count += 1
        event.attempt_token = str(uuid4())
        event.lease_expires_at = claimed_at + timedelta(seconds=120)
        event.next_attempt_at = None
        event.updated_at = claimed_at
        claim = Claim(event.id, event.attempt_token, message)
        session.commit()
        return claim


def _visible_notification_events(session):
    query = session.query(NotificationEventDB).outerjoin(
        InviteTokenDB,
        and_(
            NotificationEventDB.invite_token == InviteTokenDB.token,
            NotificationEventDB.instructor_id == InviteTokenDB.instructor_id,
        ),
    )
    if not demo_data_access_enabled_from_env():
        query = query.filter(or_(NotificationEventDB.invite_token.is_(None), InviteTokenDB.is_demo.is_(False)))
    return query


def complete_claim(session_factory, provider, claim, result, now=None):
    now = now or utcnow()
    with session_factory() as session:
        event = session.query(NotificationEventDB).filter_by(id=claim.event_id).with_for_update().one()
        if event.status != "processing" or event.attempt_token != claim.attempt_token:
            return False
        outcome = result.outcome
        if outcome in {"accepted", "delivered"}:
            event.status = outcome
            event.provider_message_id = result.provider_message_id
            event.failure_code = None
        elif outcome == "retryable_failure" or (outcome == "unknown" and provider.supports_idempotent_send):
            event.status = "queued" if event.attempt_count < 5 else "failed"
            event.failure_code = "outcome_unknown" if outcome == "unknown" else "provider_retryable"
            if event.status == "queued":
                event.next_attempt_at = now + timedelta(seconds=60 * 2 ** (event.attempt_count - 1))
        else:
            event.status = "failed"
            event.failure_code = "provider_permanent" if outcome == "permanent_failure" else "outcome_unknown"
        event.lease_expires_at = None
        event.attempt_token = None
        event.updated_at = now
        session.commit()
        return True


def process_one(
    provider=None,
    *,
    session_factory=None,
    now=None,
    channel: Literal["email"] | None = None,
):
    """Process at most one email claim."""
    if provider is None:
        return False
    if not 0 < provider.timeout_seconds <= 30:
        raise ValueError("Provider transport timeout must be at most 30 seconds.")
    factory = session_factory or db.SessionLocal
    claim = claim_due(factory, provider, now, channel=channel)
    if claim is None:
        return False
    try:
        result = provider.send(claim.message, claim.event_id)
        if not isinstance(result, ProviderResult):
            result = ProviderResult("unknown")
    except Exception:
        result = ProviderResult("unknown")
    complete_claim(factory, provider, claim, result, now)
    return True
