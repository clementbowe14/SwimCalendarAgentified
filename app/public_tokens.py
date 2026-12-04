from dataclasses import dataclass
from datetime import date, datetime, timedelta
from hashlib import sha256
import secrets
from typing import Optional
from uuid import uuid4

from app import db, timezones
from app.api_errors import (
    ApiException, CalendarAvailabilityUnavailable, IdempotencyConflict, InviteExpired, InviteNotFound,
    LessonRequestExpired, LessonRequestNotFound, SlotOfferNotFound, UnsupportedRecurrence,
)
from app.config import demo_data_access_enabled_from_env
from app.models import AppointmentDB, ClientDB, InstructorDB, InviteSlotOfferDB, InviteTokenDB, LessonRequestDB, ProviderAccountDB
from app.provider_settings import ProviderLocation, ProviderNotFound, load_provider_configuration
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class InviteContext:
    token: str
    instructor_id: str
    instructor_name: str
    business_name: str
    location_label: str
    service_name: Optional[str]
    service_location: Optional[ProviderLocation]
    preferred_duration_mins: int
    allowed_durations_mins: tuple[int, ...]
    expires_at: datetime


@dataclass(frozen=True)
class LessonRequestRecord:
    id: str
    request_token: str
    invite_token: str
    instructor_id: str
    client_name: str
    client_address: str
    requested_date: date
    selected_slot_start: datetime
    selected_slot_end: datetime
    duration_mins: int
    travel_time_mins: int
    buffer_mins: int
    distance_miles: float
    location_type: str
    status: str
    recurrence: str
    recurrence_count: int
    original_slot_offer_id: Optional[str]
    expires_at: datetime
    created_at: datetime


DEMO_INVITE_TOKEN = "demo-invite-token"
# Only range offers are guaranteed to have been created with server-resolved coordinates.
RANGE_SLOT_OFFER_PREFIX = "slot_range_"
SLOT_OFFER_TTL_MINUTES = 30


def is_range_slot_offer(slot_id: str | None) -> bool:
    return slot_id is not None and slot_id.startswith(RANGE_SLOT_OFFER_PREFIX)


def legacy_slot_search_revision(invite_token: str, searched_at: datetime) -> str:
    return sha256(f"{invite_token}:{searched_at.isoformat()}".encode()).hexdigest()[:32]


def resolve_invite(token: str) -> InviteContext:
    with db.SessionLocal() as session:
        return invite_context(session, require_active_invite(session, token))


def invite_context(session: Session, invite: InviteTokenDB) -> InviteContext:
    try:
        provider = load_provider_configuration(invite.instructor_id, session=session)
    except ProviderNotFound:
        raise InviteNotFound() from None
    instructor_name = provider.display_name or "Provider"
    allowed_durations = _parse_durations(invite.allowed_durations_mins)
    preferred_duration = provider.default_duration_mins or allowed_durations[0]
    if preferred_duration not in allowed_durations:
        allowed_durations = (*allowed_durations, preferred_duration)
    return InviteContext(
        token=invite.token,
        instructor_id=invite.instructor_id,
        instructor_name=instructor_name,
        business_name=provider.business_name or instructor_name,
        location_label="Client pool",
        service_name=provider.service_name,
        service_location=provider.service_location,
        preferred_duration_mins=preferred_duration,
        allowed_durations_mins=allowed_durations,
        expires_at=invite.expires_at,
    )


def require_active_invite(
    session,
    token: str,
    *,
    instructor_id: str | None = None,
    lock: bool = False,
) -> InviteTokenDB:
    query = session.query(InviteTokenDB).filter_by(token=token)
    if instructor_id is not None:
        query = query.filter_by(instructor_id=instructor_id)
    # Revocation updates non-key fields. Keep foreign-key checks on the invite unblocked.
    invite = (query.populate_existing().with_for_update(key_share=True) if lock else query).first()
    if invite is None or invite.revoked_at is not None or not demo_invite_is_enabled(invite):
        raise InviteNotFound()
    if invite.expires_at <= datetime.utcnow():
        raise InviteExpired()
    return invite


def require_active_search_offer(session, invite_token: str, instructor_id: str, slot_id: str) -> InviteSlotOfferDB:
    offer = (
        session.query(InviteSlotOfferDB)
        .filter_by(id=slot_id, invite_token=invite_token, instructor_id=instructor_id,
                   offer_kind="search", lesson_request_id=None)
        .first()
    )
    if offer is None or offer.expires_at <= datetime.utcnow():
        raise SlotOfferNotFound()
    if offer.recurrence != "single":
        raise UnsupportedRecurrence()
    return offer


def require_unprovisioned_invite_instructor(session, instructor_id: str) -> None:
    # Provider-account inserts take a foreign-key lock on the instructor row.
    try:
        instructor = (
            session.query(InstructorDB.id).filter_by(id=instructor_id)
            .with_for_update(nowait=True).first()
        )
        account = session.query(ProviderAccountDB.id).filter_by(instructor_id=instructor_id).first()
    except OperationalError as exc:
        if getattr(exc.orig, "sqlstate", None) != "55P03":
            raise
    else:
        if instructor is not None and account is None:
            return
    raise CalendarAvailabilityUnavailable() from None


def create_lesson_request(
    invite_token: str,
    instructor_id: str,
    client_name: str,
    client_address: str,
    requested_date: date,
    selected_slot_start: datetime,
    selected_slot_end: datetime,
    duration_mins: int,
    travel_time_mins: int,
    buffer_mins: int,
    distance_miles: float,
    location_type: str,
    lat: float,
    lng: float,
    idempotency_key: Optional[str] = None,
    original_slot_offer_id: Optional[str] = None,
    expires_at: Optional[datetime] = None,
) -> LessonRequestRecord:
    selected_slot_start = timezones.to_utc_storage(selected_slot_start)
    selected_slot_end = timezones.to_utc_storage(selected_slot_end)
    session = db.SessionLocal()
    request = None
    try:
        invite = require_active_invite(session, invite_token, instructor_id=instructor_id, lock=True)
        offer = None
        if original_slot_offer_id is not None:
            if idempotency_key:
                replay = find_client_slot_request_replay(session, invite, idempotency_key, original_slot_offer_id)
                if replay is not None:
                    return replay
            offer = require_active_search_offer(session, invite_token, instructor_id, original_slot_offer_id)
        capped_expires_at = _request_expires_at(invite, expires_at)
        client_id = None
        if invite.client_id is not None:
            try:
                client_id = session.query(ClientDB.id).filter_by(
                    id=invite.client_id, instructor_id=instructor_id, status="active",
                ).with_for_update(read=True, nowait=True, of=ClientDB).scalar()
            except OperationalError:
                raise ApiException("REQUEST_UNAVAILABLE", "We couldn’t save your request. Try again.", 503) from None
            if client_id is None:
                raise InviteNotFound()
        request = LessonRequestDB(
            id=f"lr_{uuid4().hex[:12]}",
            request_token=f"req_{secrets.token_urlsafe(32)}",
            invite_token=invite_token,
            instructor_id=instructor_id,
            client_id=client_id,
            client_name=client_name,
            client_address=client_address,
            requested_date=requested_date,
            slot_start=selected_slot_start,
            slot_end=selected_slot_end,
            duration_mins=duration_mins,
            travel_time_mins=travel_time_mins,
            buffer_mins=buffer_mins,
            distance_miles=distance_miles,
            location_type=location_type,
            lat=lat,
            lng=lng,
            status="pending",
            idempotency_key=idempotency_key,
            recurrence="single",
            recurrence_count=1,
            submitted_slot_offer_id=original_slot_offer_id,
            original_slot_offer_id=original_slot_offer_id,
            client_availability_windows=offer.client_availability_windows if offer is not None else None,
            expires_at=capped_expires_at,
        )
        if idempotency_key:
            existing = session.query(LessonRequestDB).filter_by(idempotency_key=idempotency_key).first()
            if existing is not None:
                return _replay_lesson_request(existing, request)

        session.add(request)
        session.flush()
        now = datetime.utcnow()
        if invite.expires_at <= now:
            raise InviteExpired()
        if offer is not None and offer.expires_at <= now:
            raise SlotOfferNotFound()
        session.commit()
        return _lesson_request_record(request)
    except IntegrityError as exc:
        session.rollback()
        if idempotency_key and request is not None:
            existing = session.query(LessonRequestDB).filter_by(idempotency_key=idempotency_key).first()
            if existing is not None:
                require_active_invite(session, invite_token, instructor_id=instructor_id)
                return _replay_lesson_request(existing, request)
        raise exc
    finally:
        session.close()


def _replay_lesson_request(existing: LessonRequestDB, requested: LessonRequestDB) -> LessonRequestRecord:
    if requested.submitted_slot_offer_id is not None:
        matches = (
            existing.invite_token == requested.invite_token
            and existing.instructor_id == requested.instructor_id
            and existing.submitted_slot_offer_id == requested.submitted_slot_offer_id
        )
    else:
        fields = (
            "invite_token", "instructor_id", "original_slot_offer_id", "client_name", "client_address",
            "slot_start", "slot_end", "duration_mins", "travel_time_mins", "buffer_mins",
            "distance_miles", "location_type", "recurrence", "recurrence_count",
        )
        matches = all(getattr(existing, field) == getattr(requested, field) for field in fields)
    if not matches:
        raise db.IdempotencyKeyConflictError("Idempotency key was already used for a different request.")
    return _lesson_request_record(existing)


def require_public_lesson_request(session, request_token: str, *, lock: bool = False) -> LessonRequestDB:
    query = session.query(LessonRequestDB).filter_by(request_token=request_token)
    request = (query.with_for_update() if lock else query).first()
    if (
        request is None
        or request.invite is None
        or not demo_invite_is_enabled(request.invite)
        or request.invite.revoked_at is not None
    ):
        raise LessonRequestNotFound()
    return request


def require_active_lesson_request_invite(session, request: LessonRequestDB, *, lock: bool = False) -> InviteTokenDB:
    try:
        return require_active_invite(session, request.invite_token, instructor_id=request.instructor_id, lock=lock)
    except InviteNotFound:
        raise LessonRequestNotFound() from None
    except InviteExpired:
        raise LessonRequestExpired() from None


def current_alternative_offers(
    session: Session, request: LessonRequestDB, now: datetime,
) -> list[InviteSlotOfferDB]:
    if (
        request.status != "alternatives_sent"
        or request.recurrence != "single"
        or request.alternatives_sent_at is None
        or request.expires_at <= now
        or request.invite.expires_at <= now
        or request.invite.revoked_at is not None
    ):
        return []
    overlapping_appointment = session.query(AppointmentDB.id).filter(
        AppointmentDB.instructor_id == request.instructor_id,
        AppointmentDB.status.in_(db.ACTIVE_APPOINTMENT_STATUSES),
        AppointmentDB.cancelled_at.is_(None),
        AppointmentDB.start_time < InviteSlotOfferDB.slot_end,
        AppointmentDB.end_time > InviteSlotOfferDB.slot_start,
    ).exists()
    return (
        session.query(InviteSlotOfferDB)
        .filter_by(
            lesson_request_id=request.id,
            invite_token=request.invite_token,
            instructor_id=request.instructor_id,
            offer_kind="alternative",
            recurrence="single",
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


def retire_alternative_offers(session, request: LessonRequestDB, now: datetime) -> None:
    _retire_request_offers(session, request, now, offer_kinds=("alternative", "search"))


def retire_request_search_offers(session, request: LessonRequestDB, now: datetime) -> None:
    _retire_request_offers(session, request, now, offer_kinds=("search",))


def _retire_request_offers(
    session, request: LessonRequestDB, now: datetime, *, offer_kinds: tuple[str, ...],
) -> None:
    session.query(InviteSlotOfferDB).filter_by(
        lesson_request_id=request.id,
        invite_token=request.invite_token,
        instructor_id=request.instructor_id,
    ).filter(InviteSlotOfferDB.offer_kind.in_(offer_kinds), InviteSlotOfferDB.expires_at > now).update(
        {InviteSlotOfferDB.expires_at: now}, synchronize_session=False,
    )


def find_client_slot_request_replay(
    session: Session, invite: InviteTokenDB, idempotency_key: str, slot_id: str,
) -> LessonRequestRecord | None:
    request = session.query(LessonRequestDB).filter_by(
        idempotency_key=idempotency_key, invite_token=invite.token, instructor_id=invite.instructor_id,
    ).first()
    if request is None:
        return None
    if request.submitted_slot_offer_id != slot_id:
        raise IdempotencyConflict()
    return _lesson_request_record(request)


def resolve_lesson_request_by_idempotency_key(idempotency_key: Optional[str]) -> Optional[LessonRequestRecord]:
    if not idempotency_key:
        return None
    session = db.SessionLocal()
    try:
        request = session.query(LessonRequestDB).filter_by(idempotency_key=idempotency_key).first()
        return _lesson_request_record(request) if request else None
    finally:
        session.close()


def clear_lesson_requests() -> None:
    session = db.SessionLocal()
    try:
        session.query(LessonRequestDB).delete()
        session.commit()
    except OperationalError:
        session.rollback()
    finally:
        session.close()


def demo_invite_is_enabled(invite: InviteTokenDB) -> bool:
    return not invite.is_demo or demo_data_access_enabled_from_env()


def _lesson_request_record(request: LessonRequestDB) -> LessonRequestRecord:
    return LessonRequestRecord(
        id=request.id,
        request_token=request.request_token,
        invite_token=request.invite_token,
        instructor_id=request.instructor_id,
        client_name=request.client_name,
        client_address=request.client_address,
        requested_date=request.requested_date,
        selected_slot_start=request.slot_start,
        selected_slot_end=request.slot_end,
        duration_mins=request.duration_mins,
        travel_time_mins=request.travel_time_mins,
        buffer_mins=request.buffer_mins,
        distance_miles=request.distance_miles,
        location_type=request.location_type,
        status=request.status,
        recurrence=request.recurrence,
        recurrence_count=request.recurrence_count,
        original_slot_offer_id=request.original_slot_offer_id,
        expires_at=request.expires_at,
        created_at=request.created_at,
    )


def _parse_durations(raw: str) -> tuple[int, ...]:
    durations = tuple(int(value.strip()) for value in raw.split(",") if value.strip())
    return durations or (60,)


def _request_expires_at(invite: Optional[InviteTokenDB], requested: Optional[datetime]) -> datetime:
    expires_at = requested or (datetime.utcnow() + timedelta(hours=24))
    if invite is not None and invite.expires_at < expires_at:
        return invite.expires_at
    return expires_at
