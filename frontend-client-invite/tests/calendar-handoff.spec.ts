import { expect, test, type Page } from "@playwright/test";
import { createConfirmedLesson, inviteEnvelope, schedulerSlots, slotResponse } from "../src/data/mockInvite";
import type { NotificationStatus } from "../src/api/types";

const requestUrl = "http://127.0.0.1:3109/api/public/lesson-requests/request-token";
const googleUrl = "https://calendar.google.com/calendar/render?action=TEMPLATE";
const firstDates = "20260829T173000Z/20260829T181500Z";
const secondDates = "20260905T173000Z/20260905T181500Z";
const icsUrl = `${requestUrl}/calendar.ics`;
const calendarFile = { contentType: "text/calendar;charset=utf-8", body: "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n" };

function googleHandoff(dates: string) {
  return `${requestUrl}/calendar/google?dates=${encodeURIComponent(dates)}`;
}

function defer() {
  let release!: () => void;
  const promise = new Promise<void>((resolve) => { release = resolve; });
  return { promise, release };
}

async function setup(page: Page, historical = false) {
  const request = createConfirmedLesson(schedulerSlots[0]);
  request.id = "request-token";
  const links = request.confirmation!.calendar_links;
  links.apple = links.ics = new URL(icsUrl).pathname;
  links.google = links.google_events[0].url = `${googleUrl}&dates=${encodeURIComponent(firstDates)}`;
  if (historical) {
    request.confirmation!.appointment_ids.push("app_sofia_0905");
    links.google_events.push({
      start_iso: "2026-09-05T17:30:00Z",
      end_iso: "2026-09-05T18:15:00Z",
      url: `${googleUrl}&dates=${encodeURIComponent(secondDates)}`,
    });
  }
  let failRefresh = false;
  await page.route("http://127.0.0.1:3109/api/public/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("calendar.ics")) return route.fulfill(calendarFile);
    if (path.endsWith("/availability/search")) return route.fulfill({ json: slotResponse });
    if (path.endsWith("/lesson-requests")) return route.fulfill({ json: request });
    if (path.includes("/lesson-requests/")) return route.fulfill(failRefresh ? { status: 503, json: { error: { message: "Status refresh unavailable", code: "UNAVAILABLE" } } } : { json: request });
    return route.fulfill({
      json: {
        ...inviteEnvelope,
        expires_at_iso: new Date(Date.now() + 24 * 60 * 60 * 1_000).toISOString(),
        completed_preferences: { duration_mins: inviteEnvelope.preferred_duration_mins, windows: [] },
      },
    });
  });
  await page.goto("/?invite_token=bearer-secret");
  await expect(page.locator("html")).toHaveAttribute("data-data-mode", "http");
  await expect(page.getByText("Mock data", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Show available times" }).click();
  await page.getByRole("button", { name: "Request this time" }).click();
  return { request, fail: () => { failRefresh = true; } };
}

test("all delivery states refresh after confirmation and handoff; failures retain known state", async ({ page }) => {
  const { request, fail } = await setup(page);
  await expect(page.locator(".delivery-chip")).toHaveCount(0);
  const legacySms: NotificationStatus = {
    kind: "confirmation", channel: "sms", status: "accepted", updated_at: "2026-08-29T12:00:00Z",
  };
  request.notifications = [legacySms];
  await page.getByRole("button", { name: "Refresh status" }).click();
  await expect(page.locator(".delivery-chip")).toHaveCount(0);
  for (const status of ["queued", "processing", "accepted", "delivered", "failed", "skipped"] as NotificationStatus["status"][]) {
    request.notifications = [
      { kind: "confirmation", channel: "email", status, updated_at: "2026-08-29T12:00:00Z" },
      legacySms,
    ];
    await page.getByRole("button", { name: "Refresh status" }).click();
    await expect(page.locator(".delivery-chip")).toHaveCount(1);
    await expect(page.locator(".delivery-chip")).toContainText(`Email: ${status}`);
    if (status === "accepted") await expect(page.getByText("Email: accepted by provider (delivery unconfirmed)")).toBeVisible();
  }
  await page.getByRole("button", { name: "Add to calendar" }).click();
  request.notifications[0].status = "delivered";
  await page.getByRole("button", { name: "Refresh status" }).click();
  await expect(page.getByText("Email: delivered")).toBeVisible();
  fail();
  await page.getByRole("button", { name: "Refresh status" }).click();
  await expect(page.getByRole("alert")).toContainText("We couldn’t refresh your request status.");
  await expect(page.getByRole("alert")).not.toContainText("Status refresh unavailable");
  await expect(page.getByText("Email: delivered")).toBeVisible();
});

test("Google navigation opens the request-scoped handoff without a bearer referrer or opener", async ({ page, context }) => {
  await setup(page);
  await page.getByRole("button", { name: "Add to calendar" }).click();
  const link = page.getByRole("link", { name: "Google Calendar" });
  await expect(link).toHaveAttribute("href", googleHandoff(firstDates));
  await context.route(googleHandoff(firstDates), (route) =>
    route.fulfill({ contentType: "text/html", body: "Fake Google Calendar handoff" }),
  );
  const navigation = context.waitForEvent("request", (request) => request.url() === googleHandoff(firstDates));
  const popupPromise = page.waitForEvent("popup");
  await link.click();
  const [popup, handoffRequest] = await Promise.all([popupPromise, navigation]);
  await expect(popup.getByText("Fake Google Calendar handoff")).toBeVisible();
  expect(handoffRequest.headers().referer).toBeUndefined();
  expect(await popup.evaluate(() => window.opener)).toBeNull();
  await expect(page.locator('meta[name="referrer"]')).toHaveAttribute("content", "no-referrer");
  await expect(page.getByText(/Added to Google/)).toHaveCount(0);
});

test("historical calendar handoff exposes each saved occurrence", async ({ page }, testInfo) => {
  await setup(page, true);
  await page.getByRole("button", { name: "Add to calendar" }).click();
  await page.getByRole("button", { name: "Google Calendar" }).click();
  const links = page.getByRole("list", { name: "Google Calendar occurrences" }).getByRole("link");
  await expect(links).toHaveCount(2);
  await expect(links.nth(0)).toContainText("Aug 29, 2026");
  await expect(links.nth(1)).toContainText("Sep 5, 2026");
  await expect(links.nth(0)).toHaveAttribute("href", googleHandoff(firstDates));
  await expect(links.nth(1)).toHaveAttribute("href", googleHandoff(secondDates));
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("historical-calendar.png"), fullPage: true });
});

test("keeps legacy single-event calendar links on a confirmed request", async ({ page }) => {
  const { request } = await setup(page);
  const links = request.confirmation!.calendar_links;
  links.google_events = [];
  await page.getByRole("button", { name: "Refresh status" }).click();
  await page.getByRole("button", { name: "Add to calendar" }).click();
  await expect(page.getByRole("link", { name: "Google Calendar" })).toHaveAttribute("href", googleHandoff(firstDates));
  await expect(page.getByRole("button", { name: "Apple Calendar" })).toBeEnabled();
  await expect(page.getByRole("button", { name: "Download .ics" })).toBeEnabled();
});

test("Apple and ICS download from backend origin; HTTP errors never download", async ({ page }) => {
  await setup(page);
  await page.getByRole("button", { name: "Add to calendar" }).click();
  for (const name of ["Apple Calendar", "Download .ics"]) {
    const responsePromise = page.waitForRequest((r) => r.url().endsWith("calendar.ics"));
    const downloadPromise = page.waitForEvent("download");
    await page.getByRole("button", { name, exact: true }).click();
    const download = await downloadPromise;
    expect(download.suggestedFilename()).toBe("dayweave-appointments.ics");
    const request = await responsePromise;
    expect(request.url()).toBe(icsUrl);
    expect(request.headers().referer).toBeUndefined();
  }
  await page.route("**/calendar.ics", (route) => route.fulfill({ status: 409, json: { error: "unavailable" } }));
  let downloads = 0;
  page.on("download", () => { downloads++; });
  await page.getByRole("button", { name: "Download .ics", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("Calendar download failed");
  expect(downloads).toBe(0);
});

test("untrusted calendar payloads cannot navigate or download", async ({ page }) => {
  const { request } = await setup(page);
  const links = request.confirmation!.calendar_links;
  links.google_events = [];
  links.google = "javascript:alert('unsafe')";
  links.ics = "https://evil.example/calendar.ics";
  await page.getByRole("button", { name: "Refresh status" }).click();
  await expect(page.getByRole("button", { name: "Refresh status" })).toBeEnabled();
  await page.getByRole("button", { name: "Add to calendar" }).click();
  const google = page.getByRole("link", { name: "Google Calendar" });
  await expect(google).toBeDisabled();
  await expect(google).not.toHaveAttribute("href");
  await page.getByRole("button", { name: "Download .ics", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("Calendar download is unavailable");
});

test("disables the Google menu, open occurrence links and downloads while checking status", async ({ page }) => {
  const { request } = await setup(page, true);
  await page.getByRole("button", { name: "Add to calendar" }).click();
  const google = page.getByRole("button", { name: "Google Calendar" });
  const occurrences = page.getByRole("list", { name: "Google Calendar occurrences" }).getByRole("link");
  await google.click();
  await expect(occurrences.first()).toHaveAttribute("href", googleHandoff(firstDates));

  const refresh = defer();
  await page.route(requestUrl, async (route) => {
    await refresh.promise;
    await route.fulfill({ json: request });
  });
  try {
    await page.getByRole("button", { name: "Refresh status" }).click();
    await expect(page.getByRole("button", { name: "Checking status" })).toBeDisabled();
    await expect(google).toBeDisabled();
    await expect(page.getByRole("button", { name: "Apple Calendar" })).toBeDisabled();
    await expect(page.getByRole("button", { name: "Download .ics" })).toBeDisabled();
    await expect(occurrences).toHaveCount(2);
    for (const occurrence of await occurrences.all()) {
      await expect(occurrence).toBeDisabled();
      await expect(occurrence).not.toHaveAttribute("href");
    }
  } finally {
    refresh.release();
  }

  await expect(google).toBeEnabled();
  await expect(occurrences.first()).toHaveAttribute("href", googleHandoff(firstDates));
  await expect(occurrences.last()).toHaveAttribute("href", googleHandoff(secondDates));
});

test("cancellation during a delayed ICS download aborts the request and never saves it", async ({ page }) => {
  const { request } = await setup(page);
  await page.getByRole("button", { name: "Add to calendar" }).click();

  const delayedDownload = defer();
  const delayedRefresh = defer();
  await page.route(icsUrl, async (route) => {
    await delayedDownload.promise;
    await route.fulfill(calendarFile);
  });
  await page.route(requestUrl, async (route) => {
    await delayedRefresh.promise;
    await route.fulfill({ json: request });
  });
  let downloads = 0;
  page.on("download", () => { downloads++; });
  const requestedIcs = page.waitForRequest(icsUrl);
  const abortedIcs = page.waitForEvent("requestfailed", (r) => r.url() === icsUrl);

  try {
    await page.getByRole("button", { name: "Download .ics" }).click();
    await requestedIcs;
    await expect(page.getByRole("button", { name: "Downloading" })).toBeDisabled();
    request.status = "cancelled";
    await page.getByRole("button", { name: "Refresh status" }).click();
    await expect(page.getByRole("button", { name: "Checking status" })).toBeDisabled();
    const google = page.getByRole("link", { name: "Google Calendar" });
    await expect(google).toBeDisabled();
    await expect(google).not.toHaveAttribute("href");
    expect((await abortedIcs).failure()?.errorText).toBe("net::ERR_ABORTED");
  } finally {
    delayedDownload.release();
    delayedRefresh.release();
  }

  await expect(page.getByRole("heading", { name: "Appointment cancelled", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Download .ics" })).toHaveCount(0);
  await expect(page.getByText("Calendar download failed", { exact: false })).toHaveCount(0);
  expect(downloads).toBe(0);
});

test("discards a buffered calendar file when the active occurrences change", async ({ page }) => {
  await page.addInitScript((calendarUrl) => {
    const fetchFromNetwork = window.fetch.bind(window);
    window.fetch = async (input, init) => {
      const response = await fetchFromNetwork(input, init);
      if (input !== calendarUrl) return response;

      const readBlob = response.blob.bind(response);
      response.blob = async () => {
        const blob = await readBlob();
        const release = new Promise<void>((resolve) => {
          window.addEventListener("release-calendar-file", () => resolve(), { once: true });
        });
        document.documentElement.dataset.calendarFile = "buffered";
        await release;
        return blob;
      };
      return response;
    };
    const createObjectURL = URL.createObjectURL.bind(URL);
    URL.createObjectURL = (blob) => {
      document.documentElement.dataset.calendarFile = "saved";
      return createObjectURL(blob);
    };
  }, icsUrl);

  const { request } = await setup(page, true);
  await page.getByRole("button", { name: "Add to calendar" }).click();
  await page.getByRole("button", { name: "Apple Calendar" }).click();
  const html = page.locator("html");
  await expect(html).toHaveAttribute("data-calendar-file", "buffered");

  request.confirmation!.calendar_links.google_events.shift();
  await page.getByRole("button", { name: "Refresh status" }).click();
  await expect(page.getByRole("button", { name: "Apple Calendar" })).toBeEnabled();
  const google = page.getByRole("link", { name: "Google Calendar" });
  await expect(google).toHaveAttribute("href", googleHandoff(secondDates));
  await page.evaluate(async () => {
    window.dispatchEvent(new Event("release-calendar-file"));
    await new Promise((resolve) => window.setTimeout(resolve, 0));
  });
  await expect(html).toHaveAttribute("data-calendar-file", "buffered");
});

for (const screen of ["request", "handoff"]) {
  test(`${screen} refresh removes cancelled dates and retains confirmation and notifications`, async ({ page }) => {
    const { request } = await setup(page, true);
    request.notifications = [{ kind: "confirmation", channel: "email", status: "queued", updated_at: "2026-08-29T12:00:00Z" }];
    if (screen === "handoff") await page.getByRole("button", { name: "Add to calendar" }).click();
    request.confirmation!.calendar_links.google_events.shift();
    request.confirmation!.message = "Confirmed swim lesson on Sep 5, 2026.";
    await page.getByRole("button", { name: "Refresh status" }).click();
    await expect(page.getByText("Email: queued")).toBeVisible();
    await expect(page.getByLabel("Active appointment dates")).toContainText("Sep 5, 2026");
    await expect(page.getByText(/Aug 29/)).toHaveCount(0);
    request.confirmation = null;
    await page.getByRole("button", { name: "Refresh status" }).click();
    await expect(page.getByText("No active appointment dates available.")).toBeVisible();
    await expect(page.getByRole("heading", { name: "Appointment confirmed", level: 1 })).toBeVisible();
    await expect(page.getByText("Step 4 of 5: Status")).toBeVisible();
    await expect(page.getByText("Email: queued")).toBeVisible();
    await expect(page.getByRole("button", { name: "Refresh status" })).toBeEnabled();
    await expect(page.getByRole("button", { name: "Add to calendar" })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Download .ics" })).toHaveCount(0);
    await expect(page.getByText(/Sep 5|Aug 29|slot is held|time is held|Request sent/)).toHaveCount(0);
  });
}

for (const { status, heading, action } of [
  { status: "requested", heading: "Request sent", action: "Check confirmation" },
  { status: "needs_new_times", heading: "Choose a new time", action: "Refresh status" },
  { status: "awaiting_alternatives", heading: "Waiting for new times", action: "Refresh status" },
  { status: "declined", heading: "Request declined", action: "Request a different time" },
  { status: "cancelled", heading: "Appointment cancelled", action: "Find a new appointment" },
  { status: "expired", heading: "Request expired", action: "Find another time" },
] as const) {
  test(`calendar refresh returns to request status for ${status} with stale confirmation`, async ({ page }) => {
    const { request } = await setup(page);
    await page.getByRole("button", { name: "Add to calendar" }).click();
    await expect(page.getByRole("link", { name: "Google Calendar" })).toBeVisible();
    await expect(page.getByText("Step 5 of 5: Calendar")).toBeVisible();

    request.status = status;
    request.alternative_slots = [schedulerSlots[1]];
    if (status === "cancelled") {
      request.notifications = [
        { kind: "confirmation", channel: "sms", status: "accepted", updated_at: "2026-08-29T12:00:00Z" },
        { kind: "confirmation", channel: "email", status: "accepted", updated_at: "2026-08-29T12:00:00Z" },
        { kind: "invite", channel: "email", status: "delivered", updated_at: "2026-08-27T12:00:00Z" },
      ];
    }
    await page.getByRole("button", { name: "Refresh status" }).click();

    await expect(page.getByRole("heading", { name: "Your appointment request", level: 1 })).toBeFocused();
    await expect(page.getByRole("heading", { name: heading, level: 2 })).toBeVisible();
    await expect(page.getByText("Step 4 of 5: Status")).toBeVisible();
    await expect(page.getByRole("button", { name: action, exact: true })).toBeEnabled();
    await expect(page.getByLabel("Active appointment dates")).toHaveCount(0);
    await expect(page.getByText(request.confirmation!.message, { exact: true })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Add to calendar" })).toHaveCount(0);
    await expect(page.getByRole("link", { name: "Google Calendar" })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Apple Calendar" })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Download .ics" })).toHaveCount(0);
    await expect(page.getByText("Only appointment times that are available to request are shown.")).toHaveCount(0);
    await expect(page.getByRole("group", { name: "Alternative appointment times" })).toHaveCount(status === "needs_new_times" ? 1 : 0);
    if (status === "declined" || status === "cancelled" || status === "expired") {
      await expect(page.locator(".request-timeline")).toHaveCount(0);
    }
    if (status === "cancelled") {
      await expect(page.getByText("Confirmation message history")).toBeVisible();
      await expect(page.getByText("Email: accepted by provider (delivery unconfirmed)")).toBeVisible();
      await expect(page.getByText(/^Text:/)).toHaveCount(0);
      await expect(page.getByText(/: delivered/)).toHaveCount(0);
    }
  });
}
