import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timezone
from functools import partial
import inspect
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import availability_search, client_invites, db, tools
from app.api_schemas import PublicAvailabilitySearchRequest
from app.auth import seed_demo_provider_account
from app.calendar_connections import replace_google_calendar_connection
from app.calendar_credentials import CalendarCredentialCipher
from app.external_calendar import CalendarBusyInterval, CalendarBusySnapshot, ExternalCalendarTimeout
from app.google_calendar_busy_source_factory import GoogleCalendarBusySourceFactory
from app.google_calendar_availability_source import GoogleCalendarAvailabilitySource
from app.models import AppointmentDB, InstructorDB, InviteSlotOfferDB, InviteTokenDB, LessonRequestDB, ProviderAccountDB, ProviderWorkingHoursDB
from app.provider_settings import load_provider_configuration
from app.public_tokens import _replay_lesson_request, require_active_invite, resolve_invite
from app.routes.public import _invite_calendar_builder
from tests.public_contract_safety import CLIENT_INVITE_SLOT_KEYS, PUBLIC_SCHEDULING_EVIDENCE_KEYS, flatten_keys


INVITE = db.SOFIA_INVITE_TOKEN
SLOTS_PATH = f"/api/public/client-invites/{INVITE}/slots"
RANGE_PATH = f"/api/public/client-invites/{INVITE}/availability/search"
LEGACY_PATH = f"/api/public/invites/{INVITE}/availability"
ADDRESS = "450 North Blvd, Austin, TX"
BASE_PAYLOAD = {"client_name": "Sofia Martinez", "requested_date": "2026-08-20", "duration_mins": 45}
SLOT_PAYLOAD = {
    **BASE_PAYLOAD,
    "location": {"address": ADDRESS, "is_instructor_facility": False},
    "instructor_id": "inst_untrusted",
}
LEGACY_PAYLOAD = {**BASE_PAYLOAD, "client_address": ADDRESS}
RANGE_PAYLOAD = {"client_name": "Client for range search", "duration_mins": 45, "is_instructor_facility": True}
BUSY_START = datetime(2026, 8, 20, 18, tzinfo=timezone.utc)
BUSY_END = datetime(2026, 8, 20, 21, tzinfo=timezone.utc)
UNAVAILABLE = {
    "error": {
        "code": "CALENDAR_AVAILABILITY_UNAVAILABLE",
        "message": "Calendar availability could not be verified.",
    }
}


def _connect() -> None:
    cipher = CalendarCredentialCipher(active_key_id="test-key", keys={"test-key": b"k" * 32})
    with db.SessionLocal.begin() as session:
        account_id = session.query(ProviderAccountDB.id).filter_by(instructor_id="inst_001").scalar()
        replace_google_calendar_connection(
            session, account_id=account_id, refresh_token="fake-refresh-token", cipher=cipher,
            now=BUSY_START,
        )


def _mock_google(monkeypatch, query: Mock) -> Mock:
    factory = Mock(return_value=SimpleNamespace(query_busy_periods=query))
    monkeypatch.setattr(GoogleCalendarBusySourceFactory, "create_for", factory)
    return factory


def _set_range_clock(monkeypatch, instant):
    monkeypatch.setattr(
        client_invites, "search_one_time_availability",
        partial(availability_search.search_one_time_availability, now=datetime.fromisoformat(instant)),
    )


def test_range_search_defaults_to_provider_dates_and_persists_exact_later_day(api_client, monkeypatch):
    # UTC has reached December 1 while it is still November 30 for the provider.
    _set_range_clock(monkeypatch, "2026-12-01T01:00:00+00:00")
    _connect()
    query = Mock(return_value=CalendarBusySnapshot("verified", (
        CalendarBusyInterval(
            datetime.fromisoformat("2026-12-02T14:00:00-06:00"),
            datetime.fromisoformat("2026-12-02T14:45:00-06:00"),
        ),
    )))
    _mock_google(monkeypatch, query)

    payload = {**RANGE_PAYLOAD, "limit": 2, "windows": [
        {"days": ["tuesday", "wednesday", "thursday"], "start_time": "14:00", "end_time": "14:45"},
    ]}
    response = api_client.post(RANGE_PATH, json=payload)

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    result = response.json()
    assert set(result) == {"start_date", "end_date", "duration_mins", "slots"}
    assert result["start_date"] == "2026-11-30"
    assert result["end_date"] == "2026-12-13"
    assert result["duration_mins"] == 45
    slots = result["slots"]
    assert [slot["start_iso"] for slot in slots] == ["2026-12-01T14:00:00-06:00", "2026-12-03T14:00:00-06:00"]
    assert all(set(slot) == CLIENT_INVITE_SLOT_KEYS and slot["duration_mins"] == 45 for slot in slots)
    query.assert_called_once()

    later = slots[-1]
    with db.SessionLocal() as session:
        offer = session.get(InviteSlotOfferDB, later["id"])
        assert offer.requested_date == date(2026, 12, 3)
        assert (offer.recurrence, offer.recurrence_count, offer.recurrence_available) == ("single", 1, False)
        assert (offer.invite_token, offer.instructor_id) == (INVITE, "inst_001")

    other_path = f"/api/public/client-invites/{db.DEMO_INVITE_TOKEN}/lesson-requests"
    create_path = f"/api/public/client-invites/{INVITE}/lesson-requests"
    request = {"slot_id": later["id"], "idempotency_key": "range-selected-later-day"}
    assert api_client.post(other_path, json=request).status_code == 404
    check_slot = Mock(wraps=tools.find_available_swim_slots)
    monkeypatch.setattr(tools, "find_available_swim_slots", check_slot)
    submitted = api_client.post(create_path, json=request)
    assert submitted.status_code == 200, submitted.text
    replay = api_client.post(create_path, json=request)
    assert replay.json()["id"] == submitted.json()["id"]
    assert submitted.json()["slot"]["start_iso"] == later["start_iso"]
    assert check_slot.call_args.kwargs["requested_start"] == datetime.fromisoformat(later["start_iso"])
    with db.SessionLocal() as session:
        record = session.query(LessonRequestDB).filter_by(request_token=submitted.json()["id"]).one()
        assert record.requested_date == date(2026, 12, 3)


def test_range_offer_preserves_location_through_confirmation(api_client, coach_auth_headers, monkeypatch):
    _set_range_clock(monkeypatch, "2026-12-01T01:00:00+00:00")
    payload = {**RANGE_PAYLOAD, "limit": 1, "windows": [
        {"days": ["tuesday"], "start_time": "14:00", "end_time": "14:45"},
    ]}
    in_facility = api_client.post(RANGE_PATH, json=payload)
    assert in_facility.status_code == 200, in_facility.text
    facility = in_facility.json()["slots"][0]
    home_coords = (30.28, -97.75)
    monkeypatch.setattr(tools.routing_provider, "geocode", lambda _address: home_coords)
    at_home = api_client.post(RANGE_PATH, json={
        **payload, "is_instructor_facility": False, "client_address": facility["location_address"],
    })
    assert at_home.status_code == 200, at_home.text
    home = at_home.json()["slots"][0]
    assert home["start_iso"] == facility["start_iso"]
    assert home["id"] != facility["id"]
    with db.SessionLocal() as session:
        original_facility = session.get(InviteSlotOfferDB, facility["id"])
        stored_home = session.get(InviteSlotOfferDB, home["id"])
        assert original_facility.location_type == "facility"
        assert stored_home.location_type == "home"
        assert (stored_home.lat, stored_home.lng) == home_coords

    geocode = Mock(side_effect=AssertionError("The saved offer location should be reused"))
    monkeypatch.setattr(tools.routing_provider, "geocode", geocode)
    selection = api_client.post(f"/api/public/client-invites/{INVITE}/lesson-requests", json={"slot_id": home["id"]})
    assert selection.status_code == 200, selection.text
    confirmed = api_client.post(
        f"/api/coach/lesson-requests/{selection.json()['id']}/confirm", headers=coach_auth_headers, json={},
    )
    assert confirmed.status_code == 200, confirmed.text
    geocode.assert_not_called()
    with db.SessionLocal() as session:
        appointment = session.get(AppointmentDB, confirmed.json()["appointment_ids"][0])
        assert appointment.location_address == home["location_address"]
        assert (appointment.lat, appointment.lng) == home_coords


@pytest.mark.parametrize(("change", "status", "code"), [
    ("revoked", 404, "INVITE_NOT_FOUND"),
    ("invite_expired", 410, "INVITE_EXPIRED"),
    ("offer_expired", 404, "SLOT_OFFER_NOT_FOUND"),
])
def test_redemption_rechecks_invite_and_offer_before_writing(api_client, monkeypatch, change, status, code):
    _set_range_clock(monkeypatch, "2026-12-01T01:00:00+00:00")
    result = api_client.post(RANGE_PATH, json={**RANGE_PAYLOAD, "limit": 1})
    assert result.status_code == 200, result.text
    slot_id = result.json()["slots"][0]["id"]
    validate_occurrences = client_invites._validate_offer_occurrences

    def validate_then_change(*args):
        location = validate_occurrences(*args)
        now = datetime.utcnow()
        with db.SessionLocal.begin() as session:
            if change == "offer_expired":
                session.get(InviteSlotOfferDB, slot_id).expires_at = now
            else:
                invite = session.get(InviteTokenDB, INVITE)
                if change == "revoked":
                    invite.revoked_at = now
                else:
                    invite.expires_at = now
        return location

    monkeypatch.setattr(client_invites, "_validate_offer_occurrences", validate_then_change)
    key = "range-selected-slot-invite-liveness"
    response = api_client.post(f"/api/public/client-invites/{INVITE}/lesson-requests", json={
        "slot_id": slot_id, "idempotency_key": key,
    })
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
    with db.SessionLocal() as session:
        assert session.query(LessonRequestDB).filter_by(idempotency_key=key).first() is None


def test_legacy_home_coordinates_are_resolved_before_request_and_booking(api_client, coach_auth_headers, monkeypatch):
    resolved = (30.28, -97.75)
    geocode = Mock(return_value=resolved)
    monkeypatch.setattr(tools.routing_provider, "geocode", geocode)
    slots = api_client.post(SLOTS_PATH, json=SLOT_PAYLOAD)
    assert slots.status_code == 200, slots.text
    slot_id = slots.json()["slots"][0]["id"]
    with db.SessionLocal.begin() as session:
        offer = session.get(InviteSlotOfferDB, slot_id)
        assert (offer.lat, offer.lng) == resolved
        offer.lat, offer.lng = (30.25, -97.78)

    response = api_client.post(f"/api/public/client-invites/{INVITE}/lesson-requests", json={"slot_id": slot_id})
    assert response.status_code == 200, response.text
    request_token = response.json()["id"]
    with db.SessionLocal.begin() as session:
        request = session.query(LessonRequestDB).filter_by(request_token=request_token).one()
        assert (request.lat, request.lng) == resolved
        request.lat, request.lng = (30.25, -97.78)

    confirmed = api_client.post(
        f"/api/coach/lesson-requests/{request_token}/confirm", headers=coach_auth_headers, json={},
    )
    assert confirmed.status_code == 200, confirmed.text
    with db.SessionLocal() as session:
        appointment = session.get(AppointmentDB, confirmed.json()["appointment_ids"][0])
        assert (appointment.lat, appointment.lng) == resolved
    assert geocode.call_count == 3


def test_later_fold_offer_preserves_the_selected_instant(api_client, coach_auth_headers, monkeypatch):
    _set_range_clock(monkeypatch, "2026-11-01T05:00:00+00:00")
    with db.SessionLocal.begin() as session:
        sunday = session.get(ProviderWorkingHoursDB, ("inst_001", 6))
        sunday.enabled, sunday.start_time, sunday.end_time = True, time(0, 30), time(4)
    found = api_client.post(RANGE_PATH, json={
        **RANGE_PAYLOAD, "start_date": "2026-11-01", "end_date": "2026-11-01", "duration_mins": 30,
        "windows": [{"days": ["sunday"], "start_time": "01:00", "end_time": "02:00"}],
    })
    assert found.status_code == 200, found.text
    by_start = {slot["start_iso"]: slot for slot in found.json()["slots"]}
    assert by_start["2026-11-01T01:00:00-05:00"]["display"].endswith("CDT")
    later = by_start["2026-11-01T01:00:00-06:00"]
    assert later["display"].endswith("CST")

    response = api_client.post(f"/api/public/client-invites/{INVITE}/lesson-requests", json={"slot_id": later["id"]})
    assert response.status_code == 200, response.text
    assert response.json()["slot"]["start_iso"] == later["start_iso"]
    confirmed = api_client.post(
        f"/api/coach/lesson-requests/{response.json()['id']}/confirm", headers=coach_auth_headers, json={},
    )
    assert confirmed.status_code == 200, confirmed.text
    with db.SessionLocal() as session:
        appointment = session.get(AppointmentDB, confirmed.json()["appointment_ids"][0])
        assert appointment.start_time == datetime(2026, 11, 1, 7)


def test_range_validation_keeps_contact_inputs_out_of_the_response(api_client):
    address = "Private client address"
    response = api_client.post(RANGE_PATH, json={
        **RANGE_PAYLOAD, "is_instructor_facility": False, "client_address": address,
        "start_date": "2026-12-03", "end_date": "2026-12-01",
    })
    assert response.status_code == 422
    assert response.headers["cache-control"] == "private, no-store"
    assert all(value not in response.text for value in (address, RANGE_PAYLOAD["client_name"]))


@pytest.mark.parametrize("path,payload", [(LEGACY_PATH, LEGACY_PAYLOAD), (SLOTS_PATH, SLOT_PAYLOAD)])
def test_compatibility_search_validation_keeps_inputs_out_of_the_response(api_client, path, payload):
    private_value = "Private client address"
    response = api_client.post(path, json={**payload, "duration_mins": private_value})
    assert response.status_code == 422
    assert response.headers["cache-control"] == "private, no-store"
    assert private_value not in response.text


@pytest.mark.parametrize("field", ["invite_token", "instructor_id", "original_slot_offer_id"])
def test_request_replay_requires_the_same_invite_provider_and_offer(field):
    context = {
        "invite_token": "invite-for-client",
        "instructor_id": "provider-for-client",
        "original_slot_offer_id": "selected-offer",
    }
    saved = LessonRequestDB(**context)
    submitted = LessonRequestDB(**{**context, field: "different"})
    with pytest.raises(db.IdempotencyKeyConflictError):
        _replay_lesson_request(saved, submitted)


@pytest.mark.parametrize(("path", "payload", "field"), [
    (SLOTS_PATH, SLOT_PAYLOAD, "slots"),
    (LEGACY_PATH, LEGACY_PAYLOAD, "available_slots"),
])
def test_public_search_excludes_busy_slots_without_explaining_why(
    api_client, monkeypatch, assert_public_payload_safe, path, payload, field
):
    query = Mock(return_value=CalendarBusySnapshot(
        "verified", (CalendarBusyInterval(BUSY_START, BUSY_END),)
    ))
    factory = _mock_google(monkeypatch, query)
    baseline = api_client.post(path, json=payload)
    assert baseline.status_code == 200, baseline.text
    factory.assert_not_called()

    _connect()
    response = api_client.post(path, json=payload)

    assert response.status_code == 200, response.text
    data = response.json()
    assert 0 < len(data[field]) < len(baseline.json()[field])
    assert_public_payload_safe(data)
    assert PUBLIC_SCHEDULING_EVIDENCE_KEYS.isdisjoint(flatten_keys(data))
    for slot in data[field]:
        start = datetime.fromisoformat(slot["start_iso"])
        end = datetime.fromisoformat(slot["end_iso"])
        assert end <= BUSY_START or start >= BUSY_END
    query.assert_called_once()
    assert query.call_args.kwargs["instructor_id"] == "inst_001"


def test_public_search_routes_offer_the_same_times_and_only_save_redeemable_offers(
    api_client, monkeypatch, assert_public_payload_safe,
):
    _set_range_clock(monkeypatch, "2026-08-20T05:00:00+00:00")
    geocode = Mock(wraps=tools.routing_provider.geocode)
    monkeypatch.setattr(tools.routing_provider, "geocode", geocode)
    date = BASE_PAYLOAD["requested_date"]
    range_payload = {
        "client_name": BASE_PAYLOAD["client_name"], "client_address": ADDRESS,
        "start_date": date, "end_date": date, "duration_mins": 45, "limit": 48,
    }
    with db.SessionLocal() as session:
        total_offers = session.query(InviteSlotOfferDB).count()

    legacy = api_client.post(LEGACY_PATH, json=LEGACY_PAYLOAD)
    assert legacy.status_code == 200, legacy.text
    with db.SessionLocal() as session:
        assert session.query(InviteSlotOfferDB).count() == total_offers

    single_day = api_client.post(SLOTS_PATH, json=SLOT_PAYLOAD)
    canonical = api_client.post(RANGE_PATH, json=range_payload)
    assert single_day.status_code == canonical.status_code == 200
    legacy_slots = legacy.json()["available_slots"]
    day_slots, range_slots = single_day.json()["slots"], canonical.json()["slots"]
    intervals = [(slot["start_iso"], slot["end_iso"]) for slot in legacy_slots]
    assert intervals
    for slots in (day_slots, range_slots):
        assert [(slot["start_iso"], slot["end_iso"]) for slot in slots] == intervals
        assert_public_payload_safe(slots)
    with db.SessionLocal() as session:
        assert session.query(InviteSlotOfferDB).count() == total_offers + len(day_slots) + len(range_slots)
    assert geocode.call_count == 3


def test_compatibility_windows_require_the_whole_lesson_and_keep_the_original_window_labels(api_client):
    window = {"id": "narrow", "days": ["Thu"], "start_time": "14:00", "end_time": "14:30"}
    result = api_client.post(SLOTS_PATH, json={**SLOT_PAYLOAD, "windows": [window]})
    assert result.status_code == 200, result.text
    assert result.json()["slots"] == []
    assert result.json()["unavailable_windows"] == [{"id": "narrow", "label": "Thu 14:00-14:30"}]


def test_compatibility_windows_accept_unpadded_hours_and_repeated_weekdays(api_client):
    window = {"id": "morning", "days": ["Thu", "Thu"], "start_time": "8:00", "end_time": "13:00"}
    response = api_client.post(SLOTS_PATH, json={**SLOT_PAYLOAD, "windows": [window]})
    assert response.status_code == 200, response.text
    assert response.json()["slots"]


@pytest.mark.parametrize("weekday_active", [True, False], ids=["one-active-group", "no-active-groups"])
def test_compatibility_search_handles_cleared_day_groups(api_client, monkeypatch, weekday_active):
    _connect()
    query = Mock(return_value=CalendarBusySnapshot("verified", ()))
    _mock_google(monkeypatch, query)
    windows = [
        {"id": "weekday", "days": ["Thu"] if weekday_active else [], "start_time": "08:00", "end_time": "13:00"},
        {"id": "weekend", "days": [], "start_time": "10:00", "end_time": "14:00"},
    ]
    response = api_client.post(SLOTS_PATH, json={**SLOT_PAYLOAD, "windows": windows})
    assert response.status_code == 200, response.text
    payload = response.json()
    if weekday_active:
        assert payload["slots"]
        query.assert_called_once()
    else:
        assert payload["slots"] == []
        assert [window["id"] for window in payload["unavailable_windows"]] == ["weekday", "weekend"]
        query.assert_not_called()


def test_compatibility_facility_alias_keeps_its_own_offer(api_client, monkeypatch):
    envelope = api_client.get(f"/api/public/client-invites/{INVITE}").json()
    facility = envelope["service_location"]
    configured = load_provider_configuration("inst_001").service_location
    assert configured is not None
    assert facility == {"address": configured.address}
    monkeypatch.setattr(tools.routing_provider, "geocode", lambda _address: (configured.lat, configured.lng))
    searches = [
        api_client.post(SLOTS_PATH, json={**BASE_PAYLOAD, "location": {"address": "facility"}}),
        api_client.post(SLOTS_PATH, json={**BASE_PAYLOAD, "location": {"address": facility["address"]}}),
    ]
    for response in searches:
        assert response.status_code == 200, response.text

    at_facility = searches[0].json()["slots"][0]
    at_home = next(slot for slot in searches[1].json()["slots"] if slot["start_iso"] == at_facility["start_iso"])
    assert at_facility["id"] != at_home["id"]
    selected = api_client.post(
        f"/api/public/client-invites/{INVITE}/lesson-requests", json={"slot_id": at_facility["id"]},
    )
    assert selected.status_code == 200, selected.text
    with db.SessionLocal() as session:
        request = session.query(LessonRequestDB).filter_by(request_token=selected.json()["id"]).one()
        assert request.location_type == "facility"
        assert request.client_address == facility["address"]


def test_legacy_weekly_search_gives_a_one_time_recovery_without_creating_offers(api_client, monkeypatch):
    _connect()
    factory = _mock_google(monkeypatch, Mock(return_value=CalendarBusySnapshot("verified", ())))
    with db.SessionLocal() as session:
        total_offers = session.query(InviteSlotOfferDB).count()
    response = api_client.post(SLOTS_PATH, json={**SLOT_PAYLOAD, "recurrence": "weekly"})
    assert response.status_code == 400
    assert response.json()["error"] == {
        "code": "UNSUPPORTED_RECURRENCE",
        "message": "Weekly availability search is unavailable. Choose One time and try again.",
    }
    factory.assert_not_called()
    with db.SessionLocal() as session:
        assert session.query(InviteSlotOfferDB).count() == total_offers
    recovered = api_client.post(SLOTS_PATH, json=SLOT_PAYLOAD)
    assert recovered.status_code == 200
    assert recovered.json()["slots"]


def test_invalid_invite_never_reaches_calendar(api_client, monkeypatch):
    build_source = Mock(side_effect=AssertionError("Invalid invite reached calendar"))
    monkeypatch.setattr("app.routes.public.google_calendar_availability_source", build_source)
    response = api_client.post("/api/public/client-invites/unknown-invite/slots", json=SLOT_PAYLOAD)
    assert response.status_code == 404
    build_source.assert_not_called()


@pytest.mark.parametrize(("path", "payload"), [
    (SLOTS_PATH, SLOT_PAYLOAD),
    (LEGACY_PATH, LEGACY_PAYLOAD),
])
def test_inflight_invite_revocation_stops_calendar_search(api_client, monkeypatch, path, payload):
    _connect()

    def query_busy(**kwargs):
        with db.SessionLocal.begin() as session:
            invite = session.get(InviteTokenDB, INVITE)
            invite.revoked_at = datetime.now(timezone.utc).replace(tzinfo=None)
        return CalendarBusySnapshot("verified", ())

    query = Mock(side_effect=query_busy)
    _mock_google(monkeypatch, query)
    with db.SessionLocal() as session:
        total_offers = session.query(InviteSlotOfferDB).count()

    response = api_client.post(path, json=payload)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "INVITE_NOT_FOUND"
    query.assert_called_once()
    with db.SessionLocal() as session:
        assert session.query(InviteSlotOfferDB).count() == total_offers


@pytest.mark.parametrize("path,payload", [
    (SLOTS_PATH, SLOT_PAYLOAD),
    (LEGACY_PATH, LEGACY_PAYLOAD),
    (RANGE_PATH, {**RANGE_PAYLOAD, "client_address": ADDRESS, "is_instructor_facility": False}),
])
@pytest.mark.parametrize("field,status,code", [
    ("revoked_at", 404, "INVITE_NOT_FOUND"),
    ("expires_at", 410, "INVITE_EXPIRED"),
])
def test_public_search_rechecks_invite_before_calendar_io(api_client, monkeypatch, path, payload, field, status, code):
    _set_range_clock(monkeypatch, "2026-08-20T05:00:00+00:00")
    _connect()
    factory = _mock_google(monkeypatch, Mock(return_value=CalendarBusySnapshot("verified", ())))
    geocode = tools.routing_provider.geocode

    def invalidate_during_geocoding(address):
        with db.SessionLocal.begin() as session:
            setattr(session.get(InviteTokenDB, INVITE), field, datetime(2025, 1, 1))
        return geocode(address)

    monkeypatch.setattr(tools.routing_provider, "geocode", invalidate_during_geocoding)
    with db.SessionLocal() as session:
        total_offers = session.query(InviteSlotOfferDB).count()
    response = api_client.post(path, json=payload)

    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
    factory.assert_not_called()
    with db.SessionLocal() as session:
        assert session.query(InviteSlotOfferDB).count() == total_offers


@pytest.mark.parametrize("interruption", [KeyboardInterrupt, asyncio.CancelledError])
def test_shared_public_search_releases_its_source_on_calendar_interruption(api_client, monkeypatch, interruption):
    _connect()
    query = Mock(side_effect=interruption())
    _mock_google(monkeypatch, query)
    invite = resolve_invite(INVITE)
    request = PublicAvailabilitySearchRequest.model_validate(LEGACY_PAYLOAD)
    with _invite_calendar_builder(api_client.app.state, invite) as builder:
        with pytest.raises(interruption) as captured:
            client_invites.search_legacy_public_availability(invite, request, build_calendar_source=builder)
    query.assert_called_once()
    assert "query_calendar_busy_snapshot" in _check_calendar_source_traceback(captured.value)


@pytest.mark.parametrize("target,line_fragment,provider_timeout", [
    (availability_search._read_busy_periods, "start = min(", False),
    (availability_search._read_busy_periods, "return periods", False),
    (tools.query_scheduling_calendar, "try:", False),
    (tools.query_scheduling_calendar, "query_handoff = source_handoff.copy()", False),
    (tools.query_scheduling_calendar, "try: _clear_optional_calendar_busy_source_handoff(", False),
    (availability_search.search_one_time_availability, "try: source_handoff.clear()", False),
    (availability_search.search_one_time_availability, "try: source_handoff.clear()", True),
    (client_invites._evaluate_invite_availability, "        pass", True),
])
@pytest.mark.parametrize("interruption", [KeyboardInterrupt, asyncio.CancelledError])
def test_public_calendar_source_is_released_at_scheduling_boundaries(
    api_client, monkeypatch, target, line_fragment, provider_timeout, interruption,
):
    _connect()
    query = Mock(
        side_effect=ExternalCalendarTimeout() if provider_timeout else None,
        return_value=CalendarBusySnapshot("verified", ()),
    )
    _mock_google(monkeypatch, query)
    lines, first_line = inspect.getsourcelines(target)
    target_line = first_line + next(i for i, line in enumerate(lines) if line_fragment in line)
    invite = resolve_invite(INVITE)
    request = PublicAvailabilitySearchRequest.model_validate(LEGACY_PAYLOAD)
    interrupted = False

    def interrupt(frame, event, _arg):
        nonlocal interrupted
        if event == "line" and frame.f_code is target.__code__ and frame.f_lineno == target_line:
            interrupted = True
            raise interruption()
        return interrupt

    def run_interrupted_search():
        with _invite_calendar_builder(api_client.app.state, invite) as builder:
            try:
                sys.settrace(interrupt)
                with pytest.raises(interruption) as captured:
                    client_invites.search_legacy_public_availability(invite, request, build_calendar_source=builder)
            finally:
                sys.settrace(None)
        return captured.value

    # The trace hook can interrupt Python's own exception bookkeeping. Keep it off the test runner thread.
    with ThreadPoolExecutor(max_workers=1) as worker:
        error = worker.submit(run_interrupted_search).result(timeout=10)
    assert interrupted
    assert error.__cause__ is None
    assert error.__context__ is None
    frames = _check_calendar_source_traceback(error)
    if provider_timeout:
        query.assert_called_once()
        assert target.__name__ not in frames
    else:
        assert target.__name__ in frames


def _check_calendar_source_traceback(error):
    def contains_source(value):
        if isinstance(value, GoogleCalendarAvailabilitySource):
            return True
        if isinstance(value, tools._OneShotCalendarBusySource):
            return contains_source(value._source_handoff)
        if isinstance(value, (list, tuple)):
            return any(contains_source(item) for item in value)
        return False

    names = set()
    current = error.__traceback__
    while current is not None:
        frame = current.tb_frame
        if "/app/" in frame.f_code.co_filename:
            assert not any(contains_source(value) for value in frame.f_locals.values())
            names.add(frame.f_code.co_name)
        current = current.tb_next
    return names


def test_legacy_instructor_without_an_account_keeps_working(api_client, monkeypatch):
    factory = _mock_google(monkeypatch, Mock())
    with db.SessionLocal.begin() as session:
        account = session.query(ProviderAccountDB).filter_by(instructor_id="inst_001").one()
        session.delete(account)

    response = api_client.post(SLOTS_PATH, json=SLOT_PAYLOAD)

    assert response.status_code == 200, response.text
    assert response.json()["slots"]
    factory.assert_not_called()


def test_legacy_invite_search_retries_without_waiting_for_instructor_lock(api_client):
    with db.SessionLocal.begin() as session:
        account = session.query(ProviderAccountDB).filter_by(instructor_id="inst_001").one()
        session.delete(account)

    with ThreadPoolExecutor(max_workers=1) as worker:
        with db.SessionLocal.begin() as session:
            session.query(InstructorDB).filter_by(id="inst_001").with_for_update().one()
            response = worker.submit(api_client.post, SLOTS_PATH, json=SLOT_PAYLOAD).result(timeout=5)

    assert response.status_code == 503
    assert response.json() == UNAVAILABLE


def test_offer_invite_lock_allows_notification_foreign_key_check(migrated_postgres_db):
    with db.SessionLocal.begin() as offers:
        require_active_invite(offers, INVITE, instructor_id="inst_001", lock=True)
        with db.SessionLocal.begin() as notification:
            notification.query(InviteTokenDB).filter_by(token=INVITE).with_for_update(
                read=True, key_share=True, nowait=True
            ).one()


@pytest.mark.parametrize(("path", "payload"), [(SLOTS_PATH, SLOT_PAYLOAD), (LEGACY_PATH, LEGACY_PAYLOAD)])
@pytest.mark.parametrize("empty_result", [False, True], ids=["result", "empty-result"])
def test_invite_search_retries_if_calendar_is_enabled_during_legacy_search(
    api_client, monkeypatch, path, payload, empty_result
):
    with db.SessionLocal.begin() as session:
        account = session.query(ProviderAccountDB).filter_by(instructor_id="inst_001").one()
        session.delete(account)
        total_offers = session.query(InviteSlotOfferDB).count()
    find = tools.slots_for_working_day

    def provision_after_search(*args, **kwargs):
        slots = find(*args, **kwargs)
        seed_demo_provider_account()
        _connect()
        return [] if empty_result else slots

    monkeypatch.setattr(tools, "slots_for_working_day", provision_after_search)

    response = api_client.post(path, json=payload)

    assert response.status_code == 503
    assert response.json() == UNAVAILABLE
    with db.SessionLocal() as session:
        assert session.query(InviteSlotOfferDB).count() == total_offers


def test_single_day_public_search_rejects_a_changed_calendar_generation(api_client, monkeypatch):
    _connect()
    query = Mock(return_value=CalendarBusySnapshot("verified", ()))
    _mock_google(monkeypatch, query)
    find_slots = tools.slots_for_working_day

    def find_slots_with_reconnect(provider, requested_date, *args, **kwargs):
        slots = find_slots(provider, requested_date, *args, **kwargs)
        if requested_date.isoformat() == "2026-08-20":
            _connect()
        return slots

    monkeypatch.setattr(tools, "slots_for_working_day", find_slots_with_reconnect)
    with db.SessionLocal() as session:
        total_offers = session.query(InviteSlotOfferDB).count()

    response = api_client.post(SLOTS_PATH, json=SLOT_PAYLOAD)

    assert response.status_code == 503
    assert response.json() == UNAVAILABLE
    with db.SessionLocal() as session:
        assert session.query(InviteSlotOfferDB).count() == total_offers


@pytest.mark.parametrize("path,payload", [(SLOTS_PATH, SLOT_PAYLOAD), (RANGE_PATH, RANGE_PAYLOAD)])
def test_public_search_rolls_back_offers_if_calendar_changes_during_save(api_client, monkeypatch, path, payload):
    _connect()
    _mock_google(monkeypatch, Mock(return_value=CalendarBusySnapshot("verified", ())))
    _set_range_clock(monkeypatch, "2026-12-01T01:00:00+00:00")
    upsert = client_invites._upsert_slot_offer
    replaced = False

    def upsert_with_reconnect(*args, **kwargs):
        nonlocal replaced
        upsert(*args, **kwargs)
        if not replaced:
            _connect()
            replaced = True

    monkeypatch.setattr(client_invites, "_upsert_slot_offer", upsert_with_reconnect)
    with db.SessionLocal() as session:
        total_offers = session.query(InviteSlotOfferDB).count()

    response = api_client.post(path, json=payload)

    assert replaced
    assert response.status_code == 503
    assert response.json() == UNAVAILABLE
    with db.SessionLocal() as session:
        assert session.query(InviteSlotOfferDB).count() == total_offers


@pytest.mark.parametrize("provisioned", [False, True], ids=["legacy", "connected"])
def test_public_calendar_busy_limit_rejects_without_calling_google(api_client, monkeypatch, provisioned):
    if provisioned:
        _connect()
    else:
        with db.SessionLocal.begin() as session:
            account = session.query(ProviderAccountDB).filter_by(instructor_id="inst_001").one()
            session.delete(account)
    factory = _mock_google(monkeypatch, Mock())
    claim = Mock(side_effect=AssertionError("Capacity limit should run before calendar lifecycle locks"))
    monkeypatch.setattr(availability_search, "claim_google_calendar_availability_fence", claim)
    permits = api_client.app.state.public_calendar_reads
    for _ in range(4):
        assert permits.acquire(blocking=False)
    try:
        response = api_client.post(SLOTS_PATH, json=SLOT_PAYLOAD)
    finally:
        for _ in range(4):
            permits.release()
    assert response.status_code == 503
    assert response.json() == UNAVAILABLE
    factory.assert_not_called()
    claim.assert_not_called()
