from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
import json
from threading import Event
from urllib.parse import parse_qs, urlsplit

import httpx
from icalendar import Calendar
import pytest
from sqlalchemy import event

from app import db, notifications as n, timezones
from app.client_invite_links import client_invite_share_url, client_request_status_url
from app.email_templates import EmailContent, render_email
from app.models import AppointmentDB, InstructorDB, InviteTokenDB, LessonRequestDB, NotificationEventDB
from app.resend_email import ResendEmailProvider
from tests.test_notifications import INVITE, REQUEST, Provider, prepare


ORIGIN = "https://schedule.example.test"


def _render(kind, **context):
    return render_email(n.NotificationMessage(kind, "email", "client@example.com", "1", context))


def test_legacy_emails_use_neutral_copy_and_keep_client_links():
    invite_url = client_invite_share_url(ORIGIN, "opaque+a&b/#")
    invite = _render("invite", title="Swim lesson invitation", invite_url=invite_url)
    assert invite.subject == "Appointment invitation"
    assert invite_url in invite.text
    assert invite.ics is None

    status_url = client_request_status_url(ORIGIN, "opaque+a&b/#")
    confirmation = _render(
        "confirmation",
        title="Swim lesson",
        timezone="unknown/zone",
        occurrences=[{"start_iso": "2026-08-20T16:15:00-05:00", "end_iso": "2026-08-20T22:00:00Z"}],
        request_status_url=status_url,
    )
    assert confirmation.subject == "Appointment confirmed"
    assert "09:15 PM UTC to 10:00 PM UTC" in confirmation.text
    assert status_url in confirmation.text
    assert confirmation.ics is None


@pytest.mark.parametrize("url", [
    "javascript:alert(1)",
    "https://schedule.example.test/?invite_token=a\r\nInjected: header",
    "https://user@schedule.example.test/?invite_token=a",
    "https://schedule.example.test\\@evil.example/?invite_token=a",
    "http://schedule.example.test/?invite_token=a",
    "https://schedule.example.test/redirect?invite_token=a",
    "https://schedule.example.test/?invite_token=a&redirect=elsewhere",
    "https://{CLIENT_ORIGIN}/?invite_token=a",
    "https://invalid_hostname.example.com/?invite_token=a",
])
def test_invite_renderer_requires_a_safe_link(url):
    with pytest.raises(ValueError, match="valid booking link"):
        _render("invite", provider_name="Studio North", invite_url=url)


def test_invite_renderer_normalizes_untrusted_subject_text():
    url = client_invite_share_url(ORIGIN, "opaque")
    content = _render("invite", provider_name="Studio\r\n North\0", invite_url=url)
    assert content.subject == "Appointment invitation from Studio North"
    assert url in content.text


def test_invitation_on_an_ascii_dns_label_with_double_hyphens_sends(migrated_postgres_db, monkeypatch):
    origin = "https://qa--booking.example.test"
    monkeypatch.setenv("SWIM_CLIENT_INVITE_ORIGIN", origin)
    instructor = prepare()
    n.enqueue_invite(instructor, INVITE, "ascii-double-hyphen")
    sent = []

    def respond(request):
        sent.append(json.loads(request.content)["text"])
        return httpx.Response(200, json={"id": "432a39b5-c783-4136-a673-c2dd33bdd205"})

    provider = _resend_with_transport(respond)
    assert n.process_one(provider, channel="email")
    assert len(sent) == 1
    assert client_invite_share_url(origin, INVITE) in sent[0]


def test_confirmation_renderer_rejects_unsafe_links_and_malformed_occurrences():
    content = _render(
        "confirmation",
        title="Consultation\r\n follow-up",
        request_status_url="//schedule.example.test/#request_token=a",
        google_calendar_url="https://calendar.google.com.evil.example/calendar/render?action=TEMPLATE",
        occurrences=[{"start_iso": "invalid", "end_iso": "2026-08-20T22:00:00Z"}],
    )
    assert content == EmailContent("Consultation follow-up confirmed", (
        "Your appointment is confirmed.\n\nService\nConsultation follow-up"
    ))


def test_email_worker_claims_only_email_and_releases_locks_before_send(migrated_postgres_db, monkeypatch):
    monkeypatch.setenv("SWIM_CLIENT_INVITE_ORIGIN", ORIGIN)
    instructor = prepare()
    n.enqueue_invite(instructor, INVITE, "email-only")
    with db.SessionLocal.begin() as session:
        email = session.query(NotificationEventDB).one()
        session.add(NotificationEventDB(
            instructor_id=instructor, invite_token=INVITE, kind="invite", channel="sms",
            logical_key=email.logical_key, status="queued", recipient="+15125551234",
            created_at=email.created_at - timedelta(seconds=1),
        ))
    assert [summary.channel for summary in n.enqueue_invite(instructor, INVITE, "email-only")] == ["email"]

    class LockCheckingProvider(Provider):
        def send(self, message, idempotency_key):
            with db.SessionLocal() as session:
                email = (
                    session.query(NotificationEventDB)
                    .filter_by(id=idempotency_key)
                    .with_for_update(nowait=True)
                    .one()
                )
                session.query(InviteTokenDB).filter_by(token=INVITE).with_for_update(nowait=True).one()
                assert (email.status, email.attempt_count) == ("processing", 1)
            return super().send(message, idempotency_key)

    provider = LockCheckingProvider()
    assert n.process_one(provider)
    assert not n.process_one(provider, channel="email")
    assert not n.process_one(provider, channel="sms")
    [(message, _)] = provider.calls
    assert message.channel == "email"
    assert message.context["provider_name"] == "Swim Command"
    assert client_invite_share_url(ORIGIN, INVITE) in render_email(message).text
    with db.SessionLocal() as session:
        sms = session.query(NotificationEventDB).filter_by(channel="sms").one()
        email = session.query(NotificationEventDB).filter_by(channel="email").one()
        assert (sms.status, sms.attempt_count) == ("queued", 0)
        assert (email.status, email.attempt_count) == ("accepted", 1)


def test_worker_skips_queued_email_when_the_invite_contact_changes(api_client):
    instructor = prepare(email="former-contact@example.com")
    n.enqueue_invite(instructor, INVITE, "old-contact")
    updated = api_client.post(f"/api/public/client-invites/{INVITE}/intake", json={
        "client_name": "Synthetic client",
        "email": "new-contact@example.com",
        "location": {"address": "820 Lakeview Dr, Austin, TX"},
    })
    assert updated.status_code == 200, updated.text
    provider = Provider()
    assert not n.process_one(provider, channel="email")
    assert not provider.calls
    with db.SessionLocal() as session:
        former = session.query(NotificationEventDB).filter_by(channel="email").one()
        assert (former.recipient, former.status, former.attempt_count) == ("former-contact@example.com", "skipped", 0)

    n.enqueue_invite(instructor, INVITE, "new-contact")
    assert n.process_one(provider, channel="email")
    (message, _), = provider.calls
    assert message.recipient == "new-contact@example.com"


@pytest.mark.parametrize("inactive", ["revoked", "expired"])
def test_inactive_invite_is_skipped_without_consuming_an_attempt(migrated_postgres_db, inactive):
    instructor = prepare()
    n.enqueue_invite(instructor, INVITE, "inactive-email")
    checked_at = n.utcnow()
    with db.SessionLocal.begin() as session:
        invite = session.get(InviteTokenDB, INVITE)
        if inactive == "revoked":
            invite.revoked_at = checked_at.replace(tzinfo=None)
        else:
            invite.expires_at = (checked_at + timedelta(minutes=1)).replace(tzinfo=None)
            checked_at += timedelta(minutes=2)

    provider = Provider()
    assert not n.process_one(provider, now=checked_at, channel="email")
    assert provider.calls == []
    with db.SessionLocal() as session:
        row = session.query(NotificationEventDB).filter_by(channel="email").one()
        assert (row.status, row.failure_code, row.attempt_count) == ("skipped", "source_inactive", 0)
        assert row.next_attempt_at is row.lease_expires_at is row.attempt_token is None

    assert not n.process_one(provider, now=checked_at)
    assert not provider.calls


def _schedule_seed_request_in_the_future():
    today = timezones.requested_local_date(n.utcnow(), "America/Chicago")
    day = today + timedelta(days=(3 - today.weekday()) % 7 or 7)
    start = timezones.validate_local_datetime(datetime.combine(day, time(16, 15)), "America/Chicago")
    with db.SessionLocal.begin() as session:
        request = session.get(LessonRequestDB, REQUEST)
        request.requested_date = day
        request.slot_start = timezones.to_utc_storage(start)
        request.slot_end = request.slot_start + timedelta(minutes=45)


def _confirm_future_appointment(client):
    _schedule_seed_request_in_the_future()
    response = client.post(f"/api/coach/lesson-requests/{REQUEST}/confirm", json={})
    assert response.status_code == 200, response.text
    return response.json()


def test_worker_skips_a_confirmation_after_the_appointment_ends(authenticated_api_client):
    prepare()
    booked = _confirm_future_appointment(authenticated_api_client)
    with db.SessionLocal() as session:
        appointment = session.get(AppointmentDB, booked["appointment_id"])
        end = timezones.storage_to_aware_utc(appointment.end_time)
    provider = Provider()
    assert not n.process_one(provider, channel="email", now=end)
    assert not provider.calls
    with db.SessionLocal() as session:
        row = session.get(NotificationEventDB, booked["email_delivery"]["id"])
        assert (row.status, row.failure_code, row.attempt_count) == ("skipped", "source_inactive", 0)


@pytest.mark.parametrize("action", ["resend", "contact"])
def test_ended_confirmation_cannot_be_requeued(authenticated_api_client, monkeypatch, action):
    client = authenticated_api_client
    prepare(email="original-client@example.com" if action == "resend" else "invalid-address")
    booked = _confirm_future_appointment(client)
    email_id = booked["email_delivery"]["id"]
    path = f"/api/coach/email-deliveries/{email_id}"
    with db.SessionLocal.begin() as session:
        end = timezones.storage_to_aware_utc(session.get(AppointmentDB, booked["appointment_id"]).end_time)
        if action == "resend":
            row = session.get(NotificationEventDB, email_id)
            row.status = "failed"
            row.failure_code = "provider_retryable"
            row.attempt_count = 5
    monkeypatch.setattr(n, "utcnow", lambda: end)
    delivery, = client.get("/api/coach/email-deliveries").json()
    assert (delivery["source_state"], delivery["can_resend"], delivery["can_edit_contact"]) == (
        "appointment_inactive", False, False,
    )
    request = client.post(f"{path}/resend") if action == "resend" else client.put(
        f"{path}/contact", json={"email": "current-client@example.com"},
    )
    assert request.status_code == 409, request.text
    with db.SessionLocal() as session:
        row = session.get(NotificationEventDB, email_id)
        assert row.status == ("failed" if action == "resend" else "skipped")
        assert row.recipient != "current-client@example.com"


@pytest.mark.parametrize("hostname", ["<client-origin>", "192.0.2.256", "[v1.example.test]", "xn--a.example.test"])
def test_legacy_invite_with_an_invalid_saved_link_cannot_be_sent_or_requeued(authenticated_api_client, hostname):
    instructor = prepare()
    n.enqueue_invite(instructor, INVITE, "old-invite")
    with db.SessionLocal.begin() as session:
        row = session.query(NotificationEventDB).filter_by(channel="email").one()
        email_id = row.id
        row.template_context = {**row.template_context, "invite_url": f"https://{hostname}/?invite_token=legacy"}
    provider = Provider()
    assert not n.process_one(provider, channel="email")
    assert not provider.calls
    with db.SessionLocal.begin() as session:
        row = session.get(NotificationEventDB, email_id)
        assert (row.status, row.failure_code, row.attempt_count) == ("skipped", "source_inactive", 0)
        row.status = "failed"
        row.failure_code = "provider_permanent"
    client = authenticated_api_client
    delivery, = client.get("/api/coach/email-deliveries").json()
    assert (delivery["source_state"], delivery["can_resend"]) == ("invite_inactive", False)
    assert client.post(f"/api/coach/email-deliveries/{email_id}/resend").status_code == 409


@pytest.mark.parametrize("contact_changed_after_requeue", [False, True])
def test_contact_changes_cannot_recycle_a_submitted_email_key(authenticated_api_client, contact_changed_after_requeue):
    client = authenticated_api_client
    instructor = prepare(email="original-client@example.com")
    queued = n.enqueue_invite_for_coach(instructor, INVITE, "stable-provider-key").email_delivery
    path = f"/api/coach/email-deliveries/{queued.id}"
    requests = []

    def respond(request):
        requests.append((json.loads(request.content)["to"], request.headers["Idempotency-Key"]))
        return httpx.Response(422)

    provider = _resend_with_transport(respond)
    assert n.process_one(provider, channel="email")
    if contact_changed_after_requeue:
        assert client.post(f"{path}/resend").status_code == 200

    prepare(email="changed-client@example.com")
    [delivery] = client.get("/api/coach/email-deliveries").json()
    assert delivery["can_resend"] is False
    if contact_changed_after_requeue:
        assert not n.process_one(provider, channel="email")
    else:
        assert client.post(f"{path}/resend").status_code == 409
    [delivery] = client.get("/api/coach/email-deliveries").json()
    assert delivery["can_edit_contact"] is False
    assert client.put(f"{path}/contact", json={"email": "changed-client@example.com"}).status_code == 409
    assert not n.process_one(provider, channel="email")
    assert requests == [(["original-client@example.com"], queued.id)]


@pytest.mark.parametrize("status", [422, 429])
@pytest.mark.parametrize("sender_changed", [True, False])
def test_resend_retries_keep_the_exact_submitted_payload(authenticated_api_client, status, sender_changed):
    client = authenticated_api_client
    instructor = prepare()
    queued = n.enqueue_invite_for_coach(instructor, INVITE, "stable-mail-payload").email_delivery
    requests = []

    def respond(request):
        requests.append((request.headers["Idempotency-Key"], request.content))
        return httpx.Response(status)

    def sender(address):
        return ResendEmailProvider(
            api_key="re_synthetic", from_email=address, transport=httpx.MockTransport(respond),
        )

    original = "First Studio <first@example.com>"
    assert n.process_one(sender(original), channel="email")
    if status == 422:
        assert client.post(f"/api/coach/email-deliveries/{queued.id}/resend").status_code == 200
    with db.SessionLocal() as session:
        event = session.get(NotificationEventDB, queued.id)
        retry_at = event.next_attempt_at
        assert len(event.template_context["email_payload_fingerprint"]) == 64

    address = "Second Studio <second@example.com>" if sender_changed else original
    assert n.process_one(sender(address), now=retry_at, channel="email") is not sender_changed
    if sender_changed:
        assert len(requests) == 1
        with db.SessionLocal() as session:
            event = session.get(NotificationEventDB, queued.id)
            assert (event.status, event.failure_code) == ("failed", "payload_changed")
        [delivery] = client.get("/api/coach/email-deliveries").json()
        assert (delivery["status"], delivery["can_resend"], delivery["can_edit_contact"]) == ("failed", False, False)
        assert client.post(f"/api/coach/email-deliveries/{queued.id}/resend").status_code == 409
    else:
        assert len(requests) == 2 and requests[0] == requests[1]


@pytest.mark.parametrize("history", ["automatic", "manual", "manual_contact_changed", "manual_marker", "uncertain"])
def test_resend_cannot_retry_an_old_attempt_without_a_fingerprint(authenticated_api_client, history):
    client = authenticated_api_client
    instructor = prepare()
    queued = n.enqueue_invite_for_coach(instructor, INVITE, "old-mail-payload").email_delivery
    manual = history.startswith("manual")
    outcome = "unknown" if history == "uncertain" else "permanent_failure" if manual else "retryable_failure"
    legacy = Provider(outcome)
    assert n.process_one(legacy, channel="email")
    path = f"/api/coach/email-deliveries/{queued.id}"
    [delivery] = client.get("/api/coach/email-deliveries").json()
    assert delivery["can_resend"] is False
    if history == "uncertain":
        assert delivery["issue"] == "delivery_uncertain"
    if manual:
        assert client.post(f"{path}/resend").status_code == 409
    with db.SessionLocal.begin() as session:
        event = session.get(NotificationEventDB, queued.id)
        if manual:
            # The legacy manual requeue reset all attempt fields and used one timestamp.
            event.status = "queued"
            event.attempt_count = 0
            event.failure_code = "manual_resend" if history == "manual_marker" else None
            event.next_attempt_at = event.updated_at = n.utcnow()
        retry_at = event.next_attempt_at
        assert retry_at is not None
        assert "email_payload_fingerprint" not in event.template_context
        assert "email_unsubmitted" not in event.template_context
    if history == "manual_contact_changed":
        prepare(email="replacement@example.com")

    def reject_send(_request):
        pytest.fail("The unverified email reached transport.")

    provider = _resend_with_transport(reject_send)
    assert not n.process_one(provider, now=retry_at, channel="email")
    with db.SessionLocal() as session:
        event = session.get(NotificationEventDB, queued.id)
        expected = {
            "uncertain": ("failed", "outcome_unknown"),
            "manual_contact_changed": ("skipped", "source_inactive"),
            "automatic": ("failed", "payload_retry_unverified"),
            "manual_marker": ("failed", "payload_retry_unverified"),
        }.get(history, ("failed", "payload_unverified"))
        assert (event.status, event.failure_code) == expected
    if history == "uncertain":
        [delivery] = client.get("/api/coach/email-deliveries").json()
        assert delivery["issue"] == "delivery_uncertain"
    if history in {"automatic", "manual_marker", "uncertain"}:
        assert not n.restore_verified_unsent_email(queued.id)
    assert client.post(f"{path}/resend").status_code == 409
    assert client.put(f"{path}/contact", json={"email": "replacement@example.com"}).status_code == 409


@pytest.mark.parametrize("address_changed", [False, True])
def test_legacy_email_with_original_queue_state_can_send(authenticated_api_client, address_changed):
    client = authenticated_api_client
    instructor = prepare()
    queued = n.enqueue_invite_for_coach(instructor, INVITE, "untouched-mail").email_delivery
    with db.SessionLocal.begin() as session:
        event = session.get(NotificationEventDB, queued.id)
        event.template_context = {
            key: value for key, value in event.template_context.items() if key != "email_unsubmitted"
        }
    sent = []

    def respond(request):
        sent.append((json.loads(request.content)["to"], request.headers["Idempotency-Key"]))
        return httpx.Response(200, json={"id": "432a39b5-c783-4136-a673-c2dd33bdd205"})

    provider = _resend_with_transport(respond)
    recipient = "guardian@example.com"
    if address_changed:
        recipient = "replacement@example.com"
        prepare(email=recipient)
        assert not n.process_one(provider, channel="email")
        assert not sent
        path = f"/api/coach/email-deliveries/{queued.id}/contact"
        assert client.put(path, json={"email": recipient}).status_code == 200
    assert n.process_one(provider, channel="email")
    assert sent == [([recipient], queued.id)]


def test_verified_cutover_restores_a_legacy_confirmation_contact_correction(authenticated_api_client):
    client = authenticated_api_client
    prepare(email=None)
    delivery_id = _confirm_future_appointment(client)["email_delivery"]["id"]
    contact_path = f"/api/coach/email-deliveries/{delivery_id}/contact"
    recipient = "verified-first-send@example.com"
    assert client.put(contact_path, json={"email": recipient}).status_code == 200
    with db.SessionLocal.begin() as session:
        event = session.get(NotificationEventDB, delivery_id)
        event.template_context = {
            key: value for key, value in event.template_context.items() if key != "email_unsubmitted"
        }
        assert event.next_attempt_at == event.updated_at
    sent = []

    def respond(request):
        sent.append((json.loads(request.content)["to"], request.headers["Idempotency-Key"]))
        return httpx.Response(200, json={"id": "432a39b5-c783-4136-a673-c2dd33bdd205"})

    provider = _resend_with_transport(respond)
    assert not n.process_one(provider, channel="email")
    assert not sent
    assert client.post(f"/api/coach/email-deliveries/{delivery_id}/resend").status_code == 409
    assert n.restore_verified_unsent_email(delivery_id)
    assert not n.restore_verified_unsent_email(delivery_id)
    assert n.process_one(provider, channel="email")
    assert sent == [([recipient], delivery_id)]
    assert not n.restore_verified_unsent_email(delivery_id)
    assert not n.process_one(provider, channel="email")


def _resend_with_transport(handler):
    return ResendEmailProvider(
        api_key="re_synthetic", from_email="Studio <studio@example.com>",
        transport=httpx.MockTransport(handler),
    )


def test_changed_confirmation_contact_can_be_corrected_before_the_first_attempt(authenticated_api_client):
    client = authenticated_api_client
    prepare(email="old-client@example.com")
    booked = _confirm_future_appointment(client)
    email_id = booked["email_delivery"]["id"]
    changed = client.post(f"/api/public/client-invites/{INVITE}/intake", json={
        "client_name": "Synthetic client",
        "email": "current-client@example.com",
        "location": {"address": "820 Lakeview Dr, Austin, TX"},
    })
    assert changed.status_code == 200, changed.text
    provider = Provider()
    assert not n.process_one(provider, channel="email")
    assert not provider.calls
    delivery, = client.get("/api/coach/email-deliveries").json()
    assert delivery["issue"] == "address_changed"
    assert delivery["can_edit_contact"] is True
    corrected = client.put(f"/api/coach/email-deliveries/{email_id}/contact", json={"email": "current-client@example.com"})
    assert corrected.status_code == 200, corrected.text
    assert corrected.json()["id"] == email_id
    assert n.process_one(provider, channel="email")
    (message, send_key), = provider.calls
    assert (message.recipient, send_key) == ("current-client@example.com", email_id)


def test_confirmation_snapshots_names_instant_location_and_calendar(authenticated_api_client, monkeypatch):
    monkeypatch.setenv("SWIM_CLIENT_INVITE_ORIGIN", ORIGIN)
    instructor = prepare()
    with db.SessionLocal.begin() as session:
        profile = session.get(InstructorDB, instructor)
        profile.business_name = "Studio North"
        profile.service_name = "Movement consultation"

    _confirm_future_appointment(authenticated_api_client)

    with db.SessionLocal.begin() as session:
        profile = session.get(InstructorDB, instructor)
        profile.business_name = "Renamed Studio"
        profile.timezone = "America/Los_Angeles"
        appointment = session.query(AppointmentDB).filter_by(request_id=REQUEST).one()
        start = timezones.storage_to_aware_utc(appointment.start_time)
        end = timezones.storage_to_aware_utc(appointment.end_time)
        uid = appointment.calendar_uid
        address = appointment.location_address

    monkeypatch.setenv("SWIM_CLIENT_INVITE_ORIGIN", "https://new.example.test")
    provider = Provider()
    assert n.process_one(provider, channel="email")
    [(message, _)] = provider.calls
    assert message.context["occurrences"] == [{"start_iso": start.isoformat(), "end_iso": end.isoformat()}]
    assert message.context["timezone"] == "America/Chicago"
    content = render_email(message)
    assert content.subject == "Movement consultation confirmed"
    assert "Studio North" in content.text
    zone = timezones.get_zone("America/Chicago")
    assert f"{start.astimezone(zone):%I:%M %p %Z} to {end.astimezone(zone):%I:%M %p %Z}" in content.text
    assert address in content.text
    assert client_request_status_url(ORIGIN, REQUEST) in content.text
    assert message.context["google_calendar_url"] in content.text
    query = parse_qs(urlsplit(message.context["google_calendar_url"]).query)
    assert query["dates"] == [f"{start:%Y%m%dT%H%M%SZ}/{end:%Y%m%dT%H%M%SZ}"]
    assert query["location"] == [address]
    assert content.ics == message.context["ics"]
    [calendar_event] = Calendar.from_ical(content.ics).walk("VEVENT")
    assert calendar_event.decoded("DTSTART") == start
    assert calendar_event.decoded("DTEND") == end
    assert calendar_event["UID"] == uid


@pytest.mark.parametrize("source_change", ["client_link", "cancelled", "invite_revoked"])
def test_claim_waits_for_request_before_locking_invite_and_rechecks_source(
    authenticated_api_client, source_change,
):
    prepare()
    email_id = _confirm_future_appointment(authenticated_api_client)["email_delivery"]["id"]
    provider = Provider()
    requesting_lock = Event()

    def mark_request_lock(_conn, _cursor, statement, *_args):
        if "FROM lesson_requests" in statement and "FOR UPDATE" in statement:
            requesting_lock.set()

    with ThreadPoolExecutor(max_workers=1) as pool, db.SessionLocal() as writer:
        writer.query(LessonRequestDB).filter_by(id=REQUEST).with_for_update().one()
        event.listen(db.engine, "before_cursor_execute", mark_request_lock)
        try:
            processing = pool.submit(n.process_one, provider, channel="email")
            assert requesting_lock.wait(timeout=5)
            invite = writer.query(InviteTokenDB).filter_by(token=INVITE).with_for_update(nowait=True).one()
            if source_change == "client_link":
                invite.client_id = "client_alice"
            elif source_change == "invite_revoked":
                invite.revoked_at = n.utcnow().replace(tzinfo=None)
            else:
                appointment = writer.query(AppointmentDB).filter_by(request_id=REQUEST).one()
                appointment.status = "cancelled"
                appointment.cancelled_at = n.utcnow().replace(tzinfo=None)
            writer.commit()
        finally:
            writer.rollback()
            event.remove(db.engine, "before_cursor_execute", mark_request_lock)
        assert not processing.result(timeout=5)

    assert provider.calls == []
    with db.SessionLocal() as session:
        row = session.get(NotificationEventDB, email_id)
        assert (row.status, row.failure_code, row.attempt_count) == ("skipped", "source_inactive", 0)


@pytest.mark.parametrize("revoked", [False, True])
def test_email_lease_retry_preserves_key_and_rechecks_source(migrated_postgres_db, revoked):
    instructor = prepare()
    n.enqueue_invite(instructor, INVITE, "email-lease")
    provider = Provider()
    now = n.utcnow()
    claim = n.claim_due(db.SessionLocal, provider, now, channel="email")
    assert claim and claim.message.channel == "email"
    provider.send(claim.message, claim.event_id)

    assert not n.process_one(provider, now=now + timedelta(seconds=119), channel="email")
    expired = now + timedelta(seconds=121)
    assert not n.process_one(provider, now=expired, channel="email")
    assert not n.complete_claim(db.SessionLocal, provider, claim, n.ProviderResult("accepted"))
    if revoked:
        with db.SessionLocal.begin() as session:
            session.get(InviteTokenDB, INVITE).revoked_at = n.utcnow().replace(tzinfo=None)

    retry_at = expired + timedelta(seconds=60)
    assert n.process_one(provider, now=retry_at, channel="email") is not revoked
    with db.SessionLocal() as session:
        row = session.get(NotificationEventDB, claim.event_id)
        expected = ("failed", "outcome_unknown", 1) if revoked else ("accepted", None, 2)
        assert (row.status, row.failure_code, row.attempt_count) == expected
    assert [key for _, key in provider.calls] == [claim.event_id] * (1 if revoked else 2)
