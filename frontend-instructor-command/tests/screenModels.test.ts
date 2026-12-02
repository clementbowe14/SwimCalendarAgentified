import assert from "node:assert/strict";
import test from "node:test";
import { InstructorCommandApiError, MockInstructorCommandApi } from "../src/api/instructorApi.js";
import { candidateSlots, snapshot } from "../src/api/mockData.js";
import { renderAvailabilityFinder } from "../src/components/AvailabilityFinder.js";
import { renderClientDetail } from "../src/components/ClientDetail.js";
import { renderRequestManagement } from "../src/components/RequestManagement.js";
import { renderSettingsRules } from "../src/components/SettingsRules.js";
import { renderTodaySchedule } from "../src/components/TodaySchedule.js";
import {
  buildAgendaRows,
  buildAvailabilityRangeRequest,
  buildFindSlotsRequest,
  buildReadinessReport,
  findFeaturedClient,
  requestDateLabel,
  slotExplanation,
  summarizeRequests,
} from "../src/domain/screenModels.js";
import { schedulingPolicyDraftFromPolicy } from "../src/domain/schedulingPolicy.js";

test("Today schedule renders lessons, travel, buffers, and open gaps", () => {
  const html = renderTodaySchedule(snapshot);
  const agendaRows = buildAgendaRows(snapshot.schedule);

  assert.equal(agendaRows.some((row) => row.tone === "buffer"), true);
  assert.match(html, /Maya Chen/);
  assert.match(html, /Recovery buffer/);
  assert.match(html, /Open gap/);
});

test("Today schedule never presents canceled lessons as an on-time departure", () => {
  const canceledSnapshot = structuredClone(snapshot);
  canceledSnapshot.schedule = canceledSnapshot.schedule.map((item) => (
    item.kind === "lesson" ? { ...item, status: "canceled" as const } : item
  ));
  const html = renderTodaySchedule(canceledSnapshot);

  assert.match(html, /No active lessons that day/);
  assert.doesNotMatch(html, /On time/);
});

test("request labels preserve provider-local wall time for naive and offset timestamps", () => {
  assert.match(requestDateLabel(snapshot.requests[0], snapshot.instructor.timezone), /6:00 PM-6:45 PM/);
  const offsetRequest = structuredClone(snapshot.requests[0]);
  offsetRequest.requested_slot.start_time = "2026-08-27T18:00:00-05:00";
  offsetRequest.requested_slot.end_time = "2026-08-27T18:45:00-05:00";

  assert.match(requestDateLabel(offsetRequest, "America/Chicago"), /6:00 PM-6:45 PM/);
});

test("Availability Finder builds backend-shaped slot requests and renders safety evidence", async () => {
  const api = new MockInstructorCommandApi();
  const client = findFeaturedClient(snapshot, "client_sofia");
  const range = { start_date: snapshot.date, end_date: "2026-08-29" };
  const request = buildAvailabilityRangeRequest(client, range);
  const result = await api.searchAvailability(request, snapshot.instructor.id);
  result.available_slots[0].evidence = {
    free_at: "2026-08-29T14:30:00Z",
    from_shift_start: false,
    ready_at: "2026-08-29T14:55:00Z",
    search_start_at: "2026-08-29T15:00:00Z",
    rounded_start_at: null,
    gap_end_at: "2026-08-29T16:30:00Z",
    outbound: {
      departure_at: "2026-08-29T17:00:00Z",
      deadline_at: "2026-08-29T17:30:00Z",
      travel_mins: 8,
      buffer_mins: 10,
    },
  };
  const html = renderAvailabilityFinder(snapshot, {
    clients: snapshot.clients, selectedClient: client, range, bounds: range, rangeError: "",
    result, availability: { status: "current", message: "" },
  });

  assert.deepEqual(request.windows.map(({ days }) => days), [["thursday"], ["saturday"]]);
  assert.equal(request.client_address, client.default_location.address);
  assert.match(result.available_slots[0].start_time, /^2026-08-29T10:00:00-05:00$/);
  assert.match(html, /Travel 8 min/);
  assert.match(html, /15 min rounding/);
  assert.match(html, /Travel and buffer clear by 9:55 AM CDT\. This search allows starts from 10:00 AM CDT\./);
  assert.match(html, /This gap ends at 11:30 AM CDT\./);
  assert.match(html, /Leave at 12:00 PM CDT to allow 8 min for travel and 10 min for buffer before 12:30 PM CDT/);
});

test("Finder evidence distinguishes the two occurrences of a repeated hour", () => {
  const explanation = slotExplanation({
    ...candidateSlots[0],
    start_time: "2026-11-01T01:00:00-06:00",
    evidence: {
      free_at: "2026-11-01T06:47:00Z",
      from_shift_start: false,
      ready_at: "2026-11-01T06:57:00.000100Z",
      search_start_at: null,
      rounded_start_at: "2026-11-01T07:00:00Z",
      gap_end_at: "2026-11-01T08:00:00Z",
      outbound: null,
    },
  }, "America/Chicago");
  assert.match(explanation, /clear just after 1:57 AM CDT\. Rounded to 1:00 AM CST\./);
});

test("Client Detail renders contact, availability, notes, and next lesson state", () => {
  const html = renderClientDetail(snapshot, "client_maya");

  assert.match(html, /Maya Chen/);
  assert.match(html, /Parent prefers text/);
  assert.match(html, /Mon, Wed, Thu 16:00-18:00/);
  assert.match(html, /Riverside Aquatic Center/);
});

test("Settings renders only the canonical provider-editable scheduling policy", () => {
  const html = renderSettingsRules(
    snapshot.scheduling_policy,
    schedulingPolicyDraftFromPolicy(snapshot.scheduling_policy),
  );

  assert.deepEqual(
    snapshot.scheduling_policy.distance_buffer_tiers.map((tier) => tier.buffer_mins),
    [10, 20, 30],
  );
  assert.equal(snapshot.scheduling_policy.post_break_recovery_mins, 15);
  assert.match(html, /Under 5 mi/);
  assert.match(html, /Over 10 mi/);
  assert.match(html, /role="switch"/);
  assert.match(html, /name="distance_buffers_enabled"/);
  assert.match(html, /name="tier\.near\.buffer_mins"/);
  assert.match(html, /name="post_break_recovery_mins"/);
  assert.match(html, /15-minute local-time boundaries/);
  assert.doesNotMatch(html, /payments|rounding_increment_mins|shift start/i);
  assert.match(html, /data-scheduling-policy-form/);
});

test("Request management summarizes clear and at-risk pending requests", () => {
  const summary = summarizeRequests(snapshot.requests);
  const html = renderRequestManagement(snapshot);

  assert.equal(summary.totalPending, 2);
  assert.equal(summary.clear, 1);
  assert.equal(summary.atRisk, 1);
  assert.match(html, /Sofia Martinez/);
  assert.match(html, /At risk/);
  assert.doesNotMatch(html, /data-confirm-slot-id=/);
});

test("Request management carries action data only for the selected request-bound alternative", () => {
  const selectedAlternative = candidateSlots[1];
  const selectedSnapshot = {
    ...snapshot,
    requests: [
      {
        ...snapshot.requests[0],
        requested_slot: selectedAlternative,
        alternative_slots: [selectedAlternative, candidateSlots[2]],
      },
    ],
  };

  const html = renderRequestManagement(selectedSnapshot);

  assert.match(
    html,
    /data-confirm-request="req_sofia_0827" data-confirm-slot-id="slot_sofia_0827_1845"/,
  );
  assert.equal((html.match(/data-confirm-slot-id=/g) ?? []).length, 1);
});

test("Mock confirmation returns one appointment and its single-event calendar handoff", async () => {
  const api = new MockInstructorCommandApi();
  const confirmed = await api.confirmRequest("req_sofia_0827");
  const updated = await api.getSnapshot(snapshot.instructor.id, snapshot.date);

  assert.equal(confirmed.status, "confirmed");
  assert.equal(confirmed.appointment_id, "appt_req_sofia_0827_1");
  assert.deepEqual(confirmed.appointment_ids, [confirmed.appointment_id]);
  assert.deepEqual(confirmed.calendar_links?.google_events.map(({ start_iso, end_iso }) => [start_iso, end_iso]), [
    ["2026-08-27T18:00:00.000Z", "2026-08-27T18:45:00.000Z"],
  ]);
  assert.deepEqual(await api.getAppointmentCalendarLinks(confirmed.appointment_ids[0]), confirmed.calendar_links);
  assert.equal(confirmed.email_delivery?.status, "queued");
  assert.equal(updated.requests.find((request) => request.id === "req_sofia_0827")?.status, "approved");
  assert.equal(candidateSlots[0].start_time, "2026-08-27T18:00:00");
});

test("Mock confirmation persists a selected alternative and enforces deterministic replay", async () => {
  const api = new MockInstructorCommandApi();
  const selectedAlternative = candidateSlots[1];

  const confirmed = await api.confirmRequest("req_sofia_0827", selectedAlternative.id);
  const explicitReplay = await api.confirmRequest("req_sofia_0827", selectedAlternative.id);
  const omittedReplay = await api.confirmRequest("req_sofia_0827");
  const updated = await api.getSnapshot(snapshot.instructor.id, snapshot.date);
  const updatedRequest = updated.requests.find((request) => request.id === "req_sofia_0827");

  assert.equal(updatedRequest?.status, "approved");
  assert.equal(updatedRequest?.requested_slot.id, selectedAlternative.id);
  assert.equal(updatedRequest?.requested_slot.start_time, selectedAlternative.start_time);
  assert.deepEqual(confirmed.appointment_ids, [confirmed.appointment_id]);
  assert.deepEqual(confirmed.calendar_links?.google_events.map(({ start_iso, end_iso }) => [start_iso, end_iso]), [
    ["2026-08-27T18:45:00.000Z", "2026-08-27T19:30:00.000Z"],
  ]);
  assert.deepEqual(explicitReplay, confirmed);
  assert.deepEqual(omittedReplay, confirmed);
  assert.equal(
    updated.email_deliveries.filter((delivery) => delivery.id === "delivery_confirmation_req_sofia_0827").length,
    1,
  );

  await assert.rejects(
    () => api.confirmRequest("req_sofia_0827", candidateSlots[2].id),
    (error: unknown) =>
      error instanceof InstructorCommandApiError
      && error.status === 409
      && error.code === "LESSON_REQUEST_CONFIRM_CONFLICT",
  );

  const afterConflict = await api.getSnapshot(snapshot.instructor.id, snapshot.date);
  assert.equal(
    afterConflict.requests.find((request) => request.id === "req_sofia_0827")?.requested_slot.id,
    selectedAlternative.id,
  );
});

test("Readiness report covers every representative screen and calls out backend gaps", () => {
  const report = buildReadinessReport();

  assert.deepEqual(
    report.map((screen) => screen.screen),
    ["Today schedule", "Availability Finder/New Client", "Client Detail", "Settings", "Request management"],
  );
  assert.equal(report.some((screen) => !screen.isReadyForBackend), true);
  assert.equal(report.find((screen) => screen.screen === "Settings")?.isReadyForBackend, true);
  assert.equal(
    report.some((screen) =>
      screen.missingApiContracts.includes("coach client notes, availability, lesson history, and progress detail fields"),
    ),
    true,
  );
});

test("legacy screen models supply a placeholder when the snapshot has no clients", () => {
  const quietSnapshot = {
    ...snapshot,
    clients: [],
    schedule: [],
  };
  const client = findFeaturedClient(quietSnapshot, "missing_client");
  const request = buildFindSlotsRequest(quietSnapshot.instructor.id, client, quietSnapshot.date);

  assert.equal(client.id, "client_new");
  assert.equal(request.client_name, "New client");
  assert.equal(request.location.is_instructor_facility, true);
});
