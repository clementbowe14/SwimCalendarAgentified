import assert from "node:assert/strict";
import test from "node:test";
import { InstructorCommandApiError, MockInstructorCommandApi } from "../src/api/instructorApi.js";
import { candidateSlots, snapshot } from "../src/api/mockData.js";
import { renderRequestAlternatives } from "../src/components/RequestAlternatives.js";
import { renderRequestManagement } from "../src/components/RequestManagement.js";
import { sameRequestForAlternativeSearch } from "../src/domain/requestAlternatives.js";

const request = snapshot.requests[0];
const instructorId = snapshot.instructor.id;

function errorCode(code: string): (error: unknown) => boolean {
  return (error) => error instanceof InstructorCommandApiError && error.code === code;
}

test("mock alternatives are request-bound, limited to five distinct current slots, and can be replaced", async () => {
  const api = new MockInstructorCommandApi();
  const { slots, id, timezone, client_availability_known } = await api.searchRequestAlternatives(request.id, instructorId);
  assert.equal(id, request.id);
  assert.equal(timezone, snapshot.instructor.timezone);
  assert.equal(client_availability_known, true);
  assert.equal(slots.length > 5, true);
  assert.equal(slots.every((slot) => slot.target_location.address === request.requested_slot.target_location.address), true);
  const ids = slots.map((slot) => slot.id);
  for (const invalid of [[], ids.slice(0, 6), [ids[0], ids[0]]]) {
    await assert.rejects(() => api.requestAlternatives(request.id, invalid, instructorId), errorCode("VALIDATION_ERROR"));
  }
  const otherSearch = await api.searchRequestAlternatives(snapshot.requests[1].id, instructorId);
  await assert.rejects(
    () => api.requestAlternatives(request.id, [otherSearch.slots[0].id], instructorId),
    errorCode("ALTERNATIVE_SLOT_CONTEXT_MISMATCH"),
  );
  await assert.rejects(
    () => api.requestAlternatives(request.id, [request.alternative_slots[0].id], instructorId),
    errorCode("ALTERNATIVE_SLOT_CONTEXT_MISMATCH"),
  );

  const chosen = ids.slice(1, 6);
  const response = await api.requestAlternatives(request.id, chosen, instructorId);
  assert.equal(response.status, "needs_alternatives");
  assert.equal(response.appointment_id, null);
  const awaiting = (await api.getSnapshot(instructorId, snapshot.date)).requests[0];
  assert.equal(awaiting.status, "needs_alternatives");
  assert.deepEqual(awaiting.alternative_slots.map((slot) => slot.start_time), slots.slice(1, 6).map((slot) => slot.start_time));

  const updatedSearch = await api.searchRequestAlternatives(request.id, instructorId);
  await assert.rejects(
    () => api.requestAlternatives(request.id, chosen, instructorId),
    errorCode("ALTERNATIVE_SLOT_CONTEXT_MISMATCH"),
  );
  await api.requestAlternatives(request.id, [updatedSearch.slots[0].id], instructorId);
  const latest = await api.getSnapshot(instructorId, snapshot.date);
  assert.equal(latest.requests[0].alternative_slots.length, 1);
  assert.equal(latest.email_deliveries.length, snapshot.email_deliveries.length);
});

test("mock search scopes protected requests to their owner and refuses closed requests", async () => {
  const api = new MockInstructorCommandApi();
  await assert.rejects(() => api.searchRequestAlternatives(request.id, "different-instructor"), errorCode("CALENDAR_CONNECTION_OWNER_CHANGED"));
  await assert.rejects(() => api.searchRequestAlternatives("missing-request", instructorId), errorCode("LESSON_REQUEST_NOT_FOUND"));
  await api.confirmRequest(request.id);
  await assert.rejects(() => api.searchRequestAlternatives(request.id, instructorId), errorCode("INVALID_SCHEDULING_REQUEST"));
});

test("alternative picker renders local option times, feasibility, availability and selection limits", () => {
  const slot = {
    ...candidateSlots[1],
    start_time: "2026-08-29T02:00:00Z",
    end_time: "2026-08-29T02:45:00Z",
    evidence: {
      free_at: "2026-08-29T01:35:00Z",
      from_shift_start: false,
      ready_at: "2026-08-29T01:53:00Z",
      search_start_at: null,
      rounded_start_at: "2026-08-29T02:00:00Z",
      gap_end_at: "2026-08-29T03:30:00Z",
      outbound: null,
    },
  };
  const slots = [slot, ...Array.from({ length: 5 }, (_, index) => ({ ...candidateSlots[2], id: `other-${index}` }))];
  const result = { id: request.id, timezone: "America/Chicago", client_availability_known: false, slots };
  const html = renderRequestAlternatives({
    request, instructorId, view: { status: "ready", result, selectedIds: slots.slice(0, 5).map((candidate) => candidate.id) },
  });

  assert.match(html, /role="dialog"/);
  assert.match(html, /Choose 1–5 times for Sofia Martinez/);
  assert.match(html, /Fri, Aug 28 · 9:00 PM CDT–9:45 PM CDT/);
  assert.match(html, /Travel 8 min \| Buffer 10 min \| 2\.4 mi/);
  assert.match(html, /Hillcrest Swim Club/);
  assert.match(html, /Free from 8:35 PM CDT/);
  assert.match(html, /Client availability is unknown/);
  assert.match(html, /5 of 5 selected/);
  assert.equal((html.match(/\bchecked\b/g) ?? []).length, 5);
  assert.match(html, /data-alternative-slot="other-4"[\s\S]*?disabled/);
});

test("alternative picker keeps loading, empty, retry and refresh states free of stale submit controls", () => {
  const result = { id: request.id, timezone: "America/Chicago", client_availability_known: true, slots: [] };
  const base = { request, instructorId };
  const loading = renderRequestAlternatives({ ...base, view: { status: "loading" } });
  const empty = renderRequestAlternatives({ ...base, view: { status: "ready", result, selectedIds: [] } });
  const retry = renderRequestAlternatives({ ...base, view: { status: "retry", message: "Search again for current options." } });
  const refresh = renderRequestAlternatives({ ...base, view: { status: "refresh", message: "This request changed." } });
  assert.match(loading, /Checking for available times/);
  assert.match(empty, /No alternative times found/);
  assert.match(empty, /data-retry-alternatives/);
  assert.match(retry, /role="alert">Search again for current options\./);
  assert.match(retry, /data-retry-alternatives/);
  assert.match(refresh, /data-refresh-alternatives-request/);
  for (const html of [loading, empty, retry, refresh]) assert.doesNotMatch(html, /data-offer-alternatives/);
});

test("Requests refresh can surface a replacement for the existing Confirm action", () => {
  const replacement = request.alternative_slots[0];
  const awaiting = { ...request, status: "needs_alternatives" as const };
  const pending = { ...awaiting, status: "pending" as const, requested_slot: replacement };
  const waitingHtml = renderRequestManagement({ ...snapshot, requests: [awaiting] });
  assert.match(waitingHtml, /data-refresh-requests/);
  assert.match(waitingHtml, /Awaiting client choice/);
  assert.match(waitingHtml, /data-alternatives-request/);
  assert.doesNotMatch(waitingHtml, /data-confirm-request/);

  const refreshedHtml = renderRequestManagement({ ...snapshot, requests: [pending] });
  assert.match(refreshedHtml, /Client selected a replacement time/);
  assert.match(refreshedHtml, /data-confirm-slot-id="slot_sofia_0827_1845"/);
  assert.equal(sameRequestForAlternativeSearch(awaiting, pending), false);
  assert.equal(sameRequestForAlternativeSearch(request, { ...request, requested_slot: replacement }), false);
  assert.equal(sameRequestForAlternativeSearch(pending, structuredClone(pending)), true);
});
