from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Any
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest

from app import availability_search, client_invites, db, tools
from app.api import create_app
from app.db import SOFIA_INVITE_TOKEN
from app.models import AppointmentDB, LessonRequestDB, ProviderWorkingHoursDB
from app.routing import RoutingTimeout
from tests.db_test_utils import reset_postgres_database
from tests.public_contract_safety import (
    CLIENT_INVITE_SLOT_KEYS,
    PUBLIC_FORBIDDEN_KEYS,
    flatten_keys,
)


def test_client_invite_openapi_documents_fetch_adapter_contract():
    schema = create_app().openapi()

    expected_paths = {
        ("GET", "/api/public/client-invites/{token}"): "ClientInviteEnvelopeResponse",
        ("POST", "/api/public/client-invites/{token}/intake"): "ClientInviteEnvelopeResponse",
        ("POST", "/api/public/client-invites/{token}/slots"): "ClientInviteAvailabilityResponse",
        ("POST", "/api/public/client-invites/{token}/availability/search"): "ClientInviteAvailabilityRangeResponse",
        ("POST", "/api/public/client-invites/{token}/lesson-requests"): "ClientInviteLessonRequestResponse",
        ("GET", "/api/public/lesson-requests/{request_token}"): "ClientInviteLessonRequestResponse",
        ("POST", "/api/public/lesson-requests/{request_token}/select-alternative"): "ClientInviteLessonRequestResponse",
        ("GET", "/api/public/lesson-requests/{request_token}/calendar-links"): "ClientInviteCalendarLinks",
    }

    for (method, path), response_schema in expected_paths.items():
        operation = schema["paths"][path][method.lower()]
        success_response = operation["responses"]["200"]["content"]["application/json"]["schema"]
        assert success_response["$ref"].endswith(f"/{response_schema}")


@pytest.fixture()
def client():
    reset_postgres_database()
    with TestClient(create_app(), raise_server_exceptions=False) as test_client:
        yield test_client
    db.configure_database()


def test_client_invite_envelope_is_seeded_and_public_safe(client):
    response = client.get(f"/api/public/client-invites/{SOFIA_INVITE_TOKEN}")

    assert response.status_code == 200
    payload = response.json()
    assert payload["invite_token"] == SOFIA_INVITE_TOKEN
    assert payload["intake"]["client_name"] == "Sofia Martinez"
    assert PUBLIC_FORBIDDEN_KEYS.isdisjoint(flatten_keys(payload))


def test_client_invite_intake_can_be_submitted(client):
    response = client.post(
        f"/api/public/client-invites/{SOFIA_INVITE_TOKEN}/intake",
        json={
            "client_name": "Sofia Martinez",
            "guardian_phone": "(512) 555-0194",
            "guardian_email": "ana.martinez@example.com",
            "notes": "Likes a warmup game.",
            "location_type": "home",
            "location": {
                "address": "450 North Blvd, Austin, TX",
                "lat": 30.33,
                "lng": -97.72,
                "is_instructor_facility": False,
            },
        },
    )

    assert response.status_code == 200
    assert response.json()["intake"]["notes"] == "Likes a warmup game."


def test_client_invite_slots_ignore_spoofed_internal_ids_and_return_slot_ids(client):
    response = client.post(
        f"/api/public/client-invites/{SOFIA_INVITE_TOKEN}/slots",
        json={
            "invite_token": SOFIA_INVITE_TOKEN,
            "instructor_id": "inst_attacker",
            "client_id": "client_attacker",
            "client_name": "Sofia Martinez",
            "location": {
                "address": "450 North Blvd, Austin, TX",
                "lat": 30.33,
                "lng": -97.72,
                "is_instructor_facility": False,
            },
            "requested_date": "2026-08-20",
            "duration_mins": 45,
            "recurrence": "single",
            "windows": [{"id": "all_day", "days": ["Thu"], "start_time": "08:00", "end_time": "18:00"}],
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "PRESENTING"
    assert payload["slots"]
    assert payload["slots"][0]["id"].startswith("slot_")
    assert set(payload["slots"][0]) == CLIENT_INVITE_SLOT_KEYS
    assert "inst_attacker" not in str(payload)
    assert "client_attacker" not in str(payload)
    assert PUBLIC_FORBIDDEN_KEYS.isdisjoint(flatten_keys(payload))
    assert "travel" not in payload["dialogue_response"].lower()
    assert "buffer" not in payload["dialogue_response"].lower()


def test_parallel_slot_searches_reuse_server_issued_offer_ids(client):
    request = _slot_search_request()

    def search_slots() -> dict[str, Any]:
        response = client.post(f"/api/public/client-invites/{SOFIA_INVITE_TOKEN}/slots", json=request)
        assert response.status_code == 200
        return response.json()

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.map(lambda _: search_slots(), range(2))

    assert first["slots"]
    assert second["slots"]
    assert [slot["id"] for slot in first["slots"]] == [slot["id"] for slot in second["slots"]]


def test_client_invite_lesson_request_uses_server_issued_slot_offer(client):
    slot_response = _create_slot_offer(client)
    slot_id = slot_response["slots"][0]["id"]

    response = client.post(
        f"/api/public/client-invites/{SOFIA_INVITE_TOKEN}/lesson-requests",
        json={"slot_id": slot_id},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["id"].startswith("req_")
    assert payload["status"] == "requested"
    assert payload["slot"]["id"] == slot_id
    assert payload["slot"]["start_iso"].endswith("-05:00")
    assert payload["confirmation"] is None
    assert set(payload["slot"]) == CLIENT_INVITE_SLOT_KEYS
    assert payload["slot"]["duration_mins"] == 45
    assert PUBLIC_FORBIDDEN_KEYS.isdisjoint(flatten_keys(payload))

    status_response = client.get(f"/api/public/lesson-requests/{payload['id']}")
    assert status_response.status_code == 200
    status_payload = status_response.json()
    assert status_payload["id"] == payload["id"]
    assert status_payload["slot"] == payload["slot"]
    assert PUBLIC_FORBIDDEN_KEYS.isdisjoint(flatten_keys(status_payload))


def test_unknown_slot_offer_returns_stable_public_error(client):
    response = client.post(
        f"/api/public/client-invites/{SOFIA_INVITE_TOKEN}/lesson-requests",
        json={"slot_id": "slot_not_real"},
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "SLOT_OFFER_NOT_FOUND"


def test_public_creation_routes_persist_the_same_selection_and_replay(client, monkeypatch):
    monkeypatch.setattr(client_invites, "search_one_time_availability", partial(
        availability_search.search_one_time_availability, now=datetime(2026, 8, 20, 5, tzinfo=timezone.utc),
    ))
    day = "2026-08-20"
    address = "450 North Blvd, Austin, TX"
    canonical_path = f"/api/public/client-invites/{SOFIA_INVITE_TOKEN}"
    legacy_path = f"/api/public/invites/{SOFIA_INVITE_TOKEN}/requests"
    search = client.post(f"{canonical_path}/availability/search", json={
        "client_name": "Sofia Martinez", "client_address": address,
        "start_date": day, "end_date": day, "duration_mins": 45,
    })
    assert search.status_code == 200, search.text
    slot = search.json()["slots"][0]
    geocode = Mock(wraps=tools.routing_provider.geocode)
    monkeypatch.setattr(tools.routing_provider, "geocode", geocode)
    canonical_payload = {"slot_id": slot["id"], "idempotency_key": "public-canonical-selection"}
    legacy_payload = {
        "client_name": "Sofia Martinez", "client_address": address, "requested_date": day,
        "slot_start": slot["start_iso"], "duration_mins": 45, "idempotency_key": "public-legacy-selection",
    }

    canonical = client.post(f"{canonical_path}/lesson-requests", json=canonical_payload)
    legacy = client.post(legacy_path, json=legacy_payload)
    assert canonical.status_code == 200, canonical.text
    assert legacy.status_code == 200, legacy.text
    legacy_token = legacy.json()["request_token"]
    canonical_token = canonical.json()["id"]
    assert legacy.json()["selected_slot"]["start_iso"] == canonical.json()["slot"]["start_iso"]
    assert legacy.json()["selected_slot"]["end_iso"] == canonical.json()["slot"]["end_iso"]
    assert client.post(f"{canonical_path}/lesson-requests", json=canonical_payload).json()["id"] == canonical_token
    assert client.post(legacy_path, json=legacy_payload).json()["request_token"] == legacy_token
    geocode.assert_called_once_with(address)

    with db.SessionLocal() as session:
        by_token = {
            record.request_token: record
            for record in session.query(LessonRequestDB).filter(
                LessonRequestDB.request_token.in_([legacy_token, canonical_token])
            )
        }
        original, modern = by_token[legacy_token], by_token[canonical_token]
        for field in ("invite_token", "instructor_id", "client_address", "slot_start", "slot_end", "duration_mins"):
            assert getattr(original, field) == getattr(modern, field)
        assert original.original_slot_offer_id is None
        assert modern.original_slot_offer_id == slot["id"]


def test_closed_day_timestamp_request_returns_conflict_without_geocoding(client, monkeypatch):
    earlier_offer = _create_slot_offer(client)["slots"][0]
    weekday = datetime.fromisoformat(earlier_offer["start_iso"]).weekday()
    invite = client_invites.resolve_invite(SOFIA_INVITE_TOKEN)
    with db.SessionLocal.begin() as session:
        hours = session.get(ProviderWorkingHoursDB, (invite.instructor_id, weekday))
        hours.enabled, hours.start_time, hours.end_time = False, None, None
        requests_before = session.query(LessonRequestDB).count()
    geocode = Mock(side_effect=RoutingTimeout())
    monkeypatch.setattr(tools.routing_provider, "geocode", geocode)

    response = client.post(f"/api/public/invites/{SOFIA_INVITE_TOKEN}/requests", json={
        "client_name": "Sofia Martinez", "client_address": earlier_offer["location_address"],
        "requested_date": "2026-08-20", "slot_start": earlier_offer["start_iso"], "duration_mins": 45,
    })

    assert response.status_code == 409, response.text
    assert response.json()["error"] == {
        "code": "SCHEDULING_CONFLICT",
        "message": "The requested time is unavailable.",
        "details": {"requested_start": earlier_offer["start_iso"], "requested_date": "2026-08-20"},
    }
    geocode.assert_not_called()
    with db.SessionLocal() as session:
        assert session.query(LessonRequestDB).count() == requests_before


def test_unknown_lesson_request_returns_stable_public_error(client):
    response = client.get("/api/public/lesson-requests/req_not_real")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "LESSON_REQUEST_NOT_FOUND"


@pytest.mark.parametrize(
    ("stored_status", "expired", "canonical_status", "legacy_status"),
    [
        ("pending", False, "requested", "pending"),
        ("alternatives_sent", False, "awaiting_alternatives", "awaiting_alternatives"),
        ("declined", False, "declined", "declined"),
        ("cancelled", False, "cancelled", "cancelled"),
        ("alternatives_sent", True, "expired", "expired"),
        ("confirmed", True, "confirmed", "confirmed"),
    ],
)
def test_request_status_routes_share_lifecycle(client, stored_status, expired, canonical_status, legacy_status):
    token = "req_sofia_pending_0820"
    with db.SessionLocal.begin() as session:
        request = session.query(LessonRequestDB).filter_by(request_token=token).one()
        request.status = stored_status
        request.expires_at = datetime.utcnow() + timedelta(days=-1 if expired else 1)

    canonical = client.get(f"/api/public/lesson-requests/{token}")
    legacy = client.get(f"/api/public/requests/{token}")
    assert canonical.status_code == legacy.status_code == 200
    assert canonical.json()["status"] == canonical_status
    assert legacy.json()["status"] == legacy_status
    assert legacy.json()["request_token"] == canonical.json()["id"] == token
    assert legacy.json()["notifications"] == canonical.json()["notifications"]
    assert PUBLIC_FORBIDDEN_KEYS.isdisjoint(flatten_keys(legacy.json()))


def test_calendar_links_are_unavailable_until_request_is_confirmed(client):
    slot_response = _create_slot_offer(client)
    request_response = client.post(
        f"/api/public/client-invites/{SOFIA_INVITE_TOKEN}/lesson-requests",
        json={"slot_id": slot_response["slots"][0]["id"]},
    )
    request_token = request_response.json()["id"]

    response = client.get(f"/api/public/lesson-requests/{request_token}/calendar-links")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "CALENDAR_LINKS_UNAVAILABLE"


def test_confirmed_request_returns_public_calendar_links(client):
    slot_response = _create_slot_offer(client)
    request_response = client.post(
        f"/api/public/client-invites/{SOFIA_INVITE_TOKEN}/lesson-requests",
        json={"slot_id": slot_response["slots"][0]["id"]},
    )
    request_token = request_response.json()["id"]
    _mark_request_confirmed(request_token)

    response = client.get(f"/api/public/lesson-requests/{request_token}/calendar-links")

    assert response.status_code == 200
    payload = response.json()
    assert set(payload.keys()) == {"google", "apple", "ics", "google_events"}
    assert request_token in payload["ics"]
    assert "app_" not in payload["google"]
    from urllib.parse import parse_qs, urlsplit
    dates = parse_qs(urlsplit(payload["google"]).query)["dates"][0]
    assert all(value.endswith("Z") for value in dates.split("/"))
    assert payload["google_events"][0]["url"] == payload["google"]

    ics_response = client.get(payload["ics"])
    assert ics_response.status_code == 200
    assert "DTSTART:" in ics_response.text
    assert "Z\r\n" in ics_response.text


def _create_slot_offer(client: TestClient) -> dict[str, Any]:
    response = client.post(
        f"/api/public/client-invites/{SOFIA_INVITE_TOKEN}/slots",
        json=_slot_search_request(),
    )
    assert response.status_code == 200
    return response.json()


def _slot_search_request() -> dict[str, Any]:
    return {
        "invite_token": SOFIA_INVITE_TOKEN,
        "client_name": "Sofia Martinez",
        "location": {
            "address": "450 North Blvd, Austin, TX",
            "lat": 30.33,
            "lng": -97.72,
            "is_instructor_facility": False,
        },
        "requested_date": "2026-08-20",
        "duration_mins": 45,
        "recurrence": "single",
        "windows": [{"id": "all_day", "days": ["Thu"], "start_time": "08:00", "end_time": "18:00"}],
    }


def _mark_request_confirmed(request_token: str) -> None:
    session = db.SessionLocal()
    try:
        lesson_request = session.query(LessonRequestDB).filter_by(request_token=request_token).one()
        lesson_request.status = "confirmed"
        appointment = AppointmentDB(
            id="app_confirmed_private",
            instructor_id=lesson_request.instructor_id,
            client_id="client_sofia",
            request_id=lesson_request.id,
            title="Lesson with Sofia Martinez",
            start_time=lesson_request.slot_start,
            end_time=lesson_request.slot_end,
            location_address=lesson_request.client_address,
            lat=lesson_request.lat,
            lng=lesson_request.lng,
            is_break=False,
            event_type="lesson",
            status="scheduled",
        )
        session.add(appointment)
        session.commit()
    finally:
        session.close()
