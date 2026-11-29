"""Provider-owned creation, history, and revocation of client invite links."""

from datetime import datetime, timedelta, timezone
from secrets import token_urlsafe

from sqlalchemy import and_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app import db
from app.api_errors import ApiException, InviteLinkUnavailable, InviteNotFound, ResourceNotFound
from app.api_schemas import CoachInviteListResponse, CoachInviteResponse
from app.client_invite_links import client_invite_origin, client_invite_share_url
from app.config import demo_data_access_enabled_from_env
from app.models import ClientDB, InviteTokenDB, ProviderAccountDB
from app.provider_settings import ProviderNotFound, load_provider_configuration


INVITE_LIFETIME = timedelta(days=7)
INVITE_TOKEN_BYTES = 32


def create_coach_invite(instructor_id: str, client_id: str | None) -> CoachInviteResponse:
    origin = client_invite_origin()
    with db.SessionLocal.begin() as session:
        try:
            provider = load_provider_configuration(instructor_id, session=session)
        except ProviderNotFound:
            raise ResourceNotFound("The provider could not be found.") from None
        client = None
        if client_id is not None:
            client = (
                session.query(ClientDB.id, ClientDB.name)
                .filter_by(id=client_id, instructor_id=instructor_id, status="active")
                .with_for_update(read=True, of=ClientDB)
                .one_or_none()
            )
            if client is None:
                raise ResourceNotFound("The client could not be found.")
        is_demo = session.query(ProviderAccountDB.is_demo).filter_by(instructor_id=instructor_id).scalar()
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        statement = insert(InviteTokenDB).on_conflict_do_nothing(
            index_elements=[InviteTokenDB.token],
        ).returning(InviteTokenDB)
        for _ in range(3):
            invite = session.execute(statement.values(
                token=token_urlsafe(INVITE_TOKEN_BYTES),
                instructor_id=instructor_id,
                client_id=client_id,
                business_name=provider.presentation_business_name,
                location_label="Appointment location",
                preferred_duration_mins=provider.default_duration_mins or 45,
                is_demo=bool(is_demo),
                created_at=now,
                expires_at=now + INVITE_LIFETIME,
            )).scalar_one_or_none()
            if invite is not None:
                return _invite_response(invite, client_id, client.name if client is not None else None, now, origin)
    raise ApiException("INVITE_CREATE_UNAVAILABLE", "The invitation could not be created. Try again.", 503)


def list_coach_invites(instructor_id: str) -> CoachInviteListResponse:
    try:
        origin = client_invite_origin()
    except InviteLinkUnavailable:
        origin = None
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with db.SessionLocal() as session:
        rows = _owned_invites(session, instructor_id).order_by(
            InviteTokenDB.created_at.desc(), InviteTokenDB.token,
        ).all()
        return CoachInviteListResponse(invites=[
            _invite_response(invite, client_id, name, now, origin) for invite, client_id, name in rows
        ])


def revoke_coach_invite(instructor_id: str, invite_token: str) -> CoachInviteResponse:
    with db.SessionLocal.begin() as session:
        row = (
            _owned_invites(session, instructor_id)
            .filter(InviteTokenDB.token == invite_token)
            .with_for_update(of=InviteTokenDB, key_share=True)
            .one_or_none()
        )
        if row is None:
            raise InviteNotFound()
        invite, client_id, name = row
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        if invite.revoked_at is None:
            invite.revoked_at = now
        return _invite_response(invite, client_id, name, now, None)


def _owned_invites(session: Session, instructor_id: str):
    query = session.query(InviteTokenDB, ClientDB.id, ClientDB.name).outerjoin(
        ClientDB,
        and_(ClientDB.id == InviteTokenDB.client_id, ClientDB.instructor_id == InviteTokenDB.instructor_id),
    ).filter(InviteTokenDB.instructor_id == instructor_id)
    if not demo_data_access_enabled_from_env():
        query = query.filter(InviteTokenDB.is_demo.is_(False))
    return query


def _invite_response(
    invite: InviteTokenDB,
    client_id: str | None,
    client_name: str | None,
    now: datetime,
    origin: str | None,
) -> CoachInviteResponse:
    if invite.revoked_at is not None:
        status = "revoked"
    elif invite.expires_at <= now:
        status = "expired"
    else:
        status = "active"
    return CoachInviteResponse(
        id=invite.token,
        client_id=client_id,
        client_name=client_name,
        share_url=client_invite_share_url(origin, invite.token) if status == "active" and origin else None,
        status=status,
        created_at=invite.created_at.replace(tzinfo=timezone.utc),
        expires_at=invite.expires_at.replace(tzinfo=timezone.utc),
        revoked_at=invite.revoked_at.replace(tzinfo=timezone.utc) if invite.revoked_at is not None else None,
    )
