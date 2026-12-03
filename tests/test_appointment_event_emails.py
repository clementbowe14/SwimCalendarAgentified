from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from urllib.parse import parse_qs, urlsplit

from alembic import command
from alembic.config import Config
from icalendar import Calendar
import pytest
from sqlalchemy import text

from app import coach_appointments, coach_rescheduling, db, notifications, timezones
from app.models import AppointmentDB, ClientDB, InstructorDB, NotificationEventDB
from tests.db_test_utils import TEST_DATABASE_URL
from tests.test_coach_appointment_cancellation import _appointment_state, _test_appointment
from tests.test_coach_appointment_rescheduling import _confirmed, _move, _options


def test_reschedule_email_uses_the_replacement_and_cancellation_has_no_calendar_actions(authenticated_api_client):
    client = authenticated_api_client
    original_id, _, _ = _confirmed(client)
    with db.SessionLocal.begin() as session:
        session.get(InstructorDB, "inst_001").service_name = "On-site training"
    selected = _options(client, original_id)["slots"][0]
    moved = _move(client, original_id, selected["id"])
    assert moved.status_code == 200, moved.text
    assert _move(client, original_id, selected["id"]).json() == moved.json()
    replacement_id = moved.json()["appointment_id"]
    replacement = _appointment_state(replacement_id)
    rescheduled, = _events("rescheduled")
    assert (rescheduled.appointment_id, rescheduled.appointment_revision, rescheduled.channel) == (original_id, 2, "email")
    assert rescheduled.recipient == "ana.martinez@example.com"
    context = rescheduled.template_context
    assert context["title"] == "On-site training"
    assert context["timezone"] == "America/Chicago"
    assert "request_status_url" not in context
    expected = [timezones.storage_to_aware_utc(replacement[field]) for field in ("start_time", "end_time")]
    assert context["occurrences"] == [{
        "start_iso": expected[0].isoformat(), "end_iso": expected[1].isoformat(),
    }]
    dates = parse_qs(urlsplit(context["google_calendar_url"]).query)["dates"]
    assert dates == ["/".join(timezones.calendar_utc_timestamp(value) for value in expected)]
    calendar_event, = Calendar.from_ical(context["ics"]).walk("VEVENT")
    assert [calendar_event.decoded("dtstart"), calendar_event.decoded("dtend")] == expected
    assert str(calendar_event["uid"]) == replacement["calendar_uid"]

    for _ in range(2):
        cancelled = _cancel(client, replacement_id)
        assert cancelled.status_code == 204, cancelled.text
    cancellation, = _events("cancelled")
    assert (cancellation.appointment_id, cancellation.appointment_revision, cancellation.channel) == (
        replacement_id, 2, "email",
    )
    assert cancellation.template_context["occurrences"] == context["occurrences"]
    assert cancellation.template_context.keys().isdisjoint({"google_calendar_url", "ics", "request_status_url"})

    response = client.get("/api/coach/email-deliveries")
    assert response.status_code == 200, response.text
    deliveries = {row["kind"]: row for row in response.json()}
    assert deliveries["rescheduled"]["source_state"] == "appointment_inactive"
    assert deliveries["cancelled"]["source_state"] == "active"
    assert cancellation.recipient not in response.text
    assert "calendar.google.com" not in response.text


@pytest.mark.parametrize("kind", ["rescheduled", "cancelled"])
def test_outbox_is_invisible_until_commit_and_rolls_back_with_the_appointment(authenticated_api_client, monkeypatch, kind):
    client = authenticated_api_client
    original_id, _, _ = _confirmed(client)
    before = _appointment_state(original_id)
    implementation = coach_rescheduling if kind == "rescheduled" else coach_appointments
    selected = _options(client, original_id)["slots"][0] if kind == "rescheduled" else None
    enqueue = notifications.enqueue_appointment_change
    observed = []

    def fail_after_flush(session, *args, **kwargs):
        enqueue(session, *args, **kwargs)
        session.flush()
        observed.append(len(_events(kind)))
        raise RuntimeError("synthetic failure before commit")

    monkeypatch.setattr(implementation, "enqueue_appointment_change", fail_after_flush)
    response = _move(client, original_id, selected["id"]) if selected else _cancel(client, original_id)
    assert response.status_code == 500, response.text
    assert observed == [0]
    assert not _events(kind)
    assert _appointment_state(original_id) == before
    with db.SessionLocal() as session:
        assert session.query(AppointmentDB).filter_by(replaces_appointment_id=original_id).count() == 0


def test_conflict_enqueues_nothing_and_concurrent_replays_enqueue_once(authenticated_api_client):
    client = authenticated_api_client
    original_id, _, _ = _confirmed(client)
    assert _cancel(client, original_id, revision=2).status_code == 409
    assert not _events("cancelled")

    barrier = Barrier(2)

    def cancel():
        barrier.wait(timeout=5)
        return _cancel(client, original_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = [pool.submit(cancel) for _ in range(2)]
        assert first.result(timeout=8).status_code == second.result(timeout=8).status_code == 204
    event, = _events("cancelled")
    assert event.appointment_revision == 2


def test_direct_cancellation_can_correct_a_missing_client_email(authenticated_api_client):
    client = authenticated_api_client
    with db.SessionLocal.begin() as session:
        session.add(_test_appointment(
            "direct_email_cancel", client_profile_id="client_alice", client_selection_recorded=True,
        ))
        session.get(InstructorDB, "inst_001").service_name = None
    cancelled = _cancel(client, "direct_email_cancel")
    assert cancelled.status_code == 204, cancelled.text
    row, = _events("cancelled")
    assert row.invite_token is row.request_id is None
    assert row.status == "skipped"
    assert row.failure_code == "missing_recipient"
    assert row.template_context["title"] == "Appointment"
    assert row.template_context.keys().isdisjoint({"google_calendar_url", "ics", "request_status_url"})

    path = f"/api/coach/email-deliveries/{row.id}/contact"
    payload = {"email": "client-contact@example.com"}
    corrected = client.put(path, json=payload)
    assert corrected.status_code == 200, corrected.text
    assert corrected.json()["kind"] == "cancelled"
    assert corrected.json()["status"] == "queued"
    assert client.put(path, json=payload).json() == corrected.json()
    with db.SessionLocal() as session:
        assert session.get(ClientDB, "client_alice").email == payload["email"]
    replay, = _events("cancelled")
    assert replay.id == row.id
    assert replay.recipient == payload["email"]


def test_downgrade_keeps_earlier_email_and_refuses_to_drop_appointment_email(authenticated_api_client, monkeypatch):
    client = authenticated_api_client
    original_id, _, _ = _confirmed(client)
    confirmation_ids = {event.id for event in _events("confirmation")}
    assert confirmation_ids
    monkeypatch.setenv("SWIM_DATABASE_URL", TEST_DATABASE_URL)
    config = Config("alembic.ini")
    command.downgrade(config, "20261203_0024")
    with db.engine.connect() as connection:
        assert set(connection.execute(text("SELECT id FROM notification_events")).scalars()) == confirmation_ids
    command.upgrade(config, "20261203_0025")

    assert _cancel(client, original_id).status_code == 204
    cancelled, = _events("cancelled")
    assert cancelled.status == "queued"
    with pytest.raises(RuntimeError, match="Cannot downgrade after saving appointment change emails"):
        command.downgrade(config, "20261203_0024")
    after, = _events("cancelled")
    assert (after.id, after.status) == (cancelled.id, "queued")
    assert {event.id for event in _events("confirmation")} == confirmation_ids
    assert _appointment_state(original_id)["status"] == "cancelled"


def _cancel(client, appointment_id, *, revision=1):
    return client.post(f"/api/coach/appointments/{appointment_id}/cancel", json={"expected_revision": revision})


def _events(kind):
    with db.SessionLocal() as session:
        rows = session.query(NotificationEventDB).filter_by(kind=kind).all()
        for row in rows:
            session.expunge(row)
        return rows
