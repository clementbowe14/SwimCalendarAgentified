from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from threading import Barrier, BoundedSemaphore, Event
from unittest.mock import Mock
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError, OperationalError

from app import coach_rescheduling, db, timezones
from app.auth import CSRF_HEADER_NAME
from app.external_calendar import CalendarBusyInterval, CalendarBusySnapshot
from app.models import (
    AppointmentDB, AppointmentRescheduleOptionDB, ClientAvailabilityWindowDB,
    InstructorDB, LessonRequestDB, ProviderWorkingHoursDB, SchedulerSettingsDB,
)
from tests.test_coach_appointment_cancellation import _appointment_state, _next_thursday, _test_appointment
from tests.test_issue47_scheduling_policy import _update_payload
from tests.test_one_time_booking_scope import INVITE_PATH, _one_time_slot
from tests.test_public_calendar_availability import _connect, _mock_google


def test_moves_a_confirmed_request_and_reads_the_new_calendar_time(authenticated_api_client):
    client = authenticated_api_client
    appointment_id, token, booking = _confirmed(client)
    before = _appointment_state(appointment_id)
    public_path = f"/api/public/lesson-requests/{token}"
    old_links = client.get(public_path).json()["confirmation"]["calendar_links"]
    dates = parse_qs(urlsplit(old_links["google"]).query)["dates"][0]
    old_google = f"{public_path}/calendar/google?{urlencode({'dates': dates})}"

    day = timezones.storage_to_local(before["start_time"], "America/Chicago").date()
    same_day = _options(client, appointment_id, day)
    starts = [timezones.to_utc_storage(datetime.fromisoformat(slot["start_iso"])) for slot in same_day["slots"]]
    assert before["start_time"] not in starts
    assert any(before["start_time"] < start < before["end_time"] for start in starts)

    selected, *others = _options(client, appointment_id, day + timedelta(days=1))["slots"]
    moved = _move(client, appointment_id, selected["id"])
    assert moved.status_code == 200, moved.text
    replacement_id = moved.json()["appointment_id"]
    assert replacement_id != appointment_id
    assert _move(client, appointment_id, selected["id"]).json() == moved.json()
    stale = _move(client, appointment_id, others[0]["id"])
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "APPOINTMENT_STALE"
    assert _appointment_state(appointment_id) == {**before, "status": "rescheduled", "revision": 2}

    start, end = _instants(selected)
    assert not db.has_active_schedule_conflict("inst_001", before["start_time"], before["end_time"])
    assert db.has_active_schedule_conflict("inst_001", start, end)
    with db.SessionLocal() as session:
        replacement = session.get(AppointmentDB, replacement_id)
        assert replacement.replaces_appointment_id == appointment_id
        assert replacement.request_id == before["request_id"]
        assert (replacement.start_time, replacement.end_time) == (start, end)
        request = session.get(LessonRequestDB, replacement.request_id)
        assert request.status == "confirmed"
        assert (request.slot_start, request.slot_end) == (before["start_time"], before["end_time"])

    current = client.get(public_path).json()
    assert current["status"] == "confirmed"
    assert _instants(current["slot"]) == (start, end)
    links = current["confirmation"]["calendar_links"]
    assert len(links["google_events"]) == 1
    assert _instants(links["google_events"][0]) == (start, end)
    assert client.get(links["ics"]).text.count("BEGIN:VEVENT") == 1
    assert client.get(old_google, follow_redirects=False).status_code == 409
    assert client.get(booking["calendar_links"]["ics"]).status_code == 409
    confirm_again = client.post(f"/api/coach/lesson-requests/{token}/confirm", json={})
    assert confirm_again.json()["appointment_ids"] == [replacement_id]

    cancelled = client.post(f"{_path(replacement_id)}/cancel", json={"expected_revision": 1})
    assert cancelled.status_code == 204, cancelled.text
    assert client.get(public_path).json()["status"] == "cancelled"


@pytest.mark.parametrize("changed", ["blocker", "hours", "client", "calendar"])
def test_rechecks_constraints_and_keeps_the_original(authenticated_api_client, monkeypatch, changed):
    client = authenticated_api_client
    appointment_id, _, _ = _confirmed(client)
    before = _appointment_state(appointment_id)
    day = timezones.storage_to_local(before["start_time"], "America/Chicago").date() + timedelta(days=1)
    if changed == "calendar":
        _connect()
        query = Mock(return_value=CalendarBusySnapshot("verified", ()))
        _mock_google(monkeypatch, query)
    options = _options(client, appointment_id, day)
    assert options["client_name"] == "Sofia Martinez"
    assert options["duration_mins"] == 45
    selected = options["slots"][0]
    assert selected["evidence"] is not None
    start, end = _instants(selected)
    with db.SessionLocal.begin() as session:
        if changed == "blocker":
            session.add(_test_appointment(
                "app_reschedule_block", event_type="block", blocker_kind="unavailable", client_id=None,
                location_address=None, lat=None, lng=None, start_time=start, end_time=end,
            ))
        elif changed == "hours":
            hours = session.get(ProviderWorkingHoursDB, ("inst_001", day.weekday()))
            hours.enabled, hours.start_time, hours.end_time = False, None, None
        elif changed == "client":
            session.add(ClientAvailabilityWindowDB(
                id="window_reschedule_changed", client_id=before["client_id"], instructor_id="inst_001",
                day_mask=1 << ((day.weekday() + 1) % 7), start_time=time(9), end_time=time(10), position=0,
            ))
    if changed == "calendar":
        query.return_value = CalendarBusySnapshot(
            "verified", (CalendarBusyInterval(timezones.storage_to_aware_utc(start), timezones.storage_to_aware_utc(end)),),
        )
        query.reset_mock()

    failed = _move(client, appointment_id, selected["id"])
    assert failed.status_code == 409, failed.text
    assert failed.json()["error"]["code"] == "SCHEDULING_CONFLICT"
    if changed == "calendar":
        query.assert_called()
    assert _appointment_state(appointment_id) == before
    assert not _replacement_ids(appointment_id)


def test_snapshot_change_after_calendar_validation_rolls_back(authenticated_api_client, monkeypatch):
    client = authenticated_api_client
    appointment_id, _, _ = _confirmed(client)
    before = _appointment_state(appointment_id)
    day = timezones.storage_to_local(before["start_time"], "America/Chicago").date() + timedelta(days=1)
    selected = _options(client, appointment_id, day)["slots"][0]
    start, end = _instants(selected)
    evaluate = coach_rescheduling._search_replacement_times

    def add_block_after_validation(*args, **kwargs):
        result = evaluate(*args, **kwargs)
        assert result.slots
        with db.SessionLocal.begin() as session:
            session.add(_test_appointment(
                "app_reschedule_adjacent", start_time=end, end_time=end + timedelta(minutes=15),
                location_address="Far location", lat=33.44, lng=-94.04,
            ))
        return result

    monkeypatch.setattr(coach_rescheduling, "_search_replacement_times", add_block_after_validation)
    response = _move(client, appointment_id, selected["id"])
    assert response.status_code == 409, response.text
    assert not db.has_active_schedule_conflict("inst_001", start, end)
    assert _appointment_state(appointment_id) == before
    assert not _replacement_ids(appointment_id)


def test_a_direct_booking_can_move_to_an_overlapping_time_after_rollback(authenticated_api_client):
    client = authenticated_api_client
    original_slot = _one_time_slot(client)
    payload = {
        "client_id": "client_sofia", "client_name": "Sofia Martinez", "client_address": "820 Lakeview Dr, Austin, TX",
        "start_time": original_slot["start_iso"], "duration_mins": 45, "idempotency_key": "move-direct-booking",
    }
    booked = client.post("/api/coach/bookings", json=payload)
    assert booked.status_code == 200, booked.text
    appointment_id = booked.json()["appointment_id"]
    before = _appointment_state(appointment_id)
    day = timezones.storage_to_local(before["start_time"], "America/Chicago").date()
    selected = next(
        slot for slot in _options(client, appointment_id, day)["slots"]
        if before["start_time"] < _instants(slot)[0] < before["end_time"]
    )
    assert selected in _options(client, appointment_id, day)["slots"]
    _options(client, appointment_id, day + timedelta(days=1))

    def reject_insert(session, *_):
        if any(
            isinstance(row, AppointmentDB) and row.replaces_appointment_id == appointment_id
            for row in session.new
        ):
            raise IntegrityError("synthetic replacement failure", None, RuntimeError())

    event.listen(db.SessionLocal, "before_flush", reject_insert)
    try:
        failed = _move(client, appointment_id, selected["id"])
        assert failed.status_code == 409, failed.text
    finally:
        event.remove(db.SessionLocal, "before_flush", reject_insert)
    assert _appointment_state(appointment_id) == before
    assert not _replacement_ids(appointment_id)

    moved = _move(client, appointment_id, selected["id"])
    assert moved.status_code == 200, moved.text
    replacement_id = moved.json()["appointment_id"]
    assert _replacement_ids(appointment_id) == {replacement_id}
    assert client.get(f"{_path(replacement_id)}/calendar.ics").status_code == 200
    replay = client.post("/api/coach/bookings", json=payload)
    assert replay.status_code == 200
    assert replay.json()["appointment_id"] == appointment_id
    assert replay.json()["appointment_rescheduled"] is True
    assert replay.json()["calendar_links"] is None


@pytest.mark.parametrize("same_choice", [True, False])
def test_two_concurrent_moves_create_one_replacement(authenticated_api_client, monkeypatch, same_choice):
    client = authenticated_api_client
    appointment_id, _, _ = _confirmed(client)
    slots = _options(client, appointment_id)["slots"]
    picks = (slots[0]["id"], slots[0 if same_choice else 1]["id"])
    responses = _concurrent_moves(client, [(appointment_id, option) for option in picks], monkeypatch)

    assert sorted(response.status_code for response in responses) == ([200, 200] if same_choice else [200, 409])
    replacements = {response.json()["appointment_id"] for response in responses if response.status_code == 200}
    assert _replacement_ids(appointment_id) == replacements
    assert len(replacements) == 1


def test_concurrent_moves_recheck_other_appointments_that_share_the_target_day(authenticated_api_client, monkeypatch):
    client = authenticated_api_client
    first_id, second_id = "app_move_first", "app_move_second"
    other_start = datetime(2028, 3, 3, 20)
    with db.SessionLocal.begin() as session:
        session.add(_test_appointment(first_id))
        session.add(_test_appointment(
            second_id, start_time=other_start, end_time=other_start + timedelta(minutes=45),
            location_address="Another site", lat=30.5, lng=-97.9,
        ))
    day = _next_thursday() + timedelta(days=1)
    first_choices = _options(client, first_id, day)["slots"]
    second_choices = _options(client, second_id, day)["slots"]
    first, second = next(
        (a, b) for a in first_choices for b in second_choices if _instants(a)[1] == _instants(b)[0]
    )
    responses = _concurrent_moves(client, [(first_id, first["id"]), (second_id, second["id"])], monkeypatch)
    assert sorted(response.status_code for response in responses) == [200, 409]
    assert next(response for response in responses if response.status_code == 409).json()["error"]["code"] == "SCHEDULING_CONFLICT"
    assert len(_replacement_ids(first_id) | _replacement_ids(second_id)) == 1


@pytest.mark.parametrize("first_writer", ["move", "book"])
def test_move_and_direct_booking_recheck_travel_under_the_same_lock(authenticated_api_client, monkeypatch, first_writer):
    client = authenticated_api_client
    appointment_id = "app_reschedule_before_book"
    with db.SessionLocal.begin() as session:
        session.add(_test_appointment(appointment_id))
    day = _next_thursday() + timedelta(days=1)
    booking_details = {
        "client_name": "Travel client", "client_address": "800 West Lake Dr, Austin, TX", "duration_mins": 45,
    }
    free = client.post("/api/coach/availability", json={**booking_details, "requested_date": day.isoformat()})
    assert free.status_code == 200, free.text
    direct_starts = {timezones.to_utc_storage(datetime.fromisoformat(slot["start_iso"]))
                     for slot in free.json()["available_slots"]}
    selected = next(slot for slot in _options(client, appointment_id, day)["slots"] if _instants(slot)[1] in direct_starts)
    booking = {**booking_details, "start_time": selected["end_iso"], "idempotency_key": "reschedule-direct-race"}
    lock = db.lock_provider_schedule_starts
    first_locked, second_waiting = Event(), Event()

    def interleave(session, instructor_id, timezone_name, *starts):
        action = "book" if len(starts) == 1 else "move"
        if action == first_writer:
            lock(session, instructor_id, timezone_name, *starts)
            first_locked.set()
            assert second_waiting.wait(timeout=10)
        else:
            second_waiting.set()
            lock(session, instructor_id, timezone_name, *starts)

    monkeypatch.setattr(db, "lock_provider_schedule_starts", interleave)
    actions = {
        "move": lambda: _move(client, appointment_id, selected["id"]),
        "book": lambda: client.post("/api/coach/bookings", json=booking),
    }
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(actions[first_writer])
        assert first_locked.wait(timeout=10)
        second_writer = "move" if first_writer == "book" else "book"
        second = pool.submit(actions[second_writer])
        accepted, rejected = first.result(), second.result()
    assert accepted.status_code == 200, accepted.text
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["error"]["code"] == "SCHEDULING_CONFLICT"
    assert _appointment_state(appointment_id)["status"] == ("rescheduled" if first_writer == "move" else "scheduled")


def test_coach_calendar_reads_the_anchor_and_occurrences_from_one_snapshot(authenticated_api_client):
    client = authenticated_api_client
    appointment_id, _, booking = _confirmed(client)
    before = _appointment_state(appointment_id)
    day = timezones.storage_to_local(before["start_time"], "America/Chicago").date() + timedelta(days=1)
    selected = _options(client, appointment_id, day)["slots"][0]
    anchor_read, moved = Event(), Event()

    def wait_for_move(_connection, _cursor, statement, _parameters, context, _executemany):
        if anchor_read.is_set() or "FROM appointments" not in statement:
            return
        if not any(appointment_id in params.values() for params in context.compiled_parameters):
            return
        anchor_read.set()
        assert moved.wait(timeout=10)

    def after_anchor():
        try:
            assert anchor_read.wait(timeout=10)
            return _move(client, appointment_id, selected["id"])
        finally:
            moved.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(after_anchor)
        event.listen(db.engine, "after_cursor_execute", wait_for_move)
        try:
            ics = client.get(booking["calendar_links"]["ics"])
        finally:
            event.remove(db.engine, "after_cursor_execute", wait_for_move)
        result = future.result()
    assert result.status_code == 200, result.text
    assert ics.status_code == 200, ics.text
    assert f"UID:{before['calendar_uid']}" in ics.text
    assert client.get(booking["calendar_links"]["ics"]).status_code == 409


def test_provider_working_hours_and_policy_stay_locked_through_a_move(authenticated_api_client, monkeypatch):
    client = authenticated_api_client
    appointment_id, _, _ = _confirmed(client)
    policy_path = "/api/coach/scheduling-policy"
    policy = client.get(policy_path).json()
    saved = client.put(policy_path, json=_update_payload(policy))
    assert saved.status_code == 200, saved.text
    day = _next_thursday() + timedelta(days=1)
    selected = _options(client, appointment_id, day)["slots"][0]
    write = coach_rescheduling._replace_appointment
    checked = []

    def check_held_rows(session, *args):
        for model, key in (
            (InstructorDB, "inst_001"),
            (ProviderWorkingHoursDB, ("inst_001", day.weekday())),
            (SchedulerSettingsDB, "inst_001"),
        ):
            try:
                with db.SessionLocal.begin() as editing:
                    editing.get(model, key, with_for_update={"nowait": True})
            except OperationalError as blocked:
                checked.append(blocked.orig.sqlstate)
        return write(session, *args)

    monkeypatch.setattr(coach_rescheduling, "_replace_appointment", check_held_rows)
    moved = _move(client, appointment_id, selected["id"])
    assert moved.status_code == 200, moved.text
    assert checked == ["55P03"] * 3


def test_option_publication_releases_capacity_when_the_appointment_is_locked(authenticated_api_client):
    client = authenticated_api_client
    appointment_id, _, _ = _confirmed(client)
    path = f"{_path(appointment_id)}/reschedule/search"
    body = {"expected_revision": 1, "requested_date": _next_thursday().isoformat()}
    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.SessionLocal.begin() as holder:
            holder.get(AppointmentDB, appointment_id, with_for_update=True)
            result = pool.submit(client.post, path, json=body).result(timeout=6)
            assert result.status_code == 503, result.text
            assert result.json()["error"]["code"] == "AVAILABILITY_SEARCH_BUDGET_EXCEEDED"
    assert client.post(path, json=body).status_code == 200


def test_committed_replay_bypasses_a_saturated_availability_budget(authenticated_api_client, monkeypatch):
    client = authenticated_api_client
    appointment_id, _, _ = _confirmed(client)
    selection = _options(client, appointment_id)["slots"][0]["id"]
    moved = _move(client, appointment_id, selection)
    assert moved.status_code == 200, moved.text
    busy = BoundedSemaphore(1)
    busy.acquire()
    monkeypatch.setattr(client.app.state, "provider_availability_reads", busy)
    try:
        replay = _move(client, appointment_id, selection)
        assert replay.status_code == 200, replay.text
        assert replay.json() == moved.json()
    finally:
        busy.release()


def test_rejects_unscoped_expired_and_legacy_selections(api_client, coach_auth_headers):
    client = api_client
    appointment_id, _, _ = _confirmed(client, headers=coach_auth_headers)
    options = _options(client, appointment_id, headers=coach_auth_headers)["slots"]
    before = _appointment_state(appointment_id)
    with db.SessionLocal.begin() as session:
        session.add(InstructorDB(
            id="inst_reschedule_other", name="Other", main_address="500 Other Ave", lat=30.27, lng=-97.74,
        ))
        session.flush()
        session.add(_test_appointment("foreign_reschedule", instructor_id="inst_reschedule_other"))
        session.get(AppointmentRescheduleOptionDB, options[0]["id"]).expires_at = datetime(2000, 1, 1)

    path = f"{_path(appointment_id)}/reschedule/search"
    assert client.post(path, json={"expected_revision": 1}).status_code == 401
    no_csrf = {key: value for key, value in coach_auth_headers.items() if key != CSRF_HEADER_NAME}
    assert _move(client, appointment_id, options[0]["id"], headers=no_csrf).status_code == 403
    foreign = _move(client, "foreign_reschedule", options[0]["id"], headers=coach_auth_headers)
    missing = _move(client, "missing_reschedule", options[0]["id"], headers=coach_auth_headers)
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json() == missing.json()
    expired = _move(client, appointment_id, options[0]["id"], headers=coach_auth_headers)
    assert expired.status_code == 409
    assert expired.json()["error"]["code"] == "RESCHEDULE_OPTION_UNAVAILABLE"

    with db.SessionLocal.begin() as session:
        linked = session.get(LessonRequestDB, before["request_id"])
        linked.recurrence, linked.recurrence_count = "weekly", 2
    recurring = client.post(path, json={"expected_revision": 1}, headers=coach_auth_headers)
    assert recurring.status_code == 409
    assert recurring.json()["error"]["code"] == "APPOINTMENT_NOT_RESCHEDULABLE"
    assert _appointment_state(appointment_id) == before


def _confirmed(client, *, headers=None):
    slot = _one_time_slot(client)
    created = client.post(f"{INVITE_PATH}/lesson-requests", json={"slot_id": slot["id"]})
    assert created.status_code == 200, created.text
    token = created.json()["id"]
    response = client.post(f"/api/coach/lesson-requests/{token}/confirm", json={}, headers=headers)
    assert response.status_code == 200, response.text
    booking = response.json()
    return booking["appointment_id"], token, booking


def _path(appointment_id):
    return f"/api/coach/appointments/{appointment_id}"


def _options(client, appointment_id, day=None, *, headers=None):
    body = {"expected_revision": 1}
    if day is not None:
        body["requested_date"] = day.isoformat()
    result = client.post(f"{_path(appointment_id)}/reschedule/search", json=body, headers=headers)
    assert result.status_code == 200, result.text
    return result.json()


def _move(client, appointment_id, slot_id, *, headers=None):
    return client.post(
        f"{_path(appointment_id)}/reschedule", json={"expected_revision": 1, "slot_id": slot_id}, headers=headers,
    )


def _concurrent_moves(client, picks, monkeypatch):
    both_verified = Barrier(2)
    evaluate = coach_rescheduling._search_replacement_times

    def verify_together(*args, **kwargs):
        result = evaluate(*args, **kwargs)
        assert result.slots
        both_verified.wait(timeout=10)
        return result

    monkeypatch.setattr(coach_rescheduling, "_search_replacement_times", verify_together)
    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(lambda pick: _move(client, *pick), picks))


def _instants(slot):
    return tuple(timezones.to_utc_storage(datetime.fromisoformat(slot[key])) for key in ("start_iso", "end_iso"))


def _replacement_ids(appointment_id):
    with db.SessionLocal() as session:
        return {
            row.id for row in session.query(AppointmentDB).filter_by(replaces_appointment_id=appointment_id).all()
        }
