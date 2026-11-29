import { expect, test, type Page } from "@playwright/test";
import type { AvailabilitySearchResponse, ClientInviteEnvelope } from "../src/api/types";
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
  expires_at_iso: "2027-01-01T00:00:00Z",
  preferred_duration_mins: 60,
  allowed_durations_mins: [30, 60],
  intake: {
    client_name: "Avery Chen",
    guardian_phone: "(555) 010-2020",
    guardian_email: "avery@example.test",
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

test("a fresh invite requires a client name and appointment address", async ({ page }) => {
  const submittedIntakes: ClientInviteEnvelope["intake"][] = [];
  const freshEnvelope: ClientInviteEnvelope = {
    ...serverEnvelope,
    intake: {
      ...serverEnvelope.intake,
      client_name: "",
      location: {
        address: "Enter home pool address",
        is_instructor_facility: false,
      },
    },
  };
  await page.route(apiPattern, async (route) => {
    if (route.request().method() === "POST") {
      submittedIntakes.push(route.request().postDataJSON() as ClientInviteEnvelope["intake"]);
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
  await expect(address).toBeFocused();

  await address.fill("77 Client Way");
  await page.getByRole("button", { name: "Continue to availability" }).click();
  await expect(page.getByRole("heading", { name: "Choose the times that suit you" })).toBeVisible();
  expect(submittedIntakes.at(-1)?.location.address).toBe("77 Client Way");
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

  test("submits weekday preferences and requests the selected later-day offer", async ({ page }) => {
    const laterSlot = rangeResponse.slots[1];
    const requested = { ...createRequestedLesson(laterSlot), invite_token: serverEnvelope.invite_token };
    let releaseSearch = () => {};
    const searchGate = new Promise<void>((resolve) => { releaseSearch = resolve; });
    await page.route(apiPattern, async (route) => {
      const path = new URL(route.request().url()).pathname;
      if (path.endsWith("/availability/search")) {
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
    const search = page.waitForRequest((request) => request.url().endsWith("/availability/search"));
    await page.getByRole("button", { name: "Show available times" }).click();
    try {
      expect((await search).postDataJSON()).toEqual({
        client_name: "Avery Chen",
        client_address: "42 Server Lane",
        is_instructor_facility: false,
        duration_mins: 30,
        windows: [
          { days: ["thursday"], start_time: "16:00", end_time: "18:00" },
          { days: ["saturday"], start_time: "10:00", end_time: "12:00" },
        ],
      });
      await expect(page.getByRole("button", { name: "60 min", exact: true })).toBeDisabled();
      await expect(page.getByRole("button", { name: "Thu", exact: true })).toBeDisabled();
      await expect(page.getByRole("button", { name: "Sat", exact: true })).toBeDisabled();
      await expect(page.getByRole("button", { name: "4 PM-6 PM", exact: true }).first()).toBeDisabled();
    } finally {
      releaseSearch();
    }

    await expect(page.getByText(/Searched Jan 29.*Feb 11, 2027/)).toBeVisible();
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

  test("keeps the searched dates visible when no times are returned", async ({ page }) => {
    await page.route(apiPattern, (route) => route.fulfill({
      json: route.request().url().endsWith("/availability/search")
        ? { ...rangeResponse, slots: [] }
        : serverEnvelope,
    }));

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
});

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
