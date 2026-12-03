from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from threading import Event

import httpx
from icalendar import Calendar
import pytest
from sqlalchemy import event

from app import coach_rescheduling, db, notifications, timezones
from app.email_templates import render_email
from app.models import AppointmentDB, ClientDB, InstructorDB, InviteTokenDB, LessonRequestDB
from app.resend_email import ResendEmailProvider
from tests.test_appointment_event_emails import _cancel, _events
from tests.test_coach_appointment_cancellation import _appointment_state, _test_appointment
from tests.test_coach_appointment_rescheduling import _confirmed, _move, _options
from tests.test_one_time_booking_scope import INVITE, INVITE_PATH, _one_time_slot


def test_email_worker_sends_each_committed_change_once(authenticated_api_client):
    client = authenticated_api_client
    original = _direct_appointment()
    provider, sent = _fake_sender()
    selected = _options(client, original)["slots"][0]
    moved = _move(client, original, selected["id"])
    assert moved.status_code == 200, moved.text
    replacement = moved.json()["appointment_id"]
    assert notifications.process_one(provider, channel="email")
    assert _move(client, original, selected["id"]).json() == moved.json()
    assert not notifications.process_one(provider, channel="email")

    rescheduled, = _events("rescheduled")
    assert rescheduled.status == "accepted"
    event_key, reschedule_email = sent[0]
    assert event_key == rescheduled.id
    assert reschedule_email["to"] == ["client-contact@example.com"]
    assert reschedule_email["subject"] == "On-site training rescheduled"
    assert "Add to Google Calendar" in reschedule_email["text"]
    attachment, = reschedule_email["attachments"]
    decoded, = Calendar.from_ical(b64decode(attachment["content"])).walk("VEVENT")
    new_start = timezones.storage_to_aware_utc(_appointment_state(replacement)["start_time"])
    assert decoded.decoded("dtstart") == new_start

    assert _cancel(client, replacement).status_code == 204
    assert notifications.process_one(provider, channel="email")
    assert _cancel(client, replacement).status_code == 204
    assert not notifications.process_one(provider, channel="email")
    cancelled, = _events("cancelled")
    assert cancelled.status == "accepted"
    assert len(sent) == 2
    event_key, cancellation_email = sent[1]
    assert event_key == cancelled.id
    assert cancellation_email["subject"] == "On-site training cancelled"
    assert "https://" not in cancellation_email["text"]
    assert "attachments" not in cancellation_email


def test_cancellation_renderer_omits_calendar_details_even_if_present():
    message = notifications.NotificationMessage(
        "cancelled", "email", "client@example.com", "1", {
            "google_calendar_url": "https://calendar.google.com/calendar/render?action=TEMPLATE",
            "request_status_url": "https://schedule.example.com/#request_token=synthetic",
            "ics": "BEGIN:VCALENDAR",
        },
    )
    email = render_email(message)
    assert email.subject == "Appointment cancelled"
    assert "https://" not in email.text
    assert email.ics is None


@pytest.mark.parametrize("saved_client", [False, True])
def test_only_an_explicit_direct_client_selection_can_receive_email(authenticated_api_client, saved_client):
    client = authenticated_api_client
    profile_id = "client_sofia"
    email = "saved-profile@example.com"
    with db.SessionLocal.begin() as session:
        session.get(ClientDB, profile_id).email = email
    slot = _one_time_slot(client)
    payload = {
        "client_name": "Sofia",
        "client_address": "820 Lakeview Dr, Austin, TX",
        "start_time": slot["start_iso"],
        "duration_mins": 45,
        "idempotency_key": "direct-recipient-provenance",
    }
    if saved_client:
        payload["client_id"] = profile_id
    booking = client.post("/api/coach/bookings", json=payload)
    assert booking.status_code == 200, booking.text
    appointment_id = booking.json()["appointment_id"]
    with db.SessionLocal() as session:
        appointment = session.get(AppointmentDB, appointment_id)
        assert appointment.client_id == profile_id
        assert appointment.client_profile_id == (profile_id if saved_client else None)
        assert appointment.client_selection_recorded

    replay = client.post("/api/coach/bookings", json=payload)
    assert replay.status_code == 200 and replay.json()["appointment_id"] == appointment_id
    changed_selection = {**payload, "client_id": None if saved_client else profile_id}
    conflict = client.post("/api/coach/bookings", json=changed_selection)
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"
    with pytest.raises(db.IdempotencyKeyConflictError):
        db.save_appointment(
            instructor_id=appointment.instructor_id, client_id=profile_id, title=appointment.title,
            start_time=appointment.start_time, end_time=appointment.end_time,
            location_address=appointment.location_address, lat=appointment.lat, lng=appointment.lng,
            idempotency_key=payload["idempotency_key"], client_profile_id=changed_selection["client_id"],
        )

    assert _cancel(client, appointment_id).status_code == 204
    provider, sent = _fake_sender()
    assert notifications.process_one(provider, channel="email") is saved_client
    cancellation, = _events("cancelled")
    if saved_client:
        assert [(key, message["to"]) for key, message in sent] == [(cancellation.id, [email])]
    else:
        assert not sent and cancellation.recipient is None
        assert (cancellation.status, cancellation.failure_code) == ("skipped", "missing_recipient")
        [delivery] = client.get("/api/coach/email-deliveries").json()
        assert not delivery["can_edit_contact"]


def test_direct_booking_from_before_client_selection_recording_can_replay(authenticated_api_client):
    address = "820 Lakeview Dr, Austin, TX"
    appointment = _test_appointment(
        "old-direct-booking", client_id="client_sofia", location_address=address,
        idempotency_key="legacy-direct-client",
    )
    start = timezones.storage_to_aware_utc(appointment.start_time)
    duration = int((appointment.end_time - appointment.start_time).total_seconds() // 60)
    with db.SessionLocal.begin() as session:
        session.add(appointment)
    response = authenticated_api_client.post("/api/coach/bookings", json={
        "client_name": "Sofia Martinez", "client_id": "client_sofia", "client_address": address,
        "start_time": start.isoformat(), "duration_mins": duration,
        "idempotency_key": "legacy-direct-client",
    })
    assert response.status_code == 200, response.text
    assert response.json()["appointment_id"] == "old-direct-booking"


def test_ambiguous_provider_failure_preserves_the_saved_reschedule(authenticated_api_client):
    client = authenticated_api_client
    original = _direct_appointment()
    provider, sent = _fake_sender(timeout=True)
    selected = _options(client, original)["slots"][0]
    moved = _move(client, original, selected["id"])
    assert moved.status_code == 200, moved.text
    assert notifications.process_one(provider, channel="email")
    event, = _events("rescheduled")
    assert event.status == "failed"
    assert event.failure_code == "outcome_unknown"
    assert _appointment_state(original)["status"] == "rescheduled"
    assert _appointment_state(moved.json()["appointment_id"])["status"] == "scheduled"
    assert _move(client, original, selected["id"]).json() == moved.json()
    assert not notifications.process_one(provider, channel="email")
    assert len(sent) == 1


@pytest.mark.parametrize("changed", ["superseded", "contact", "ended"])
def test_email_worker_skips_a_stale_reschedule(authenticated_api_client, changed):
    client = authenticated_api_client
    original = _direct_appointment()
    provider, sent = _fake_sender()
    selected = _options(client, original)["slots"][0]
    moved = _move(client, original, selected["id"])
    assert moved.status_code == 200, moved.text
    now = None
    if changed == "superseded":
        assert _cancel(client, moved.json()["appointment_id"]).status_code == 204
    elif changed == "contact":
        with db.SessionLocal.begin() as session:
            session.get(ClientDB, "client_alice").email = "different-contact@example.com"
    else:
        now = datetime.fromisoformat(moved.json()["end_iso"])
    channel = None if changed == "contact" else "email"
    notifications.process_one(provider, channel=channel, now=now)
    assert not sent
    event, = _events("rescheduled")
    assert event.status == "skipped"
    assert event.failure_code == ("recipient_changed" if changed == "contact" else "source_inactive")


def test_reschedule_can_commit_while_worker_claims_the_linked_invite(authenticated_api_client, monkeypatch):
    client = authenticated_api_client
    original, _, _ = _confirmed(client)
    selected = _options(client, original)["slots"][0]
    provider, sent = _fake_sender()
    assert notifications.process_one(provider, channel="email")
    sent.clear()
    invite = client.post(f"/api/coach/invites/{INVITE}/notifications", headers={"Idempotency-Key": "overlapping-claim"})
    assert invite.status_code == 202, invite.text
    invite_email_id = invite.json()["email_delivery"]["id"]
    ready_to_enqueue = Event()
    invite_locked = Event()
    enqueue = notifications.enqueue_appointment_change

    def wait_for_worker(session, *args, **kwargs):
        ready_to_enqueue.set()
        assert invite_locked.wait(timeout=5)
        return enqueue(session, *args, **kwargs)

    def observe_invite_lock(_conn, _cursor, statement, _parameters, _context, _executemany):
        if "FROM invite_tokens" in statement and statement.endswith("UPDATE"):
            invite_locked.set()

    monkeypatch.setattr(coach_rescheduling, "enqueue_appointment_change", wait_for_worker)
    event.listen(db.engine, "after_cursor_execute", observe_invite_lock)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            move = pool.submit(_move, client, original, selected["id"])
            assert ready_to_enqueue.wait(timeout=5)
            send = pool.submit(notifications.process_one, provider, channel="email")
            moved = move.result(timeout=10)
            assert moved.status_code == 200, moved.text
            assert send.result(timeout=10)
    finally:
        event.remove(db.engine, "after_cursor_execute", observe_invite_lock)
    assert [key for key, _ in sent] == [invite_email_id]
    assert len(_events("rescheduled")) == 1


def test_legacy_reschedule_uses_current_intake_email(authenticated_api_client):
    client = authenticated_api_client
    original = _legacy_appointment(client)
    provider, sent = _fake_sender()
    assert notifications.process_one(provider, channel="email")
    sent.clear()
    selected = _options(client, original)["slots"][0]
    moved = _move(client, original, selected["id"])
    assert moved.status_code == 200, moved.text

    new_email = "updated-contact@example.com"
    updated = client.post(f"{INVITE_PATH}/intake", json={
        "client_name": "Sofia Martinez",
        "phone": "",
        "email": new_email,
        "location_type": "home",
        "location": {"address": "820 Lakeview Dr, Austin, TX"},
    })
    assert updated.status_code == 200, updated.text
    assert not notifications.process_one(provider, channel="email")
    assert not sent
    rescheduled, = _events("rescheduled")
    assert rescheduled.failure_code == "recipient_changed"

    corrected = client.put(f"/api/coach/email-deliveries/{rescheduled.id}/contact", json={"email": new_email})
    assert corrected.status_code == 200, corrected.text
    assert notifications.process_one(provider, channel="email")
    assert [(key, message["to"]) for key, message in sent] == [(rescheduled.id, [new_email])]


def test_legacy_cancellation_uses_the_profile_created_through_the_same_invite(authenticated_api_client):
    client = authenticated_api_client
    original = _legacy_appointment(client)
    provider, sent = _fake_sender()
    assert notifications.process_one(provider, channel="email")
    sent.clear()
    completed = client.post(f"{INVITE_PATH}/intake/complete", json={
        "name": "Sofia Martinez",
        "phone": None,
        "email": "new-profile@example.com",
        "notes": "",
        "location_mode": "service_location",
        "default_duration_mins": 45,
        "availability": [{"days": ["thursday"], "start_time": "10:00", "end_time": "12:00"}],
    })
    assert completed.status_code == 200, completed.text
    with db.SessionLocal.begin() as session:
        profile_id = session.get(InviteTokenDB, INVITE).client_id
        assert profile_id != _appointment_state(original)["client_id"]
        session.get(ClientDB, profile_id).email = "updated-profile@example.com"

    assert _cancel(client, original).status_code == 204
    assert notifications.process_one(provider, channel="email")
    cancelled, = _events("cancelled")
    assert [(key, message["to"]) for key, message in sent] == [(cancelled.id, ["updated-profile@example.com"])]


def test_ended_replacement_does_not_offer_resend(authenticated_api_client, monkeypatch):
    client = authenticated_api_client
    original = _direct_appointment()
    selected = _options(client, original)["slots"][0]
    moved = _move(client, original, selected["id"])
    assert moved.status_code == 200, moved.text
    provider, _ = _fake_sender(status_code=422)
    assert notifications.process_one(provider, channel="email")
    rescheduled, = _events("rescheduled")
    assert rescheduled.status == "failed"
    [delivery] = client.get("/api/coach/email-deliveries").json()
    assert delivery["can_resend"] is True

    ended_at = datetime.fromisoformat(moved.json()["end_iso"])
    monkeypatch.setattr(notifications, "utcnow", lambda: ended_at)
    [delivery] = client.get("/api/coach/email-deliveries").json()
    assert (delivery["source_state"], delivery["can_resend"]) == ("appointment_inactive", False)
    assert client.post(f"/api/coach/email-deliveries/{rescheduled.id}/resend").status_code == 409


def _legacy_appointment(client) -> str:
    with db.SessionLocal.begin() as session:
        session.get(InviteTokenDB, INVITE).client_id = None
    original, token, _ = _confirmed(client)
    with db.SessionLocal.begin() as session:
        request = session.query(LessonRequestDB).filter_by(request_token=token).one()
        assert request.client_id is None
        request.client_email = "ana.martinez@example.com"
    return original


def _direct_appointment() -> str:
    appointment_id = "direct_email_reschedule"
    with db.SessionLocal.begin() as session:
        session.get(ClientDB, "client_alice").email = "client-contact@example.com"
        session.get(InstructorDB, "inst_001").service_name = "On-site training"
        session.add(_test_appointment(
            appointment_id, client_profile_id="client_alice", client_selection_recorded=True,
        ))
    return appointment_id


def _fake_sender(*, timeout=False, status_code=200):
    sent = []

    def deliver(request):
        sent.append((request.headers["Idempotency-Key"], json.loads(request.content)))
        if timeout:
            raise httpx.ReadTimeout("synthetic ambiguous provider response", request=request)
        return httpx.Response(status_code, json={"id": "432a39b5-c783-4136-a673-c2dd33bdd205"})

    provider = ResendEmailProvider(
        api_key="re_synthetic", from_email="Dayweave <appointments@example.com>",
        transport=httpx.MockTransport(deliver),
    )
    return provider, sent
