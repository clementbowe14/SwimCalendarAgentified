from datetime import datetime, timedelta, timezone

import pytest

from app import db, timezones
from app.models import AppointmentDB, InviteSlotOfferDB, LessonRequestDB


INVITE = db.SOFIA_INVITE_TOKEN
INVITE_PATH = f"/api/public/client-invites/{INVITE}"
LEGACY_PATH = f"/api/public/invites/{INVITE}"


@pytest.mark.parametrize("series", [{"recurrence": "weekly"}, {"recurrence_count": 4}])
def test_booking_contracts_reject_series_with_one_error(authenticated_api_client, series):
    client = authenticated_api_client
    created = client.post(f"{INVITE_PATH}/lesson-requests", json={"slot_id": _one_time_slot(client)["id"]})
    assert created.status_code == 200, created.text
    token = created.json()["id"]
    public_request = f"/api/public/lesson-requests/{token}"
    coach_request = f"/api/coach/lesson-requests/{token}"
    for path in (
        f"{INVITE_PATH}/availability/search",
        f"{INVITE_PATH}/slots",
        f"{INVITE_PATH}/lesson-requests",
        f"{LEGACY_PATH}/availability",
        f"{LEGACY_PATH}/requests",
        f"{public_request}/select-alternative",
        "/api/coach/availability/search",
        "/api/coach/availability",
        "/api/coach/bookings",
        f"{coach_request}/confirm",
        f"{coach_request}/approve",
        f"{coach_request}/alternatives",
        f"{coach_request}/alternatives/search",
    ):
        result = client.post(path, json=series)
        assert result.status_code == 400, (path, result.text)
        assert result.json()["error"]["code"] == "UNSUPPORTED_RECURRENCE", path
    with db.SessionLocal() as session:
        request = session.query(LessonRequestDB).filter_by(request_token=token).one()
        assert request.status == "pending"
        assert session.query(InviteSlotOfferDB).filter_by(lesson_request_id=request.id).count() == 0
        assert session.query(AppointmentDB).filter_by(request_id=request.id).count() == 0


def test_confirmation_has_one_appointment_and_one_calendar_event(authenticated_api_client):
    client = authenticated_api_client
    slot = _one_time_slot(client)
    request_path = f"{INVITE_PATH}/lesson-requests"
    created = client.post(request_path, json={"slot_id": slot["id"]})
    assert created.status_code == 200, created.text
    request_token = created.json()["id"]
    confirm_path = f"/api/coach/lesson-requests/{request_token}/confirm"
    confirmed = client.post(confirm_path, json={})
    assert confirmed.status_code == 200, confirmed.text
    booking = confirmed.json()
    appointment_id = booking["appointment_id"]
    assert booking["appointment_ids"] == [appointment_id]
    replay = client.post(confirm_path, json={})
    assert replay.status_code == 200, replay.text
    assert replay.json()["appointment_ids"] == [appointment_id]

    status = client.get(f"/api/public/lesson-requests/{request_token}")
    assert status.status_code == 200, status.text
    confirmation = status.json()["confirmation"]
    assert confirmation["appointment_ids"] == [request_token]
    for links in (booking["calendar_links"], confirmation["calendar_links"]):
        assert len(links["google_events"]) == 1
        ics = client.get(links["ics"])
        assert ics.status_code == 200, ics.text
        assert ics.text.count("BEGIN:VEVENT") == 1
        assert "RRULE" not in ics.text

    with db.SessionLocal() as session:
        request = session.query(LessonRequestDB).filter_by(request_token=request_token).one()
        assert (request.recurrence, request.recurrence_count) == ("single", 1)
        assert session.query(AppointmentDB.id).filter_by(request_id=request.id).scalar() == appointment_id


def test_scoped_retry_reads_existing_series_without_accepting_a_new_one(api_client):
    slot = _one_time_slot(api_client)
    path = f"{INVITE_PATH}/lesson-requests"
    payload = {"slot_id": slot["id"], "idempotency_key": "pilot-historical-replay"}
    result = api_client.post(path, json=payload)
    assert result.status_code == 200, result.text
    token = result.json()["id"]
    with db.SessionLocal.begin() as session:
        offer = session.get(InviteSlotOfferDB, slot["id"])
        offer.recurrence, offer.recurrence_count = "weekly", 2
        request = session.query(LessonRequestDB).filter_by(request_token=token).one()
        request.recurrence, request.recurrence_count = "weekly", 2

    replay = api_client.post(path, json=payload)
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == token
    fresh = api_client.post(path, json={**payload, "idempotency_key": "pilot-fresh-series"})
    assert fresh.status_code == 400, fresh.text
    assert fresh.json()["error"]["code"] == "UNSUPPORTED_RECURRENCE"

    with db.SessionLocal() as session:
        assert session.query(LessonRequestDB).filter_by(submitted_slot_offer_id=slot["id"]).count() == 1
        request = session.query(LessonRequestDB).filter_by(request_token=token).one()
        assert (request.recurrence, request.recurrence_count, request.status) == ("weekly", 2, "pending")


def test_public_status_hides_weekly_alternatives_and_rejects_selection(authenticated_api_client):
    client = authenticated_api_client
    created = client.post(f"{INVITE_PATH}/lesson-requests", json={"slot_id": _one_time_slot(client)["id"]})
    assert created.status_code == 200, created.text
    request_token = created.json()["id"]
    alternatives = f"/api/coach/lesson-requests/{request_token}/alternatives"
    options = client.post(f"{alternatives}/search", json={})
    assert options.status_code == 200, options.text
    candidate_id = options.json()["slots"][0]["id"]
    published = client.post(alternatives, json={"slot_ids": [candidate_id]})
    assert published.status_code == 200, published.text

    public_path = f"/api/public/lesson-requests/{request_token}"
    before = client.get(public_path).json()
    [option] = before["alternative_slots"]
    with db.SessionLocal.begin() as session:
        offer = session.get(InviteSlotOfferDB, option["id"])
        offer.recurrence, offer.recurrence_count = "weekly", 2

    response = client.post(f"{public_path}/select-alternative", json={"slot_id": option["id"]})
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "UNSUPPORTED_RECURRENCE"
    after = client.get(public_path).json()
    assert after["status"] == "awaiting_alternatives"
    assert after["alternative_slots"] == []
    assert after["slot"] == before["slot"]
    with db.SessionLocal() as session:
        offer = session.get(InviteSlotOfferDB, option["id"])
        assert (offer.recurrence, offer.recurrence_count) == ("weekly", 2)


def _one_time_slot(client):
    today = timezones.aware_to_local(datetime.now(timezone.utc), "America/Chicago").date()
    day = today + timedelta(days=(3 - today.weekday()) % 7 or 7)
    result = client.post(f"{INVITE_PATH}/availability/search", json={
        "client_name": "Sofia Martinez",
        "client_address": "820 Lakeview Dr, Austin, TX",
        "start_date": day.isoformat(),
        "end_date": day.isoformat(),
        "duration_mins": 45,
        "limit": 1,
        "recurrence": "single",
        "recurrence_count": 1,
    })
    assert result.status_code == 200, result.text
    return result.json()["slots"][0]
