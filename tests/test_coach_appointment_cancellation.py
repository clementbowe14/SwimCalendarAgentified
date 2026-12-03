from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from sqlalchemy import event

from app import db, timezones
from app.auth import CSRF_HEADER_NAME
from app.models import AppointmentDB, InstructorDB, LessonRequestDB
from tests.test_coach_calendar_handoff import _create_confirmed_series
from tests.test_public_client_invite_api import _slot_search_request


INSTRUCTOR_ID = "inst_001"
EXPECTED_PROVIDER = {"X-Expected-Instructor-Id": INSTRUCTOR_ID}


def test_cancellation_preserves_history_and_releases_the_interval(authenticated_api_client):
    client = authenticated_api_client
    day = _next_thursday()
    invite_path = f"/api/public/client-invites/{db.SOFIA_INVITE_TOKEN}"
    search = {**_slot_search_request(), "requested_date": day.isoformat()}

    def available_slots():
        response = client.post(f"{invite_path}/slots", json=search)
        assert response.status_code == 200, response.text
        return response.json()["slots"]

    slot = available_slots()[0]
    submitted = client.post(f"{invite_path}/lesson-requests", json={"slot_id": slot["id"]})
    assert submitted.status_code == 200, submitted.text
    token = submitted.json()["id"]
    status_path = f"/api/public/lesson-requests/{token}"
    confirm_path = f"/api/coach/lesson-requests/{token}/confirm"
    confirmed = client.post(confirm_path, json={})
    assert confirmed.status_code == 200, confirmed.text
    appointment_id = confirmed.json()["appointment_id"]
    public_before = client.get(status_path).json()
    assert public_before["status"] == "confirmed"
    calendar_links = public_before["confirmation"]["calendar_links"]
    public_calendar = calendar_links["ics"]
    google_dates = parse_qs(urlsplit(calendar_links["google_events"][0]["url"]).query)["dates"][0]
    query = urlencode({"dates": google_dates})
    google_guard = f"{status_path}/calendar/google?{query}"
    coach_guard = f"/api/coach/appointments/{appointment_id}/calendar/google?{query}"
    agenda_path = f"/api/coach/agenda?date={day}"
    agenda_before = client.get(agenda_path, headers=EXPECTED_PROVIDER).json()
    item = next(row for row in agenda_before["items"] if row["id"] == appointment_id)
    assert item["revision"] == 1
    assert client.get(public_calendar).status_code == 200
    for path in (google_guard, coach_guard):
        redirect = client.get(path, follow_redirects=False)
        assert redirect.status_code == 303
        assert redirect.headers["location"].startswith("https://calendar.google.com/calendar/render?")
        assert redirect.headers["cache-control"] == "private, no-store"
        assert redirect.headers["referrer-policy"] == "no-referrer"
    assert slot["start_iso"] not in {row["start_iso"] for row in available_slots()}

    history_before = _appointment_state(appointment_id)
    cancelled = _cancel(client, appointment_id, revision=item["revision"])
    assert cancelled.status_code == 204, cancelled.text
    assert cancelled.content == b""
    assert cancelled.headers["cache-control"] == "private, no-store"

    history_after = _appointment_state(appointment_id)
    assert history_after["cancelled_at"] is not None
    assert history_after == {
        **history_before, "status": "cancelled", "revision": 2, "cancelled_at": history_after["cancelled_at"],
    }
    assert _cancel(client, appointment_id).status_code == 204
    assert _appointment_state(appointment_id) == history_after
    with db.SessionLocal() as session:
        stored_request = session.get(LessonRequestDB, history_after["request_id"])
        assert stored_request.status == "cancelled"
        assert stored_request.confirmed_at is not None

    current = client.get(status_path).json()
    assert current["status"] == "cancelled"
    assert current["confirmation"] is None
    assert client.get(f"/api/public/requests/{token}").json()["status"] == "cancelled"
    for path in (
        public_calendar, google_guard, coach_guard, f"{status_path}/calendar-links",
        f"/api/coach/appointments/{appointment_id}/calendar-links",
        f"/api/coach/appointments/{appointment_id}/calendar.ics",
    ):
        result = client.get(path, follow_redirects=False)
        assert result.status_code == 409
        assert result.json()["error"]["code"] == "CALENDAR_LINKS_UNAVAILABLE"
        assert "location" not in result.headers
    confirmation_replay = client.post(confirm_path, json={})
    assert confirmation_replay.status_code == 409
    assert confirmation_replay.json()["error"]["code"] == "APPOINTMENT_CANCELLED"
    agenda_after = client.get(agenda_path, headers=EXPECTED_PROVIDER).json()
    assert appointment_id not in {row["id"] for row in agenda_after["items"]}
    assert slot["start_iso"] in {row["start_iso"] for row in available_slots()}


def test_cancellation_requires_auth_and_hides_foreign_appointments(api_client, coach_auth_headers):
    with db.SessionLocal.begin() as session:
        session.add(InstructorDB(
            id="inst_cancel_other", name="Another provider", main_address="500 Other Ave", lat=30.27, lng=-97.74,
        ))
        session.flush()
        session.add(_test_appointment("app_cancel_other", instructor_id="inst_cancel_other"))
    foreign_id = "app_cancel_other"
    assert _cancel(api_client, foreign_id).status_code == 401

    no_csrf = {k: v for k, v in coach_auth_headers.items() if k != CSRF_HEADER_NAME}
    _, ids = _create_confirmed_series(count=1)
    assert _cancel(api_client, ids[0], headers=no_csrf).status_code == 403
    stale_provider = {**coach_auth_headers, "X-Expected-Instructor-Id": "inst_cancel_other"}
    stale = _cancel(api_client, ids[0], headers=stale_provider)
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "CALENDAR_CONNECTION_OWNER_CHANGED"

    denied = _cancel(api_client, foreign_id, headers=coach_auth_headers)
    missing = _cancel(api_client, "app_cancel_missing", headers=coach_auth_headers)
    assert denied.status_code == missing.status_code == 404
    assert denied.json() == missing.json()
    dates = urlencode({"dates": "20280303T160000Z/20280303T164500Z"})
    foreign_google = f"/api/coach/appointments/{foreign_id}/calendar/google?{dates}"
    assert api_client.get(foreign_google, follow_redirects=False).status_code == 401
    cross_account = api_client.get(foreign_google, headers=coach_auth_headers, follow_redirects=False)
    assert cross_account.status_code == 404
    assert "location" not in cross_account.headers
    assert _appointment_state(foreign_id)["status"] == "scheduled"


def test_google_calendar_handoff_keeps_unexpected_failures_private(authenticated_api_client, monkeypatch):
    def fail_calendar_lookup(instructor_id, appointment_id):
        assert instructor_id == INSTRUCTOR_ID
        assert appointment_id == "app_cancel_lookup"
        raise RuntimeError("Synthetic calendar lookup failure")

    monkeypatch.setattr("app.routes.coach.get_coach_calendar_links", fail_calendar_lookup)
    query = urlencode({"dates": "20280303T160000Z/20280303T164500Z"})
    response = authenticated_api_client.get(
        f"/api/coach/appointments/app_cancel_lookup/calendar/google?{query}", follow_redirects=False,
    )
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_SERVER_ERROR"
    assert "Synthetic calendar lookup failure" not in response.text
    assert "location" not in response.headers
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["referrer-policy"] == "no-referrer"


@pytest.mark.parametrize("kind", ["completed", "hold", "block", "stale"])
def test_cancellation_rejects_invalid_state_and_stale_revisions(authenticated_api_client, kind):
    appointment_id = f"app_cancel_{kind}"
    overrides = {
        "completed": {"status": "completed"},
        "hold": {"status": "hold", "event_type": "hold"},
        "block": {
            "event_type": "block", "blocker_kind": "unavailable",
            "client_id": None, "location_address": None, "lat": None, "lng": None,
        },
        "stale": {"revision": 2},
    }
    with db.SessionLocal.begin() as session:
        session.add(_test_appointment(appointment_id, **overrides[kind]))
    before = _appointment_state(appointment_id)

    invalid = _cancel(authenticated_api_client, appointment_id)
    assert invalid.status_code == 409
    expected = "APPOINTMENT_STALE" if kind == "stale" else "APPOINTMENT_NOT_CANCELLABLE"
    assert invalid.json()["error"]["code"] == expected
    assert _appointment_state(appointment_id) == before


def test_cancel_rolls_back_the_appointment_when_the_request_cannot_commit(authenticated_api_client):
    request_id, (appointment_id,) = _create_confirmed_series(count=1)
    before = _appointment_state(appointment_id)

    def reject_commit(session):
        if any(
            isinstance(row, LessonRequestDB) and row.id == request_id and row.status == "cancelled"
            for row in session.dirty
        ):
            raise RuntimeError("Simulated cancellation commit failure")

    event.listen(db.SessionLocal, "before_commit", reject_commit)
    try:
        assert _cancel(authenticated_api_client, appointment_id).status_code == 500
    finally:
        event.remove(db.SessionLocal, "before_commit", reject_commit)

    assert _appointment_state(appointment_id) == before
    with db.SessionLocal() as session:
        assert session.get(LessonRequestDB, request_id).status == "confirmed"


@pytest.mark.parametrize("lookup_misses", [0, 1, 2], ids=["api", "scheduler", "persistence"])
def test_cancels_and_rebooks_a_manually_booked_appointment(authenticated_api_client, monkeypatch, lookup_misses):
    client = authenticated_api_client
    client_details = {
        "client_name": "Manual appointment",
        "client_address": "450 North Blvd, Austin, TX",
        "duration_mins": 45,
    }
    availability = client.post("/api/coach/availability", json={
        **client_details, "requested_date": _next_thursday().isoformat(),
    })
    assert availability.status_code == 200, availability.text
    payload = {
        **client_details,
        "start_time": availability.json()["available_slots"][0]["start_iso"],
        "idempotency_key": "cancel-original-direct-booking",
    }
    booking = client.post("/api/coach/bookings", json=payload)
    assert booking.status_code == 200, booking.text
    assert booking.json()["appointment_cancelled"] is False
    appointment_id = booking.json()["appointment_id"]
    before = _appointment_state(appointment_id)
    interval = before["start_time"], before["end_time"]
    assert before["request_id"] is None

    assert db.has_active_schedule_conflict(INSTRUCTOR_ID, *interval)
    assert _cancel(client, appointment_id).status_code == 204
    assert not db.has_active_schedule_conflict(INSTRUCTOR_ID, *interval)
    get_by_key = db.get_appointment_by_idempotency_key
    remaining_misses = lookup_misses

    def replay_seen_later(instructor_id, key, **kwargs):
        nonlocal remaining_misses
        if remaining_misses and instructor_id == INSTRUCTOR_ID and key == payload["idempotency_key"]:
            remaining_misses -= 1
            return None
        return get_by_key(instructor_id, key, **kwargs)

    with monkeypatch.context() as replay_context:
        replay_context.setattr(db, "get_appointment_by_idempotency_key", replay_seen_later)
        replay = client.post("/api/coach/bookings", json=payload)
    assert remaining_misses == 0
    assert replay.status_code == 200
    assert replay.json()["appointment_id"] == appointment_id
    assert replay.json()["appointment_cancelled"] is True
    assert replay.json()["calendar_links"] is None
    mismatched_replay = client.post("/api/coach/bookings", json={**payload, "duration_mins": 30})
    assert mismatched_replay.status_code == 409
    assert mismatched_replay.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"
    assert not db.has_active_schedule_conflict(INSTRUCTOR_ID, *interval)

    rebooking = client.post("/api/coach/bookings", json={**payload, "idempotency_key": "cancel-new-direct-booking"})
    assert rebooking.status_code == 200, rebooking.text
    replacement_id = rebooking.json()["appointment_id"]
    assert replacement_id != appointment_id
    assert _appointment_state(replacement_id)["status"] == "scheduled"
    assert _appointment_state(appointment_id)["status"] == "cancelled"


def test_cancelling_one_legacy_occurrence_preserves_its_sibling(authenticated_api_client):
    client = authenticated_api_client
    request_id, appointments = _create_confirmed_series(count=2)
    with db.SessionLocal() as session:
        token = session.get(LessonRequestDB, request_id).request_token
    path = f"/api/public/lesson-requests/{token}"
    assert _cancel(client, appointments[0]).status_code == 204
    status = client.get(path).json()
    assert status["status"] == "confirmed"
    assert len(status["confirmation"]["calendar_links"]["google_events"]) == 1
    assert _appointment_state(appointments[1])["status"] == "scheduled"

    assert _cancel(client, appointments[1]).status_code == 204
    assert client.get(path).json()["status"] == "cancelled"


@pytest.mark.parametrize("count", [1, 2])
def test_concurrent_cancellations_commit_each_occurrence_once(authenticated_api_client, count):
    request_id, appointments = _create_confirmed_series(count=count)
    ready = Barrier(2)

    def cancel(appointment_id):
        ready.wait(timeout=10)
        return _cancel(authenticated_api_client, appointment_id).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(cancel, appointments if count == 2 else appointments * 2)) == [204, 204]

    for appointment in appointments:
        state = _appointment_state(appointment)
        assert state["status"] == "cancelled"
        assert state["revision"] == 2
        assert state["cancelled_at"] is not None
    with db.SessionLocal() as session:
        assert session.get(LessonRequestDB, request_id).status == "cancelled"


def _next_thursday():
    today = datetime.now(timezones.get_zone(None)).date()
    return today + timedelta(days=(3 - today.weekday()) % 7 or 7)


def _cancel(client, appointment_id, *, revision=1, headers=None):
    return client.post(
        f"/api/coach/appointments/{appointment_id}/cancel",
        json={"expected_revision": revision},
        headers={**EXPECTED_PROVIDER, **(headers or {})},
    )


def _test_appointment(appointment_id, **overrides):
    start = datetime(2028, 3, 3, 16)
    return AppointmentDB(**{
        "id": appointment_id, "instructor_id": INSTRUCTOR_ID, "client_id": "client_alice",
        "title": "Test appointment", "location_address": "Test site", "lat": 30.27, "lng": -97.74,
        "start_time": start, "end_time": start + timedelta(minutes=45),
        **overrides,
    })


def _appointment_state(appointment_id):
    with db.SessionLocal() as session:
        appointment = session.get(AppointmentDB, appointment_id)
        return {
            field: getattr(appointment, field)
            for field in ("start_time", "end_time", "calendar_uid", "client_id", "request_id", "status", "revision", "cancelled_at")
        }
