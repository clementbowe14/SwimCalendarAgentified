import { expect, test, type Page } from "@playwright/test";
import type { AvailabilitySearchResponse, ClientIntakeCompletionRequest, ClientInviteEnvelope } from "../src/api/types";
import { createRequestedLesson } from "../src/data/mockInvite";

const apiPattern = "http://127.0.0.1:3109/api/public/client-invites/**";
const serverEnvelope: ClientInviteEnvelope = {
  invite_token: "server-invite-token",
  instructor_name: "Jordan Lee",
  business_name: "Clearwater Services",
  service_name: "On-site session",
  service_location: {
    address: "500 Provider Plaza",
  },
  expires_at_iso: new Date(Date.now() + 24 * 60 * 60 * 1_000).toISOString(),
  preferred_duration_mins: 60,
  allowed_durations_mins: [30, 60],
  completed_preferences: null,
  intake: {
    client_name: "Avery Chen",
    phone: "(202) 555-0120",
    email: "avery@example.com",
    notes: "Server-provided notes.",
    location_type: "home",
    location: {
      address: "42 Server Lane",
      is_instructor_facility: false,
    },
  },
};

test("delayed HTTP bootstrap remains neutral and fixture-free until server data arrives", async ({ page }) => {
  let releaseResponse: () => void = () => undefined;
  const submittedIntakes: ClientInviteEnvelope["intake"][] = [];
  const responseGate = new Promise<void>((resolve) => { releaseResponse = resolve; });
  await page.route(apiPattern, async (route) => {
    await responseGate;
    if (route.request().method() === "POST") {
      submittedIntakes.push(route.request().postDataJSON() as ClientInviteEnvelope["intake"]);
    }
    await route.fulfill({ json: serverEnvelope });
  });

  await page.goto("/?invite_token=server-invite-token");

  await expectHttpMode(page);
  await expect(page.getByRole("heading", { name: "Loading your invitation" })).toBeVisible();
  await expectFixtureFree(page);

  releaseResponse();
  await expect(page.getByLabel("Client name")).toHaveValue("Avery Chen");
  await expect(page.getByText("Clearwater Services", { exact: true })).toBeVisible();
  await expect(page.getByText(/Jordan Lee/).first()).toBeVisible();
  await expectNoMockFixtureText(page);
  await page.getByRole("button", { name: "Provider location" }).click();
  await expect(page.getByLabel("Service location")).toHaveValue("500 Provider Plaza");
  await expect(page.getByLabel("Service location")).toHaveAttribute("readonly", "");
  await page.getByRole("button", { name: "My location" }).click();
  await expect(page.getByLabel("Appointment address")).toHaveValue("42 Server Lane");
  await page.getByRole("button", { name: "Continue to availability" }).click();
  await expect(page.getByRole("heading", { name: "Choose the times that suit you" })).toBeVisible();
  expect(submittedIntakes).toHaveLength(1);
  expect(submittedIntakes.at(-1)?.location).toEqual({
    address: "42 Server Lane",
    is_instructor_facility: false,
  });
  await expectNoMockFixtureText(page);
});

test("provider location submits its address and facility flag", async ({ page }) => {
  const submittedIntakes: ClientInviteEnvelope["intake"][] = [];
  await page.route(apiPattern, async (route) => {
    if (route.request().method() === "POST") {
      submittedIntakes.push(route.request().postDataJSON() as ClientInviteEnvelope["intake"]);
    }
    await route.fulfill({ json: serverEnvelope });
  });

  await page.goto("/?invite_token=server-invite-token");
  await page.getByRole("button", { name: "Provider location" }).click();
  await page.getByRole("button", { name: "Continue to availability" }).click();
  await expect(page.getByRole("heading", { name: "Choose the times that suit you" })).toBeVisible();
  expect(submittedIntakes.at(-1)?.location).toEqual({
    address: "500 Provider Plaza",
    is_instructor_facility: true,
  });
});

test("a draft response can restore preferences completed since the invite was opened", async ({ page }) => {
  const saved: ClientInviteEnvelope = {
    ...serverEnvelope,
    completed_preferences: {
      duration_mins: 30,
      windows: [{ days: ["sunday"], start_time: "08:00", end_time: "10:00" }],
    },
  };
  await page.route(apiPattern, (route) =>
    route.fulfill({ json: route.request().url().endsWith("/intake") ? saved : serverEnvelope }),
  );

  await page.goto("/?invite_token=server-invite-token");
  await page.getByRole("button", { name: "Continue to availability" }).click();
  await expect(page.getByRole("button", { name: "30 min", exact: true })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByRole("button", { name: "Sun", exact: true })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByRole("button", { name: "Sat", exact: true })).toHaveAttribute("aria-pressed", "false");
  await expect(page.getByRole("button", { name: "Back to details" })).toHaveCount(0);
});

test("a fresh invite requires a name, one contact, and an appointment address", async ({ page }) => {
  const submittedIntakes: ClientInviteEnvelope["intake"][] = [];
  const freshEnvelope: ClientInviteEnvelope = {
    ...serverEnvelope,
    intake: {
      ...serverEnvelope.intake,
      client_name: "",
      phone: "",
      email: "",
      location: {
        address: "Enter home pool address",
        is_instructor_facility: false,
      },
    },
  };
  await page.route(apiPattern, async (route) => {
    if (route.request().method() === "POST") {
      const intake = route.request().postDataJSON() as ClientInviteEnvelope["intake"];
      submittedIntakes.push(intake);
      return route.fulfill({ json: { ...freshEnvelope, intake } });
    }
    await route.fulfill({ json: freshEnvelope });
  });

  await page.goto("/?invite_token=server-invite-token");
  const address = page.getByLabel("Appointment address");
  const clientName = page.getByLabel("Client name");
  await expect(clientName).toHaveValue("");
  await expect(address).toHaveValue("");
  await expect(address).toHaveAttribute("placeholder", "Enter appointment address");

  await page.getByRole("button", { name: "Continue to availability" }).click();
  expect(submittedIntakes).toHaveLength(0);
  await expect(clientName).toBeFocused();

  await clientName.fill("New client");
  await page.getByRole("button", { name: "Continue to availability" }).click();
  expect(submittedIntakes).toHaveLength(0);
  await expect(page.getByLabel("Phone number")).toBeFocused();

  await page.getByLabel("Email").fill("new.client@example.com");
  await page.getByRole("button", { name: "Continue to availability" }).click();
  expect(submittedIntakes).toHaveLength(0);
  await expect(address).toBeFocused();

  await address.fill("77 Client Way");
  await page.getByRole("button", { name: "Continue to availability" }).click();
  await expect(page.getByRole("heading", { name: "Choose the times that suit you" })).toBeVisible();
  expect(submittedIntakes.at(-1)?.location.address).toBe("77 Client Way");
  expect(submittedIntakes.at(-1)).toMatchObject({ phone: "", email: "new.client@example.com" });
});

test.describe("one-time availability search", () => {
  test.use({ timezoneId: "America/Los_Angeles" });

  const rangeResponse: AvailabilitySearchResponse = {
    start_date: "2027-01-29",
    end_date: "2027-02-11",
    duration_mins: 30,
    slots: [
      {
        id: "slot_earlier_day",
        start_iso: "2027-01-30T10:15:00-06:00",
        end_iso: "2027-01-30T10:45:00-06:00",
        display: "Sat, Jan 30 at 10:15 AM",
        duration_mins: 30,
        location_address: "42 Server Lane",
      },
      {
        id: "slot_later_day",
        start_iso: "2027-02-04T16:30:00-06:00",
        end_iso: "2027-02-04T17:00:00-06:00",
        display: "Thu, Feb 4 at 4:30 PM",
        duration_mins: 30,
        location_address: "42 Server Lane",
      },
    ],
  };

  test("completes intake before searching and requests the selected later-day offer", async ({ page }) => {
    const laterSlot = rangeResponse.slots[1];
    const requested = createRequestedLesson(laterSlot);
    let releaseSearch = () => {};
    let releaseCompletion = () => {};
    const searchGate = new Promise<void>((resolve) => { releaseSearch = resolve; });
    const completionGate = new Promise<void>((resolve) => { releaseCompletion = resolve; });
    let completions = 0;
    let searches = 0;
    await page.route(apiPattern, async (route) => {
      const path = new URL(route.request().url()).pathname;
      if (path.endsWith("/intake/complete")) {
        completions += 1;
        await completionGate;
        const completed = completedInvite(serverEnvelope, route.request().postDataJSON());
        return route.fulfill({ json: completed });
      }
      if (path.endsWith("/availability/search")) {
        searches += 1;
        await searchGate;
        return route.fulfill({ json: rangeResponse });
      }
      if (path.endsWith("/lesson-requests")) {
        return route.fulfill({ json: requested });
      }
      return route.fulfill({ json: serverEnvelope });
    });
    await page.route(`http://127.0.0.1:3109/api/public/lesson-requests/${requested.id}`, (route) =>
      route.fulfill({ json: { ...requested, status: "needs_new_times", alternative_slots: [rangeResponse.slots[0]] } }),
    );

    await page.goto("/?invite_token=server-invite-token");
    await page.getByRole("button", { name: "Continue to availability" }).click();
    await page.getByRole("button", { name: "Tue", exact: true }).click();
    await page.getByRole("button", { name: "30 min", exact: true }).click();
    const completion = page.waitForRequest((request) => request.url().endsWith("/intake/complete"));
    const search = page.waitForRequest((request) => request.url().endsWith("/availability/search"));
    await page.getByRole("button", { name: "Show available times" }).evaluate((button: HTMLButtonElement) => {
      button.click();
      button.click();
    });
    const windows = [
      { days: ["thursday"], start_time: "16:00", end_time: "18:00" },
      { days: ["saturday"], start_time: "10:00", end_time: "12:00" },
    ];
    try {
      expect((await completion).postDataJSON()).toEqual({
        name: "Avery Chen",
        phone: "(202) 555-0120",
        email: "avery@example.com",
        notes: "Server-provided notes.",
        location_mode: "client_location",
        client_location: { address: "42 Server Lane" },
        default_duration_mins: 30,
        availability: windows,
      });
      await expect(page.getByRole("button", { name: "Back to details" })).toBeDisabled();
      expect(searches).toBe(0);
      releaseCompletion();
      expect((await search).postDataJSON()).toEqual({
        client_name: "Avery Chen",
        client_address: "42 Server Lane",
        is_instructor_facility: false,
        duration_mins: 30,
        windows,
      });
      await expect(page.getByRole("button", { name: "Back to details" })).toHaveCount(0);
      await expect(page.getByRole("button", { name: "60 min", exact: true })).toBeDisabled();
      await expect(page.getByRole("button", { name: "Thu", exact: true })).toBeDisabled();
      await expect(page.getByRole("button", { name: "Sat", exact: true })).toBeDisabled();
      await expect(page.getByRole("button", { name: "4 PM-6 PM", exact: true }).first()).toBeDisabled();
    } finally {
      releaseCompletion();
      releaseSearch();
    }

    await expect(page.getByText(/Searched Jan 29.*Feb 11, 2027/)).toBeVisible();
    expect(completions).toBe(1);
    const laterCard = page.getByRole("button", { name: /Thu, Feb 4 at 4:30 PM/ });
    await expect(laterCard).toContainText("42 Server Lane");
    await expect(laterCard).toContainText("30 min");
    await expect(laterCard).not.toContainText(/travel|buffer|distance|weekly/i);
    await expect(laterCard).toHaveAttribute("aria-pressed", "false");
    await laterCard.click();
    await expect(laterCard).toHaveAttribute("aria-pressed", "true");
    const redemption = page.waitForRequest((request) => request.url().endsWith("/lesson-requests"));
    await page.getByRole("button", { name: "Request this time" }).click();
    expect((await redemption).postDataJSON()).toEqual({
      slot_id: laterSlot.id,
      idempotency_key: `invite-request:server-invite-token:${laterSlot.id}`,
    });
    await expect(page.getByRole("status")).toContainText(laterSlot.display);
    await page.getByRole("button", { name: "Check confirmation" }).click();
    const alternative = page.getByRole("button", { name: /Sat, Jan 30 at 10:15 AM/ });
    await expect(alternative).toContainText("30 min · 42 Server Lane");
    await expect(alternative).not.toContainText(/travel|buffer|distance|weekly/i);
  });

  for (const action of ["submission", "recovery"] as const) {
    test(`keeps the open request URL when an earlier ${action} finishes`, async ({ page }) => {
      const apiBase = "http://127.0.0.1:3109/api/public";
      const invitePath = `${apiBase}/client-invites/${serverEnvelope.invite_token}`;
      const pendingPath = action === "submission" ? `${invitePath}/lesson-requests` : invitePath;
      const declined = { ...createRequestedLesson(rangeResponse.slots[0]), status: "declined" };
      const completed = {
        ...serverEnvelope,
        completed_preferences: { duration_mins: 30, windows: [] },
      };
      let delayAction = false;
      let releaseAction = () => {};
      const actionGate = new Promise<void>((resolve) => { releaseAction = resolve; });
      await page.route(apiPattern, async (route) => {
        const url = route.request().url();
        if (delayAction && url === pendingPath) await actionGate;
        if (url.endsWith("/availability/search")) return route.fulfill({ json: rangeResponse });
        if (url.endsWith("/lesson-requests")) return route.fulfill({ json: declined });
        return route.fulfill({ json: completed });
      });
      await page.route(`${apiBase}/lesson-requests/another-request`, (route) =>
        route.fulfill({ json: { ...declined, id: "another-request", status: "cancelled" } }),
      );

      await page.goto("/?invite_token=server-invite-token");
      await page.getByRole("button", { name: "Show available times" }).click();
      if (action === "recovery") {
        await page.getByRole("button", { name: "Request this time" }).click();
        await expect(page.getByRole("heading", { name: "Request declined" })).toBeVisible();
      }

      const actionStarted = page.waitForRequest((request) => request.url() === pendingPath);
      const actionFinished = page.waitForEvent("requestfinished", {
        predicate: (request) => request.url() === pendingPath,
      });
      const activeRequestUrl = "/#request_token=another-request";
      try {
        delayAction = true;
        await page.getByRole("button", {
          name: action === "submission" ? "Request this time" : "Request a different time",
        }).click();
        await actionStarted;
        // Change only the fragment so the earlier response still reaches this tab.
        await page.evaluate(() => { window.location.hash = "request_token=another-request"; });
        await expect(page.getByRole("heading", { name: "Appointment cancelled" })).toBeVisible();
      } finally {
        releaseAction();
      }

      await actionFinished;
      await page.evaluate(() => new Promise<void>((resolve) => {
        requestAnimationFrame(() => requestAnimationFrame(() => resolve()));
      }));
      await expect(page).toHaveURL(activeRequestUrl);
      await expect(page.getByRole("heading", { name: "Appointment cancelled" })).toBeVisible();
    });
  }

  test("hides saved intake when an idle invitation expires", async ({ page }) => {
    await page.clock.install({ time: new Date("2026-08-27T12:00:00Z") });
    let reads = 0;
    await page.route(apiPattern, (route) => {
      reads++;
      return route.fulfill({ json: {
        ...serverEnvelope,
        expires_at_iso: "2026-08-27T12:01:00.123456",
        completed_preferences: { duration_mins: 30, windows: [] },
      } });
    });

    await page.goto("/?invite_token=server-invite-token");
    const saved = page.getByRole("region", { name: "Saved details" });
    await expect(saved.getByText("Avery Chen", { exact: true })).toBeVisible();
    await expect(saved.getByText("42 Server Lane", { exact: true })).toBeVisible();
    const readsBeforeExpiry = reads;
    await page.clock.fastForward(61_000);
    await expect(page.getByRole("heading", { name: "Invitation expired" })).toBeVisible();
    await expect(saved).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Show available times" })).toHaveCount(0);
    expect(reads).toBe(readsBeforeExpiry);
  });

  for (const source of ["invite", "request", "alternative"] as const) {
    test(`checks the open request automatically when the ${source} deadline passes`, async ({ page }) => {
      await page.clock.install({ time: new Date("2026-08-27T12:00:00Z") });
      const deadline = "2026-08-27T05:01:00-07:00";
      const pending = createRequestedLesson(rangeResponse.slots[0]);
      const original = {
        ...pending,
        refresh_in_ms: source === "invite" ? undefined : 60_000,
        status: source === "alternative" ? "needs_new_times" : "requested",
        alternative_slots: source === "alternative" ? [rangeResponse.slots[1]] : [],
      };
      let releaseStatus = () => {};
      const statusGate = new Promise<void>((resolve) => { releaseStatus = resolve; });
      await page.route(apiPattern, (route) => {
        const path = new URL(route.request().url()).pathname;
        if (path.endsWith("/availability/search")) return route.fulfill({ json: rangeResponse });
        if (path.endsWith("/lesson-requests")) return route.fulfill({ json: original });
        return route.fulfill({ json: {
          ...serverEnvelope,
          expires_at_iso: source === "invite" ? deadline : "2026-08-28T12:00:00Z",
          completed_preferences: { duration_mins: 30, windows: [] },
        } });
      });
      await page.route(`http://127.0.0.1:3109/api/public/lesson-requests/${pending.id}`, async (route) => {
        await statusGate;
        return route.fulfill({ json: {
          ...pending,
          status: source === "alternative" ? "awaiting_alternatives" : "expired",
          refresh_in_ms: source === "alternative" ? 86_400_000 : null,
        } });
      });

      await page.goto("/?invite_token=server-invite-token");
      await page.getByRole("button", { name: "Show available times" }).click();
      await page.getByRole("button", { name: "Request this time" }).click();
      const previousControl = page.getByRole("button", {
        name: source === "alternative" ? /Thu, Feb 4 at 4:30 PM/ : "Check confirmation",
      });
      try {
        await expect(previousControl).toBeEnabled();
        await page.clock.fastForward(61_000);
        await expect(page.getByRole("status")).toContainText("Checking your request status");
        await expect(previousControl).toHaveCount(0);
      } finally {
        releaseStatus();
      }

      await expect(page.getByRole("heading", {
        name: source === "alternative" ? "Waiting for new times" : "Request expired",
      })).toBeVisible();
      await expect(page.getByRole("group", { name: "Alternative appointment times" })).toHaveCount(0);
    });
  }

  test("rechecks a repeated open deadline without relying on the device clock", async ({ page }) => {
    await page.clock.install({ time: new Date("2026-08-27T14:00:00Z") });
    const pending = createRequestedLesson(rangeResponse.slots[0]);
    let reads = 0;
    await page.route(apiPattern, (route) => {
      const path = new URL(route.request().url()).pathname;
      if (path.endsWith("/availability/search")) return route.fulfill({ json: rangeResponse });
      if (path.endsWith("/lesson-requests")) {
        return route.fulfill({ json: { ...pending, refresh_in_ms: 60_000 } });
      }
      return route.fulfill({ json: {
        ...serverEnvelope,
        expires_at_iso: "2026-08-28T12:00:00Z",
        completed_preferences: { duration_mins: 30, windows: [] },
      } });
    });
    await page.route(`http://127.0.0.1:3109/api/public/lesson-requests/${pending.id}`, (route) =>
      route.fulfill({ json: ++reads === 1
        ? { ...pending, refresh_in_ms: 15_000 }
        : { ...pending, status: "expired", refresh_in_ms: null } }),
    );

    await page.goto("/?invite_token=server-invite-token");
    await page.getByRole("button", { name: "Show available times" }).click();
    await page.getByRole("button", { name: "Request this time" }).click();
    const checkConfirmation = page.getByRole("button", { name: "Check confirmation" });
    await expect(checkConfirmation).toBeEnabled();

    await page.clock.setSystemTime(new Date("2026-08-27T16:00:00Z"));
    await page.clock.fastForward(59_000);
    expect(reads).toBe(0);
    await page.clock.fastForward(2_000);
    await expect.poll(() => reads).toBe(1);
    await expect(checkConfirmation).toBeEnabled();
    await page.clock.fastForward(16_000);
    await expect(page.getByRole("heading", { name: "Request expired" })).toBeVisible();
    expect(reads).toBe(2);
  });

  test("keeps the searched dates visible when no times are returned", async ({ page }) => {
    await page.route(apiPattern, (route) => {
      const url = route.request().url();
      if (url.endsWith("/intake/complete")) {
        return route.fulfill({ json: completedInvite(serverEnvelope, route.request().postDataJSON()) });
      }
      if (url.endsWith("/availability/search")) {
        return route.fulfill({ json: { ...rangeResponse, slots: [] } });
      }
      return route.fulfill({ json: serverEnvelope });
    });

    await page.goto("/?invite_token=server-invite-token");
    await page.getByRole("button", { name: "Continue to availability" }).click();
    await page.getByRole("button", { name: "Show available times" }).click();

    await expect(page.getByText(/Searched Jan 29.*Feb 11, 2027/)).toBeVisible();
    await expect(page.getByRole("status")).toContainText("No appointment times found");
    await expect(page.getByText("Try changing your days, time windows, or duration.")).toBeVisible();
    await expect(page.getByRole("button", { name: "Request this time" })).toHaveCount(0);
    await page.getByRole("button", { name: "Edit preferences" }).click();
    await expect(page.getByRole("button", { name: "Show available times" })).toBeEnabled();
  });

  test("corrects an invalid appointment address without losing preferences", async ({ page, isMobile }) => {
    let draft = serverEnvelope;
    const completions: ClientIntakeCompletionRequest[] = [];
    let searches = 0;
    await page.route(apiPattern, (route) => {
      const url = route.request().url();
      if (url.endsWith("/intake")) {
        draft = { ...draft, intake: route.request().postDataJSON() };
      } else if (url.endsWith("/intake/complete")) {
        const body = route.request().postDataJSON() as ClientIntakeCompletionRequest;
        completions.push(body);
        if (body.client_location?.address === "42 Server Lane") {
          return route.fulfill({
            status: 400,
            json: { error: { code: "GEOCODING_FAILED", message: "The address could not be geocoded." } },
          });
        }
        draft = completedInvite(draft, body);
      } else if (url.endsWith("/availability/search")) {
        searches += 1;
        return route.fulfill({ json: rangeResponse });
      }
      return route.fulfill({ json: draft });
    });

    await page.setViewportSize({ width: 320, height: 800 });
    await page.goto("/?invite_token=server-invite-token");
    await page.getByRole("button", { name: "Continue to availability" }).click();
    await page.getByRole("button", { name: "30 min", exact: true }).click();
    const sunday = page.getByRole("button", { name: "Sun", exact: true });
    await sunday.click();
    const find = page.getByRole("button", { name: "Show available times" });
    const back = page.getByRole("button", { name: "Back to details" });
    const activate = isMobile ? "tap" : "click";
    await find[activate]();
    await expect(page.getByRole("alert")).toContainText("Check the appointment address");
    expect(searches).toBe(0);
    await back.scrollIntoViewIfNeeded();
    await expect(find).toBeInViewport();
    expect((await find.boundingBox())?.height).toBeGreaterThanOrEqual(44);
    expect((await back.boundingBox())?.height).toBeGreaterThanOrEqual(44);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);

    await back[activate]();
    const address = page.getByLabel("Appointment address");
    await expect(address).toHaveValue("42 Server Lane");
    await address.fill("77 Client Way");
    await page.getByRole("button", { name: "Continue to availability" }).click();
    await expect(page.getByRole("button", { name: "30 min", exact: true })).toHaveAttribute("aria-pressed", "true");
    await expect(sunday).toHaveAttribute("aria-pressed", "true");
    await find[activate]();
    await expect(page.getByRole("heading", { name: "Choose your preferred time" })).toBeVisible();
    expect(searches).toBe(1);
    expect(completions).toHaveLength(2);
    expect(completions[1]).toEqual({ ...completions[0], client_location: { address: "77 Client Way" } });
  });

  test("retries a lost completion response and skips completion when only the search failed", async ({ page }) => {
    const completions: ClientIntakeCompletionRequest[] = [];
    let searches = 0;
    let saved = serverEnvelope;
    await page.route(apiPattern, (route) => {
      const url = route.request().url();
      if (url.endsWith("/intake/complete")) {
        const body = route.request().postDataJSON() as ClientIntakeCompletionRequest;
        completions.push(body);
        if (completions.length === 1) {
          saved = completedInvite(serverEnvelope, body);
          return route.abort();
        }
      } else if (url.endsWith("/availability/search")) {
        return ++searches === 1 ? route.abort() : route.fulfill({ json: rangeResponse });
      }
      return route.fulfill({ json: saved });
    });

    await page.goto("/?invite_token=server-invite-token");
    await page.getByRole("button", { name: "Continue to availability" }).click();
    const find = page.getByRole("button", { name: "Show available times" });
    await find.click();
    await expect(page.getByRole("alert")).toContainText("Try showing available times again");
    await expect(page.getByRole("button", { name: "Back to details" })).toBeEnabled();
    expect(searches).toBe(0);

    await find.click();
    await expect(page.getByRole("button", { name: "Back to details" })).toHaveCount(0);
    await expect(find).toBeEnabled();
    await expect(page.getByRole("alert")).toBeVisible();
    expect(searches).toBe(1);
    expect(completions).toEqual([completions[0], completions[0]]);

    await find.click();
    await expect(page.getByRole("heading", { name: "Choose your preferred time" })).toBeVisible();
    expect(searches).toBe(2);
    expect(completions).toHaveLength(2);
  });

  test("loads the winning intake after a conflict and keeps search edits local", async ({ page }) => {
    const winningInvite: ClientInviteEnvelope = {
      ...serverEnvelope,
      intake: {
        ...serverEnvelope.intake,
        client_name: "Taylor Chen",
        location: { address: "70 Saved Way", is_instructor_facility: false },
      },
      completed_preferences: {
        duration_mins: 30,
        windows: [
          { days: ["sunday"], start_time: "08:00", end_time: "10:00" },
          { days: ["monday", "saturday"], start_time: "14:30", end_time: "16:30" },
        ],
      },
    };
    let current = serverEnvelope;
    let drafts = 0;
    let completions = 0;
    let searches = 0;
    await page.route(apiPattern, (route) => {
      const url = route.request().url();
      if (url.endsWith("/intake")) drafts += 1;
      if (url.endsWith("/intake/complete")) {
        completions += 1;
        current = winningInvite;
        return route.fulfill({
          status: 409,
          json: { error: { code: "INTAKE_ALREADY_COMPLETED", message: "These details have already been saved." } },
        });
      }
      if (url.endsWith("/availability/search")) {
        searches += 1;
        return route.fulfill({ json: { ...rangeResponse, slots: [] } });
      }
      return route.fulfill({ json: current });
    });

    await page.goto("/?invite_token=server-invite-token");
    await page.getByRole("button", { name: "Continue to availability" }).click();
    const find = page.getByRole("button", { name: "Show available times" });
    await find.click();
    await expect(page.getByRole("alert")).toContainText("Details are already saved for this invitation");
    const savedDetails = page.getByRole("region", { name: "Saved details" });
    await expect(savedDetails.getByText("Taylor Chen", { exact: true })).toBeVisible();
    await expect(savedDetails.getByText("70 Saved Way", { exact: true })).toBeVisible();
    await expect(savedDetails.getByRole("textbox")).toHaveCount(0);
    expect(searches).toBe(0);
    const weekendTimes = page.getByLabel("Weekend time availability");
    const savedDays = page.getByLabel("Saved window days");
    await expect(weekendTimes.getByRole("button", { name: "8 AM-10 AM" })).toHaveAttribute("aria-pressed", "true");
    await expect(savedDays.getByRole("button", { name: "Mon" })).toHaveAttribute("aria-pressed", "true");
    await expect(savedDays.getByRole("button", { name: "Sat" })).toHaveAttribute("aria-pressed", "true");
    await expect(page.getByRole("button", { name: "30 min", exact: true })).toHaveAttribute("aria-pressed", "true");
    await expect(page.getByRole("button", { name: "Back to details" })).toHaveCount(0);

    await page.getByRole("button", { name: "60 min", exact: true }).click();
    await weekendTimes.getByRole("button", { name: "12 PM-2 PM" }).click();
    const search = page.waitForRequest((request) => request.url().endsWith("/availability/search"));
    await find.click();
    expect((await search).postDataJSON()).toEqual({
      client_name: "Taylor Chen",
      client_address: "70 Saved Way",
      is_instructor_facility: false,
      duration_mins: 60,
      windows: [
        { days: ["sunday"], start_time: "12:00", end_time: "14:00" },
        { days: ["monday", "saturday"], start_time: "14:30", end_time: "16:30" },
      ],
    });
    await expect(page.getByRole("heading", { name: "Choose your preferred time" })).toBeVisible();
    await page.reload();
    await expect(find).toBeEnabled();
    await expect(page.getByRole("button", { name: "30 min", exact: true })).toHaveAttribute("aria-pressed", "true");
    await expect(weekendTimes.getByRole("button", { name: "8 AM-10 AM" })).toHaveAttribute("aria-pressed", "true");
    await expect(savedDetails.getByText("Taylor Chen", { exact: true })).toBeVisible();
    expect({ drafts, completions, searches }).toEqual({ drafts: 1, completions: 1, searches: 1 });
  });
});

function completedInvite(draft: ClientInviteEnvelope, completion: ClientIntakeCompletionRequest): ClientInviteEnvelope {
  return {
    ...draft,
    completed_preferences: { duration_mins: completion.default_duration_mins, windows: completion.availability },
  };
}

test("missing HTTP invite token shows an invalid-link state without making a request", async ({ page }) => {
  let inviteRequests = 0;
  await page.route(apiPattern, async (route) => {
    inviteRequests += 1;
    await route.abort();
  });

  await page.goto("/");

  await expectHttpMode(page);
  await expect(page.getByRole("heading", { name: "Invitation link needed" })).toBeVisible();
  await expectFixtureFree(page);
  expect(inviteRequests).toBe(0);
});

for (const { status, code, heading } of [
  { status: 410, code: "INVITE_EXPIRED", heading: "Invitation expired" },
  { status: 404, code: "INVITE_NOT_FOUND", heading: "Invitation unavailable" },
]) {
  test(`shows ${heading.toLowerCase()} without loading client details`, async ({ page }) => {
    await page.route(apiPattern, (route) => route.fulfill({
      status,
      json: { error: { code, message: "Internal response detail" } },
    }));
    await page.goto("/?invite_token=server-invite-token");

    await expect(page.getByRole("heading", { name: heading })).toBeVisible();
    await expect(page.getByRole("alert")).toContainText("Ask your service provider for a new scheduling link.");
    await expect(page.getByText("Internal response detail")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Try again" })).toHaveCount(0);
    await expectFixtureFree(page);
  });

  test(`shows ${heading.toLowerCase()} when intake completion is blocked`, async ({ page }) => {
    let searches = 0;
    await page.route(apiPattern, (route) => {
      const url = route.request().url();
      if (url.endsWith("/availability/search")) searches += 1;
      return url.endsWith("/intake/complete")
        ? route.fulfill({ status, json: { error: { code, message: "Internal response detail" } } })
        : route.fulfill({ json: serverEnvelope });
    });

    await page.goto("/?invite_token=server-invite-token");
    await page.getByRole("button", { name: "Continue to availability" }).click();
    await page.getByRole("button", { name: "Show available times" }).click();
    await expect(page.getByRole("heading", { name: heading })).toBeVisible();
    await expectFixtureFree(page);
    expect(searches).toBe(0);
  });
}

test("a revoked link clears an already open intake when the client continues", async ({ page }) => {
  await page.route(apiPattern, (route) => route.request().method() === "GET"
    ? route.fulfill({ json: serverEnvelope })
    : route.fulfill({ status: 404, json: { error: { code: "INVITE_NOT_FOUND", message: "Not found" } } }),
  );
  await page.goto("/?invite_token=server-invite-token");
  await expect(page.getByLabel("Client name")).toHaveValue("Avery Chen");
  await page.getByRole("button", { name: "Continue to availability" }).click();

  await expect(page.getByRole("heading", { name: "Invitation unavailable" })).toBeVisible();
  await expect(page.getByText("Clearwater Services", { exact: true })).toHaveCount(0);
  await expectFixtureFree(page);
});

test("failed HTTP bootstrap stays fixture-free and retries the same explicit token", async ({ page }) => {
  let failRequests = true;
  const requestedTokens: string[] = [];
  await page.route(apiPattern, async (route) => {
    requestedTokens.push(new URL(route.request().url()).pathname.split("/").at(-1) ?? "");
    if (failRequests) {
      await route.fulfill({
        status: 503,
        json: { error: { code: "INVITE_UNAVAILABLE", message: "Invitation service is unavailable." } },
      });
      return;
    }
    await route.fulfill({ json: serverEnvelope });
  });

  await page.goto("/?invite_token=server-invite-token");

  await expectHttpMode(page);
  await expect(page.getByRole("heading", { name: "We couldn’t load this invitation" })).toBeVisible();
  await expect(page.getByRole("alert")).toContainText("Invitation service is unavailable");
  await expectFixtureFree(page);

  failRequests = false;
  await page.getByRole("button", { name: "Try again" }).click();
  await expect(page.getByLabel("Client name")).toHaveValue("Avery Chen");
  expect(requestedTokens.length).toBeGreaterThanOrEqual(2);
  expect(new Set(requestedTokens)).toEqual(new Set(["server-invite-token"]));
});

async function expectHttpMode(page: Page) {
  await expect(page.locator("html")).toHaveAttribute("data-data-mode", "http");
  await expect(page.getByText("Mock data", { exact: true })).toHaveCount(0);
}

async function expectFixtureFree(page: Page) {
  await expectNoMockFixtureText(page);
  await expect(page.getByLabel("Client name")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Continue to availability" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Show available times" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Request this time" })).toHaveCount(0);
}

async function expectNoMockFixtureText(page: Page) {
  for (const fixtureValue of [
    "Sofia Martinez",
    "Riley",
    "Swim Command",
    "ana.martinez",
    "820 Lakeview",
    "Riverside facility",
  ]) {
    await expect(page.getByText(new RegExp(fixtureValue, "i"))).toHaveCount(0);
  }
}
