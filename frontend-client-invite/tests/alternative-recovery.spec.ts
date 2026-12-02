import { expect, test, type Page } from "@playwright/test";
import type { AvailabilitySlot, LessonRequest } from "../src/api/types";
import { createRequestedLesson, inviteEnvelope, schedulerSlots, slotResponse } from "../src/data/mockInvite";

const apiUrl = "http://127.0.0.1:3109/api/public";
const [originalSlot, staleSlot, currentSlot] = schedulerSlots;
const otherStaleSlot = {
  ...staleSlot,
  id: "alt_other_stale",
  start_iso: "2026-09-03T17:00:00-05:00",
  end_iso: "2026-09-03T17:45:00-05:00",
  display: "Thu, Sep 3 at 5:00 PM",
};
const pending = createRequestedLesson(originalSlot);
const completedInvite = {
  ...inviteEnvelope,
  expires_at_iso: new Date(Date.now() + 24 * 60 * 60 * 1_000).toISOString(),
  completed_preferences: { duration_mins: inviteEnvelope.preferred_duration_mins, windows: [] },
};
const inviteUrl = `${apiUrl}/client-invites/${inviteEnvelope.invite_token}`;
const createUrl = `${inviteUrl}/lesson-requests`;
const statusUrl = `${apiUrl}/lesson-requests/${pending.id}`;
const selectionUrl = `${statusUrl}/select-alternative`;

test("reloads superseded options and sends only the selected current time", async ({ page }) => {
  let statusReads = 0;
  let releaseSelection = () => {};
  const selectionGate = new Promise<void>((resolve) => { releaseSelection = resolve; });
  const selections: unknown[] = [];
  const currentOffer = { ...currentSlot, travel_time_mins: 20, buffer_mins: 15, distance_miles: 8 };
  await page.route(statusUrl, (route) =>
    route.fulfill({
      json: ++statusReads === 1 ? alternatives(staleSlot, otherStaleSlot) : alternatives(staleSlot, currentOffer),
    }),
  );
  await page.route(selectionUrl, async (route) => {
    const body = route.request().postDataJSON();
    selections.push(body);
    if (body.slot_id === staleSlot.id) {
      await selectionGate;
      return route.fulfill(apiError(409, "ALTERNATIVE_SELECTION_CONFLICT"));
    }
    return route.fulfill({ json: { ...pending, slot: currentSlot } });
  });

  await openPendingRequest(page);
  await page.getByRole("button", { name: "Check confirmation" }).click();
  const staleChoice = alternativeButton(page, staleSlot);
  const otherStaleChoice = alternativeButton(page, otherStaleSlot);
  const refresh = page.getByRole("button", { name: "Refresh status" });
  await expect(staleChoice).toBeEnabled();
  await expect(otherStaleChoice).toBeEnabled();
  await expect(refresh).toBeEnabled();

  try {
    // Activate both choices and refresh in one browser task before React can re-render.
    await staleChoice.or(otherStaleChoice).or(refresh).evaluateAll((buttons) => {
      for (const button of buttons) (button as HTMLButtonElement).click();
    });
    await expect(staleChoice).toBeDisabled();
    await expect(otherStaleChoice).toBeDisabled();
    await expect(page.getByRole("button", { name: "Updating status" })).toBeDisabled();
    expect(statusReads).toBe(1);
  } finally {
    releaseSelection();
  }

  const currentChoice = alternativeButton(page, currentSlot);
  await expect(currentChoice).toBeEnabled();
  await expect(page.getByRole("alert")).toContainText("We refreshed your request status.");
  await expect(staleChoice).toHaveCount(0);
  await expect(otherStaleChoice).toHaveCount(0);
  await expect(currentChoice).toContainText(`${currentSlot.duration_mins} min · ${currentSlot.location_address}`);
  await expect(currentChoice).not.toContainText(/travel|buffer|distance/i);
  await page.getByRole("button", { name: "Refresh status" }).click();
  await expect(currentChoice).toBeEnabled();
  await expect(staleChoice).toHaveCount(0);

  await currentChoice.click();
  await expect(page.getByRole("status")).toContainText(currentSlot.display);
  await expect(page.getByRole("status")).toContainText("Pending confirmation");
  await expect(page.getByRole("group", { name: "Alternative appointment times" })).toHaveCount(0);
  await expect(page.getByRole("alert")).toHaveCount(0);
  expect(statusReads).toBe(3);
  expect(selections).toEqual([staleSlot, currentSlot].map(({ id }) => ({
    slot_id: id,
    idempotency_key: `invite-alternative:${pending.id}:${id}`,
  })));
});

test("refreshes an empty waiting state and recovers when a status check fails", async ({ page }) => {
  let statusReads = 0;
  const statuses = [
    { json: alternatives() },
    { json: alternatives(staleSlot) },
    apiError(503, "UNAVAILABLE"),
    { json: alternatives(currentSlot) },
  ];
  await page.route(statusUrl, (route) => route.fulfill(statuses[statusReads++]));
  await page.route(selectionUrl, (route) => route.fulfill(apiError(404, "SLOT_OFFER_NOT_FOUND")));

  await openPendingRequest(page);
  await page.getByRole("button", { name: "Check confirmation" }).click();
  await expect(page.getByRole("heading", { name: "Waiting for new times" })).toBeVisible();
  await expect(page.getByRole("status")).toContainText("No new appointment times to choose from right now");
  const refresh = page.getByRole("button", { name: "Refresh status" });
  await refresh.click();
  const staleChoice = alternativeButton(page, staleSlot);
  await staleChoice.click();
  await expect(page.getByRole("alert")).toContainText("Please refresh status to try again.");
  await expect(staleChoice).toHaveCount(0);

  await refresh.click();
  await expect(alternativeButton(page, currentSlot)).toBeEnabled();
  await expect(page.getByRole("alert")).toHaveCount(0);
  expect(statusReads).toBe(4);
});

test("waits when the only returned alternative is filtered out and refreshes to new choices", async ({ page }) => {
  let reportedRequest: LessonRequest = { ...pending, status: "awaiting_alternatives" };
  await page.route(statusUrl, (route) => route.fulfill({ json: reportedRequest }));
  await page.route(selectionUrl, (route) => route.fulfill(apiError(404, "SLOT_OFFER_NOT_FOUND")));

  await openPendingRequest(page);
  await page.getByRole("button", { name: "Check confirmation" }).click();
  const waitingHeading = page.getByRole("heading", { name: "Waiting for new times" });
  const choices = page.getByRole("group", { name: "Alternative appointment times" });
  const refresh = page.getByRole("button", { name: "Refresh status" });
  await expect(waitingHeading).toBeVisible();
  await expect(choices).toHaveCount(0);

  reportedRequest = alternatives(staleSlot);
  await refresh.click();
  await alternativeButton(page, staleSlot).click();
  await expect(page.getByRole("alert")).toContainText("We refreshed your request status.");
  await expect(waitingHeading).toBeVisible();
  await expect(choices).toHaveCount(0);
  await refresh.click();
  await expect(refresh).toBeEnabled();
  await expect(choices).toHaveCount(0);

  reportedRequest = alternatives(currentSlot);
  await refresh.click();
  await expect(alternativeButton(page, currentSlot)).toBeEnabled();
});

for (const { status, code, latest, heading } of [
  { status: 409, code: "LESSON_REQUEST_EXPIRED", latest: { ...pending, status: "expired" }, heading: "Request expired" },
  { status: 400, code: "INVALID_SCHEDULING_REQUEST", latest: alternatives(staleSlot, currentSlot), heading: "Choose a new time" },
]) {
  test(`reloads request status after ${code}`, async ({ page }) => {
    let statusReads = 0;
    await page.route(statusUrl, (route) =>
      route.fulfill({ json: ++statusReads === 1 ? alternatives(staleSlot) : latest }),
    );
    await page.route(selectionUrl, (route) => route.fulfill(apiError(status, code)));

    await openPendingRequest(page);
    await page.getByRole("button", { name: "Check confirmation" }).click();
    const staleChoice = alternativeButton(page, staleSlot);
    await staleChoice.click();
    await expect(page.getByRole("alert")).toContainText("We refreshed your request status.");
    await expect(page.getByRole("heading", { name: heading })).toBeVisible();
    await expect(staleChoice).toHaveCount(0);
    expect(statusReads).toBe(2);
    if (latest.status === "expired") {
      let restarted = 0;
      await page.route(createUrl, (route) =>
        ++restarted === 1 ? route.abort() : route.fulfill({ json: { ...pending, id: "replacement-request" } }),
      );
      await page.getByRole("button", { name: "Find another time" }).click();
      await expect(page.getByRole("button", { name: "Show available times" })).toBeEnabled();
      await expect(page.getByRole("alert")).toHaveCount(0);
      await page.getByRole("button", { name: "Show available times" }).click();
      const retry = page.waitForRequest((request) =>
        request.method() === "POST" && request.url().endsWith("/lesson-requests"),
      );
      await page.getByRole("button", { name: "Request this time" }).click();
      const restartBody = (await retry).postDataJSON();
      expect(restartBody).toEqual({
        slot_id: originalSlot.id,
        idempotency_key: expect.stringMatching(/^invite-request-retry:[0-9a-f-]+:/),
      });
      await expect(page.getByRole("alert")).toBeVisible();
      await page.reload();
      await page.getByRole("button", { name: "Show available times" }).click();
      const resend = page.waitForRequest((request) =>
        request.method() === "POST" && request.url().endsWith("/lesson-requests"),
      );
      await page.getByRole("button", { name: "Request this time" }).click();
      expect((await resend).postDataJSON()).toEqual(restartBody);
      await expect(page.getByRole("status")).toContainText("Pending confirmation");
    } else {
      await page.getByRole("button", { name: "Refresh status" }).click();
      await expect(alternativeButton(page, currentSlot)).toBeEnabled();
      await expect(staleChoice).toBeEnabled();
    }
  });
}

test("rechecks a delayed response before enabling an expired choice", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-08-27T12:00:00Z") });
  let reads = 0;
  let releaseStaleRead = () => {};
  let releaseCurrentRead = () => {};
  const staleGate = new Promise<void>((resolve) => { releaseStaleRead = resolve; });
  const currentGate = new Promise<void>((resolve) => { releaseCurrentRead = resolve; });
  await page.route(statusUrl, async (route) => {
    if (++reads === 1) {
      await staleGate;
      return route.fulfill({ json: { ...alternatives(staleSlot), refresh_in_ms: 60_000 } });
    }
    await currentGate;
    return route.fulfill({ json: { ...pending, status: "awaiting_alternatives" } });
  });

  await openPendingRequest(page);
  try {
    await page.getByRole("button", { name: "Check confirmation" }).click();
    await expect.poll(() => reads).toBe(1);
    await page.clock.fastForward(61_000);
    releaseStaleRead();

    await expect.poll(() => reads).toBe(2);
    await expect(alternativeButton(page, staleSlot)).toHaveCount(0);
    await expect(page.getByRole("status")).toContainText("Checking your request status");
  } finally {
    releaseStaleRead();
    releaseCurrentRead();
  }
  await expect(page.getByRole("heading", { name: "Waiting for new times" })).toBeVisible();
});

test("hides choices when the alternative request becomes unavailable", async ({ page }) => {
  await page.route(statusUrl, (route) => route.fulfill({ json: alternatives(staleSlot) }));
  await page.route(selectionUrl, (route) => route.fulfill(apiError(404, "LESSON_REQUEST_NOT_FOUND")));
  await openPendingRequest(page);
  await page.getByRole("button", { name: "Check confirmation" }).click();
  await alternativeButton(page, staleSlot).click();
  await expect(page.getByRole("heading", { name: "Request unavailable" })).toBeVisible();
  await expect(page.getByRole("status")).toContainText("Ask your service provider for a new scheduling link.");
  await expect(alternativeButton(page, staleSlot)).toHaveCount(0);
});

test("retires a rejected legacy alternative and reloads status with one-time guidance", async ({ page }) => {
  const message = "Choose one appointment time and try again.";
  let selectionRejected = false;
  await page.route(statusUrl, (route) => route.fulfill({
    json: selectionRejected ? alternatives(staleSlot, currentSlot) : alternatives(staleSlot),
  }));
  await page.route(selectionUrl, (route) => {
    selectionRejected = true;
    return route.fulfill({ status: 400, json: { error: { code: "UNSUPPORTED_RECURRENCE", message } } });
  });
  await page.goto(`/#request_token=${pending.id}`);
  await alternativeButton(page, staleSlot).click();

  await expect(page.getByRole("alert")).toHaveText(message);
  await expect(alternativeButton(page, staleSlot)).toHaveCount(0);
  await expect(alternativeButton(page, currentSlot)).toBeEnabled();
  await expect(page.getByRole("button", { name: "Add to calendar" })).toHaveCount(0);

  const refreshed = page.waitForResponse(statusUrl);
  await page.getByRole("button", { name: "Refresh status" }).click();
  await refreshed;
  await expect(alternativeButton(page, currentSlot)).toBeEnabled();
  await expect(alternativeButton(page, staleSlot)).toHaveCount(0);
});

for (const { status, heading, message, action } of [
  { status: "declined", heading: "Request declined", message: "declined your request for this time", action: "Request a different time" },
  { status: "cancelled", heading: "Appointment cancelled", message: "This appointment is no longer scheduled", action: "Find a new appointment" },
  { status: "expired", heading: "Request expired", message: "This request expired before it could be confirmed", action: "Find another time" },
] as const) {
  test(`${status} starts another request from the same invite with a fresh key`, async ({ page }) => {
    await page.route(statusUrl, (route) => route.fulfill({ json: { ...pending, status } }));
    const originalPost = page.waitForRequest((request) => request.url() === createUrl && request.method() === "POST");
    await openPendingRequest(page);
    const originalBody = (await originalPost).postDataJSON();
    await page.getByRole("button", { name: "Check confirmation" }).click();
    await expect(page.getByRole("heading", { name: heading })).toBeVisible();
    await expect(page.getByRole("status")).toContainText(message);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);

    await page.route(inviteUrl, (route) => route.fulfill({ json: completedInvite }));
    await page.route(createUrl, (route) => route.fulfill({ json: { ...pending, id: "replacement-request" } }));
    const inviteRecheck = page.waitForRequest((request) => request.url() === inviteUrl && request.method() === "GET");
    await page.getByRole("button", { name: action, exact: true }).click();
    await inviteRecheck;
    await expect(page.getByRole("heading", { name: "Saved details" })).toBeVisible();
    await page.getByRole("button", { name: "Show available times" }).click();
    const replacementPost = page.waitForRequest((request) => request.url() === createUrl && request.method() === "POST");
    await page.getByRole("button", { name: "Request this time" }).click();
    const replacementBody = (await replacementPost).postDataJSON();
    expect(replacementBody).toEqual({ slot_id: originalBody.slot_id, idempotency_key: expect.any(String) });
    expect(replacementBody.idempotency_key).not.toBe(originalBody.idempotency_key);
    await expect(page.getByRole("status")).toContainText("Pending confirmation");
  });
}

for (const { requestStatus, action, status, code, heading } of [
  { requestStatus: "expired", action: "Find another time", status: 410, code: "INVITE_EXPIRED", heading: "Invitation expired" },
  { requestStatus: "cancelled", action: "Find a new appointment", status: 404, code: "INVITE_NOT_FOUND", heading: "Invitation unavailable" },
] as const) {
  test(`asks for a new scheduling link when a restart finds the ${heading.toLowerCase()}`, async ({ page }) => {
    await page.route(statusUrl, (route) => route.fulfill({ json: { ...pending, status: requestStatus } }));
    await openPendingRequest(page);
    await page.getByRole("button", { name: "Check confirmation" }).click();
    await page.route(inviteUrl, (route) => route.fulfill(apiError(status, code)));

    await page.getByRole("button", { name: action, exact: true }).click();
    await expect(page.getByRole("heading", { name: heading })).toBeVisible();
    await expect(page.getByRole("alert")).toContainText("Ask your service provider for a new scheduling link.");
    await expect(page.getByRole("button", { name: "Show available times" })).toHaveCount(0);
    await expect(page.getByText(completedInvite.intake.client_name, { exact: true })).toHaveCount(0);
  });
}

test("reopens an active invitation when the device clock moves past the displayed expiry", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-08-27T12:00:00Z") });
  await page.route(statusUrl, (route) => route.fulfill({ json: { ...pending, status: "declined" } }));
  await openPendingRequest(page);
  await page.getByRole("button", { name: "Check confirmation" }).click();
  await expect(page.getByRole("heading", { name: "Request declined" })).toBeVisible();

  await page.route(inviteUrl, (route) => route.fulfill({
    headers: {
      "date": "Thu, 27 Aug 2026 12:01:00 GMT",
      "access-control-expose-headers": "Date",
    },
    json: { ...completedInvite, expires_at_iso: "2026-08-27T12:10:00" },
  }));
  await page.clock.setSystemTime(new Date("2026-08-27T14:00:00Z"));
  await page.getByRole("button", { name: "Request a different time" }).click();
  await expect(page.getByRole("heading", { name: "Saved details" })).toBeVisible();
  await page.clock.fastForward(9 * 60_000 + 1_000);
  await expect(page.getByRole("heading", { name: "Invitation expired" })).toBeVisible();
});

test("uses the current invite duration when restarting an expired request", async ({ page }) => {
  await page.route(statusUrl, (route) => route.fulfill({ json: { ...pending, status: "expired" } }));
  await openPendingRequest(page);
  await page.getByRole("button", { name: "Check confirmation" }).click();
  await page.route(inviteUrl, (route) => route.fulfill({
    json: { ...completedInvite, allowed_durations_mins: [60, 90], preferred_duration_mins: 90 },
  }));

  await page.getByRole("button", { name: "Find another time" }).click();
  await expect(page.getByRole("button", { name: "45 min", exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "90 min", exact: true })).toHaveAttribute("aria-pressed", "true");
  const search = page.waitForRequest((request) => request.url().endsWith("/availability/search"));
  await page.getByRole("button", { name: "Show available times" }).click();
  expect((await search).postDataJSON()).toMatchObject({ duration_mins: 90 });
});

async function openPendingRequest(page: Page) {
  await page.route(`${apiUrl}/client-invites/**`, (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/availability/search")) return route.fulfill({ json: slotResponse });
    if (path.endsWith("/lesson-requests")) return route.fulfill({ json: pending });
    return route.fulfill({ json: completedInvite });
  });
  await page.goto(`/?invite_token=${inviteEnvelope.invite_token}`);
  await page.getByRole("button", { name: "Show available times" }).click();
  await page.getByRole("button", { name: "Request this time" }).click();
}

function alternatives(...slots: AvailabilitySlot[]): LessonRequest {
  return { ...pending, status: "needs_new_times", alternative_slots: slots };
}

function alternativeButton(page: Page, slot: AvailabilitySlot) {
  return page.getByRole("group", { name: "Alternative appointment times" })
    .getByRole("button").filter({ hasText: slot.display });
}

function apiError(status: number, code: string) {
  return { status, json: { error: { code, message: "Simulated API error." } } };
}
