from datetime import timedelta
import json
from urllib.parse import parse_qs, urlsplit

from alembic import command
from alembic.config import Config
import httpx
import pytest
from sqlalchemy.exc import IntegrityError

from app import db, notifications, timezones
from app.client_invite_links import client_request_status_url
from app.models import AppointmentDB, ClientDB, InviteSlotOfferDB, LessonRequestDB, NotificationEventDB
from tests.db_test_utils import TEST_DATABASE_URL
from tests.test_resend_email import MESSAGE_ID, _provider


REQUEST = "req_sofia_pending_0820"
ADDRESS = "new-times@example.com"
ORIGIN = "https://schedule.example.com"
OPTIONS = ["alt_email_test_1", "alt_email_test_2"]


@pytest.fixture()
def queued_notice(migrated_postgres_db, monkeypatch):
    monkeypatch.setenv("SWIM_CLIENT_INVITE_ORIGIN", ORIGIN)
    sent_at = timezones.to_utc_storage(notifications.utcnow())
    with db.SessionLocal.begin() as session:
        request = session.query(LessonRequestDB).filter_by(request_token=REQUEST).one()
        request.status = "alternatives_sent"
        request.alternatives_sent_at = sent_at
        request.expires_at = request.invite.expires_at = sent_at + timedelta(days=2)
        client = session.get(ClientDB, request.client_id or request.invite.client_id)
        client.email = ADDRESS
        for index, option_id in enumerate(OPTIONS, start=1):
            start = sent_at + timedelta(days=1, hours=index)
            session.add(InviteSlotOfferDB(
                id=option_id, invite_token=request.invite_token, instructor_id=request.instructor_id,
                lesson_request_id=request.id, client_name=request.client_name, client_address=request.client_address,
                location_address=request.client_address, location_type=request.location_type,
                lat=request.lat, lng=request.lng, duration_mins=45,
                requested_date=start.date(), slot_start=start, slot_end=start + timedelta(minutes=45),
                travel_time_mins=23, buffer_mins=19, distance_miles=11.1, message="Private scheduling note",
                offer_kind="alternative", notified_at=sent_at, expires_at=start,
            ))
        event = NotificationEventDB(
            instructor_id=request.instructor_id, invite_token=request.invite_token, request_id=request.id,
            kind="alternatives", channel="email", logical_key="seeded-alternatives-email",
            recipient=ADDRESS, status="queued", template_context={
                "email_unsubmitted": True,
                "provider_name": "Fixture Studio",
                "title": "Training",
                "request_status_url": client_request_status_url(ORIGIN, REQUEST),
                "alternatives_revision": sent_at.isoformat(),
                "alternatives_client_id": client.id,
                "address": "Private scheduling address",
                "distance_miles": 11.1,
                "ics": "Private calendar data",
            },
        )
        session.add(event)
        session.flush()
        return event.id


@pytest.mark.parametrize(("http_status", "delivery_status"), [(202, "accepted"), (422, "failed")])
def test_alternatives_worker_sends_only_client_safe_copy_and_live_status_link(
    queued_notice, authenticated_api_client, assert_public_payload_safe, http_status, delivery_status,
):
    client = authenticated_api_client
    # One choice expired. The email should still reach the remaining choice.
    with db.SessionLocal.begin() as session:
        session.get(InviteSlotOfferDB, OPTIONS[0]).expires_at -= timedelta(days=2)
    sent = []

    def transport(request):
        sent.append(request)
        return httpx.Response(http_status, json={"id": MESSAGE_ID} if http_status == 202 else {"name": "validation_error"})

    assert notifications.process_one(_provider(transport), channel="email")
    delivered, = sent
    assert delivered.headers["Idempotency-Key"] == queued_notice
    payload = json.loads(delivered.content)
    link = client_request_status_url(ORIGIN, REQUEST)
    assert payload["to"] == [ADDRESS]
    assert payload["subject"] == "New appointment times from Fixture Studio"
    assert payload["text"] == (
        "Your provider offered new times for your appointment.\n\n"
        "Provider\nFixture Studio\n\nService\nTraining\n\nView and choose a time\n" + link
    )
    assert "attachments" not in payload
    parts = urlsplit(link)
    assert not parts.query
    request_token, = parse_qs(parts.fragment)["request_token"]
    status = client.get(f"/api/public/lesson-requests/{request_token}")
    assert status.status_code == 200, status.text
    assert status.json()["status"] == "needs_new_times"
    assert [option["id"] for option in status.json()["alternative_slots"]] == OPTIONS[1:]
    assert status.json()["notifications"] == []
    assert_public_payload_safe(status.json())

    ledger = client.get("/api/coach/email-deliveries")
    assert ledger.status_code == 200, ledger.text
    delivery, = ledger.json()
    assert (delivery["kind"], delivery["status"], delivery["source_state"]) == ("alternatives", delivery_status, "active")
    assert delivery["can_edit_contact"] is False
    assert ADDRESS not in ledger.text and link not in ledger.text


@pytest.mark.parametrize("change", ["superseded", "selected", "revoked", "blocked", "address", "unlinked", "link"])
def test_worker_suppresses_an_obsolete_alternative_email(queued_notice, change):
    with db.SessionLocal.begin() as session:
        event = session.get(NotificationEventDB, queued_notice)
        request = session.get(LessonRequestDB, event.request_id)
        if change == "superseded":
            request.alternatives_sent_at += timedelta(microseconds=1)
        elif change == "selected":
            request.status = "pending"
        elif change == "revoked":
            request.invite.revoked_at = request.alternatives_sent_at
        elif change == "blocked":
            first, last = [session.get(InviteSlotOfferDB, opt_id) for opt_id in OPTIONS]
            session.add(AppointmentDB(
                id="new-times-email-blocker", instructor_id=event.instructor_id,
                title="Unavailable", event_type="block", is_break=False, blocker_kind="unavailable",
                start_time=first.slot_start, end_time=last.slot_end, status="scheduled",
            ))
        elif change == "address":
            session.get(ClientDB, event.template_context["alternatives_client_id"]).email = "updated@example.com"
        elif change == "unlinked":
            request.client_id = None
        else:
            event.template_context = {
                **event.template_context, "request_status_url": client_request_status_url(ORIGIN, "different-request"),
            }

    def transport(_request):
        pytest.fail("An obsolete alternative email must not reach the fake transport.")

    assert not notifications.process_one(_provider(transport), channel="email")
    with db.SessionLocal() as session:
        event = session.get(NotificationEventDB, queued_notice)
        assert event.status == "skipped" and event.attempt_count == 0
        assert event.failure_code == ("recipient_changed" if change == "address" else "source_inactive")


def test_alternative_email_migration_preserves_ledger_and_requires_email(queued_notice, monkeypatch):
    with pytest.raises(IntegrityError), db.SessionLocal.begin() as session:
        session.get(NotificationEventDB, queued_notice).channel = "sms"

    monkeypatch.setenv("SWIM_DATABASE_URL", TEST_DATABASE_URL)
    with pytest.raises(RuntimeError, match="after saving alternative offer emails"):
        command.downgrade(Config("alembic.ini"), "20261203_0025")
    with db.SessionLocal() as session:
        assert session.get(NotificationEventDB, queued_notice).channel == "email"
