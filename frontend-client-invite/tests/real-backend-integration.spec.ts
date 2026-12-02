import { expect, request as playwrightRequest, test, type APIRequestContext, type Page } from "@playwright/test";
import ICAL from "ical.js";
import { readFile } from "node:fs/promises";
import type { LessonConfirmation, LessonRequest } from "../src/api/types";

const apiBase = process.env.VITE_CLIENT_INVITE_API_URL;
if (!apiBase) {
  throw new Error("VITE_CLIENT_INVITE_API_URL is required for the client invite live Playwright suite.");
}
const backend = new URL(apiBase).origin;

test.describe("live backend calendar and notification handoff", () => {
  test("one-time booking, canonical coach confirmation, notification refresh and parsed calendar download", async ({ browser, page, request, context }, testInfo) => {
    const backendUrl = new URL(backend);
    const token = await mintClientInvite();
    const name = "Calendar Test Client";
    const email = `calendar.${testInfo.project.name}@example.com`;
    await context.addCookies([{
      name: "swim_session",
      value: "public-client-must-not-send-coach-cookie",
      domain: backendUrl.hostname,
      path: "/api",
      httpOnly: true,
      secure: backendUrl.protocol === "https:",
      sameSite: "Strict",
    }]);
    const inviteResponse = page.waitForResponse((response) =>
      response.request().method() === "GET" && response.url().endsWith(`/client-invites/${token}`),
    );
    await page.goto(`/?invite_token=${encodeURIComponent(token)}`);
    const inviteNetworkResponse = await inviteResponse;
    expect(inviteNetworkResponse.ok()).toBeTruthy();
    expect((await inviteNetworkResponse.request().allHeaders()).cookie ?? "").not.toContain("swim_session");
    expect(await inviteNetworkResponse.json()).toMatchObject({ completed_preferences: null });
    await expect(page.locator("html")).toHaveAttribute("data-data-mode", "http");
    await expect(page.getByText("Mock data", { exact: true })).toHaveCount(0);
    await expect(page.getByLabel("Client name")).toHaveValue("");
    await submitClientDetails(page, name, email, "client_location");
    const mobile = testInfo.project.name === "mobile-chrome";
    const excludedDays = mobile ? ["Tue", "Thu"] : ["Sat"];
    for (const day of excludedDays) {
      await page.getByRole("button", { name: day, exact: true }).click();
    }
    await page.getByLabel("Weekdays time availability")
      .getByRole("button", { name: "10 AM-12 PM", exact: true }).click();
    const completion = page.waitForResponse((response) =>
      response.request().method() === "POST" && response.url().endsWith("/intake/complete"),
    );
    await page.getByRole("button", { name: "Show available times" }).click();
    const completed = await completion;
    expect(completed.ok(), await completed.text()).toBeTruthy();
    const savedDetails = {
      intake: { client_name: name, phone: "", email },
      completed_preferences: {
        duration_mins: 45,
        windows: [{ days: mobile ? ["saturday"] : ["tuesday", "thursday"], start_time: "10:00", end_time: "12:00" }],
      },
    };
    expect(await completed.json()).toMatchObject(savedDetails);
    const savedInvite = await request.get(`${apiBase}/client-invites/${encodeURIComponent(token)}`);
    expect(savedInvite.ok(), await savedInvite.text()).toBeTruthy();
    expect(await savedInvite.json()).toMatchObject(savedDetails);
    await expect(page.getByRole("button", { name: "Request this time" })).toBeEnabled();
    const createdPromise = page.waitForResponse((r) => r.request().method() === "POST" && r.url().endsWith("/lesson-requests"));
    await page.getByRole("button", { name: "Request this time" }).click();
    const createdResponse = await createdPromise;
    expect(createdResponse.ok()).toBeTruthy();
    const created = await createdResponse.json() as LessonRequest;
    expect(created.notifications).toEqual([]);
    expect(created).not.toHaveProperty("invite_token");
    expect(created.slot!.duration_mins).toBe(45);
    expect(Object.keys(created.slot!).sort()).toEqual(
      ["display", "duration_mins", "end_iso", "id", "location_address", "start_iso"],
    );
    const selectedOccurrence = eventInstants(created.slot!);
    await expect(page).toHaveURL((url) =>
      !url.search && new URLSearchParams(url.hash.slice(1)).get("request_token") === created.id,
    );
    await page.reload();
    await expect(page.getByRole("button", { name: "Check confirmation" })).toBeEnabled();
    const persistedResponse = await request.get(
      `${apiBase}/lesson-requests/${encodeURIComponent(created.id)}`,
    );
    expect(persistedResponse.ok(), await persistedResponse.text()).toBeTruthy();
    const persisted = await persistedResponse.json() as LessonRequest;
    expect(persisted.id).toBe(created.id);
    expect(persisted.status).toBe("requested");
    expect(eventInstants(persisted.slot!)).toEqual(selectedOccurrence);
    const coachConfirmation = await confirmWithIsolatedCoachSession(created.id);
    expect(coachConfirmation.status).toBe("confirmed");
    expect(coachConfirmation.appointment_ids).toHaveLength(1);
    expect(coachConfirmation.calendar_links).not.toBeNull();

    const freshPage = await browser.newPage();
    try {
      await freshPage.goto(page.url());
      await expect(freshPage.getByRole("heading", { name: "Appointment confirmed", level: 1 })).toBeVisible();
      await freshPage.getByRole("button", { name: "Add to calendar" }).click();
      await expect(freshPage.getByRole("link", { name: "Google Calendar", exact: true })).toBeEnabled();
      await expect(freshPage.getByRole("button", { name: "Download .ics", exact: true })).toBeEnabled();
    } finally {
      await freshPage.close();
    }

    const refreshedPromise = page.waitForResponse((r) => r.request().method() === "GET" && r.url().endsWith(`/lesson-requests/${created.id}`));
    await page.getByRole("button", { name: "Check confirmation" }).click();
    const confirmed = await (await refreshedPromise).json() as LessonRequest;
    expect(confirmed.status).toBe("confirmed");
    expect(eventInstants(confirmed.slot!)).toEqual(selectedOccurrence);
    expect(confirmed.confirmation).not.toBeNull();
    expect(confirmed.confirmation!.calendar_links.google_events.map(eventInstants)).toEqual(
      coachConfirmation.calendar_links!.google_events.map(eventInstants),
    );
    expect(eventInstants(confirmed.confirmation!.calendar_links.google_events[0])).toEqual(
      selectedOccurrence,
    );
    await expect(page.getByText("Text: skipped")).toBeVisible();
    await expect(page.getByText("Email: queued")).toBeVisible();
    await page.getByRole("button", { name: "Refresh status" }).click();
    await expect(page.getByRole("button", { name: "Refresh status" })).toBeEnabled();
    await page.getByRole("button", { name: "Add to calendar" }).click();
    await page.getByRole("button", { name: "Refresh status" }).click();
    await expect(page.getByText("Email: queued")).toBeVisible();
    const events = confirmed.confirmation!.calendar_links.google_events;
    expect(events).toHaveLength(1);
    const googleLink = page.getByRole("link", { name: "Google Calendar", exact: true });
    const compact = (value: string) => new Date(value).toISOString().replace(/[-:]/g, "").replace(/\.\d{3}Z$/, "Z");
    const dates = `${compact(events[0].start_iso)}/${compact(events[0].end_iso)}`;
    expect(new URL(events[0].url).searchParams.get("dates")).toBe(dates);
    const handoff = new URL(`/api/public/lesson-requests/${encodeURIComponent(created.id)}/calendar/google`, backend);
    handoff.searchParams.set("dates", dates);
    await expect(googleLink).toHaveAttribute("href", handoff.href);

    const fakeGoogle = new URL("/assets/dayweave-mark.png", page.url()).href;
    await context.route(handoff.href, async (route) => {
      const redirect = await route.fetch({ maxRedirects: 0 });
      expect(redirect.status()).toBe(303);
      expect(redirect.headers()).toMatchObject({
        location: events[0].url,
        "cache-control": "private, no-store",
        "referrer-policy": "no-referrer",
      });
      // Follow the browser redirect with a local destination for this test.
      await route.fulfill({ response: redirect, headers: { ...redirect.headers(), location: fakeGoogle } });
    });
    const handoffRequest = context.waitForEvent("request", (r) => r.url() === handoff.href);
    const redirectedRequest = context.waitForEvent("request", (r) => r.url() === fakeGoogle && r.isNavigationRequest());
    const popupPromise = page.waitForEvent("popup");
    await googleLink.click();
    const [popup, initial, redirected] = await Promise.all([popupPromise, handoffRequest, redirectedRequest]);
    await expect(popup).toHaveURL(fakeGoogle);
    expect(initial.headers().referer).toBeUndefined();
    expect(redirected.headers().referer).toBeUndefined();
    expect(await popup.evaluate(() => window.opener)).toBeNull();
    await popup.close();
    for (const name of ["Download .ics", "Apple Calendar"]) {
      const downloadPromise = page.waitForEvent("download");
      const calendarRequestPromise = page.waitForRequest((r) => r.url().endsWith(".ics"));
      await page.getByRole("button", { name, exact: true }).click();
      const download = await downloadPromise;
      expect(download.suggestedFilename()).toBe("dayweave-appointments.ics");
      const calendarRequest = await calendarRequestPromise;
      expect(new URL(calendarRequest.url()).origin).toBe(backend);
      expect(calendarRequest.headers().referer).toBeUndefined();
      const text = await readFile((await download.path())!, "utf8");
      const calendar = new ICAL.Component(ICAL.parse(text));
      const parsedEvents = calendar.getAllSubcomponents("vevent").map((event) => new ICAL.Event(event));
      expect(parsedEvents).toHaveLength(events.length);
      expect(parsedEvents.map((event) => event.startDate.toJSDate().toISOString())).toEqual(events.map((event) => new Date(event.start_iso).toISOString()));
      expect(parsedEvents.map((event) => event.endDate.toJSDate().toISOString())).toEqual(events.map((event) => new Date(event.end_iso).toISOString()));
      for (const event of parsedEvents) {
        expect(event.summary).toBe("Swim lesson");
        expect(event.description).toBe("Confirmed swim lesson.");
      }
      expect(text).not.toContain(token);
      expect(text).not.toContain(email);
    }
    await expect(page.getByText(/Added to Google|Text sent|Email sent/)).toHaveCount(0);
  });

  test("shows general suggestions when the provider cannot offer any times", async ({ page }, testInfo) => {
    const token = await mintClientInvite();
    await page.goto(`/?invite_token=${encodeURIComponent(token)}`);
    await submitClientDetails(page, "No Availability Test Client", `no-times.${testInfo.project.name}@example.com`, "service_location");
    for (const group of ["Weekdays", "Weekend"]) {
      await page.getByLabel(`${group} time availability`)
        .getByRole("button", { name: "8 PM-10 PM", exact: true }).click();
    }
    const search = page.waitForResponse((response) => (
      response.request().method() === "POST" && response.url().endsWith("/availability/search")
    ));
    await page.getByRole("button", { name: "Show available times" }).click();
    const response = await search;
    expect(response.ok(), await response.text()).toBeTruthy();
    expect(await response.json()).toEqual({
      start_date: expect.any(String),
      end_date: expect.any(String),
      duration_mins: 45,
      slots: [],
    });
    await expect(page.getByRole("status")).toContainText("Try changing your days, time windows, or duration.");
    await expect(page.getByRole("button", { name: "Request this time" })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Edit preferences" })).toBeVisible();
  });

  test("invalid invite shows a neutral unavailable state", async ({ page }) => {
    await page.goto("/?invite_token=invalid-token");
    await expect(page.getByRole("heading", { name: "Invitation unavailable" })).toBeVisible();
    await expect(page.getByLabel("Client name")).toHaveCount(0);
  });
});

async function submitClientDetails(
  page: Page,
  name: string,
  email: string,
  location: "client_location" | "service_location",
) {
  await page.getByLabel("Client name").fill(name);
  await page.getByLabel("Email", { exact: true }).fill(email);
  if (location === "client_location") {
    await page.getByLabel("Appointment address").fill("820 Lakeview Dr, Austin, TX");
  } else {
    await page.getByRole("button", { name: "Provider location" }).click();
  }
  await page.getByRole("button", { name: "Continue to availability" }).click();
}

async function mintClientInvite(): Promise<string> {
  return withIsolatedCoachSession(async (coach) => {
    const response = await coach.post(`${backend}/api/coach/invites`, {
      data: {},
      headers: { "X-CSRF-Protection": "1" },
    });
    expect(response.status(), await response.text()).toBe(201);
    const invite = await response.json() as { id: string };
    return invite.id;
  });
}

function eventInstants(value: { start_iso: string; end_iso: string }): { start: string; end: string } {
  return {
    start: new Date(value.start_iso).toISOString(),
    end: new Date(value.end_iso).toISOString(),
  };
}

type CoachConfirmation = {
  status: "confirmed";
  appointment_ids: string[];
  calendar_links: LessonConfirmation["calendar_links"] | null;
};

async function confirmWithIsolatedCoachSession(
  requestId: string,
): Promise<CoachConfirmation> {
  return withIsolatedCoachSession(async (coach) => {
    const response = await coach.post(`${backend}/api/coach/lesson-requests/${requestId}/confirm`, {
      data: {},
      headers: { "X-CSRF-Protection": "1" },
    });
    expect(response.ok(), await response.text()).toBeTruthy();
    return await response.json() as CoachConfirmation;
  });
}

async function withIsolatedCoachSession<T>(run: (coach: APIRequestContext) => Promise<T>): Promise<T> {
  const coach = await playwrightRequest.newContext();
  try {
    const login = await coach.post(`${backend}/api/auth/coach/sign-in`, {
      data: {
        email: process.env.VITE_INSTRUCTOR_E2E_EMAIL ?? "coach@example.com",
        password: process.env.VITE_INSTRUCTOR_E2E_PASSWORD ?? "swim-dev-pass",
      },
      headers: { "X-CSRF-Protection": "1" },
    });
    const loginBody = await login.text();
    expect(login.ok(), loginBody).toBeTruthy();
    const session = JSON.parse(loginBody) as Record<string, unknown>;
    expect(session).toMatchObject({ authenticated: true });
    expect(session).not.toHaveProperty("access_token");
    expect(session).not.toHaveProperty("token_type");

    return await run(coach);
  } finally {
    await coach.post(`${backend}/api/auth/coach/sign-out`, {
      headers: { "X-CSRF-Protection": "1" },
    }).catch(() => undefined);
    await coach.dispose();
  }
}
