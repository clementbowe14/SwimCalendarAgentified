from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event, text

from app import api_services, availability_search, client_invites, db, timezones, tools
from app.api_schemas import CoachLessonRequestAlternativesRequest
from app.calendar_connections import replace_google_calendar_connection
from app.calendar_credentials import CalendarCredentialCipher
from app.calendar_connection_access import EXPECTED_CALENDAR_INSTRUCTOR_HEADER
from app.external_calendar import CalendarBusyInterval, CalendarBusySnapshot
from app.google_calendar_busy_source_factory import GoogleCalendarBusySourceFactory
from app.models import (
    AppointmentDB, ClientAvailabilityWindowDB, InviteSlotOfferDB, InviteTokenDB, LessonRequestDB, ProviderAccountDB,
    NotificationEventDB, RouteEstimateDB,
)
from app.routing_cache import CachingRoutingProvider, DatabaseRouteEstimateCache
from tests.db_test_utils import TEST_DATABASE_URL


INVITE = f"/api/public/client-invites/{db.SOFIA_INVITE_TOKEN}"
COACH = "/api/coach/lesson-requests"
EXPECTED_OWNER = {EXPECTED_CALENDAR_INSTRUCTOR_HEADER: "inst_001"}


@pytest.fixture()
def next_tuesday(monkeypatch):
    today = datetime.now(timezones.get_zone("America/Chicago")).date()
    tuesday = today + timedelta(days=(1 - today.weekday()) % 7 or 7)
    search = partial(
        availability_search.search_one_time_availability,
        now=timezones.parse_local_date_time(tuesday, "08:00", "America/Chicago"),
    )
    monkeypatch.setattr(client_invites, "search_one_time_availability", search)
    monkeypatch.setattr(api_services, "search_one_time_availability", search)
    return tuesday


def _offer_request(client, tuesday, days, *, address=None):
    response = client.post(f"{INVITE}/availability/search", json={
        "client_name": "Availability Test",
        "duration_mins": 45,
        "is_instructor_facility": address is None,
        "client_address": address,
        "start_date": tuesday.isoformat(),
        "end_date": tuesday.isoformat(),
        **(
            {"windows": [{"days": days, "start_time": "14:00", "end_time": "14:45"}] if days else []}
            if days is not None else {}
        ),
    })
    assert response.status_code == 200, response.text
    return response.json()["slots"][0]


def _submit_request(client, slot_id):
    created = client.post(f"{INVITE}/lesson-requests", json={"slot_id": slot_id})
    assert created.status_code == 200, created.text
    return created.json()["id"]


def _search(client, token):
    return client.post(f"{COACH}/{token}/alternatives/search", headers=EXPECTED_OWNER, json={})


def _publish(client, token, option_ids):
    return client.post(f"{COACH}/{token}/alternatives", json={"slot_ids": option_ids})


def _mock_connected_calendar(monkeypatch, query):
    cipher = CalendarCredentialCipher(active_key_id="fixture", keys={"fixture": b"k" * 32})
    with db.SessionLocal.begin() as session:
        account_id = session.query(ProviderAccountDB.id).filter_by(instructor_id="inst_001").scalar()
        replace_google_calendar_connection(
            session, account_id=account_id, refresh_token="synthetic-test-token",
            cipher=cipher, now=datetime.now(timezones.UTC),
        )
    monkeypatch.setattr(
        GoogleCalendarBusySourceFactory, "create_for",
        Mock(return_value=SimpleNamespace(query_busy_periods=query)),
    )


def test_request_specific_options_respect_client_windows_and_cannot_cross_requests(
    authenticated_api_client, monkeypatch, next_tuesday, assert_public_payload_safe,
):
    client = authenticated_api_client
    original = _offer_request(client, next_tuesday, ["tuesday", "wednesday", "thursday"])
    another = _offer_request(client, next_tuesday, ["tuesday"])
    assert original["start_iso"] == another["start_iso"]
    assert original["id"] != another["id"]
    request_token = _submit_request(client, original["id"])
    other_token = _submit_request(client, another["id"])
    wednesday = next_tuesday + timedelta(days=1)
    busy_start = timezones.parse_local_date_time(wednesday, "14:00", "America/Chicago")
    busy = CalendarBusyInterval(busy_start, busy_start + timedelta(minutes=45))
    query = Mock(return_value=CalendarBusySnapshot("verified", (busy,)))
    _mock_connected_calendar(monkeypatch, query)

    response = _search(client, request_token)
    assert response.status_code == 200, response.text
    options = response.json()
    assert (options["id"], options["timezone"], options["client_availability_known"]) == (
        request_token, "America/Chicago", True,
    )
    assert len(options["slots"]) == 4
    start_times = [datetime.fromisoformat(slot["start_time"]) for slot in options["slots"]]
    assert [value.date() for value in start_times] == [
        next_tuesday + timedelta(days=2),
        next_tuesday + timedelta(days=7),
        next_tuesday + timedelta(days=8),
        next_tuesday + timedelta(days=9),
    ]
    assert {value.strftime("%H:%M") for value in start_times} == {"14:00"}
    assert all(slot["evidence"] and slot["target_location"]["is_instructor_facility"] for slot in options["slots"])
    ids = [slot["id"] for slot in options["slots"]]
    query.assert_called()
    assert client.post(f"{INVITE}/lesson-requests", json={"slot_id": ids[0]}).status_code == 404
    assert _publish(client, other_token, ids[:2]).status_code == 409
    assert client.get(f"/api/public/lesson-requests/{request_token}").json()["alternative_slots"] == []

    response = _publish(client, request_token, ids[:2])
    assert response.status_code == 200, response.text
    public_path = f"/api/public/lesson-requests/{request_token}"
    waiting = client.get(public_path).json()
    assert waiting["status"] == "needs_new_times"
    assert [slot["start_iso"] for slot in waiting["alternative_slots"]] == [value.isoformat() for value in start_times[:2]]
    assert_public_payload_safe(waiting)
    selected = waiting["alternative_slots"][1]
    selection = client.post(f"{public_path}/select-alternative", json={"slot_id": selected["id"]})
    assert selection.status_code == 200, selection.text
    assert selection.json()["status"] == "requested"
    with db.SessionLocal() as session:
        request = session.query(LessonRequestDB).filter_by(request_token=request_token).one()
        assert request.original_slot_offer_id == selected["id"]
        assert request.client_availability_windows[0]["days"] == ["tuesday", "wednesday", "thursday"]
        assert session.query(AppointmentDB.id).filter_by(request_id=request.id).count() == 0
    repeated = _search(client, request_token)
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["client_availability_known"] is True


def test_publish_rechecks_connected_calendar_without_changing_the_request(
    authenticated_api_client, monkeypatch, next_tuesday,
):
    client = authenticated_api_client
    request_token = _submit_request(client, _offer_request(client, next_tuesday, ["tuesday", "thursday"])["id"])
    query = Mock(return_value=CalendarBusySnapshot("verified", ()))
    _mock_connected_calendar(monkeypatch, query)
    search = _search(client, request_token)
    assert search.status_code == 200, search.text
    option = search.json()["slots"][0]
    start, end = (datetime.fromisoformat(option[key]) for key in ("start_time", "end_time"))
    query.return_value = CalendarBusySnapshot("verified", (CalendarBusyInterval(start, end),))

    failed = _publish(client, request_token, [option["id"]])
    assert failed.status_code == 409, failed.text
    assert failed.json()["error"]["code"] == "SCHEDULING_CONFLICT"
    status = client.get(f"/api/public/lesson-requests/{request_token}").json()
    assert status["status"] == "requested"
    assert status["alternative_slots"] == []


def test_publish_owns_one_write_transaction_for_the_batch_and_outbox(
    authenticated_api_client, monkeypatch, next_tuesday,
):
    client = authenticated_api_client
    sessions = []

    def query_calendar(**_kwargs):
        assert not any(session.in_transaction() for session in sessions)
        return CalendarBusySnapshot("verified", ())

    calendar = Mock(side_effect=query_calendar)
    _mock_connected_calendar(monkeypatch, calendar)
    monkeypatch.setattr(tools.routing_provider, "geocode", Mock(return_value=(30.28, -97.75)))
    original = _offer_request(client, next_tuesday, ["tuesday", "thursday"], address="450 North Blvd, Austin, TX")
    token = _submit_request(client, original["id"])
    options = _search(client, token)
    assert options.status_code == 200, options.text
    first = _publish(client, token, [options.json()["slots"][0]["id"]])
    assert first.status_code == 200, first.text
    options = _search(client, token)
    assert options.status_code == 200, options.text
    selection = CoachLessonRequestAlternativesRequest(slot_ids=[options.json()["slots"][-1]["id"]])

    factory = db.SessionLocal
    marker = "alternative-publish-test"
    checkpoints = []

    def persisted_batch(session):
        request = session.query(LessonRequestDB).filter_by(request_token=token).one()
        offers = (
            session.query(InviteSlotOfferDB.id, InviteSlotOfferDB.expires_at)
            .filter_by(lesson_request_id=request.id).order_by(InviteSlotOfferDB.id).all()
        )
        outbox = session.query(NotificationEventDB.id).filter_by(logical_key=marker).count()
        return request.alternatives_sent_at, offers, outbox

    with factory.begin() as session:
        session.query(RouteEstimateDB).delete()
        before = persisted_batch(session)

    def before_commit(session):
        request = next((row for row in session.dirty if isinstance(row, LessonRequestDB)), None)
        if request is None:
            return  # The calendar fence owns a separate preflight read.
        session.add(NotificationEventDB(
            instructor_id=request.instructor_id, invite_token=request.invite_token,
            kind="invite", channel="email", logical_key=marker, status="skipped", failure_code="missing_recipient",
        ))
        session.flush()
        checkpoints.append(persisted_batch(session))
        assert checkpoints[-1][0] != before[0]
        assert checkpoints[-1][2] == 1
        with factory() as observer:
            assert persisted_batch(observer) == before
        if len(checkpoints) == 1:
            raise RuntimeError("simulated outbox failure")

    def owned_session():
        assert not any(session.in_transaction() for session in sessions)
        session = factory()
        event.listen(session, "before_commit", before_commit)
        sessions.append(session)
        return session

    cache = DatabaseRouteEstimateCache()
    read_cache = Mock(wraps=cache.get)
    monkeypatch.setattr(cache, "get", read_cache)
    monkeypatch.setattr(tools, "routing_provider", CachingRoutingProvider(tools.routing_provider, cache))
    calendar.reset_mock()
    publish = partial(
        api_services.request_alternatives_for_coach_lesson_request,
        "inst_001", token, selection,
        build_calendar_source=lambda: SimpleNamespace(query_busy_periods=calendar),
        session_factory=owned_session,
    )
    with monkeypatch.context() as isolated:
        global_factory = Mock(side_effect=AssertionError("Opened a session outside the publish factory"))
        isolated.setattr(db, "SessionLocal", global_factory)
        with pytest.raises(RuntimeError, match="simulated outbox failure"):
            publish()
        with factory() as observer:
            assert persisted_batch(observer) == before
        assert publish().status == "needs_alternatives"
        global_factory.assert_not_called()

    read_cache.assert_called()
    assert calendar.call_count == 2
    assert not any(session.in_transaction() for session in sessions)
    with factory() as observer:
        assert persisted_batch(observer) == checkpoints[-1]
        assert observer.query(RouteEstimateDB.id).count() == 0


def test_search_rechecks_invite_revocation_before_storing_options(authenticated_api_client, monkeypatch, next_tuesday):
    client = authenticated_api_client
    request_token = _submit_request(client, _offer_request(client, next_tuesday, ["tuesday", "thursday"])["id"])

    def revoke_during_calendar_read(**kwargs):
        with db.SessionLocal.begin() as session:
            session.get(InviteTokenDB, db.SOFIA_INVITE_TOKEN).revoked_at = datetime.utcnow()
        return CalendarBusySnapshot("verified", ())

    calendar = Mock(side_effect=revoke_during_calendar_read)
    _mock_connected_calendar(monkeypatch, calendar)
    response = _search(client, request_token)
    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "LESSON_REQUEST_NOT_FOUND"
    calendar.assert_called()
    with db.SessionLocal() as session:
        request = session.query(LessonRequestDB).filter_by(request_token=request_token).one()
        assert session.query(InviteSlotOfferDB.id).filter_by(lesson_request_id=request.id).count() == 0


@pytest.mark.parametrize("client_selects_first", [True, False])
def test_home_replacement_reuses_verified_coordinates_through_confirmation(
    authenticated_api_client, monkeypatch, next_tuesday, client_selects_first,
):
    client = authenticated_api_client
    address = "450 North Blvd, Austin, TX"
    location = (30.28, -97.75)
    monkeypatch.setattr(tools.routing_provider, "geocode", Mock(return_value=(30.30, -97.73)))
    original = _offer_request(client, next_tuesday, ["tuesday", "thursday"], address=address)
    request_token = _submit_request(client, original["id"])
    monkeypatch.setattr(tools.routing_provider, "geocode", Mock(return_value=location))
    response = _search(client, request_token)
    assert response.status_code == 200, response.text
    slot = response.json()["slots"][0]
    assert slot["target_location"]["address"] == address
    assert slot["target_location"]["is_instructor_facility"] is False
    geocode = Mock(side_effect=AssertionError("Use the server-issued coordinates for this offer."))
    monkeypatch.setattr(tools.routing_provider, "geocode", geocode)

    offered = _publish(client, request_token, [slot["id"]])
    assert offered.status_code == 200, offered.text
    public_path = f"/api/public/lesson-requests/{request_token}"
    selected = client.get(public_path).json()["alternative_slots"][0]
    if client_selects_first:
        selection = client.post(f"{public_path}/select-alternative", json={"slot_id": selected["id"]})
        assert selection.status_code == 200, selection.text
    confirmation = client.post(f"{COACH}/{request_token}/confirm", json={"slot_id": selected["id"]})
    assert confirmation.status_code == 200, confirmation.text
    geocode.assert_not_called()
    with db.SessionLocal() as session:
        appointment = session.get(AppointmentDB, confirmation.json()["appointment_ids"][0])
        assert appointment.location_address == address
        assert (appointment.lat, appointment.lng) == location


def test_historical_request_uses_linked_client_windows_when_available(authenticated_api_client, next_tuesday):
    client = authenticated_api_client
    request_token = "req_sofia_pending_0820"
    unknown = _search(client, request_token)
    assert unknown.status_code == 200, unknown.text
    assert unknown.json()["client_availability_known"] is False
    with db.SessionLocal.begin() as session:
        session.add(ClientAvailabilityWindowDB(
            id="thursday-window",
            client_id="client_sofia",
            instructor_id="inst_001",
            day_mask=1 << 3,
            start_time=time(14),
            end_time=time(14, 45),
        ))

    known = _search(client, request_token)
    assert known.status_code == 200, known.text
    assert known.json()["client_availability_known"] is True
    starts = [datetime.fromisoformat(slot["start_time"]) for slot in known.json()["slots"]]
    assert [start.date() for start in starts] == [
        next_tuesday + timedelta(days=2), next_tuesday + timedelta(days=9),
    ]
    assert all(start.time() == time(14) for start in starts)
    assert _publish(client, request_token, [unknown.json()["slots"][0]["id"]]).status_code == 409

    for days, saved_windows in ((None, None), ([], [])):
        new_request = _submit_request(client, _offer_request(client, next_tuesday, days)["id"])
        with db.SessionLocal() as session:
            record = session.query(LessonRequestDB).filter_by(request_token=new_request).one()
            assert record.client_availability_windows == saved_windows
        available = _search(client, new_request)
        assert available.status_code == 200, available.text
        assert available.json()["client_availability_known"] is True
        returned = [slot["start_time"] for slot in available.json()["slots"]]
        profile_times = [start.isoformat() for start in starts]
        if days is None:
            assert returned == profile_times
        else:
            assert set(returned) - set(profile_times)

    with db.SessionLocal.begin() as session:
        session.get(ClientAvailabilityWindowDB, "thursday-window").day_mask = 1 << 2
    stale_option = known.json()["slots"][0]
    stale = _publish(client, request_token, [stale_option["id"]])
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["code"] == "SCHEDULING_CONFLICT"
    active = client.get(f"/api/public/lesson-requests/{request_token}").json()
    assert active["status"] == "requested"
    assert active["alternative_slots"] == []


def test_a_published_replacement_expires_at_its_start(authenticated_api_client, next_tuesday):
    client = authenticated_api_client
    request_token = _submit_request(client, _offer_request(client, next_tuesday, ["tuesday", "thursday"])["id"])
    with db.SessionLocal.begin() as session:
        request = session.query(LessonRequestDB).filter_by(request_token=request_token).one()
        request.expires_at = datetime.utcnow() + timedelta(days=20)
    candidates = _search(client, request_token)
    assert candidates.status_code == 200, candidates.text
    option = candidates.json()["slots"][0]
    sent = _publish(client, request_token, [option["id"]])
    assert sent.status_code == 200, sent.text
    waiting = client.get(f"/api/public/lesson-requests/{request_token}").json()
    assert [choice["start_iso"] for choice in waiting["alternative_slots"]] == [option["start_time"]]
    with db.SessionLocal() as session:
        request = session.query(LessonRequestDB).filter_by(request_token=request_token).one()
        offer = session.get(InviteSlotOfferDB, waiting["alternative_slots"][0]["id"])
        assert offer.expires_at == offer.slot_start
        assert client_invites._current_alternative_offers(session, request, offer.slot_start) == []


@pytest.mark.parametrize("explicit", [False, True])
def test_a_selected_replacement_cannot_be_confirmed_after_its_start(
    authenticated_api_client, monkeypatch, next_tuesday, explicit,
):
    client = authenticated_api_client
    request_token = _submit_request(client, _offer_request(client, next_tuesday, ["tuesday", "thursday"])["id"])
    candidates = _search(client, request_token)
    assert candidates.status_code == 200, candidates.text
    option = candidates.json()["slots"][0]
    sent = _publish(client, request_token, [option["id"]])
    assert sent.status_code == 200, sent.text
    public_path = f"/api/public/lesson-requests/{request_token}"
    stored_choice = client.get(public_path).json()["alternative_slots"][0]
    selected = client.post(f"{public_path}/select-alternative", json={"slot_id": stored_choice["id"]})
    assert selected.status_code == 200, selected.text
    after_start = timezones.to_utc_storage(
        datetime.fromisoformat(option["start_time"]) + timedelta(minutes=1),
    )
    with db.SessionLocal.begin() as session:
        request = session.query(LessonRequestDB).filter_by(request_token=request_token).one()
        request.expires_at = after_start + timedelta(days=1)

    class AdvancedClock(datetime):
        @classmethod
        def utcnow(cls):
            return after_start

    monkeypatch.setattr(api_services, "datetime", AdvancedClock)
    body = {"slot_id": stored_choice["id"]} if explicit else {}
    confirmation = client.post(f"{COACH}/{request_token}/confirm", json=body)
    assert confirmation.status_code == 409, confirmation.text
    assert confirmation.json()["error"]["code"] == "SCHEDULING_CONFLICT"
    with db.SessionLocal() as session:
        request = session.query(LessonRequestDB).filter_by(request_token=request_token).one()
        assert request.status == "pending"
        assert session.query(AppointmentDB.id).filter_by(request_id=request.id).count() == 0


def test_initial_request_lookup_respects_the_search_budget(authenticated_api_client, monkeypatch, next_tuesday):
    client = authenticated_api_client
    request_token = _submit_request(client, _offer_request(client, next_tuesday, ["tuesday", "thursday"])["id"])
    monkeypatch.setattr(availability_search, "_SEARCH_SECONDS", 0.25)
    with db.engine.connect() as conn, ThreadPoolExecutor(max_workers=1) as pool:
        transaction = conn.begin()
        conn.execute(text("LOCK TABLE lesson_requests IN ACCESS EXCLUSIVE MODE"))
        try:
            pending = pool.submit(_search, client, request_token)
            response = pending.result(timeout=3)
        finally:
            transaction.rollback()
    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "AVAILABILITY_SEARCH_BUDGET_EXCEEDED"


def test_public_range_offers_cannot_be_published_as_request_bound_candidates(
    authenticated_api_client, next_tuesday,
):
    client = authenticated_api_client
    public_search = client.post(f"{INVITE}/availability/search", json={
        "client_name": "Availability Test",
        "duration_mins": 45,
        "is_instructor_facility": True,
        "start_date": next_tuesday.isoformat(),
        "end_date": next_tuesday.isoformat(),
        "windows": [{"days": ["tuesday"], "start_time": "14:00", "end_time": "16:00"}],
        "limit": 2,
    })
    assert public_search.status_code == 200, public_search.text
    original, unbound = public_search.json()["slots"]
    request_token = _submit_request(client, original["id"])
    response = _publish(client, request_token, [unbound["id"]])
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "ALTERNATIVE_SLOT_CONTEXT_MISMATCH"


def test_search_windows_survive_a_rejected_migration_downgrade(
    authenticated_api_client, monkeypatch, next_tuesday,
):
    client = authenticated_api_client
    original = _offer_request(client, next_tuesday, ["tuesday", "thursday"])
    token = _submit_request(client, original["id"])
    monkeypatch.setenv("SWIM_DATABASE_URL", TEST_DATABASE_URL)
    with pytest.raises(RuntimeError, match="saving client availability"):
        command.downgrade(Config("alembic.ini"), "20261128_0020")
    with db.SessionLocal() as session:
        offer = session.get(InviteSlotOfferDB, original["id"])
        lesson_request = session.query(LessonRequestDB).filter_by(request_token=token).one()
        assert offer.client_availability_windows == lesson_request.client_availability_windows == [
            {"days": ["tuesday", "thursday"], "start_time": "14:00", "end_time": "14:45"},
        ]
