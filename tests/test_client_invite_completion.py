from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta, timezone
from threading import Barrier
from time import monotonic
from unittest.mock import Mock

import pytest
from sqlalchemy import event

from app import db, tools
from app.coach_invites import revoke_coach_invite
from app.models import (
    AppointmentDB, ClientAvailabilityWindowDB, ClientDB, InstructorDB,
    InviteIntakeDB, InviteTokenDB, LessonRequestDB,
)
from app.routing import GeocodeFailed
from app.routing_providers import routing_request_deadline


CLIENTS = "/api/coach/clients"
INVITES = "/api/coach/invites"
PUBLIC = "/api/public/client-invites"
HOME_ADDRESS = "450 North Blvd, Austin, TX"
WINDOWS = [
    {"days": ["thursday", "tuesday"], "start_time": "16:00", "end_time": "18:00"},
    {"days": ["saturday"], "start_time": "10:00", "end_time": "12:00"},
]
BASE = {
    "name": "Robin Client",
    "phone": "+15125550121",
    "email": "",
    "notes": "Use the side entrance.",
    "location_mode": "client_location",
    "client_location": {"address": HOME_ADDRESS},
    "default_duration_mins": 60,
    "availability": WINDOWS,
}


def _new_link(api, headers, client_id=None):
    response = api.post(INVITES, headers=headers, json={"client_id": client_id})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _client_list(api, headers):
    response = api.get(CLIENTS, headers=headers)
    assert response.status_code == 200, response.text
    return {client["id"]: client for client in response.json()["clients"]}


def _complete(api, token, payload=BASE):
    return api.post(f"{PUBLIC}/{token}/intake/complete", json=payload)


def _provider_location(payload=BASE):
    return {**payload, "location_mode": "service_location", "client_location": None}


def test_new_intake_persists_profile_before_a_request_and_links_future_requests(
    api_client, coach_auth_headers, assert_public_payload_safe, monkeypatch,
):
    api, headers = api_client, coach_auth_headers
    initial = _client_list(api, headers)
    token = _new_link(api, headers)
    draft = api.post(f"{PUBLIC}/{token}/intake", json={
        "client_name": "Robin Client",
        "phone": BASE["phone"],
        "email": "",
        "location_type": "home",
        "location": {"address": HOME_ADDRESS},
    })
    assert draft.status_code == 200, draft.text
    assert draft.json()["completed_preferences"] is None
    assert _client_list(api, headers) == initial

    def bounded_geocode(_address):
        assert monotonic() < routing_request_deadline.get() <= monotonic() + 15
        return 30.3300, -97.7200

    geocode = Mock(side_effect=bounded_geocode)
    monkeypatch.setattr(tools.routing_provider, "geocode", geocode)
    response = _complete(api, token, {**BASE, "name": " Robin Client ", "notes": " Use the side entrance. "})
    assert response.status_code == 200, response.text
    geocode.assert_called_once_with(HOME_ADDRESS)
    public = response.json()
    assert_public_payload_safe(public)
    assert "fingerprint" not in response.text
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert public["intake"]["phone"] == BASE["phone"]
    assert public["intake"]["phone"] == public["intake"]["guardian_phone"]
    assert public["intake"]["location"] == {"address": HOME_ADDRESS, "is_instructor_facility": False}
    saved_windows = [{**WINDOWS[0], "days": ["tuesday", "thursday"]}, WINDOWS[1]]
    assert public["completed_preferences"] == {"duration_mins": 60, "windows": saved_windows}

    listed = _client_list(api, headers)
    [created] = [client for client_id, client in listed.items() if client_id not in initial]
    client_id = created["id"]
    assert created["name"] == BASE["name"]
    assert created["phone"] == BASE["phone"] and created["email"] is None
    assert created["notes"] == BASE["notes"]
    assert created["location_mode"] == "client_location"
    location = {"address": HOME_ADDRESS, "lat": 30.3300, "lng": -97.7200}
    assert created["client_location"] == created["effective_location"] == location
    assert created["default_duration_mins"] == 60 and created["revision"] == 1
    assert [{k: value for k, value in window.items() if k != "id"} for window in created["availability"]] == saved_windows
    with db.SessionLocal() as session:
        assert session.get(InviteTokenDB, token).client_id == client_id
        assert session.query(LessonRequestDB).filter_by(invite_token=token).count() == 0
        assert session.query(AppointmentDB).filter_by(client_id=client_id).count() == 0

    assert _complete(api, token).json() == public
    assert _client_list(api, headers) == listed
    geocode.assert_called_once_with(HOME_ADDRESS)
    assert api.get(f"{PUBLIC}/{token}").json() == public

    result = api.post(f"{PUBLIC}/{token}/availability/search", json={
        "client_name": BASE["name"], "client_address": HOME_ADDRESS, "duration_mins": 60, "limit": 1,
        "windows": WINDOWS,
    })
    assert result.status_code == 200, result.text
    [slot] = result.json()["slots"]
    request_url = f"{PUBLIC}/{token}/lesson-requests"
    selection = {"slot_id": slot["id"]}
    with db.SessionLocal.begin() as session:
        session.query(ClientDB).filter_by(id=client_id).with_for_update().one()
        unavailable = api.post(request_url, json=selection)
        assert unavailable.status_code == 503, unavailable.text
        assert unavailable.json()["error"]["code"] == "REQUEST_UNAVAILABLE"
        assert_public_payload_safe(unavailable.json())
        assert session.query(LessonRequestDB).filter_by(invite_token=token).count() == 0
    requested = api.post(request_url, json=selection)
    assert requested.status_code == 200, requested.text
    assert_public_payload_safe(requested.json())
    with db.SessionLocal() as session:
        assert session.query(LessonRequestDB).filter_by(invite_token=token).one().client_id == client_id
        assert session.query(AppointmentDB).filter_by(client_id=client_id).count() == 0


def test_older_client_can_edit_contacts_when_spreading_the_whole_draft(api_client, coach_auth_headers):
    token = _new_link(api_client, coach_auth_headers)
    path = f"{PUBLIC}/{token}"
    initial = api_client.get(path).json()["intake"]
    first = api_client.post(f"{path}/intake", json={
        **initial,
        "client_name": "Legacy draft client",
        "guardian_phone": "+15125550111",
        "guardian_email": "draft@example.com",
        "location": {"address": HOME_ADDRESS},
    })
    assert first.status_code == 200, first.text
    draft = first.json()["intake"]
    assert draft["phone"] == draft["guardian_phone"] == "+15125550111"
    assert draft["email"] == draft["guardian_email"] == "draft@example.com"

    second = api_client.post(f"{path}/intake", json={
        **draft, "guardian_phone": "", "guardian_email": "updated@example.com",
    })
    assert second.status_code == 200, second.text
    saved = api_client.get(path).json()["intake"]
    assert saved["phone"] == saved["guardian_phone"] == ""
    assert saved["email"] == saved["guardian_email"] == "updated@example.com"


def test_existing_client_uses_provider_location_and_replay_does_not_overwrite_edits(
    api_client, coach_auth_headers, assert_public_payload_safe, monkeypatch,
):
    api, headers = api_client, coach_auth_headers
    client_id = "client_sofia"
    with db.SessionLocal.begin() as session:
        session.add(ClientAvailabilityWindowDB(
            id="prior-window", client_id=client_id, instructor_id="inst_001",
            day_mask=1, start_time=time(9), end_time=time(10), position=0,
        ))
    initial = _client_list(api, headers)
    token = _new_link(api, headers, client_id)
    initial_envelope = api.get(f"{PUBLIC}/{token}").json()
    assert initial_envelope["intake"]["client_name"] == initial_envelope["intake"]["email"] == ""
    assert initial_envelope["completed_preferences"] is None
    geocode = Mock()
    monkeypatch.setattr(tools.routing_provider, "geocode", geocode)
    body = _provider_location({**BASE, "email": "robin@example.com", "phone": None})
    response = _complete(api, token, body)
    assert response.status_code == 200, response.text
    public = response.json()
    assert_public_payload_safe(public)
    assert public["intake"]["email"] == body["email"]
    assert public["intake"]["location"] == {
        **initial_envelope["service_location"], "is_instructor_facility": True,
    }
    listed = _client_list(api, headers)
    assert listed.keys() == initial.keys()
    updated = listed[client_id]
    assert updated["name"] == BASE["name"]
    assert updated["phone"] is None and updated["email"] == body["email"]
    assert updated["revision"] == initial[client_id]["revision"] + 1
    assert updated["location_mode"] == "service_location" and updated["client_location"] is None
    assert updated["effective_location"]["address"] == public["intake"]["location"]["address"]
    assert len(updated["availability"]) == len(WINDOWS)
    assert "prior-window" not in {window["id"] for window in updated["availability"]}
    geocode.assert_not_called()

    with db.SessionLocal.begin() as session:
        profile = session.get(ClientDB, client_id)
        profile.notes = "Provider-only update"
        profile.revision += 1
        provider = session.get(InstructorDB, "inst_001")
        provider.service_address = "Updated public service location"
    replay = _complete(api, token, body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["intake"]["notes"] == BASE["notes"]
    assert replay.json()["intake"]["location"]["address"] == "Updated public service location"
    assert "Provider-only update" not in replay.text
    different = _complete(api, token, {**body, "notes": "Changed after completion"})
    assert different.status_code == 409
    assert different.json()["error"]["code"] == "INTAKE_ALREADY_COMPLETED"
    late_draft = api.post(f"{PUBLIC}/{token}/intake", json={
        "client_name": "Stale draft",
        "guardian_phone": "+15125550100",
        "location": {"address": HOME_ADDRESS},
    })
    assert late_draft.status_code == 200, late_draft.text
    assert late_draft.json() == replay.json()
    current = _client_list(api, headers)[client_id]
    assert current["notes"] == "Provider-only update"
    assert current["revision"] == updated["revision"] + 1
    assert current["availability"] == updated["availability"]
    geocode.assert_not_called()


def test_completion_replay_keeps_submitted_contact_after_private_delivery_edit(api_client, coach_auth_headers):
    api, headers = api_client, coach_auth_headers
    token = _new_link(api, headers)
    submitted = _provider_location()
    first = _complete(api, token, submitted)
    assert first.status_code == 200, first.text
    queued = api.post(
        f"{INVITES}/{token}/notifications",
        headers={**headers, "Idempotency-Key": "intake-edit-contact-test"},
    )
    assert queued.status_code == 202, queued.text
    delivery = queued.json()["email_delivery"]
    assert delivery["status"] == "skipped"
    corrected_address = "private-correction@example.com"
    corrected = api.put(f"/api/coach/email-deliveries/{delivery['id']}/contact",
                        headers=headers, json={"email": corrected_address})
    assert corrected.status_code == 200, corrected.text
    assert corrected.json()["status"] == "queued"
    with db.SessionLocal() as session:
        client_id = session.get(InviteTokenDB, token).client_id
        intake = session.query(InviteIntakeDB).filter_by(invite_token=token).one()
        assert intake.guardian_email == corrected_address
        assert session.get(ClientDB, client_id).email == corrected_address

    replay = _complete(api, token, submitted)
    reopened = api.get(f"{PUBLIC}/{token}")
    assert replay.status_code == reopened.status_code == 200
    assert replay.json() == reopened.json() == first.json()
    assert corrected_address not in replay.text


@pytest.mark.parametrize("existing_client", [None, "client_sofia"])
def test_database_failure_rolls_back_profile_windows_and_intake(
    api_client, coach_auth_headers, existing_client,
):
    api, headers = api_client, coach_auth_headers
    if existing_client:
        with db.SessionLocal.begin() as session:
            session.add(ClientAvailabilityWindowDB(
                id="original-window", client_id=existing_client, instructor_id="inst_001",
                day_mask=1, start_time=time(9), end_time=time(10), position=0,
            ))
    token = _new_link(api, headers, existing_client)
    section = _client_list(api, headers)
    original = api.get(f"{PUBLIC}/{token}").json()

    def refuse_window(session, _flush_context, _instances):
        for record in session.new:
            if isinstance(record, ClientAvailabilityWindowDB):
                record.day_mask = 0

    event.listen(db.SessionLocal, "before_flush", refuse_window)
    try:
        result = _complete(api, token, _provider_location())
    finally:
        event.remove(db.SessionLocal, "before_flush", refuse_window)

    assert result.status_code == 503, result.text
    assert result.json()["error"]["code"] == "INTAKE_UNAVAILABLE"
    assert BASE["name"] not in result.text
    assert _client_list(api, headers) == section
    assert api.get(f"{PUBLIC}/{token}").json() == original
    with db.SessionLocal() as session:
        assert session.get(InviteTokenDB, token).client_id == existing_client
        assert session.query(InviteIntakeDB).filter_by(invite_token=token).count() == 0
    assert _complete(api, token, _provider_location()).status_code == 200


def test_concurrent_completion_creates_one_profile(api_client, coach_auth_headers, monkeypatch):
    api, headers = api_client, coach_auth_headers
    initial = _client_list(api, headers)
    token = _new_link(api, headers)
    ready = Barrier(2, timeout=5)

    def geocode(_):
        ready.wait()
        return 30.3300, -97.7200

    monkeypatch.setattr(tools.routing_provider, "geocode", geocode)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = [workers.submit(_complete, api, token) for _ in range(2)]
        responses = [job.result(timeout=8) for job in (first, second)]
    assert [response.status_code for response in responses] == [200, 200]
    assert responses[0].json() == responses[1].json()
    [created_id] = _client_list(api, headers).keys() - initial.keys()
    with db.SessionLocal() as session:
        assert session.get(InviteTokenDB, token).client_id == created_id
        assert session.query(InviteIntakeDB).filter_by(invite_token=token).count() == 1
        assert session.query(ClientAvailabilityWindowDB).filter_by(client_id=created_id).count() == len(WINDOWS)


@pytest.mark.parametrize("inactive", ["revoked", "expired"])
def test_invite_rechecks_liveness_after_geocoding(api_client, coach_auth_headers, monkeypatch, inactive):
    api, headers = api_client, coach_auth_headers
    initial = _client_list(api, headers)
    token = _new_link(api, headers)

    def invalidate(_):
        if inactive == "revoked":
            revoke_coach_invite("inst_001", token)
        else:
            with db.SessionLocal.begin() as session:
                invite = session.get(InviteTokenDB, token)
                invite.expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1)
        return 30.3300, -97.7200

    monkeypatch.setattr(tools.routing_provider, "geocode", invalidate)
    result = _complete(api, token)
    assert result.status_code == (404 if inactive == "revoked" else 410)
    assert _client_list(api, headers) == initial
    with db.SessionLocal() as session:
        assert session.get(InviteTokenDB, token).client_id is None
        assert session.query(InviteIntakeDB).filter_by(invite_token=token).count() == 0


def test_conversion_refuses_inactive_or_foreign_link_and_hides_profile_data(
    api_client, coach_auth_headers, monkeypatch,
):
    api, headers = api_client, coach_auth_headers
    deactivated = _new_link(api, headers, "client_sofia")
    foreign = _new_link(api, headers)
    with db.SessionLocal.begin() as session:
        session.add(InstructorDB(id="inst_other", name="Other Provider", main_address="Other", lat=30, lng=-97))
        session.flush()
        session.add(ClientDB(id="client_other", instructor_id="inst_other", name="Private client"))
        session.flush()
        session.get(InviteTokenDB, foreign).client_id = "client_other"
        inactive = session.get(ClientDB, "client_sofia")
        inactive.status = "deactivated"
        inactive.deactivated_at = datetime.now(timezone.utc).replace(tzinfo=None)

    geocode = Mock()
    monkeypatch.setattr(tools.routing_provider, "geocode", geocode)
    responses = [_complete(api, token) for token in (deactivated, foreign, "unused-invite")]
    assert all(response.status_code == 404 for response in responses)
    assert responses[0].json() == responses[1].json() == responses[2].json()
    with db.SessionLocal() as session:
        assert session.get(ClientDB, "client_other").name == "Private client"
        assert session.get(ClientDB, "client_sofia").name == "Sofia Martinez"
    geocode.assert_not_called()


def test_unexpected_completion_failure_returns_a_private_error(api_client, coach_auth_headers, monkeypatch, caplog):
    token = _new_link(api_client, coach_auth_headers)
    monkeypatch.setattr(tools.routing_provider, "geocode", Mock(side_effect=RuntimeError("private routing context")))
    result = _complete(api_client, token)
    assert result.status_code == 500
    assert result.json()["error"]["code"] == "INTERNAL_SERVER_ERROR"
    assert result.headers["Cache-Control"] == "private, no-store"
    assert "private routing context" not in result.text
    assert "private routing context" not in caplog.text


def test_locked_client_returns_retryable_failure_without_saving_intake(api_client, coach_auth_headers):
    api, headers = api_client, coach_auth_headers
    client_id = "client_sofia"
    token = _new_link(api, headers, client_id)
    initial = _client_list(api, headers)
    with db.SessionLocal.begin() as session:
        session.query(ClientDB).filter_by(id=client_id).with_for_update().one()
        result = _complete(api, token, _provider_location())
        assert result.status_code == 503, result.text
        assert result.json()["error"]["code"] == "INTAKE_UNAVAILABLE"
    assert _client_list(api, headers) == initial
    assert api.get(f"{PUBLIC}/{token}").json()["completed_preferences"] is None
    assert _complete(api, token, _provider_location()).status_code == 200


def test_completed_link_refuses_inactive_client_replay_and_redemption(api_client, coach_auth_headers):
    api, headers = api_client, coach_auth_headers
    client_id = "client_sofia"
    token = _new_link(api, headers, client_id)
    payload = _provider_location()
    assert _complete(api, token, payload).status_code == 200
    result = api.post(f"{PUBLIC}/{token}/availability/search", json={
        "client_name": BASE["name"], "is_instructor_facility": True, "duration_mins": 60, "limit": 1,
    })
    assert result.status_code == 200, result.text
    [slot] = result.json()["slots"]
    with db.SessionLocal.begin() as session:
        client = session.get(ClientDB, client_id)
        client.status = "deactivated"
        client.deactivated_at = datetime.now(timezone.utc).replace(tzinfo=None)

    readback = api.get(f"{PUBLIC}/{token}")
    retry = _complete(api, token, payload)
    booking = api.post(f"{PUBLIC}/{token}/lesson-requests", json={"slot_id": slot["id"]})
    assert readback.status_code == retry.status_code == booking.status_code == 404
    assert readback.json() == retry.json() == booking.json()
    with db.SessionLocal() as session:
        assert session.query(LessonRequestDB).filter_by(invite_token=token).count() == 0


def test_invalid_input_or_unresolvable_location_never_creates_a_profile(
    api_client, coach_auth_headers, assert_public_payload_safe, monkeypatch,
):
    api, headers = api_client, coach_auth_headers
    initial = _client_list(api, headers)
    token = _new_link(api, headers)
    for body in (
        {**BASE, "phone": "", "email": ""},
        {**BASE, "phone": "private invalid contact"},
        {**BASE, "phone": "1" * 65},
        {**BASE, "email": "private-contact@@example.com"},
        {**BASE, "private-field-name": "private-field-value"},
        {**BASE, "availability": [WINDOWS[0], WINDOWS[0]]},
        {**BASE, "client_location": {"address": HOME_ADDRESS, "lat": 12, "lng": 34}},
        {**BASE, "recurrence": "weekly"},
    ):
        invalid = _complete(api, token, body)
        assert invalid.status_code == 422, invalid.text
        assert invalid.json() == {"error": {
            "code": "VALIDATION_ERROR", "message": "Check your contact details, location, and availability.",
        }}
        assert invalid.headers["Cache-Control"] == "private, no-store"
    bad_duration = _complete(api, token, {**BASE, "default_duration_mins": 15})
    assert bad_duration.status_code == 400
    geocode = Mock(side_effect=GeocodeFailed("Provider response with private routing details"))
    monkeypatch.setattr(tools.routing_provider, "geocode", geocode)
    bad_address = _complete(api, token)
    assert bad_address.status_code == 400
    assert bad_address.json()["error"]["code"] == "GEOCODING_FAILED"
    assert "private routing details" not in bad_address.text
    with db.SessionLocal.begin() as session:
        provider = session.get(InstructorDB, "inst_001")
        provider.service_address = provider.service_lat = provider.service_lng = None
    missing = _complete(api, token, _provider_location())
    assert missing.status_code == 409
    assert missing.json()["error"]["code"] == "PROVIDER_SETUP_REQUIRED"
    assert_public_payload_safe(missing.json())
    assert _client_list(api, headers) == initial
    assert api.get(f"{PUBLIC}/{token}").json()["completed_preferences"] is None
