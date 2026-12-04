from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import datetime as dt
from threading import Barrier
from unittest.mock import Mock

from alembic import command
from alembic.config import Config
from fastapi import HTTPException
from fastapi.testclient import TestClient
from icalendar import Calendar
import pytest
from sqlalchemy.orm import Session

from app import api_services, client_invites, db, timezones, tools
from app.api import create_app
from app.api_errors import ApiException
from app.api_schemas import (
    ClientInviteAlternativeSelectionRequest,
    CoachLessonRequestAlternativesRequest,
    CoachLessonRequestConfirmRequest,
)
from app.api_services import confirm_coach_lesson_request
from app.client_invites import select_client_lesson_request_alternative
from app.auth import (
    CSRF_HEADER_NAME,
    SESSION_COOKIE_NAME,
    authenticate_coach,
    provision_provider_account,
)
from app.dependencies import get_current_coach
from app.models import (
    AppointmentDB,
    InstructorDB,
    InviteSlotOfferDB,
    LessonRequestDB,
    NotificationEventDB,
    RouteEstimateDB,
)
from app.routing_cache import CachingRoutingProvider, DatabaseRouteEstimateCache
from app.routes import coach as coach_routes
from tests.db_test_utils import TEST_DATABASE_URL
from tests.public_contract_safety import CLIENT_INVITE_SLOT_KEYS


SEEDED_REQUEST_TOKEN = "req_sofia_pending_0820"
_today = dt.datetime.now(dt.timezone.utc).date()
_next_thursday = _today + dt.timedelta(days=(3 - _today.weekday()) % 7 or 7)
UPCOMING_THURSDAY = _next_thursday.isoformat()
UPCOMING_FRIDAY = (_next_thursday + dt.timedelta(days=1)).isoformat()


def test_coach_approves_pending_request_into_scheduled_appointment(
    authenticated_api_client,
    assert_public_payload_safe,
):
    api_client = authenticated_api_client
    locked_links = api_client.get(f"/api/public/lesson-requests/{SEEDED_REQUEST_TOKEN}/calendar-links")
    assert locked_links.status_code == 409
    assert locked_links.json()["error"]["code"] == "CALENDAR_LINKS_UNAVAILABLE"

    approval = api_client.post(f"/api/coach/lesson-requests/{SEEDED_REQUEST_TOKEN}/approve")

    assert approval.status_code == 200
    approval_payload = approval.json()
    assert approval_payload["id"] == SEEDED_REQUEST_TOKEN
    assert approval_payload["status"] == "approved"
    assert approval_payload["appointment_id"].startswith("app_")
    assert _appointment_ids(SEEDED_REQUEST_TOKEN) == [approval_payload["appointment_id"]]
    coach_ics = api_client.get(f"/api/coach/appointments/{approval_payload['appointment_id']}/calendar.ics")
    assert coach_ics.status_code == 200
    assert len(Calendar.from_ical(coach_ics.content).walk("VEVENT")) == 1

    schedule = api_client.get("/api/coach/schedule", params={"date": "2026-08-20"})
    assert approval_payload["appointment_id"] in {
        appointment["id"] for appointment in schedule.json()["appointments"]
    }

    public_status = api_client.get(f"/api/public/lesson-requests/{SEEDED_REQUEST_TOKEN}")
    assert public_status.status_code == 200
    assert public_status.json()["status"] == "confirmed"
    assert public_status.json()["confirmation"]["calendar_links"]["ics"].endswith(
        f"/calendar/{SEEDED_REQUEST_TOKEN}.ics"
    )
    assert_public_payload_safe(public_status.json())

    legacy_status = api_client.get(f"/api/public/requests/{SEEDED_REQUEST_TOKEN}")
    assert legacy_status.status_code == 200
    assert legacy_status.json()["status"] == "confirmed"
    assert_public_payload_safe(legacy_status.json())

    calendar_links = api_client.get(f"/api/public/lesson-requests/{SEEDED_REQUEST_TOKEN}/calendar-links")
    assert calendar_links.status_code == 200
    assert set(calendar_links.json()) == {"google", "apple", "ics", "google_events"}
    assert len(calendar_links.json()["google_events"]) == 1


def test_coach_request_approval_is_idempotent(authenticated_api_client):
    api_client = authenticated_api_client
    first = api_client.post(f"/api/coach/lesson-requests/{SEEDED_REQUEST_TOKEN}/approve")
    second = api_client.post(f"/api/coach/lesson-requests/{SEEDED_REQUEST_TOKEN}/approve")

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["appointment_id"] == second.json()["appointment_id"]
    assert _appointment_count_for_request(SEEDED_REQUEST_TOKEN) == 1


def test_confirmation_requires_an_appointment_linked_to_its_request(authenticated_api_client):
    with db.SessionLocal.begin() as session:
        other_appointment = session.get(AppointmentDB, "app_101")
        other_appointment.idempotency_key = f"lesson-request-confirm:{SEEDED_REQUEST_TOKEN}:0"

    response = authenticated_api_client.post(
        f"/api/coach/lesson-requests/{SEEDED_REQUEST_TOKEN}/confirm", json={},
    )

    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "SCHEDULING_CONFLICT"
    assert _request_status(SEEDED_REQUEST_TOKEN) == "pending"
    assert _appointment_count_for_request(SEEDED_REQUEST_TOKEN) == 0
    assert _notification_count(SEEDED_REQUEST_TOKEN) == 0


def test_canonical_confirm_returns_confirmed_with_ordered_appointment_ids(authenticated_api_client):
    api_client = authenticated_api_client
    before = _request_slot_state(SEEDED_REQUEST_TOKEN)

    response = api_client.post(f"/api/coach/lesson-requests/{SEEDED_REQUEST_TOKEN}/confirm", json={})

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "confirmed"
    assert payload["appointment_id"] == payload["appointment_ids"][0]
    assert len(payload["appointment_ids"]) == 1
    assert payload["calendar_links"]["ics"] == (
        f"/api/coach/appointments/{payload['appointment_id']}/calendar.ics"
    )
    assert len(payload["calendar_links"]["google_events"]) == 1
    assert _request_status(SEEDED_REQUEST_TOKEN) == "confirmed"
    assert _confirmed_slot_offer_id(SEEDED_REQUEST_TOKEN) is None
    assert _appointment_times(SEEDED_REQUEST_TOKEN) == [
        (before["slot_start"], before["slot_end"])
    ]
    with db.SessionLocal() as session:
        appointment = session.get(AppointmentDB, payload["appointment_id"])
        assert appointment.idempotency_key == f"lesson-request-confirm:{appointment.request_id}:0"

    handoff = api_client.get(
        f"/api/coach/appointments/{payload['appointment_id']}/calendar-links"
    )
    assert handoff.status_code == 200
    assert handoff.json() == payload["calendar_links"]
    coach_ics = api_client.get(payload["calendar_links"]["ics"])
    assert coach_ics.status_code == 200
    assert len(Calendar.from_ical(coach_ics.content).walk("VEVENT")) == 1


def test_confirmation_persistence_survives_handoff_generation_failure(
    authenticated_api_client,
    monkeypatch,
):
    monkeypatch.setattr(
        "app.api_services.get_coach_calendar_links",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("artifact failed")),
    )

    response = authenticated_api_client.post(
        f"/api/coach/lesson-requests/{SEEDED_REQUEST_TOKEN}/confirm",
        json={},
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "confirmed"
    assert response.json()["calendar_links"] is None
    assert _request_status(SEEDED_REQUEST_TOKEN) == "confirmed"
    assert _appointment_count_for_request(SEEDED_REQUEST_TOKEN) == 1


def test_cancelled_confirmation_retry_keeps_success_and_omits_handoff(authenticated_api_client):
    first = authenticated_api_client.post(
        f"/api/coach/lesson-requests/{SEEDED_REQUEST_TOKEN}/confirm",
        json={},
    )
    assert first.status_code == 200
    appointment_id = first.json()["appointment_id"]
    with db.SessionLocal() as session:
        session.get(AppointmentDB, appointment_id).status = "cancelled"
        session.commit()

    retry = authenticated_api_client.post(
        f"/api/coach/lesson-requests/{SEEDED_REQUEST_TOKEN}/confirm",
        json={},
    )

    assert retry.status_code == 200
    assert retry.json()["appointment_id"] == appointment_id
    assert retry.json()["calendar_links"] is None
    assert _request_status(SEEDED_REQUEST_TOKEN) == "confirmed"


def test_coach_request_approval_conflict_does_not_confirm_request(
    authenticated_api_client,
    assert_public_payload_safe,
):
    api_client = authenticated_api_client
    _add_conflicting_appointment(SEEDED_REQUEST_TOKEN)

    approval = api_client.post(f"/api/coach/lesson-requests/{SEEDED_REQUEST_TOKEN}/approve")

    assert approval.status_code == 409
    assert approval.json()["error"]["code"] == "SCHEDULING_CONFLICT"
    assert _appointment_count_for_request(SEEDED_REQUEST_TOKEN) == 0
    assert _validation_failure_code(SEEDED_REQUEST_TOKEN) == "SLOT_CONFLICT"

    public_status = api_client.get(f"/api/public/lesson-requests/{SEEDED_REQUEST_TOKEN}")
    assert public_status.status_code == 200
    assert public_status.json()["status"] == "requested"
    assert public_status.json()["confirmation"] is None
    assert_public_payload_safe(public_status.json())


def test_expired_request_actions_are_rejected(authenticated_api_client):
    api_client = authenticated_api_client
    _expire_request(SEEDED_REQUEST_TOKEN)

    for path in ("approve", "confirm", "alternatives", "decline"):
        body = {"slot_ids": ["slot_unused"]} if path == "alternatives" else {}
        kwargs = {} if path == "approve" else {"json": body}
        response = api_client.post(
            f"/api/coach/lesson-requests/{SEEDED_REQUEST_TOKEN}/{path}",
            **kwargs,
        )
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "LESSON_REQUEST_EXPIRED"


@pytest.mark.parametrize("body", [None, {}, {"slot_ids": []}, {"slot_ids": ["same", "same"]}, {
    "slot_ids": [f"slot_{index}" for index in range(6)],
}])
def test_coach_cannot_publish_empty_or_invalid_alternatives(authenticated_api_client, body):
    path = f"/api/coach/lesson-requests/{SEEDED_REQUEST_TOKEN}/alternatives"
    response = authenticated_api_client.post(path, **({"json": body} if body is not None else {}))
    assert response.status_code == 422, response.text
    assert _request_status(SEEDED_REQUEST_TOKEN) == "pending"
    assert _alternative_count(SEEDED_REQUEST_TOKEN) == 0


def test_coach_can_publish_multiple_alternatives_without_exposing_private_schedule(
    authenticated_api_client,
    assert_public_payload_safe,
):
    api_client = authenticated_api_client
    request_token, _, alternatives = _create_request_with_alternatives(api_client, alternative_count=2)
    public_status = api_client.get(f"/api/public/lesson-requests/{request_token}")
    assert public_status.status_code == 200
    assert public_status.json()["status"] == "needs_new_times"
    assert public_status.json()["alternative_slots"] == alternatives
    assert public_status.json()["confirmation"] is None
    assert_public_payload_safe(public_status.json())

    legacy_status = api_client.get(f"/api/public/requests/{request_token}")
    assert legacy_status.status_code == 200
    assert legacy_status.json()["status"] == "needs_new_times"
    assert_public_payload_safe(legacy_status.json())

    calendar_links = api_client.get(f"/api/public/lesson-requests/{request_token}/calendar-links")
    assert calendar_links.status_code == 409
    assert _appointment_count_for_request(request_token) == 0


def test_publishing_a_new_batch_retires_previous_choices_atomically(authenticated_api_client):
    api_client = authenticated_api_client
    request_token, _, previous = _create_request_with_alternatives(api_client, alternative_count=2)
    public_path = f"/api/public/lesson-requests/{request_token}"
    coach_path = f"/api/coach/lesson-requests/{request_token}/alternatives"
    candidates = _create_search_offer_ids(api_client)[1:3]
    invalid = api_client.post(coach_path, json={"slot_ids": [candidates[0], "slot_unknown"]})
    assert invalid.status_code == 409, invalid.text
    assert api_client.get(public_path).json()["alternative_slots"] == previous

    published = api_client.post(coach_path, json={"slot_ids": candidates, "message": "Updated options"})
    assert published.status_code == 200, published.text
    current = api_client.get(public_path).json()["alternative_slots"]
    assert len(current) == 2
    assert {option["id"] for option in current}.isdisjoint(option["id"] for option in previous)
    assert [option["start_iso"] for option in current] == [option["start_iso"] for option in previous]
    stale = api_client.post(f"{public_path}/select-alternative", json={"slot_id": previous[0]["id"]})
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "ALTERNATIVE_SELECTION_CONFLICT"
    assert api_client.get(public_path).json()["alternative_slots"] == current
    assert _appointment_count_for_request(request_token) == 0


@pytest.mark.parametrize("reader", ["client", "coach"])
def test_status_read_never_combines_alternative_batches(authenticated_api_client, monkeypatch, reader):
    request_token, _, original = _create_request_with_alternatives(
        authenticated_api_client, alternative_count=2,
    )
    slot_ids = _create_search_offer_ids(authenticated_api_client)[1:3]
    query = Session.query
    replaced = False

    def replace_batch_before_read(session, *entities, **kwargs):
        nonlocal replaced
        if len(entities) == 1 and entities[0] is InviteSlotOfferDB and not replaced:
            replaced = True
            api_services.request_alternatives_for_coach_lesson_request(
                "inst_001", request_token,
                CoachLessonRequestAlternativesRequest(slot_ids=slot_ids, message="Replacement batch"),
            )
        return query(session, *entities, **kwargs)

    def read_options():
        if reader == "client":
            result = authenticated_api_client.get(f"/api/public/lesson-requests/{request_token}")
            assert result.status_code == 200, result.text
            return result.json()["alternative_slots"]
        return next(
            row["alternative_slots"] for row in db.get_pending_lesson_requests_for_instructor("inst_001")
            if row["request_token"] == request_token
        )

    monkeypatch.setattr(Session, "query", replace_batch_before_read)
    assert [offer["id"] for offer in read_options()] == [offer["id"] for offer in original]
    assert replaced
    current = read_options()
    assert len(current) == 2
    assert {offer["id"] for offer in current}.isdisjoint(offer["id"] for offer in original)


def test_invalid_batch_is_rejected_before_any_candidate_is_routed(authenticated_api_client, monkeypatch):
    request_token, _, _ = _create_request_with_alternatives(authenticated_api_client, alternative_count=1)
    candidates = _create_search_offer_ids(authenticated_api_client)[1:3]
    with db.SessionLocal.begin() as session:
        session.get(InviteSlotOfferDB, candidates[1]).invite_token = db.DEMO_INVITE_TOKEN

    def reject_routing(*args, **kwargs):
        pytest.fail("Every candidate must pass context checks before any candidate is routed.")

    monkeypatch.setattr(api_services, "_validate_alternative_offer", reject_routing)
    response = authenticated_api_client.post(
        f"/api/coach/lesson-requests/{request_token}/alternatives", json={"slot_ids": candidates},
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "ALTERNATIVE_SLOT_CONTEXT_MISMATCH"


def test_expired_choices_are_hidden_and_have_a_refresh_error(authenticated_api_client):
    api_client = authenticated_api_client
    request_token, _, alternatives = _create_request_with_alternatives(api_client, alternative_count=1)
    public_path = f"/api/public/lesson-requests/{request_token}"
    _expire_offer(alternatives[0]["id"])

    status = api_client.get(public_path).json()
    assert status["status"] == "awaiting_alternatives"
    assert status["alternative_slots"] == []
    legacy = api_client.get(f"/api/public/requests/{request_token}")
    assert legacy.json()["status"] == "awaiting_alternatives"
    stale = api_client.post(f"{public_path}/select-alternative", json={"slot_id": alternatives[0]["id"]})
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "ALTERNATIVE_SELECTION_CONFLICT"


def test_started_legacy_offer_is_hidden_even_if_its_old_deadline_has_not_passed(authenticated_api_client):
    client = authenticated_api_client
    token, _, alternatives = _create_request_with_alternatives(client, alternative_count=1)
    slot_id = alternatives[0]["id"]
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    with db.SessionLocal.begin() as session:
        offer = session.get(InviteSlotOfferDB, slot_id)
        offer.slot_start, offer.slot_end = now - dt.timedelta(minutes=1), now + dt.timedelta(minutes=44)

    path = f"/api/public/lesson-requests/{token}"
    status = client.get(path).json()
    assert status["status"] == "awaiting_alternatives"
    assert status["alternative_slots"] == []
    selection = client.post(f"{path}/select-alternative", json={"slot_id": slot_id})
    assert selection.status_code == 409
    assert selection.json()["error"]["code"] == "ALTERNATIVE_SELECTION_CONFLICT"


def test_committed_block_hides_current_alternative_in_both_public_routes(authenticated_api_client):
    client = authenticated_api_client
    token, _, alternatives = _create_request_with_alternatives(client, alternative_count=1)
    slot_id = alternatives[0]["id"]
    deadline = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=15)
    blocker_id = "status-test-blocker"
    with db.SessionLocal.begin() as session:
        offer = session.get(InviteSlotOfferDB, slot_id)
        offer.expires_at = deadline.replace(tzinfo=None)
        blocker = AppointmentDB(
            id=blocker_id, instructor_id=offer.instructor_id,
            title="Unavailable", start_time=offer.slot_start, end_time=offer.slot_end,
            event_type="block", blocker_kind="unavailable", status="scheduled", is_break=False,
        )

    path = f"/api/public/lesson-requests/{token}"
    before_read = dt.datetime.now(dt.timezone.utc)
    offer_status = client.get(path).json()
    after_read = dt.datetime.now(dt.timezone.utc)
    assert offer_status["status"] == "needs_new_times"
    delay = dt.timedelta(milliseconds=offer_status["refresh_in_ms"])
    assert deadline - after_read <= delay <= deadline - before_read + dt.timedelta(milliseconds=1)
    with db.SessionLocal.begin() as session:
        session.add(blocker)

    waiting = client.get(path).json()
    assert waiting["status"] == "awaiting_alternatives"
    assert waiting["alternative_slots"] == []
    assert client.get(f"/api/public/requests/{token}").json()["status"] == "awaiting_alternatives"
    assert client.post(f"{path}/select-alternative", json={"slot_id": slot_id}).status_code in (400, 409)

    with db.SessionLocal.begin() as session:
        session.get(AppointmentDB, blocker_id).status = "cancelled"
    assert client.get(path).json()["alternative_slots"] == alternatives


def test_legacy_batches_with_unknown_membership_are_hidden_until_republished(authenticated_api_client):
    request_token, _, original = _create_request_with_alternatives(
        authenticated_api_client, alternative_count=2,
    )
    with db.SessionLocal.begin() as session:
        # Older sends recorded the request timestamp separately. They could
        # also reuse old offer IDs, so exact last-batch membership is unknown.
        request = session.query(LessonRequestDB).filter_by(request_token=request_token).one()
        request.alternatives_sent_at += dt.timedelta(microseconds=1)

    public_path = f"/api/public/lesson-requests/{request_token}"
    status = authenticated_api_client.get(public_path).json()
    assert status["status"] == "awaiting_alternatives"
    assert status["alternative_slots"] == []
    coach_request = next(
        row for row in db.get_pending_lesson_requests_for_instructor("inst_001")
        if row["request_token"] == request_token
    )
    assert coach_request["alternative_slots"] == []
    selection = authenticated_api_client.post(
        f"{public_path}/select-alternative", json={"slot_id": original[0]["id"]},
    )
    assert selection.status_code == 409
    assert selection.json()["error"]["code"] == "ALTERNATIVE_SELECTION_CONFLICT"

    slot_ids = _create_search_offer_ids(authenticated_api_client)[1:3]
    published = authenticated_api_client.post(
        f"/api/coach/lesson-requests/{request_token}/alternatives",
        json={"slot_ids": slot_ids, "message": "Current options"},
    )
    assert published.status_code == 200, published.text
    assert len(authenticated_api_client.get(public_path).json()["alternative_slots"]) == 2


def test_competing_client_selections_have_one_winner_and_replay_is_read_only(authenticated_api_client, monkeypatch):
    request_token, _, alternatives = _create_request_with_alternatives(
        authenticated_api_client, alternative_count=2,
    )
    barrier = Barrier(2)
    validation_barrier = Barrier(2)
    validate = client_invites._validate_offer_start

    def wait_for_both_checks(*args, **kwargs):
        validation_barrier.wait(timeout=5)
        return validate(*args, **kwargs)

    monkeypatch.setattr(client_invites, "_validate_offer_start", wait_for_both_checks)

    def select(slot):
        barrier.wait()
        selection = ClientInviteAlternativeSelectionRequest(
            slot_id=slot["id"], idempotency_key=f"selection:{slot['id']}",
        )
        try:
            result = select_client_lesson_request_alternative(request_token, selection)
            return 200, result.slot.id
        except ApiException as exc:
            return exc.status_code, exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = dict(pool.map(select, alternatives))

    assert set(results) == {200, 409}
    assert results[409] == "ALTERNATIVE_SELECTION_CONFLICT"
    winner = results[200]

    def reject_revalidation(*args, **kwargs):
        pytest.fail("Replaying an accepted choice should not revalidate the slot.")

    monkeypatch.setattr(client_invites, "_validate_offer_start", reject_revalidation)
    replay = authenticated_api_client.post(
        f"/api/public/lesson-requests/{request_token}/select-alternative",
        json={"slot_id": winner, "idempotency_key": f"selection:{winner}"},
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["status"] == "requested"
    assert replay.json()["slot"]["id"] == winner
    assert replay.json()["alternative_slots"] == []
    assert _appointment_count_for_request(request_token) == 0
    confirmation = authenticated_api_client.post(f"/api/coach/lesson-requests/{request_token}/confirm", json={})
    assert confirmation.status_code == 200, confirmation.text
    loser = next(offer["id"] for offer in alternatives if offer["id"] != winner)
    competing = authenticated_api_client.post(
        f"/api/public/lesson-requests/{request_token}/select-alternative", json={"slot_id": loser},
    )
    assert competing.status_code == 409
    assert competing.json()["error"]["code"] == "ALTERNATIVE_SELECTION_CONFLICT"


def test_replay_releases_request_lock_before_rendering_status(authenticated_api_client, monkeypatch):
    request_token, _, alternatives = _create_request_with_alternatives(
        authenticated_api_client, alternative_count=1,
    )
    selection = ClientInviteAlternativeSelectionRequest(slot_id=alternatives[0]["id"])
    select_client_lesson_request_alternative(request_token, selection)
    render_status = client_invites._lesson_request_response

    def verify_request_is_unlocked(token):
        # A retry must not occupy a connection while waiting for another
        # connection to build the returned status.
        with db.SessionLocal() as session:
            request = session.query(LessonRequestDB).filter_by(request_token=token).with_for_update(nowait=True).one()
            assert request.status == "pending"
        return render_status(token)

    monkeypatch.setattr(client_invites, "_lesson_request_response", verify_request_is_unlocked)
    assert select_client_lesson_request_alternative(request_token, selection).slot.id == selection.slot_id


def test_selection_verification_does_not_write_to_the_database_route_cache(authenticated_api_client, monkeypatch):
    request_token, _, alternatives = _create_request_with_alternatives(
        authenticated_api_client, alternative_count=1,
    )
    with db.SessionLocal() as session:
        routes_before = session.query(RouteEstimateDB.id).count()
    monkeypatch.setattr(
        tools, "routing_provider", CachingRoutingProvider(tools.routing_provider, DatabaseRouteEstimateCache()),
    )

    response = authenticated_api_client.post(
        f"/api/public/lesson-requests/{request_token}/select-alternative", json={"slot_id": alternatives[0]["id"]},
    )
    assert response.status_code == 200, response.text
    with db.SessionLocal() as session:
        assert session.query(RouteEstimateDB.id).count() == routes_before


def test_downgrade_preserves_confirmed_client_selection_replay(authenticated_api_client, monkeypatch):
    client = authenticated_api_client
    request_token, _, alternatives = _create_request_with_alternatives(client, alternative_count=1)
    public_path = f"/api/public/lesson-requests/{request_token}/select-alternative"
    selection = {"slot_id": alternatives[0]["id"]}
    assert client.post(public_path, json=selection).status_code == 200
    assert client.post(f"/api/coach/lesson-requests/{request_token}/confirm", json={}).status_code == 200

    # Exercise the earlier migration guard with an empty alternative email ledger.
    with db.SessionLocal.begin() as session:
        session.query(NotificationEventDB).filter_by(kind="alternatives").delete()
    monkeypatch.setenv("SWIM_DATABASE_URL", TEST_DATABASE_URL)
    with pytest.raises(RuntimeError, match="confirming a client-selected alternative"):
        command.downgrade(Config("alembic.ini"), "20261114_0019")

    replay = client.post(public_path, json=selection)
    assert replay.status_code == 200, replay.text
    assert replay.json()["status"] == "confirmed"
    assert replay.json()["slot"]["id"] == selection["slot_id"]


def test_alternatives_are_request_bound_and_client_can_select_one(
    authenticated_api_client,
    assert_public_payload_safe,
):
    api_client = authenticated_api_client
    slot_ids = _create_search_offer_ids(api_client)
    request = api_client.post(
        "/api/public/client-invites/invite_sofia_0826/lesson-requests",
        json={"slot_id": slot_ids[0]},
    )
    assert request.status_code == 200
    request_token = request.json()["id"]

    alternatives = api_client.post(
        f"/api/coach/lesson-requests/{request_token}/alternatives",
        json={"slot_ids": [slot_ids[1]], "message": "Try this later opening."},
    )

    assert alternatives.status_code == 200
    public_status = api_client.get(f"/api/public/lesson-requests/{request_token}")
    assert public_status.status_code == 200
    payload = public_status.json()
    assert payload["status"] == "needs_new_times"
    assert [slot["id"] for slot in payload["alternative_slots"]]
    assert set(payload["alternative_slots"][0]) == CLIENT_INVITE_SLOT_KEYS
    assert_public_payload_safe(payload)

    selection = api_client.post(
        f"/api/public/lesson-requests/{request_token}/select-alternative",
        json={"slot_id": payload["alternative_slots"][0]["id"]},
    )

    assert selection.status_code == 200
    assert selection.json()["status"] == "requested"
    assert selection.json()["slot"]["id"] == payload["alternative_slots"][0]["id"]
    assert_public_payload_safe(selection.json())


def test_public_alternatives_exclude_offers_from_another_invite_or_provider(authenticated_api_client):
    request_token, _, alternatives = _create_request_with_alternatives(
        authenticated_api_client, requested_date=UPCOMING_FRIDAY, alternative_count=3,
    )
    with db.SessionLocal.begin() as session:
        session.add(InstructorDB(
            id="inst_other", name="Other provider", main_address="10 Example Road", lat=30.25, lng=-97.75,
        ))
        session.flush()
        session.get(InviteSlotOfferDB, alternatives[1]["id"]).invite_token = db.DEMO_INVITE_TOKEN
        session.get(InviteSlotOfferDB, alternatives[2]["id"]).instructor_id = "inst_other"

    status = authenticated_api_client.get(f"/api/public/lesson-requests/{request_token}")
    assert status.status_code == 200, status.text
    assert status.json()["alternative_slots"] == [alternatives[0]]


def test_selected_alternative_identity_survives_snapshot_confirmation_and_public_status(
    authenticated_api_client,
):
    request_token, _, alternatives = _create_request_with_alternatives(
        authenticated_api_client,
        alternative_count=1,
    )
    selected = alternatives[0]

    selection = authenticated_api_client.post(
        f"/api/public/lesson-requests/{request_token}/select-alternative",
        json={"slot_id": selected["id"]},
    )
    assert selection.status_code == 200, selection.text

    snapshot = authenticated_api_client.get(
        "/api/coach/command-center/snapshot",
        params={"date": selected["start_iso"][:10]},
    )
    request_card = next(item for item in snapshot.json()["requests"] if item["id"] == request_token)
    assert request_card["requested_slot"]["id"] == selected["id"]
    assert selected["id"] in {item["id"] for item in request_card["alternative_slots"]}

    confirmation = authenticated_api_client.post(
        f"/api/coach/lesson-requests/{request_token}/confirm",
        json={"slot_id": selected["id"]},
    )
    assert confirmation.status_code == 200, confirmation.text
    payload = confirmation.json()
    expected = (_storage_time(selected["start_iso"]), _storage_time(selected["end_iso"]))
    assert payload["status"] == "confirmed"
    assert _appointment_times(request_token) == [expected]
    assert _confirmed_slot_offer_id(request_token) == selected["id"]

    public_status = authenticated_api_client.get(
        f"/api/public/lesson-requests/{request_token}"
    ).json()
    assert _storage_time(public_status["slot"]["start_iso"]) == expected[0]
    assert _storage_time(public_status["slot"]["end_iso"]) == expected[1]
    public_events = public_status["confirmation"]["calendar_links"]["google_events"]
    assert [
        (_storage_time(event["start_iso"]), _storage_time(event["end_iso"]))
        for event in public_events
    ] == [expected]


def test_selected_alternative_replays_explicit_and_omitted_without_duplicates(
    authenticated_api_client,
):
    request_token, _, alternatives = _create_request_with_alternatives(
        authenticated_api_client,
        alternative_count=1,
    )
    selected_id = alternatives[0]["id"]

    first = authenticated_api_client.post(
        f"/api/coach/lesson-requests/{request_token}/confirm",
        json={"slot_id": selected_id},
    )
    same_explicit = authenticated_api_client.post(
        f"/api/coach/lesson-requests/{request_token}/confirm",
        json={"slot_id": selected_id},
    )
    omitted = authenticated_api_client.post(
        f"/api/coach/lesson-requests/{request_token}/confirm",
        json={},
    )

    assert first.status_code == same_explicit.status_code == omitted.status_code == 200
    assert first.json()["appointment_ids"] == same_explicit.json()["appointment_ids"]
    assert first.json()["appointment_ids"] == omitted.json()["appointment_ids"]
    assert _appointment_count_for_request(request_token) == 1
    assert _notification_count(request_token) == 1


def test_selected_alternative_can_confirm_omitted_then_replay_explicit(
    authenticated_api_client,
):
    request_token, _, alternatives = _create_request_with_alternatives(
        authenticated_api_client,
        alternative_count=1,
    )
    selected = alternatives[0]
    selection = authenticated_api_client.post(
        f"/api/public/lesson-requests/{request_token}/select-alternative",
        json={"slot_id": selected["id"]},
    )
    assert selection.status_code == 200, selection.text

    first = authenticated_api_client.post(
        f"/api/coach/lesson-requests/{request_token}/confirm",
        json={},
    )
    second = authenticated_api_client.post(
        f"/api/coach/lesson-requests/{request_token}/confirm",
        json={"slot_id": selected["id"]},
    )

    assert first.status_code == second.status_code == 200
    assert first.json()["appointment_ids"] == second.json()["appointment_ids"]
    assert _confirmed_slot_offer_id(request_token) == selected["id"]
    assert _appointment_times(request_token) == [
        (_storage_time(selected["start_iso"]), _storage_time(selected["end_iso"]))
    ]


def test_different_explicit_alternative_replay_is_rejected_without_mutation(
    authenticated_api_client,
):
    request_token, _, alternatives = _create_request_with_alternatives(
        authenticated_api_client,
        alternative_count=2,
    )
    first = authenticated_api_client.post(
        f"/api/coach/lesson-requests/{request_token}/confirm",
        json={"slot_id": alternatives[0]["id"]},
    )
    before = _request_slot_state(request_token)
    appointment_ids = first.json()["appointment_ids"]

    conflicting = authenticated_api_client.post(
        f"/api/coach/lesson-requests/{request_token}/confirm",
        json={"slot_id": alternatives[1]["id"]},
    )

    assert first.status_code == 200
    assert conflicting.status_code == 409
    assert conflicting.json()["error"]["code"] == "LESSON_REQUEST_CONFIRM_CONFLICT"
    assert _request_slot_state(request_token) == before
    assert _appointment_ids(request_token) == appointment_ids
    assert _notification_count(request_token) == 1


def test_selected_expired_alternative_remains_confirmable_until_request_expiry(
    authenticated_api_client,
):
    request_token, _, alternatives = _create_request_with_alternatives(
        authenticated_api_client,
        alternative_count=1,
    )
    selected = alternatives[0]
    selection = authenticated_api_client.post(
        f"/api/public/lesson-requests/{request_token}/select-alternative",
        json={"slot_id": selected["id"]},
    )
    assert selection.status_code == 200, selection.text
    _expire_offer(selected["id"])

    confirmation = authenticated_api_client.post(
        f"/api/coach/lesson-requests/{request_token}/confirm",
        json={"slot_id": selected["id"]},
    )

    assert confirmation.status_code == 200, confirmation.text
    assert _appointment_times(request_token) == [
        (_storage_time(selected["start_iso"]), _storage_time(selected["end_iso"]))
    ]


def test_guarded_confirmation_rechecks_the_displayed_slot_under_the_request_lock(
    authenticated_api_client, monkeypatch,
):
    client = authenticated_api_client
    original, *alternatives = _create_search_offer_ids(client)
    created = client.post(
        f"/api/public/client-invites/{db.SOFIA_INVITE_TOKEN}/lesson-requests", json={"slot_id": original},
    )
    assert created.status_code == 200, created.text
    request_token = created.json()["id"]
    prepare_calendar = api_services._prepare_confirmation_calendar
    selected_id = None

    def choose_during_confirmation_preflight(*args, **kwargs):
        nonlocal selected_id
        calendar = prepare_calendar(*args, **kwargs)
        api_services.request_alternatives_for_coach_lesson_request(
            "inst_001", request_token, CoachLessonRequestAlternativesRequest(slot_ids=alternatives[:2]),
        )
        offered = client_invites.get_client_lesson_request_status(request_token).alternative_slots[0]
        selected = select_client_lesson_request_alternative(
            request_token, ClientInviteAlternativeSelectionRequest(slot_id=offered.id),
        )
        selected_id = selected.slot.id
        return calendar

    monkeypatch.setattr(api_services, "_prepare_confirmation_calendar", choose_during_confirmation_preflight)
    path = f"/api/coach/lesson-requests/{request_token}/confirm"
    stale = client.post(path, json={"expected_requested_slot_id": original})
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["code"] == "LESSON_REQUEST_CHANGED"
    assert _appointment_count_for_request(request_token) == 0
    assert _notification_count(request_token) == 0

    monkeypatch.setattr(api_services, "_prepare_confirmation_calendar", prepare_calendar)
    assert selected_id is not None
    body = {"slot_id": selected_id, "expected_requested_slot_id": selected_id}
    active = client.post(path, json=body)
    assert active.status_code == 200, active.text
    retry = client.post(path, json=body)
    assert retry.status_code == 200, retry.text
    assert active.json()["appointment_ids"] == retry.json()["appointment_ids"]
    assert _appointment_count_for_request(request_token) == 1


def test_a_saved_choice_can_still_be_confirmed_explicitly_after_republishing(authenticated_api_client):
    client = authenticated_api_client
    request_token, _, alternatives = _create_request_with_alternatives(client, alternative_count=1)
    selected = alternatives[0]
    response = client.post(
        f"/api/public/lesson-requests/{request_token}/select-alternative", json={"slot_id": selected["id"]},
    )
    assert response.status_code == 200, response.text
    candidates = _create_search_offer_ids(client)
    sent = client.post(f"/api/coach/lesson-requests/{request_token}/alternatives", json={"slot_ids": [candidates[2]]})
    assert sent.status_code == 200, sent.text
    replay = client.post(
        f"/api/public/lesson-requests/{request_token}/select-alternative", json={"slot_id": selected["id"]},
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["status"] == "needs_new_times"
    assert replay.json()["slot"]["id"] == selected["id"]
    assert len(replay.json()["alternative_slots"]) == 1
    confirmed = client.post(f"/api/coach/lesson-requests/{request_token}/confirm", json={"slot_id": selected["id"]})
    assert confirmed.status_code == 200, confirmed.text
    assert _appointment_times(request_token) == [
        (_storage_time(selected["start_iso"]), _storage_time(selected["end_iso"]))
    ]


def test_coach_confirming_an_offer_first_does_not_create_a_client_selection(authenticated_api_client):
    client = authenticated_api_client
    request_token, _, alternatives = _create_request_with_alternatives(client, alternative_count=2)
    confirmed = client.post(
        f"/api/coach/lesson-requests/{request_token}/confirm", json={"slot_id": alternatives[0]["id"]},
    )
    assert confirmed.status_code == 200, confirmed.text
    for offer in alternatives:
        selection = client.post(
            f"/api/public/lesson-requests/{request_token}/select-alternative", json={"slot_id": offer["id"]},
        )
        assert selection.status_code == 400, selection.text
        assert selection.json()["error"]["code"] == "INVALID_SCHEDULING_REQUEST"


def test_invalid_explicit_offer_classes_share_one_non_disclosing_error(
    authenticated_api_client,
):
    request_token, search_offer_id, alternatives = _create_request_with_alternatives(
        authenticated_api_client,
        alternative_count=2,
    )
    foreign_token, _, foreign_alternatives = _create_request_with_alternatives(
        authenticated_api_client,
        requested_date=UPCOMING_FRIDAY,
        alternative_count=1,
    )
    assert foreign_token != request_token
    expired_id = alternatives[0]["id"]
    unbound_id = alternatives[1]["id"]
    _expire_offer(expired_id)
    _unbind_offer(unbound_id)
    with db.SessionLocal.begin() as session:
        foreign_offer = session.get(InviteSlotOfferDB, foreign_alternatives[0]["id"])
        foreign_offer.recurrence = "weekly"
        foreign_offer.recurrence_count = 2
    before = _request_slot_state(request_token)
    expected_error = {
        "error": {
            "code": "INVALID_SCHEDULING_REQUEST",
            "message": "The selected confirmation slot is not valid for this request.",
        }
    }

    for slot_id in (
        expired_id,
        search_offer_id,
        foreign_alternatives[0]["id"],
        unbound_id,
        "alt_unknown",
    ):
        response = authenticated_api_client.post(
            f"/api/coach/lesson-requests/{request_token}/confirm",
            json={"slot_id": slot_id},
        )
        assert response.status_code == 400
        assert response.json() == expected_error

    assert _request_slot_state(request_token) == before
    assert _appointment_count_for_request(request_token) == 0
    assert _notification_count(request_token) == 0


def test_omitted_confirmation_uses_persisted_occurrence_not_mutated_search_offer(
    authenticated_api_client,
):
    offer_ids = _create_offer_ids(authenticated_api_client, minimum=1)
    created = authenticated_api_client.post(
        "/api/public/client-invites/invite_sofia_0826/lesson-requests",
        json={"slot_id": offer_ids[0]},
    )
    assert created.status_code == 200, created.text
    request_token = created.json()["id"]
    expected = _request_slot_state(request_token)
    _shift_offer(offer_ids[0], hours=2)

    confirmation = authenticated_api_client.post(
        f"/api/coach/lesson-requests/{request_token}/confirm",
        json={},
    )

    assert confirmation.status_code == 200, confirmation.text
    assert _appointment_times(request_token) == [
        (expected["slot_start"], expected["slot_end"])
    ]
    assert _confirmed_slot_offer_id(request_token) is None


def test_approve_alias_requires_truly_empty_body_and_maps_canonical_response(
    authenticated_api_client,
):
    rejected = authenticated_api_client.post(
        f"/api/coach/lesson-requests/{SEEDED_REQUEST_TOKEN}/approve",
        json={},
    )
    assert rejected.status_code == 422
    assert rejected.json() == {
        "error": {
            "code": "VALIDATION_ERROR",
            "message": "This endpoint does not accept a request body.",
        }
    }
    assert _request_status(SEEDED_REQUEST_TOKEN) == "pending"

    accepted = authenticated_api_client.post(
        f"/api/coach/lesson-requests/{SEEDED_REQUEST_TOKEN}/approve"
    )
    assert accepted.status_code == 200
    assert accepted.json()["status"] == "approved"
    assert set(accepted.json()) == {"id", "status", "appointment_id", "message"}


def test_explicit_alternative_schedule_conflict_rolls_back_all_slot_mutations(
    authenticated_api_client,
):
    request_token, _, alternatives = _create_request_with_alternatives(
        authenticated_api_client,
        alternative_count=1,
    )
    selected = alternatives[0]
    before = _request_slot_state(request_token)
    _add_conflicting_appointment_for_offer(selected["id"])

    response = authenticated_api_client.post(
        f"/api/coach/lesson-requests/{request_token}/confirm",
        json={"slot_id": selected["id"]},
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "SCHEDULING_CONFLICT"
    assert _request_slot_state(request_token) == before
    assert _request_status(request_token) == "alternatives_sent"
    assert _validation_failure_code(request_token) == "SLOT_CONFLICT"
    assert _appointment_count_for_request(request_token) == 0
    assert _notification_count(request_token) == 0


def test_competing_alternative_confirmations_have_one_winner_on_postgres(
    authenticated_api_client,
):
    request_token, _, alternatives = _create_request_with_alternatives(
        authenticated_api_client,
        alternative_count=2,
    )
    barrier = Barrier(2)

    def confirm(slot_id: str):
        barrier.wait()
        try:
            result = confirm_coach_lesson_request(
                "inst_001",
                request_token,
                CoachLessonRequestConfirmRequest(slot_id=slot_id),
            )
            return 200, result.appointment_ids
        except ApiException as exc:
            return exc.status_code, exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(confirm, [item["id"] for item in alternatives]))

    assert sorted(result[0] for result in results) == [200, 409]
    assert next(result[1] for result in results if result[0] == 409) == (
        "LESSON_REQUEST_CONFIRM_CONFLICT"
    )
    assert _appointment_count_for_request(request_token) == 1
    assert _notification_count(request_token) == 1


def test_selection_and_confirmation_race_leaves_one_consistent_terminal_state(
    authenticated_api_client,
):
    request_token, _, alternatives = _create_request_with_alternatives(
        authenticated_api_client,
        alternative_count=1,
    )
    selected = alternatives[0]
    original = _request_slot_state(request_token)
    barrier = Barrier(2)

    def select():
        barrier.wait()
        try:
            select_client_lesson_request_alternative(
                request_token,
                ClientInviteAlternativeSelectionRequest(slot_id=selected["id"]),
            )
            return 200, None
        except ApiException as exc:
            return exc.status_code, exc.code

    def confirm():
        barrier.wait()
        result = confirm_coach_lesson_request(
            "inst_001",
            request_token,
            CoachLessonRequestConfirmRequest(),
        )
        return 200, result.appointment_ids

    with ThreadPoolExecutor(max_workers=2) as pool:
        selection_future = pool.submit(select)
        confirmation_future = pool.submit(confirm)
        selection_result = selection_future.result()
        confirmation_result = confirmation_future.result()

    assert confirmation_result[0] == 200
    assert selection_result in {
        (200, None),
        (400, "INVALID_SCHEDULING_REQUEST"),
    }
    state = _request_slot_state(request_token)
    assert _request_status(request_token) == "confirmed"
    assert _appointment_count_for_request(request_token) == 1
    if selection_result[0] == 200:
        expected = (_storage_time(selected["start_iso"]), _storage_time(selected["end_iso"]))
        assert state["original_slot_offer_id"] == selected["id"]
        assert _confirmed_slot_offer_id(request_token) == selected["id"]
    else:
        expected = (original["slot_start"], original["slot_end"])
        assert state["original_slot_offer_id"] == original["original_slot_offer_id"]
        assert _confirmed_slot_offer_id(request_token) is None
    assert _appointment_times(request_token) == [expected]


def test_selection_after_confirmation_cannot_reopen_request(authenticated_api_client):
    request_token, _, alternatives = _create_request_with_alternatives(
        authenticated_api_client,
        alternative_count=1,
    )
    confirmation = authenticated_api_client.post(
        f"/api/coach/lesson-requests/{request_token}/confirm",
        json={},
    )
    before = _request_slot_state(request_token)

    selection = authenticated_api_client.post(
        f"/api/public/lesson-requests/{request_token}/select-alternative",
        json={"slot_id": alternatives[0]["id"]},
    )

    assert confirmation.status_code == 200
    assert selection.status_code == 400
    assert selection.json()["error"]["code"] == "INVALID_SCHEDULING_REQUEST"
    assert _request_slot_state(request_token) == before
    assert _appointment_count_for_request(request_token) == 1


def test_weekly_request_cannot_search_for_or_publish_alternatives(authenticated_api_client, monkeypatch):
    with db.SessionLocal.begin() as session:
        request = session.get(LessonRequestDB, SEEDED_REQUEST_TOKEN)
        request.recurrence = "weekly"
        request.recurrence_count = 2
    build_source = Mock(side_effect=AssertionError("A weekly request reached the external calendar"))
    monkeypatch.setattr(coach_routes, "_google_calendar_availability_source", build_source)
    path = f"/api/coach/lesson-requests/{SEEDED_REQUEST_TOKEN}/alternatives"

    searched = authenticated_api_client.post(f"{path}/search")
    published = authenticated_api_client.post(path, json={"slot_ids": ["slot_unused"]})

    for response in (searched, published):
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "UNSUPPORTED_RECURRENCE"
    build_source.assert_not_called()
    with db.SessionLocal() as session:
        request = session.get(LessonRequestDB, SEEDED_REQUEST_TOKEN)
        assert request.status == "pending"
        assert not session.query(InviteSlotOfferDB).filter_by(lesson_request_id=request.id).count()


@pytest.mark.parametrize("request_bound", [False, True], ids=["legacy", "request-bound"])
def test_weekly_candidate_cannot_replace_the_current_batch(authenticated_api_client, monkeypatch, request_bound):
    client = authenticated_api_client
    token, _, previous = _create_request_with_alternatives(client, alternative_count=1)
    single_id, weekly_id = _create_offer_ids(client)[1:3]
    with db.SessionLocal.begin() as session:
        offer = session.get(InviteSlotOfferDB, weekly_id)
        offer.recurrence = "weekly"
        offer.recurrence_count = 2
        if request_bound:
            request = session.query(LessonRequestDB).filter_by(request_token=token).one()
            offer.lesson_request_id = request.id
            offer.client_availability_windows = request.client_availability_windows
        original_expiry = offer.expires_at
    build_source = Mock(side_effect=AssertionError("A weekly candidate reached the external calendar"))
    monkeypatch.setattr(coach_routes, "_google_calendar_availability_source", build_source)
    validate = Mock(side_effect=AssertionError("An invalid batch reached slot validation"))
    monkeypatch.setattr(api_services, "_validate_alternative_offer", validate)

    response = client.post(
        f"/api/coach/lesson-requests/{token}/alternatives", json={"slot_ids": [single_id, weekly_id]},
    )

    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "UNSUPPORTED_RECURRENCE"
    build_source.assert_not_called()
    validate.assert_not_called()
    assert _alternative_count(token) == len(previous)
    assert client.get(f"/api/public/lesson-requests/{token}").json()["alternative_slots"] == previous
    with db.SessionLocal() as session:
        assert session.get(InviteSlotOfferDB, weekly_id).expires_at == original_expiry


@pytest.mark.parametrize("action, explicit", [("confirm", True), ("confirm", False), ("approve", False)])
def test_weekly_alternative_cannot_be_confirmed(
    authenticated_api_client, monkeypatch, action, explicit,
):
    client = authenticated_api_client
    request_token, _, alternatives = _create_request_with_alternatives(
        client, alternative_count=1,
    )
    slot_id = alternatives[0]["id"]
    if not explicit:
        saved = client.post(
            f"/api/public/lesson-requests/{request_token}/select-alternative", json={"slot_id": slot_id},
        )
        assert saved.status_code == 200, saved.text
    with db.SessionLocal.begin() as session:
        offer = session.get(InviteSlotOfferDB, slot_id)
        offer.recurrence = "weekly"
        offer.recurrence_count = 2
    build_source = Mock(side_effect=AssertionError("A weekly alternative reached the external calendar"))
    monkeypatch.setattr(coach_routes, "_google_calendar_availability_source", build_source)
    before = _request_slot_state(request_token)
    prior_status = _request_status(request_token)

    kwargs = {"json": {"slot_id": slot_id}} if explicit else {}
    response = client.post(f"/api/coach/lesson-requests/{request_token}/{action}", **kwargs)

    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "UNSUPPORTED_RECURRENCE"
    build_source.assert_not_called()
    assert _request_slot_state(request_token) == before
    assert _request_status(request_token) == prior_status
    assert _validation_failure_code(request_token) is None
    assert _appointment_count_for_request(request_token) == 0
    assert _notification_count(request_token) == 0


def test_alternative_promotion_rejects_mismatched_context(authenticated_api_client):
    api_client = authenticated_api_client
    slot_ids = _create_search_offer_ids(api_client)
    request = api_client.post(
        "/api/public/client-invites/invite_sofia_0826/lesson-requests",
        json={"slot_id": slot_ids[0]},
    )
    request_token = request.json()["id"]
    _change_offer_duration(slot_ids[1], duration_mins=60)

    alternatives = api_client.post(
        f"/api/coach/lesson-requests/{request_token}/alternatives",
        json={"slot_ids": [slot_ids[1]]},
    )

    assert alternatives.status_code == 409
    assert alternatives.json()["error"]["code"] == "ALTERNATIVE_SLOT_CONTEXT_MISMATCH"
    assert _request_status(request_token) == "pending"
    assert _alternative_count(request_token) == 0


@pytest.fixture()
def confirmed_weekly_series(migrated_postgres_db):
    # The second appointment was saved in the later fold of 01:30 in New York.
    starts = [dt.datetime(2026, 10, 25, 5, 30), dt.datetime(2026, 11, 1, 6, 30)]
    times = [(start, start + dt.timedelta(minutes=45)) for start in starts]
    ids = [f"app_historical_weekly_{index}" for index in range(len(times))]
    uids = [f"historical-weekly-{index}" for index in range(len(times))]
    with db.SessionLocal.begin() as session:
        request = session.get(LessonRequestDB, SEEDED_REQUEST_TOKEN)
        request.instructor.timezone = "America/New_York"
        request.recurrence = "weekly"
        request.recurrence_count = len(times)
        request.status = "confirmed"
        request.confirmed_at = dt.datetime(2026, 10, 24)
        request.expires_at = dt.datetime(2026, 10, 25)
        request.requested_date = starts[0].date()
        request.slot_start, request.slot_end = times[0]
        appointments = [
            AppointmentDB(
                id=appointment_id,
                calendar_uid=uid,
                instructor_id=request.instructor_id,
                client_id=request.client_id,
                request_id=request.id,
                title="Historical lesson",
                start_time=start,
                end_time=end,
                location_address=request.client_address,
                lat=request.lat,
                lng=request.lng,
                created_at=request.confirmed_at,
                idempotency_key=f"lesson-request-confirm:{request.id}:{index}",
            )
            for index, (appointment_id, uid, (start, end)) in enumerate(zip(ids, uids, times))
        ]
        session.add_all(reversed(appointments))
    return ids, uids, times


def test_confirmation_replay_reads_persisted_weekly_series(
    authenticated_api_client, confirmed_weekly_series, monkeypatch,
):
    client = authenticated_api_client
    ids, uids, times = confirmed_weekly_series
    build_source = Mock(side_effect=AssertionError("A historical replay reached the external calendar"))
    monkeypatch.setattr(coach_routes, "_google_calendar_availability_source", build_source)
    path = f"/api/coach/lesson-requests/{SEEDED_REQUEST_TOKEN}"

    approved = client.post(f"{path}/approve")
    confirmed = client.post(f"{path}/confirm", json={})

    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"
    assert approved.json()["appointment_id"] == ids[0]
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["appointment_ids"] == ids
    build_source.assert_not_called()
    coach_links = confirmed.json()["calendar_links"]
    assert client.get(f"/api/coach/appointments/{ids[0]}/calendar-links").json() == coach_links

    status = client.get(f"/api/public/lesson-requests/{SEEDED_REQUEST_TOKEN}")
    assert status.status_code == 200, status.text
    public = status.json()
    assert public["status"] == "confirmed"
    assert (_storage_time(public["slot"]["start_iso"]), _storage_time(public["slot"]["end_iso"])) == times[0]
    assert client.get(f"/api/public/requests/{SEEDED_REQUEST_TOKEN}").json()["status"] == "confirmed"
    for links in (coach_links, public["confirmation"]["calendar_links"]):
        assert [
            (_storage_time(event["start_iso"]), _storage_time(event["end_iso"]))
            for event in links["google_events"]
        ] == times
        ics = client.get(links["ics"])
        assert ics.status_code == 200, ics.text
        events = Calendar.from_ical(ics.content).walk("VEVENT")
        assert [str(event["UID"]) for event in events] == uids
        assert [
            (timezones.to_utc_storage(event.decoded("DTSTART")), timezones.to_utc_storage(event.decoded("DTEND")))
            for event in events
        ] == times
    assert _appointment_ids(SEEDED_REQUEST_TOKEN) == ids
    assert _appointment_times(SEEDED_REQUEST_TOKEN) == times
    assert _notification_count(SEEDED_REQUEST_TOKEN) == 0


def test_coach_can_decline_request_without_exposing_private_schedule(
    authenticated_api_client,
    assert_public_payload_safe,
):
    api_client = authenticated_api_client
    decline = api_client.post(f"/api/coach/lesson-requests/{SEEDED_REQUEST_TOKEN}/decline")

    assert decline.status_code == 200
    assert decline.json() == {
        "id": SEEDED_REQUEST_TOKEN,
        "status": "declined",
        "appointment_id": None,
        "message": "Lesson request was declined.",
    }

    public_status = api_client.get(f"/api/public/lesson-requests/{SEEDED_REQUEST_TOKEN}")
    assert public_status.status_code == 200
    assert public_status.json()["status"] == "declined"
    assert public_status.json()["alternative_slots"] == []
    assert public_status.json()["confirmation"] is None
    assert_public_payload_safe(public_status.json())

    _expire_request(SEEDED_REQUEST_TOKEN)
    assert api_client.get(f"/api/public/lesson-requests/{SEEDED_REQUEST_TOKEN}").json()["status"] == "declined"
    legacy = api_client.get(f"/api/public/requests/{SEEDED_REQUEST_TOKEN}")
    assert legacy.json()["status"] == "declined"
    assert "declined" in legacy.json()["message"]


@pytest.mark.parametrize("cancel_request", [True, False], ids=["request", "all_occurrences"])
def test_public_cancelled_request_disables_calendar_after_confirmation(
    authenticated_api_client, assert_public_payload_safe, cancel_request,
):
    client = authenticated_api_client
    token = SEEDED_REQUEST_TOKEN
    path = f"/api/public/lesson-requests/{token}"
    confirmed = client.post(f"/api/coach/lesson-requests/{token}/confirm", json={})
    assert confirmed.status_code == 200, confirmed.text
    calendar_path = client.get(path).json()["confirmation"]["calendar_links"]["ics"]
    assert client.get(calendar_path).status_code == 200

    with db.SessionLocal.begin() as session:
        request = session.query(LessonRequestDB).filter_by(request_token=token).one()
        if cancel_request:
            request.status = "cancelled"
        else:
            session.get(AppointmentDB, confirmed.json()["appointment_id"]).status = "cancelled"
        request.expires_at = dt.datetime.utcnow() - dt.timedelta(minutes=1)
    # Both explicit cancellation and fully cancelled older occurrences disable calendar handoff.
    response = client.get(path)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "cancelled"
    assert payload["confirmation"] is None
    assert payload["alternative_slots"] == []
    assert_public_payload_safe(payload)
    assert client.get(f"{path}/calendar-links").status_code == 409
    assert client.get(calendar_path).status_code == 409
    legacy = client.get(f"/api/public/requests/{token}")
    assert legacy.json()["status"] == "cancelled"
    assert "cancelled" in legacy.json()["message"]


@pytest.mark.parametrize("deadline_source", ["request", "invite", "unselected_offer", "start"])
def test_confirmation_cannot_commit_after_its_deadline(authenticated_api_client, monkeypatch, deadline_source):
    client = authenticated_api_client
    token, slot_id = SEEDED_REQUEST_TOKEN, None
    if deadline_source in {"unselected_offer", "start"}:
        token, _, alternatives = _create_request_with_alternatives(client, alternative_count=1)
        slot_id = alternatives[0]["id"]

    deadline = dt.datetime.utcnow() + dt.timedelta(minutes=10)
    with db.SessionLocal.begin() as session:
        request = session.query(LessonRequestDB).filter_by(request_token=token).one()
        if deadline_source == "request":
            request.expires_at = deadline
        elif deadline_source == "invite":
            request.invite.expires_at = deadline
        else:
            offer = session.get(InviteSlotOfferDB, slot_id)
            if deadline_source == "start":
                deadline = offer.slot_start
                request.expires_at = request.invite.expires_at = offer.expires_at = deadline + dt.timedelta(hours=1)
            else:
                offer.expires_at = deadline
        request_id, prior_status = request.id, request.status

    validated = False
    validate_slot = api_services._validate_confirmation_slot

    class ConfirmationClock(dt.datetime):
        @classmethod
        def utcnow(cls):
            return deadline if validated else dt.datetime.utcnow()

    def validate_and_advance(*args, **kwargs):
        nonlocal validated
        result = validate_slot(*args, **kwargs)
        validated = True
        return result

    monkeypatch.setattr(api_services, "datetime", ConfirmationClock)
    monkeypatch.setattr(api_services, "_validate_confirmation_slot", validate_and_advance)
    payload = {"slot_id": slot_id} if slot_id else {}
    response = client.post(f"/api/coach/lesson-requests/{token}/confirm", json=payload)

    assert validated
    if slot_id:
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "INVALID_SCHEDULING_REQUEST"
    else:
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "LESSON_REQUEST_EXPIRED"
    with db.SessionLocal() as session:
        assert session.get(LessonRequestDB, request_id).status == prior_status
        assert not session.query(AppointmentDB).filter_by(request_id=request_id).count()
        assert not session.query(NotificationEventDB).filter_by(request_id=request_id, kind="confirmation").count()


def test_confirmation_locks_invite_before_calendar_account(authenticated_api_client, monkeypatch):
    order = []
    lock_invite = api_services.require_active_lesson_request_invite
    lock_calendar = api_services._lock_confirmation_calendar

    def record_invite_lock(session, request, *, lock=False):
        assert lock
        invite = lock_invite(session, request, lock=lock)
        order.append("invite")
        return invite

    def record_calendar_lock(session, calendar):
        order.append("calendar")
        return lock_calendar(session, calendar)

    monkeypatch.setattr(api_services, "require_active_lesson_request_invite", record_invite_lock)
    monkeypatch.setattr(api_services, "_lock_confirmation_calendar", record_calendar_lock)
    path = f"/api/coach/lesson-requests/{SEEDED_REQUEST_TOKEN}/confirm"
    response = authenticated_api_client.post(path, json={})
    assert response.status_code == 200, response.text
    assert order == ["invite", "calendar"]


@pytest.mark.parametrize("expire_invite", [False, True])
def test_public_open_request_expires_at_either_deadline(api_client, expire_invite):
    token = SEEDED_REQUEST_TOKEN
    path = f"/api/public/lesson-requests/{token}"
    legacy_path = f"/api/public/requests/{token}"
    assert api_client.get(path).json()["status"] == "requested"
    pending = api_client.get(legacy_path).json()
    assert pending["status"] == "pending"
    assert "Someone else may book" in pending["message"]

    if expire_invite:
        with db.SessionLocal.begin() as session:
            request = session.query(LessonRequestDB).filter_by(request_token=token).one()
            request.invite.expires_at = dt.datetime.utcnow() - dt.timedelta(minutes=1)
    else:
        _expire_request(token)

    response = api_client.get(path)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "id": token,
        "status": "expired",
        "requested_at_iso": None,
        "refresh_in_ms": None,
        "slot": {"display": "Time unavailable"},
        "alternative_slots": [],
        "notifications": [],
        "confirmation": None,
    }
    assert api_client.get(legacy_path).json()["status"] == "expired"


def test_coach_lesson_request_action_routes_require_coach_dependency(migrated_postgres_db):
    app = create_app()

    def reject_coach():
        raise HTTPException(status_code=401, detail="coach required")

    app.dependency_overrides[get_current_coach] = reject_coach
    test_client = TestClient(app, raise_server_exceptions=False)
    try:
        responses = [
            test_client.post(f"/api/coach/lesson-requests/{SEEDED_REQUEST_TOKEN}/approve"),
            test_client.post(
                f"/api/coach/lesson-requests/{SEEDED_REQUEST_TOKEN}/confirm",
                json={},
            ),
            test_client.post(f"/api/coach/lesson-requests/{SEEDED_REQUEST_TOKEN}/alternatives"),
            test_client.post(f"/api/coach/lesson-requests/{SEEDED_REQUEST_TOKEN}/decline"),
        ]
    finally:
        test_client.close()

    assert {response.status_code for response in responses} == {401}

    app.dependency_overrides.clear()
    with db.SessionLocal() as session:
        request = session.get(LessonRequestDB, SEEDED_REQUEST_TOKEN)
        request.recurrence = "weekly"
        request.recurrence_count = 2
        session.add(
            InstructorDB(
                id="inst_not_owner",
                name="Another coach",
                main_address="9 Other Provider Way",
                lat=30.2,
                lng=-97.7,
                work_start_time="08:00",
                work_end_time="17:00",
                timezone="America/Chicago",
            )
        )
        session.commit()
    provision_provider_account(
        "inst_not_owner",
        "not-owner@example.com",
        "not-owner-password",
    )
    other_session = authenticate_coach(
        "not-owner@example.com",
        "not-owner-password",
    )
    tenant_headers = {
        "Cookie": f"{SESSION_COOKIE_NAME}={other_session.raw_token}",
        CSRF_HEADER_NAME: "1",
    }
    with TestClient(app, raise_server_exceptions=False) as tenant_client:
        tenant_response = tenant_client.post(
            f"/api/coach/lesson-requests/{SEEDED_REQUEST_TOKEN}/confirm",
            json={},
            headers=tenant_headers,
        )
        missing_response = tenant_client.post(
            "/api/coach/lesson-requests/req_does_not_exist/confirm",
            json={},
            headers=tenant_headers,
        )
    assert tenant_response.status_code == 404
    assert tenant_response.json()["error"]["code"] == "LESSON_REQUEST_NOT_FOUND"
    assert tenant_response.json() == missing_response.json()


def _appointment_count_for_request(request_token: str) -> int:
    session = db.SessionLocal()
    try:
        lesson_request = session.query(LessonRequestDB).filter_by(request_token=request_token).one()
        return session.query(AppointmentDB).filter_by(request_id=lesson_request.id).count()
    finally:
        session.close()


def _request_status(request_token: str) -> str:
    session = db.SessionLocal()
    try:
        return session.query(LessonRequestDB).filter_by(request_token=request_token).one().status
    finally:
        session.close()


def _validation_failure_code(request_token: str) -> str | None:
    session = db.SessionLocal()
    try:
        return session.query(LessonRequestDB).filter_by(request_token=request_token).one().validation_failure_code
    finally:
        session.close()


def _expire_request(request_token: str) -> None:
    session = db.SessionLocal()
    try:
        lesson_request = session.query(LessonRequestDB).filter_by(request_token=request_token).one()
        lesson_request.expires_at = db.datetime.datetime.utcnow() - db.datetime.timedelta(minutes=1)
        session.commit()
    finally:
        session.close()


def _create_search_offer_ids(api_client) -> list[str]:
    return _create_offer_ids(api_client, minimum=2)


def _change_offer_duration(slot_id: str, *, duration_mins: int) -> None:
    session = db.SessionLocal()
    try:
        offer = session.query(InviteSlotOfferDB).filter_by(id=slot_id).one()
        offer.duration_mins = duration_mins
        session.commit()
    finally:
        session.close()


def _alternative_count(request_token: str) -> int:
    session = db.SessionLocal()
    try:
        lesson_request = session.query(LessonRequestDB).filter_by(request_token=request_token).one()
        return session.query(InviteSlotOfferDB).filter_by(
            lesson_request_id=lesson_request.id,
            offer_kind="alternative",
        ).count()
    finally:
        session.close()


def _add_conflicting_appointment(request_token: str) -> None:
    session = db.SessionLocal()
    try:
        lesson_request = session.query(LessonRequestDB).filter_by(request_token=request_token).one()
        session.add(
            AppointmentDB(
                id="app_request_conflict",
                instructor_id=lesson_request.instructor_id,
                client_id="client_conflict",
                title="Existing lesson",
                start_time=lesson_request.slot_start,
                end_time=lesson_request.slot_end,
                location_address=lesson_request.client_address,
                lat=lesson_request.lat,
                lng=lesson_request.lng,
                is_break=False,
                event_type="lesson",
                status="scheduled",
            )
        )
        session.commit()
    finally:
        session.close()


def _create_offer_ids(
    api_client,
    *,
    requested_date: str = UPCOMING_THURSDAY,
    minimum: int = 3,
) -> list[str]:
    slot_ids = [slot["id"] for slot in _search_same_day_offers(api_client, requested_date)["slots"]]
    assert len(slot_ids) >= minimum
    return slot_ids


def _search_same_day_offers(api_client, requested_date: str = UPCOMING_THURSDAY) -> dict:
    day = dt.date.fromisoformat(requested_date).strftime("%a")
    response = api_client.post(
        "/api/public/client-invites/invite_sofia_0826/slots",
        json={
            "client_name": "Sofia Martinez",
            "location": {
                "address": "450 North Blvd, Austin, TX",
                "lat": 30.33,
                "lng": -97.72,
                "is_instructor_facility": False,
            },
            "requested_date": requested_date,
            "duration_mins": 45,
            "windows": [
                {
                    "id": "all_day",
                    "days": [day],
                    "start_time": "08:00",
                    "end_time": "18:00",
                }
            ],
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _create_request_with_alternatives(
    api_client,
    *,
    requested_date: str = UPCOMING_THURSDAY,
    alternative_count: int,
) -> tuple[str, str, list[dict]]:
    slot_ids = _create_offer_ids(
        api_client,
        requested_date=requested_date,
        minimum=alternative_count + 1,
    )
    created = api_client.post(
        "/api/public/client-invites/invite_sofia_0826/lesson-requests",
        json={"slot_id": slot_ids[0]},
    )
    assert created.status_code == 200, created.text
    request_token = created.json()["id"]
    promoted = api_client.post(
        f"/api/coach/lesson-requests/{request_token}/alternatives",
        json={"slot_ids": slot_ids[1 : alternative_count + 1]},
    )
    assert promoted.status_code == 200, promoted.text
    status = api_client.get(f"/api/public/lesson-requests/{request_token}")
    assert status.status_code == 200, status.text
    alternatives = status.json()["alternative_slots"]
    assert len(alternatives) == alternative_count
    return request_token, slot_ids[0], alternatives


def _request_slot_state(request_token: str) -> dict:
    with db.SessionLocal() as session:
        lesson_request = session.query(LessonRequestDB).filter_by(request_token=request_token).one()
        return {
            "slot_start": lesson_request.slot_start,
            "slot_end": lesson_request.slot_end,
            "requested_date": lesson_request.requested_date,
            "travel_time_mins": lesson_request.travel_time_mins,
            "buffer_mins": lesson_request.buffer_mins,
            "distance_miles": lesson_request.distance_miles,
            "original_slot_offer_id": lesson_request.original_slot_offer_id,
        }


def _confirmed_slot_offer_id(request_token: str) -> str | None:
    with db.SessionLocal() as session:
        return (
            session.query(LessonRequestDB)
            .filter_by(request_token=request_token)
            .one()
            .confirmed_slot_offer_id
        )


def _appointment_times(request_token: str) -> list[tuple[dt.datetime, dt.datetime]]:
    with db.SessionLocal() as session:
        lesson_request = session.query(LessonRequestDB).filter_by(request_token=request_token).one()
        appointments = (
            session.query(AppointmentDB)
            .filter_by(request_id=lesson_request.id)
            .order_by(AppointmentDB.start_time.asc())
            .all()
        )
        return [(item.start_time, item.end_time) for item in appointments]


def _appointment_ids(request_token: str) -> list[str]:
    with db.SessionLocal() as session:
        lesson_request = session.query(LessonRequestDB).filter_by(request_token=request_token).one()
        return [
            item.id
            for item in session.query(AppointmentDB)
            .filter_by(request_id=lesson_request.id)
            .order_by(AppointmentDB.start_time.asc())
            .all()
        ]


def _notification_count(request_token: str) -> int:
    with db.SessionLocal() as session:
        lesson_request = session.query(LessonRequestDB).filter_by(request_token=request_token).one()
        return session.query(NotificationEventDB).filter_by(request_id=lesson_request.id, kind="confirmation").count()


def _storage_time(value: str) -> dt.datetime:
    return timezones.to_utc_storage(dt.datetime.fromisoformat(value.replace("Z", "+00:00")))


def _expire_offer(slot_id: str) -> None:
    with db.SessionLocal() as session:
        offer = session.query(InviteSlotOfferDB).filter_by(id=slot_id).one()
        offer.expires_at = dt.datetime.utcnow() - dt.timedelta(minutes=1)
        session.commit()


def _unbind_offer(slot_id: str) -> None:
    with db.SessionLocal() as session:
        offer = session.query(InviteSlotOfferDB).filter_by(id=slot_id).one()
        offer.lesson_request_id = None
        session.commit()


def _shift_offer(slot_id: str, *, hours: int) -> None:
    with db.SessionLocal() as session:
        offer = session.query(InviteSlotOfferDB).filter_by(id=slot_id).one()
        offer.slot_start += dt.timedelta(hours=hours)
        offer.slot_end += dt.timedelta(hours=hours)
        offer.requested_date = offer.slot_start.date()
        offer.travel_time_mins += 30
        offer.buffer_mins += 30
        offer.distance_miles += 10
        session.commit()


def _add_conflicting_appointment_for_offer(slot_id: str) -> None:
    with db.SessionLocal() as session:
        offer = session.query(InviteSlotOfferDB).filter_by(id=slot_id).one()
        session.add(
            AppointmentDB(
                id=f"app_conflict_{slot_id[-8:]}",
                instructor_id=offer.instructor_id,
                client_id="client_conflict",
                title="Existing lesson",
                start_time=offer.slot_start,
                end_time=offer.slot_end,
                location_address=offer.location_address,
                lat=offer.lat,
                lng=offer.lng,
                is_break=False,
                event_type="lesson",
                status="scheduled",
            )
        )
        session.commit()
