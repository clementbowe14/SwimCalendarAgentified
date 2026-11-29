import re
from base64 import urlsafe_b64decode
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from time import monotonic, sleep
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import text

from app import client_invites, coach_invites, db, public_tokens
from app.auth import provision_provider_account
from app.models import ClientDB, InstructorDB, InviteIntakeDB, InviteTokenDB
from tests.conftest import login_coach


COACH_INVITES = "/api/coach/invites"
PUBLIC_INVITES = "/api/public/client-invites"
INTAKE = {
    "client_name": "Test Client",
    "guardian_email": "client@example.test",
    "location_type": "facility",
    "location": {"address": "Unverified address", "is_instructor_facility": True, "lat": 42, "lng": -41},
}


def _create(client, client_id=None, **kwargs):
    response = client.post(COACH_INVITES, json={"client_id": client_id}, **kwargs)
    assert response.status_code == 201, response.text
    return response.json()


def _assert_private(response):
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.headers["Referrer-Policy"] == "no-referrer"


def test_create_existing_and_new_links_publicly_start_blank(
    authenticated_api_client, assert_public_payload_safe, monkeypatch,
):
    client = authenticated_api_client
    monkeypatch.setenv("SWIM_CLIENT_INVITE_ORIGIN", "https://schedule.example.test/")
    linked = _create(client, "client_sofia", headers={"Host": "unused.example.test"})
    unlinked = _create(client)
    assert linked["id"] != unlinked["id"]
    assert (linked["client_id"], linked["client_name"]) == ("client_sofia", "Sofia Martinez")
    assert unlinked["client_id"] is unlinked["client_name"] is None
    for invite in (linked, unlinked):
        assert invite["status"] == "active"
        assert invite["revoked_at"] is None
        created = datetime.fromisoformat(invite["created_at"].replace("Z", "+00:00"))
        expires = datetime.fromisoformat(invite["expires_at"].replace("Z", "+00:00"))
        assert expires - created == timedelta(days=7)
        assert created.tzinfo == expires.tzinfo == timezone.utc
        token = invite["id"]
        assert re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
        assert len(urlsafe_b64decode(token + "=")) == 32
        url = urlsplit(invite["share_url"])
        assert (url.scheme, url.netloc, url.path) == ("https", "schedule.example.test", "/")
        assert parse_qs(url.query) == {"invite_token": [token]}
        for path in (f"{PUBLIC_INVITES}/{token}", f"/api/public/invites/{token}"):
            response = client.get(path)
            assert response.status_code == 200, response.text
            _assert_private(response)
            body = response.json()
            assert_public_payload_safe(body)
            assert set(body["service_location"]) == {"address"}
            assert "Sofia Martinez" not in response.text
        initial = client.get(f"{PUBLIC_INVITES}/{token}").json()["intake"]
        assert initial["client_name"] == initial["guardian_phone"] == initial["guardian_email"] == initial["notes"] == ""
    listed = client.get(COACH_INVITES)
    _assert_private(listed)
    assert listed.json()["invites"][:2] == [unlinked, linked]


def test_own_link_retries_a_token_collision(authenticated_api_client, monkeypatch):
    values = iter([db.SOFIA_INVITE_TOKEN, "N" * 43])

    def next_token(byte_count):
        assert byte_count == 32
        return next(values)

    monkeypatch.setattr(coach_invites, "token_urlsafe", next_token)
    invite = _create(authenticated_api_client)
    assert invite["id"] == "N" * 43
    with db.SessionLocal() as session:
        original = session.get(InviteTokenDB, db.SOFIA_INVITE_TOKEN)
        assert original.client_id == "client_sofia"
        assert session.get(InviteTokenDB, invite["id"]).client_id is None


def test_link_management_checks_auth_csrf_and_provider_ownership(api_client):
    with db.SessionLocal.begin() as session:
        session.add(InstructorDB(id="inst_other", name="Other Provider", main_address="Other", lat=30, lng=-97))
        session.flush()
        session.add(ClientDB(id="client_other", instructor_id="inst_other", name="Other Client"))
        inactive = session.get(ClientDB, "client_bob")
        inactive.status = "deactivated"
        inactive.deactivated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    email, password = "other@example.com", "test-only-password"
    provision_provider_account("inst_other", email, password)

    owner = login_coach(api_client)
    other = login_coach(api_client, email=email, password=password)
    foreign_invite = _create(api_client, "client_other", headers=other)
    revoke = f"{COACH_INVITES}/{foreign_invite['id']}/revoke"
    for method, path, kwargs in (
        ("GET", COACH_INVITES, {}),
        ("POST", COACH_INVITES, {"json": {}}),
        ("POST", revoke, {}),
    ):
        response = api_client.request(method, path, **kwargs)
        assert response.status_code == 401
        _assert_private(response)

    for path, kwargs in ((COACH_INVITES, {"json": {}}), (revoke, {})):
        no_csrf = api_client.post(path, headers={"Cookie": other["Cookie"]}, **kwargs)
        cross_origin = api_client.post(path, headers={**other, "Origin": "https://untrusted.example.test"}, **kwargs)
        assert no_csrf.status_code == cross_origin.status_code == 403

    links = api_client.get(COACH_INVITES, headers=owner).json()["invites"]
    assert foreign_invite["id"] not in {invite["id"] for invite in links}
    assert api_client.get(COACH_INVITES, headers=other).json()["invites"] == [foreign_invite]
    for client_id in ("client_other", "client_bob", "client_unknown"):
        response = api_client.post(COACH_INVITES, json={"client_id": client_id}, headers=owner)
        assert response.status_code == 404
        assert response.json() == {"error": {"code": "RESOURCE_NOT_FOUND", "message": "The client could not be found."}}

    mismatch = api_client.get(COACH_INVITES, headers={**other, "X-Expected-Instructor-Id": "inst_001"})
    assert mismatch.status_code == 409
    assert api_client.post(revoke, headers=owner).status_code == 404
    assert api_client.get(COACH_INVITES, headers=other).json()["invites"] == [foreign_invite]
    assert api_client.post(revoke, headers=other).json()["status"] == "revoked"


@pytest.mark.parametrize("terminal_status", ["expired", "revoked"])
def test_terminal_links_block_public_reads_and_writes(
    authenticated_api_client, assert_public_payload_safe, terminal_status,
):
    client = authenticated_api_client
    invite = _create(client)
    token = invite["id"]
    canonical = f"{PUBLIC_INVITES}/{token}"
    if terminal_status == "expired":
        with db.SessionLocal.begin() as session:
            session.get(InviteTokenDB, token).expires_at = datetime.now(timezone.utc).replace(tzinfo=None)
        status_code, code = 410, "INVITE_EXPIRED"
    else:
        revoke_path = f"{COACH_INVITES}/{token}/revoke"
        removed = client.post(revoke_path)
        assert removed.status_code == 200, removed.text
        assert removed.json()["revoked_at"]
        assert client.post(revoke_path).json() == removed.json()
        status_code, code = 404, "INVITE_NOT_FOUND"

    [listed] = [item for item in client.get(COACH_INVITES).json()["invites"] if item["id"] == token]
    assert listed["status"] == terminal_status and listed["share_url"] is None
    responses = [
        client.get(canonical),
        client.get(f"/api/public/invites/{token}"),
        client.post(f"{canonical}/intake", json=INTAKE),
        client.post(f"{canonical}/availability/search", json={
            "client_name": "Test Client", "is_instructor_facility": True, "duration_mins": 45,
        }),
        client.post(f"{canonical}/lesson-requests", json={"slot_id": "unused-slot"}),
    ]
    for response in responses:
        assert response.status_code == status_code, response.text
        assert response.json()["error"]["code"] == code
        assert_public_payload_safe(response.json())
        _assert_private(response)
    if terminal_status == "revoked":
        unknown = client.get(f"{PUBLIC_INVITES}/unknown-test-token")
        assert unknown.json() == responses[0].json()
    with db.SessionLocal() as session:
        assert session.query(InviteIntakeDB).filter_by(invite_token=token).count() == 0


def test_intake_projects_current_public_address_and_hides_coordinates(
    authenticated_api_client, assert_public_payload_safe,
):
    client = authenticated_api_client
    url = f"{PUBLIC_INVITES}/{_create(client)['id']}"
    public_location = client.get(url).json()["service_location"]
    saved = client.post(f"{url}/intake", json=INTAKE)
    assert saved.status_code == 200, saved.text
    for response in (saved, client.get(url)):
        body = response.json()
        assert_public_payload_safe(body)
        assert body["intake"]["client_name"] == INTAKE["client_name"]
        assert body["intake"]["location"] == {**public_location, "is_instructor_facility": True}
    invalid = client.post(f"{url}/intake", json={
        **INTAKE,
        "location": {**INTAKE["location"], "lat": {"private_value": "PII fixture"}},
    })
    assert invalid.status_code == 422
    assert "PII fixture" not in invalid.text
    assert "input" not in invalid.json()["error"]["details"]["fields"][0]
    _assert_private(invalid)


def test_intake_rechecks_revocation_before_writing(authenticated_api_client, monkeypatch):
    client = authenticated_api_client
    token = _create(client)["id"]
    project = client_invites._project_authoritative_facility_intake

    def project_after_revoke(invite, intake):
        coach_invites.revoke_coach_invite(invite.instructor_id, invite.token)
        return project(invite, intake)

    monkeypatch.setattr(client_invites, "_project_authoritative_facility_intake", project_after_revoke)
    response = client.post(f"{PUBLIC_INVITES}/{token}/intake", json=INTAKE)
    assert response.status_code == 404, response.text
    with db.SessionLocal() as session:
        assert session.query(InviteIntakeDB).filter_by(invite_token=token).count() == 0


def test_intake_blocked_by_existing_record_rolls_back_after_expiry(
    authenticated_api_client, monkeypatch,
):
    client = authenticated_api_client
    invite = _create(client)
    token = invite["id"]
    url = f"{PUBLIC_INVITES}/{token}/intake"
    assert client.post(url, json=INTAKE).status_code == 200
    expires_at = datetime.fromisoformat(invite["expires_at"].replace("Z", "+00:00")).replace(tzinfo=None)
    expired = Event()

    class InviteClock(datetime):
        @classmethod
        def utcnow(cls):
            return expires_at if expired.is_set() else expires_at - timedelta(seconds=1)

    monkeypatch.setattr(public_tokens, "datetime", InviteClock)
    with ThreadPoolExecutor(max_workers=1) as worker:
        with db.SessionLocal.begin() as blocker:
            blocker.query(InviteIntakeDB).filter_by(invite_token=token).with_for_update().one()
            blocker_pid = blocker.scalar(text("SELECT pg_backend_pid()"))
            response = worker.submit(client.post, url, json={**INTAKE, "client_name": "Late update"})
            deadline = monotonic() + 5
            while monotonic() < deadline:
                with db.engine.connect() as connection:
                    waiting = connection.execute(text("""
                        SELECT EXISTS (
                            SELECT 1 FROM pg_stat_activity
                            WHERE :blocker_pid = ANY(pg_blocking_pids(pid))
                        )
                    """), {"blocker_pid": blocker_pid}).scalar_one()
                if waiting:
                    break
                sleep(0.01)
            else:
                pytest.fail("The intake update did not wait on the existing intake row.")
            expired.set()
        result = response.result(timeout=5)

    assert result.status_code == 410, result.text
    assert result.json()["error"]["code"] == "INVITE_EXPIRED"
    with db.SessionLocal() as session:
        intake = session.query(InviteIntakeDB).filter_by(invite_token=token).one()
        assert intake.client_name == INTAKE["client_name"]


def test_missing_copy_configuration_leaves_history_and_revocation_available(authenticated_api_client, monkeypatch):
    client = authenticated_api_client
    token = _create(client)["id"]
    before = client.get(COACH_INVITES).json()["invites"]
    monkeypatch.setenv("SWIM_CLIENT_INVITE_ORIGIN", "https://schedule.example.test/not-an-origin")
    refused = client.post(COACH_INVITES, json={})
    assert refused.status_code == 503
    assert refused.json()["error"]["code"] == "INVITE_LINK_UNAVAILABLE"
    assert client.get(COACH_INVITES).json()["invites"] == [
        {**invite, "share_url": None} for invite in before
    ]
    assert client.post(f"{COACH_INVITES}/{token}/revoke").json()["status"] == "revoked"
