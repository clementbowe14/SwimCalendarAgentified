from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier, Event

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import insert

from app import client_invites, db, timezones
from app.models import AppointmentDB, InstructorDB, InviteSlotOfferDB, InviteTokenDB, LessonRequestDB, NotificationEventDB
from tests.db_test_utils import TEST_DATABASE_URL
from tests.test_public_client_invite_api import _slot_search_request


INVITE = db.SOFIA_INVITE_TOKEN
CREATE_PATH = f"/api/public/client-invites/{INVITE}/lesson-requests"
KEY = "request-replay-selection"


@pytest.mark.parametrize("key_fields", [{}, {"idempotency_key": KEY}], ids=["implicit", "explicit"])
def test_committed_replay_survives_expired_offer(api_client, key_fields):
    slot_id = _search_future_slots(api_client)[0]["id"]
    payload = {"slot_id": slot_id, **key_fields}
    created = api_client.post(CREATE_PATH, json=payload)
    assert created.status_code == 200, created.text
    with db.SessionLocal.begin() as session:
        session.get(InviteSlotOfferDB, slot_id).expires_at = datetime.utcnow() - timedelta(minutes=1)

    replay = api_client.post(CREATE_PATH, json=payload)
    assert replay.status_code == 200, replay.text
    _assert_same_pending_request(replay.json(), created.json())
    fresh = api_client.post(CREATE_PATH, json={"slot_id": slot_id, "idempotency_key": "uncommitted-creation"})
    assert fresh.status_code == 404, fresh.text
    assert fresh.json()["error"]["code"] == "SLOT_OFFER_NOT_FOUND"


def test_old_writer_keeps_the_submitted_slot_through_replacement(authenticated_api_client):
    client = authenticated_api_client
    original, candidate, *_ = _search_future_slots(client)
    original_id = original["id"]
    request_token = "req_old_writer_submission"
    with db.SessionLocal.begin() as session:
        offer = session.get(InviteSlotOfferDB, original_id)
        # An old API only includes the mutable original_slot_offer_id field.
        session.execute(insert(LessonRequestDB.__table__).values(
            id="lr_old_writer_submission", request_token=request_token,
            invite_token=offer.invite_token, instructor_id=offer.instructor_id,
            client_name=offer.client_name, client_address=offer.client_address,
            requested_date=offer.requested_date, slot_start=offer.slot_start, slot_end=offer.slot_end,
            duration_mins=offer.duration_mins, location_type=offer.location_type,
            lat=offer.lat, lng=offer.lng, travel_time_mins=offer.travel_time_mins,
            buffer_mins=offer.buffer_mins, distance_miles=offer.distance_miles,
            expires_at=datetime.utcnow() + timedelta(hours=24),
            original_slot_offer_id=original_id, idempotency_key=KEY,
        ))

    replacement_id = _publish_replacement(client, request_token, candidate["id"])
    confirmation = client.post(
        f"/api/coach/lesson-requests/{request_token}/confirm", json={"slot_id": replacement_id},
    )
    assert confirmation.status_code == 200, confirmation.text
    _remove_offer(original_id)

    replay = client.post(CREATE_PATH, json={"slot_id": original_id, "idempotency_key": KEY})
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == request_token
    assert replay.json()["status"] == "confirmed"
    assert replay.json()["slot"]["id"] == replacement_id
    assert replay.json()["confirmation"] is not None

def test_replay_rejects_a_different_selection_or_invite(api_client):
    submitted, different, *_ = _search_future_slots(api_client)
    payload = {"slot_id": submitted["id"], "idempotency_key": KEY}
    created = api_client.post(CREATE_PATH, json=payload)
    assert created.status_code == 200, created.text

    wrong_slot = api_client.post(CREATE_PATH, json={**payload, "slot_id": different["id"]})
    assert wrong_slot.status_code == 409, wrong_slot.text
    assert wrong_slot.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"

    with db.SessionLocal.begin() as session:
        session.add(InviteTokenDB(
            token="another-provider-invite",
            instructor=InstructorDB(id="inst_replay_other", name="Other", main_address="Pool", lat=0, lng=0),
            business_name="Other",
            location_label="Pool",
            expires_at=datetime.utcnow() + timedelta(days=1),
        ))
    for token in (db.DEMO_INVITE_TOKEN, "another-provider-invite"):
        foreign_invite = api_client.post(f"/api/public/client-invites/{token}/lesson-requests", json=payload)
        assert foreign_invite.status_code == 404, foreign_invite.text
        assert foreign_invite.json()["error"]["code"] == "SLOT_OFFER_NOT_FOUND"

    other_path = f"/api/public/client-invites/{db.DEMO_INVITE_TOKEN}"
    other_slot_id = _search_future_slots(api_client, db.DEMO_INVITE_TOKEN)[0]["id"]
    reused_payload = {**payload, "slot_id": other_slot_id}
    reused_key = api_client.post(f"{other_path}/lesson-requests", json=reused_payload)
    assert reused_key.status_code == 409, reused_key.text
    assert reused_key.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"

    with db.SessionLocal.begin() as session:
        offer = session.get(InviteSlotOfferDB, other_slot_id)
        session.add(AppointmentDB(
            id="replay-conflict-block", instructor_id=offer.instructor_id,
            title="Unavailable", start_time=offer.slot_start, end_time=offer.slot_end,
            event_type="block", blocker_kind="unavailable", status="scheduled", is_break=False,
        ))
    blocked_reuse = api_client.post(f"{other_path}/lesson-requests", json=reused_payload)
    assert blocked_reuse.status_code == 409, blocked_reuse.text
    assert blocked_reuse.json() == reused_key.json()


@pytest.mark.parametrize(("field", "status", "code"), [
    ("revoked_at", 404, "INVITE_NOT_FOUND"),
    ("expires_at", 410, "INVITE_EXPIRED"),
])
def test_replay_requires_active_invite_through_response_read(api_client, monkeypatch, field, status, code):
    payload = {"slot_id": _search_future_slots(api_client)[0]["id"]}
    created = api_client.post(CREATE_PATH, json=payload)
    assert created.status_code == 200, created.text
    find_replay = client_invites.find_client_slot_request_replay

    def deactivate_invite_after_lookup(*args):
        replay = find_replay(*args)
        assert replay is not None
        with db.SessionLocal.begin() as session:
            setattr(session.get(InviteTokenDB, INVITE), field, datetime.utcnow() - timedelta(minutes=1))
        return replay

    monkeypatch.setattr(client_invites, "find_client_slot_request_replay", deactivate_invite_after_lookup)
    for _ in range(2):
        replay = api_client.post(CREATE_PATH, json=payload)
        assert replay.status_code == status, replay.text
        assert replay.json()["error"]["code"] == code


def test_concurrent_same_payload_returns_one_request(api_client, monkeypatch):
    payload = {"slot_id": _search_future_slots(api_client)[0]["id"], "idempotency_key": KEY}
    validate = client_invites._validate_offer_start
    checked = Barrier(2)

    def validate_together(*args):
        location = validate(*args)
        checked.wait(timeout=10)
        return location

    monkeypatch.setattr(client_invites, "_validate_offer_start", validate_together)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: api_client.post(CREATE_PATH, json=payload), range(2)))

    assert [response.status_code for response in responses] == [200, 200]
    _assert_same_pending_request(responses[0].json(), responses[1].json())
    with db.SessionLocal() as session:
        saved = session.query(LessonRequestDB).filter_by(idempotency_key=KEY).one()
        assert saved.request_token == responses[0].json()["id"]
        assert saved.submitted_slot_offer_id == payload["slot_id"]


@pytest.mark.parametrize("pause_during", ["validation", "offer_lookup"])
def test_concurrent_replay_after_provider_replacement_and_offer_removal(
    authenticated_api_client, monkeypatch, pause_during,
):
    client = authenticated_api_client
    original, candidate, *_ = _search_future_slots(client)
    payload = {"slot_id": original["id"], "idempotency_key": KEY}
    waiting, proceed = Event(), Event()

    def pause_first_submission():
        if not waiting.is_set():
            waiting.set()
            assert proceed.wait(timeout=10)

    if pause_during == "validation":
        validate = client_invites._validate_offer_start

        def pause_after_validation(*args):
            location = validate(*args)
            pause_first_submission()
            return location

        monkeypatch.setattr(client_invites, "_validate_offer_start", pause_after_validation)
    else:
        load_offer = client_invites.require_active_search_offer

        def pause_before_offer_lookup(*args):
            pause_first_submission()
            return load_offer(*args)

        monkeypatch.setattr(client_invites, "require_active_search_offer", pause_before_offer_lookup)

    with ThreadPoolExecutor(max_workers=1) as pool:
        racing = pool.submit(client.post, CREATE_PATH, json=payload)
        try:
            assert waiting.wait(timeout=10)
            created = client.post(CREATE_PATH, json=payload)
            assert created.status_code == 200, created.text
            request_id = created.json()["id"]
            replacement_id = _publish_replacement(client, request_id, candidate["id"])
            confirmed = client.post(f"/api/coach/lesson-requests/{request_id}/confirm", json={"slot_id": replacement_id})
            assert confirmed.status_code == 200, confirmed.text
            current = client.get(f"/api/public/lesson-requests/{request_id}").json()
            assert current["status"] == "confirmed"
            assert current["slot"]["id"] == replacement_id
            assert current["confirmation"] is not None
            replay = client.post(CREATE_PATH, json=payload)
            assert replay.status_code == 200, replay.text
            assert replay.json() == current
            if pause_during == "offer_lookup":
                _remove_offer(original["id"])
        finally:
            proceed.set()
        replay = racing.result(timeout=10)

    assert replay.status_code == 200, replay.text
    assert replay.json() == current
    if pause_during == "validation":
        _remove_offer(original["id"])
    removed = client.post(CREATE_PATH, json=payload)
    assert removed.status_code == 200, removed.text
    assert removed.json() == current
    wrong_slot = client.post(CREATE_PATH, json={**payload, "slot_id": replacement_id})
    assert wrong_slot.status_code == 409, wrong_slot.text
    assert wrong_slot.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"


def test_migration_backfills_only_identifiable_submissions(authenticated_api_client, monkeypatch):
    client = authenticated_api_client
    known, original, candidate, *_ = _search_future_slots(client)
    known_payload = {"slot_id": known["id"], "idempotency_key": "known-old-submission"}
    unknown_payload = {"slot_id": original["id"], "idempotency_key": "replaced-old-submission"}
    known_request = client.post(CREATE_PATH, json=known_payload)
    unknown_request = client.post(CREATE_PATH, json=unknown_payload)
    assert known_request.status_code == 200, known_request.text
    assert unknown_request.status_code == 200, unknown_request.text
    request_id = unknown_request.json()["id"]
    replacement_id = _publish_replacement(client, request_id, candidate["id"])
    selected = client.post(f"/api/public/lesson-requests/{request_id}/select-alternative", json={
        "slot_id": replacement_id,
    })
    assert selected.status_code == 200, selected.text
    assert selected.json()["slot"]["id"] == replacement_id
    replay = client.post(CREATE_PATH, json=unknown_payload)
    assert replay.status_code == 200, replay.text
    _assert_same_pending_request(replay.json(), selected.json())

    with db.SessionLocal.begin() as session:
        session.get(InviteSlotOfferDB, known["id"]).expires_at = datetime.utcnow() - timedelta(minutes=1)
        # Model the historical schema before alternative email events existed.
        replaced_request = session.query(LessonRequestDB).filter_by(request_token=request_id).one()
        session.query(NotificationEventDB).filter_by(request_id=replaced_request.id, kind="alternatives").delete()
    monkeypatch.setenv("SWIM_DATABASE_URL", TEST_DATABASE_URL)
    config = Config("alembic.ini")
    command.downgrade(config, "20261130_0022")
    command.upgrade(config, "head")

    with db.SessionLocal() as session:
        known_row = session.query(LessonRequestDB).filter_by(idempotency_key=known_payload["idempotency_key"]).one()
        unknown_row = session.query(LessonRequestDB).filter_by(idempotency_key=unknown_payload["idempotency_key"]).one()
        assert known_row.submitted_slot_offer_id == known["id"]
        assert unknown_row.submitted_slot_offer_id is None

    replay = client.post(CREATE_PATH, json=known_payload)
    assert replay.status_code == 200, replay.text
    _assert_same_pending_request(replay.json(), known_request.json())
    for slot_id in (original["id"], replacement_id):
        ambiguous = client.post(CREATE_PATH, json={**unknown_payload, "slot_id": slot_id})
        assert ambiguous.status_code == 409, ambiguous.text
        assert ambiguous.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"


def _assert_same_pending_request(first, second):
    assert first["refresh_in_ms"] > 0
    assert second["refresh_in_ms"] > 0
    assert {**first, "refresh_in_ms": None} == {**second, "refresh_in_ms": None}


def _search_future_slots(client, token=INVITE):
    today = datetime.now(timezones.get_zone(None)).date()
    day = today + timedelta(days=(3 - today.weekday()) % 7 or 7)
    response = client.post(f"/api/public/client-invites/{token}/slots", json={
        **_slot_search_request(), "invite_token": token, "requested_date": day.isoformat(), "windows": [],
    })
    assert response.status_code == 200, response.text
    return response.json()["slots"]


def _publish_replacement(client, request_id, candidate_id):
    offered = client.post(f"/api/coach/lesson-requests/{request_id}/alternatives", json={"slot_ids": [candidate_id]})
    assert offered.status_code == 200, offered.text
    status = client.get(f"/api/public/lesson-requests/{request_id}")
    assert status.status_code == 200, status.text
    return status.json()["alternative_slots"][0]["id"]


def _remove_offer(slot_id):
    with db.SessionLocal.begin() as session:
        session.delete(session.get(InviteSlotOfferDB, slot_id))
