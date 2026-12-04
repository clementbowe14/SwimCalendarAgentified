from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
from threading import Barrier
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app import api_services, db, notifications, timezones
from app.api_errors import CalendarAvailabilityUnavailable
from app.client_invite_links import client_request_status_url
from app.models import ClientDB, InviteIntakeDB, InviteTokenDB, LessonRequestDB, NotificationEventDB
from tests.test_coach_lesson_request_approval import _create_offer_ids, _search_same_day_offers
from tests.test_request_alternative_search import _offer_request, _search, _submit_request, next_tuesday
from tests.test_resend_email import MESSAGE_ID, _provider


def _request(client):
    requested, *options = _create_offer_ids(client, minimum=4)
    return _submit_request(client, requested), options


def _publish(client, token, options, *, message=None, search_revision=None):
    return client.post(
        f"/api/coach/lesson-requests/{token}/alternatives",
        json={"slot_ids": options, "message": message, "search_revision": search_revision},
    )


def _status(client, token):
    response = client.get(f"/api/public/lesson-requests/{token}")
    assert response.status_code == 200, response.text
    return response.json()


def _emails():
    with db.SessionLocal() as session:
        return session.query(NotificationEventDB).filter_by(kind="alternatives").order_by(
            NotificationEventDB.created_at, NotificationEventDB.id,
        ).all()


def test_each_new_revision_sends_once_and_replay_keeps_the_published_choices(authenticated_api_client, monkeypatch):
    client = authenticated_api_client
    token, options = _request(client)
    fixed_now = timezones.to_utc_storage(notifications.utcnow())

    class FixedClock(datetime):
        @classmethod
        def utcnow(cls):
            return fixed_now

    origin = "https://schedule.example.com"
    monkeypatch.setenv("SWIM_CLIENT_INVITE_ORIGIN", origin)
    monkeypatch.setattr(api_services, "datetime", FixedClock)
    private_note = "Private routing note and 12 minute buffer"
    published = _publish(client, token, options[:2], message=private_note)
    assert published.status_code == 200, published.text
    first_options = _status(client, token)["alternative_slots"]
    assert len(first_options) == 2
    first, = _emails()
    assert first.channel == "email" and first.status == "queued"
    assert first.template_context["alternatives_revision"] == fixed_now.isoformat()
    assert first.logical_key == f"alternatives:{first.request_id}:{fixed_now.isoformat()}"
    assert private_note not in str(first.template_context)

    replay = _publish(client, token, list(reversed(options[:2])), message=private_note)
    assert replay.status_code == 200 and replay.json() == published.json()
    assert _status(client, token)["alternative_slots"] == first_options
    assert [event.id for event in _emails()] == [first.id]

    sent = []

    def transport(request):
        sent.append(request)
        return httpx.Response(202, json={"id": MESSAGE_ID})

    provider = _provider(transport)
    assert notifications.process_one(provider, channel="email")
    replacement = _publish(client, token, [options[2]])
    assert replacement.status_code == 200, replacement.text
    superseded, current = _emails()
    assert superseded.id == first.id and superseded.status == "accepted"
    assert current.template_context["alternatives_revision"] == (fixed_now + timedelta(microseconds=1)).isoformat()
    stale = _publish(client, token, options[:2], message=private_note)
    assert stale.status_code == 409, stale.text
    assert notifications.process_one(provider, channel="email")
    assert not notifications.process_one(provider, channel="email")
    assert [request.headers["Idempotency-Key"] for request in sent] == [first.id, current.id]
    link = client_request_status_url(origin, token)
    for request in sent:
        body = json.loads(request.content)
        assert link in body["text"] and private_note not in body["text"] and "attachments" not in body
    linked_token, = parse_qs(urlsplit(link).fragment)["request_token"]
    new_options = _status(client, linked_token)["alternative_slots"]
    assert len(new_options) == 1
    assert new_options[0]["id"] not in {option["id"] for option in first_options}
    assert [event.status for event in _emails()] == ["accepted", "accepted"]


def test_concurrent_request_bound_retries_reuse_one_publication(
    authenticated_api_client, monkeypatch, next_tuesday,
):
    client = authenticated_api_client
    offered = _offer_request(client, next_tuesday, ["tuesday", "thursday"])
    token = _submit_request(client, offered["id"])
    search = _search(client, token)
    assert search.status_code == 200, search.text
    selected = [search.json()["slots"][0]["id"]]
    barrier = Barrier(2)

    def publish():
        barrier.wait(timeout=5)
        return _publish(client, token, selected)

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = [executor.submit(publish) for _ in range(2)]
        first, replay = [response.result(timeout=12) for response in responses]
    assert first.status_code == replay.status_code == 200, (first.text, replay.text)
    event, = _emails()
    previous = _status(client, token)["alternative_slots"]

    def failed_preflight(*args, **kwargs):
        raise CalendarAvailabilityUnavailable()

    monkeypatch.setattr(api_services, "_prepare_alternative_publish_calendar", failed_preflight)
    late_retry = _publish(client, token, selected)
    assert late_retry.status_code == 200, late_retry.text
    assert _status(client, token)["alternative_slots"] == previous
    assert [row.id for row in _emails()] == [event.id]


@pytest.mark.parametrize("versioned_initial_publish", [False, True])
def test_fresh_same_day_search_can_reoffer_a_superseded_time(authenticated_api_client, versioned_initial_publish):
    client = authenticated_api_client
    initial = _search_same_day_offers(client)
    requested, first, other, unused = [slot["id"] for slot in initial["slots"][:4]]
    token = _submit_request(client, requested)
    initial_revision = initial["search_revision"] if versioned_initial_publish else None
    equivalent_revision = None if versioned_initial_publish else initial["search_revision"]
    published = _publish(client, token, [first], search_revision=initial_revision)
    assert published.status_code == 200, published.text
    original_choices = _status(client, token)["alternative_slots"]
    first_notice, = _emails()
    assert first_notice.template_context["legacy_search_revision"] == initial["search_revision"]
    alias = _publish(client, token, [first], search_revision=equivalent_revision)
    assert alias.status_code == 200 and alias.json() == published.json()
    assert _status(client, token)["alternative_slots"] == original_choices
    assert [event.id for event in _emails()] == [first_notice.id]

    replacement = _publish(client, token, [other], search_revision=initial["search_revision"])
    assert replacement.status_code == 200, replacement.text
    replacement_choices = _status(client, token)["alternative_slots"]

    stale = _publish(client, token, [first], search_revision=initial_revision)
    assert stale.status_code == 409, stale.text
    stale_alias = _publish(client, token, [first], search_revision=equivalent_revision)
    assert stale_alias.status_code == 409, stale_alias.text
    assert _status(client, token)["alternative_slots"] == replacement_choices
    assert len(_emails()) == 2

    latest = _search_same_day_offers(client)
    assert [slot["id"] for slot in latest["slots"]] == [slot["id"] for slot in initial["slots"]]
    assert latest["search_revision"] != initial["search_revision"]
    late_retry = _publish(client, token, [first], search_revision=initial_revision)
    assert late_retry.status_code == 409, late_retry.text
    late_alias = _publish(client, token, [first], search_revision=equivalent_revision)
    assert late_alias.status_code == 409, late_alias.text
    stale_candidate = _publish(client, token, [unused], search_revision=initial["search_revision"])
    assert stale_candidate.status_code == 409, stale_candidate.text
    assert _status(client, token)["alternative_slots"] == replacement_choices
    assert len(_emails()) == 2

    fresh = _publish(client, token, [first], search_revision=latest["search_revision"])
    assert fresh.status_code == 200, fresh.text
    choices = _status(client, token)["alternative_slots"]
    assert choices[0]["start_iso"] == original_choices[0]["start_iso"]
    assert choices[0]["id"] != original_choices[0]["id"]
    event_ids = {event.id for event in _emails()}
    assert len(event_ids) == 3

    # Refreshing the same search can never duplicate the current publication.
    _search_same_day_offers(client)
    replay = _publish(client, token, [first], search_revision=latest["search_revision"])
    assert replay.status_code == 200 and replay.json() == fresh.json()
    assert _status(client, token)["alternative_slots"] == choices
    assert {event.id for event in _emails()} == event_ids


def test_publish_failure_rolls_back_choices_and_email_together(authenticated_api_client, monkeypatch):
    client = authenticated_api_client
    token, options = _request(client)
    before = _status(client, token)
    enqueue = api_services.enqueue_alternatives
    observed = []

    def fail_after_flush(session, request, *args, **kwargs):
        enqueue(session, request, *args, **kwargs)
        session.flush()
        assert session.query(NotificationEventDB).filter_by(kind="alternatives", request_id=request.id).count() == 1
        with db.SessionLocal() as observer:
            assert observer.get(LessonRequestDB, request.id).status == "pending"
        observed.append(_emails())
        raise RuntimeError("synthetic failure before publication commit")

    with monkeypatch.context() as fault:
        fault.setattr(api_services, "enqueue_alternatives", fail_after_flush)
        response = _publish(client, token, options[:1])
        assert response.status_code == 500, response.text
    assert observed == [[]]
    assert _emails() == []
    after = _status(client, token)
    assert after["status"] == before["status"] and after["alternative_slots"] == before["alternative_slots"]
    recovered = _publish(client, token, options[:1])
    assert recovered.status_code == 200, recovered.text
    assert len(_emails()) == 1


@pytest.mark.parametrize(("address", "failure"), [(None, "missing_recipient"), ("invalid", "invalid_recipient")])
def test_invalid_saved_contact_records_a_skipped_notice(authenticated_api_client, address, failure):
    client = authenticated_api_client
    token, options = _request(client)
    with db.SessionLocal.begin() as session:
        request = session.query(LessonRequestDB).filter_by(request_token=token).one()
        session.get(ClientDB, request.client_id or request.invite.client_id).email = address
    response = _publish(client, token, options[:1])
    assert response.status_code == 200, response.text
    event, = _emails()
    assert (event.status, event.failure_code, event.recipient) == ("skipped", failure, None)
    assert _status(client, token)["status"] == "needs_new_times"


def test_unavailable_client_origin_does_not_abort_publication(authenticated_api_client, monkeypatch):
    client = authenticated_api_client
    token, options = _request(client)
    monkeypatch.setenv("SWIM_CLIENT_INVITE_ORIGIN", "https://schedule.example.com/unexpected-path")

    response = _publish(client, token, options[:1])
    assert response.status_code == 200, response.text
    event, = _emails()
    assert (event.status, event.failure_code, event.next_attempt_at) == ("skipped", "source_inactive", None)
    assert event.template_context["request_status_url"] is None
    assert len(_status(client, token)["alternative_slots"]) == 1


@pytest.mark.parametrize("link_later_profile", [False, True])
def test_older_unlinked_request_never_emails_a_later_invite_contact(authenticated_api_client, link_later_profile):
    client = authenticated_api_client
    with db.SessionLocal.begin() as session:
        session.get(InviteTokenDB, db.SOFIA_INVITE_TOKEN).client_id = None
    token, options = _request(client)
    with db.SessionLocal.begin() as session:
        request = session.query(LessonRequestDB).filter_by(request_token=token).one()
        assert request.client_id is None
        intake = session.query(InviteIntakeDB).filter_by(invite_token=request.invite_token).one()
        intake.guardian_email = "later-household@example.com"
        if link_later_profile:
            profile = session.get(ClientDB, "client_alice")
            profile.email = intake.guardian_email
            request.invite.client_id = profile.id

    response = _publish(client, token, options[:1])
    assert response.status_code == 200, response.text
    event, = _emails()
    assert (event.status, event.failure_code, event.recipient) == ("skipped", "source_inactive", None)
    assert event.template_context["request_status_url"] is None
    assert len(_status(client, token)["alternative_slots"]) == 1
    assert not notifications.process_one(
        _provider(lambda _: pytest.fail("An unlinked request must not send email.")), channel="email",
    )
