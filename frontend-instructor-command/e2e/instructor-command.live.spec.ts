import {
  expect,
  request as playwrightRequest,
  test,
  type APIRequestContext,
  type APIResponse,
  type Page,
} from "@playwright/test";
import type {
  AppointmentRescheduleOptions,
  AppointmentRescheduleResult,
  CalendarLinks,
  ClientInvite,
  CoachAgenda,
  CoachEmailDelivery,
  CoachLessonRequestConfirmResponse,
  CommandCenterSnapshot,
  ProviderBlocker,
  ProviderConfiguration,
  SchedulingPolicy,
} from "../src/api/types";
import { dateKeyInTimeZone, formatTime } from "../src/lib/format";

const liveApiBase = readLiveApiBase();
const publicApiBase = `${liveApiBase}/public`;

type LiveSlot = {
  id: string;
  start_iso: string;
  end_iso: string;
};

type LiveLessonRequest = {
  id: string;
  status: "requested" | "confirmed" | "needs_new_times" | "expired";
  slot: LiveSlot;
  alternative_slots: LiveSlot[];
  confirmation: {
    calendar_links: CalendarLinks;
  } | null;
};

type SessionCookie = {
  name: string;
  value: string;
  domain: string;
  path: string;
  expires: number;
  httpOnly: boolean;
  secure: boolean;
  sameSite: "Strict" | "Lax" | "None";
};

test.describe("instructor command real-backend integration", () => {
  test("signs in, loads protected coach data, and signs out", async ({ page }) => {
    const initialSearch = page.waitForResponse((response) => (
      response.request().method() === "POST" && response.url().endsWith("/coach/availability/search")
    ));
    const { cookie } = await signIn(page);

    await expect(page.locator("html")).toHaveAttribute("data-data-mode", "http");
    await expect(page.getByText("Mock data", { exact: true })).toHaveCount(0);
    await expect(page.getByRole("heading", { name: "Today schedule" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Sign out" })).toHaveCount(0);
    const initialResponse = await initialSearch;
    expect(initialResponse.ok(), await initialResponse.text()).toBeTruthy();

    const apiOrder: string[] = [];
    let sessionValidated = false;
    let coachRequestStartedBeforeValidation = false;
    const recordResponse = (response: { url(): string }) => {
      if (new URL(response.url()).pathname === "/api/auth/coach/session") sessionValidated = true;
    };
    const recordRequest = (request: { url(): string }) => {
      const pathname = new URL(request.url()).pathname;
      if (!pathname.startsWith("/api/")) return;
      apiOrder.push(pathname);
      if (pathname.startsWith("/api/coach/") && !sessionValidated) {
        coachRequestStartedBeforeValidation = true;
      }
    };
    page.on("response", recordResponse);
    page.on("request", recordRequest);
    await page.reload();
    await expect(page.getByRole("heading", { name: "Today schedule" })).toBeVisible();
    page.off("response", recordResponse);
    page.off("request", recordRequest);

    expect(apiOrder[0]).toBe("/api/auth/coach/session");
    expect(coachRequestStartedBeforeValidation).toBeFalsy();

    await page.getByRole("button", { name: "Settings" }).click();
    await expect(page.getByRole("heading", { name: "Settings" })).toBeVisible();
    const signOut = page.getByRole("button", { name: "Sign out" });
    await expect(signOut).toBeVisible();
    await expect(signOut).toHaveCSS("color", "rgb(255, 255, 255)");
    await expect(signOut).toHaveCSS("background-color", "rgb(166, 81, 56)");
    const signOutResponsePromise = page.waitForResponse((response) =>
      response.request().method() === "POST" && response.url().endsWith("/auth/coach/sign-out"),
    );
    await signOut.click();
    const signOutResponse = await signOutResponsePromise;
    expect(signOutResponse.ok()).toBeTruthy();
    await expect(page.getByRole("heading", { name: /locked|sign in/i })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Today schedule" })).toHaveCount(0);
    expect((await page.context().cookies()).filter(({ name }) => name === "swim_session")).toHaveLength(0);

    const replay = await playwrightRequest.newContext({
      extraHTTPHeaders: { Cookie: `${cookie.name}=${cookie.value}` },
    });
    try {
      for (const path of ["/auth/coach/session", "/coach/me"]) {
        const response = await replay.get(`${liveApiBase}${path}`);
        expect(response.status()).toBe(401);
        expect(await response.json()).toMatchObject({ error: { code: "INVALID_AUTH_TOKEN" } });
      }
    } finally {
      await replay.dispose();
    }
  });

  test("searches a provider-local date range and reports a fully blocked day", async ({ page }) => {
    const agendaResponse = page.waitForResponse((response) => new URL(response.url()).pathname === "/api/coach/agenda");
    await signIn(page);
    const agenda = await agendaResponse;
    expect(agenda.ok(), await agenda.text()).toBeTruthy();
    expect(await agenda.json()).toMatchObject({
      instructor_id: "inst_001",
      date: process.env.VITE_INSTRUCTOR_COMMAND_DATE?.trim() || "2026-08-27",
      items: expect.any(Array),
    });

    await page.getByRole("button", { name: "Find", exact: true }).click();
    await expect(page.getByRole("heading", { name: "Availability finder" })).toBeVisible();

    const search = page.waitForResponse((response) => (
      response.request().method() === "POST" && response.url().endsWith("/coach/availability/search")
    ));
    await page.getByRole("button", { name: "Find safe starts" }).click();
    const response = await search;
    expect(response.ok(), await response.text()).toBeTruthy();
    const request = response.request().postDataJSON();
    expect(await response.request().headerValue("x-expected-instructor-id")).toBe("inst_001");
    expect(request.end_date).toBe(shiftIsoDate(request.start_date, 13));
    const results = await response.json();
    expect(results).toMatchObject({
      start_date: request.start_date,
      end_date: request.end_date,
      available_slots: expect.any(Array),
    });
    expect(results.available_slots.length).toBeGreaterThan(0);
    expect(results.available_slots[0].evidence).toMatchObject({
      free_at: expect.any(String),
      ready_at: expect.any(String),
      gap_end_at: expect.any(String),
    });
    await expect(page.getByRole("heading", { name: `${results.available_slots.length} safe options` })).toBeVisible();
    await expect(page.locator(".slot-card").first()).toContainText("Travel and buffer clear");

    const blockedDate = shiftIsoDate(request.start_date, 10);
    const coachRequest = page.context().request;
    const blocker = await jsonResponse<ProviderBlocker>(await coachRequest.post(`${liveApiBase}/coach/blockers`, {
      headers: { "X-CSRF-Protection": "1", "Idempotency-Key": `live-finder-blocker-${Date.now()}` },
      data: {
        kind: "unavailable",
        title: "Live Finder unavailable day",
        date: blockedDate,
        start_time: "08:00",
        end_time: "17:00",
      },
    }), "Finder blocker create");
    try {
      await page.getByLabel("Start date").fill(blockedDate);
      await page.getByLabel("End date").fill(blockedDate);
      const emptySearch = page.waitForResponse((result) => (
        result.request().method() === "POST" && result.url().endsWith("/coach/availability/search")
      ));
      await page.getByRole("button", { name: "Find safe starts" }).click();
      const empty = await emptySearch;
      expect(empty.ok(), await empty.text()).toBeTruthy();
      expect(await empty.json()).toMatchObject({
        start_date: blockedDate,
        end_date: blockedDate,
        available_slots: [],
        empty_reason: "no_safe_slots",
      });
      await expect(page.getByText("No safe starts found", { exact: true })).toBeVisible();
    } finally {
      const cleanup = await coachRequest.delete(
        `${liveApiBase}/coach/blockers/${encodeURIComponent(blocker.id)}?expected_revision=${blocker.revision}`,
        { headers: { "X-CSRF-Protection": "1" } },
      );
      expect(cleanup.status()).toBe(204);
    }
  });

  test("creates, persists, edits, and removes a provider schedule blocker", async ({ page }) => {
    await signIn(page);
    const commandDate = process.env.VITE_INSTRUCTOR_COMMAND_DATE?.trim() || "2026-08-27";
    const blockerDate = shiftIsoDate(commandDate, 1);
    const coachRequest = page.context().request;
    const schedule = await getJson<{
      appointments: Array<{ start_time: string; end_time: string }>;
    }>(
      coachRequest,
      `${liveApiBase}/coach/schedule?date=${encodeURIComponent(blockerDate)}`,
      "schedule before blocker create",
    );
    const window = firstOpenWindow(schedule.appointments, blockerDate, 30);
    const originalTitle = `Live protected time ${Date.now().toString(36)}`;
    const updatedTitle = `${originalTitle} updated`;
    let persisted: ProviderBlocker | null = null;
    const blockerCollectionRoutePattern = "**/api/coach/blockers";
    const agendaRoutePattern = "**/api/coach/agenda**";

    try {
      await page.getByRole("button", { name: "Add schedule event" }).click();
      let dialog = page.getByRole("dialog", { name: "Add schedule event" });
      await dialog.getByRole("radio", { name: /Unavailable/ }).check();
      await dialog.getByLabel("Title").fill(originalTitle);
      await dialog.getByLabel("Date").fill(blockerDate);
      await dialog.getByLabel("Starts").fill(window.start);
      await dialog.getByLabel("Ends").fill(window.end);
      await page.route(blockerCollectionRoutePattern, async (route) => {
        if (route.request().method() === "POST") {
          await route.fulfill({
            status: 409,
            json: {
              error: {
                code: "SCHEDULE_CONFLICT",
                message: "This time is no longer available.",
                details: {},
              },
            },
          });
          return;
        }
        await route.continue();
      });
      await dialog.getByRole("button", { name: "Add to schedule" }).click();
      const createError = page.locator("[data-blocker-status]");
      await expect(createError).toContainText("This time is no longer available");
      await expect(createError).toBeFocused();
      await expect(dialog.getByLabel("Title")).toHaveValue(originalTitle);
      await page.unroute(blockerCollectionRoutePattern);

      let failedSavedDateRefresh = false;
      await page.route(agendaRoutePattern, async (route) => {
        const url = new URL(route.request().url());
        if (!failedSavedDateRefresh && url.searchParams.get("date") === blockerDate) {
          failedSavedDateRefresh = true;
          await route.abort("failed");
          return;
        }
        await route.continue();
      });
      const createResponsePromise = page.waitForResponse((response) =>
        response.request().method() === "POST"
        && new URL(response.url()).pathname === "/api/coach/blockers",
      );
      await dialog.getByRole("button", { name: "Add to schedule" }).click();
      persisted = await jsonResponse<ProviderBlocker>(await createResponsePromise, "blocker create");
      expect(persisted).toMatchObject({
        kind: "unavailable",
        title: originalTitle,
        local_date: blockerDate,
        local_start_time: window.start,
        local_end_time: window.end,
        revision: 1,
      });
      await expect(page.getByRole("alert")).toContainText("The agenda couldn’t load");
      await expect.poll(() => new URL(page.url()).searchParams.get("date")).toBe(blockerDate);
      await page.unroute(agendaRoutePattern);
      await page.reload();
      await expect(page.getByRole("heading", { name: "Today schedule" })).toBeVisible();

      let row = page.locator("[data-agenda-row]").filter({ hasText: originalTitle });
      await expect(row).toContainText("Unavailable");
      await row.getByRole("button", { name: `Edit ${originalTitle}` }).click();
      dialog = page.getByRole("dialog", { name: `Edit ${originalTitle}` });
      await dialog.getByLabel("Title").fill(updatedTitle);
      const updateResponsePromise = page.waitForResponse((response) =>
        response.request().method() === "PUT"
        && new URL(response.url()).pathname === `/api/coach/blockers/${persisted!.id}`,
      );
      await dialog.getByRole("button", { name: "Save changes" }).click();
      persisted = await jsonResponse<ProviderBlocker>(await updateResponsePromise, "blocker update");
      expect(persisted.title).toBe(updatedTitle);
      expect(persisted.revision).toBe(2);

      await page.reload();
      await expect(page.getByRole("heading", { name: "Today schedule" })).toBeVisible();
      row = page.locator("[data-agenda-row]").filter({ hasText: updatedTitle });
      await expect(row).toHaveCount(1);
      await row.getByRole("button", { name: `Edit ${updatedTitle}` }).click();
      dialog = page.getByRole("dialog", { name: `Edit ${updatedTitle}` });
      await dialog.getByRole("button", { name: "Remove event" }).click();
      let confirmation = page.getByRole("dialog", { name: `Remove ${updatedTitle}?` });
      await expect(confirmation).toContainText("will become available for scheduling again");
      const blockerItemRoutePattern = `**/api/coach/blockers/${persisted.id}*`;
      await page.route(blockerItemRoutePattern, async (route) => {
        if (route.request().method() === "DELETE") {
          await route.fulfill({
            status: 409,
            json: {
              error: {
                code: "REVISION_CONFLICT",
                message: "This schedule event changed before it could be removed.",
                details: {},
              },
            },
          });
          return;
        }
        await route.continue();
      });
      await confirmation.getByRole("button", { name: "Remove event" }).click();
      const deleteError = page.locator("[data-blocker-status]");
      await expect(deleteError).toContainText("changed before it could be removed");
      await expect(deleteError).toBeFocused();
      confirmation = page.getByRole("dialog", { name: `Remove ${updatedTitle}?` });
      await page.unroute(blockerItemRoutePattern);

      const deleteResponsePromise = page.waitForResponse((response) =>
        response.request().method() === "DELETE"
        && new URL(response.url()).pathname === `/api/coach/blockers/${persisted!.id}`,
      );
      await confirmation.getByRole("button", { name: "Remove event" }).click();
      expect((await deleteResponsePromise).status()).toBe(204);
      persisted = null;
      await expect(row).toHaveCount(0);
    } finally {
      if (persisted) {
        const cleanup = await coachRequest.delete(
          `${liveApiBase}/coach/blockers/${encodeURIComponent(persisted.id)}`
          + `?expected_revision=${persisted.revision}`,
          { headers: { "X-CSRF-Protection": "1" } },
        );
        expect([204, 404]).toContain(cleanup.status());
      }
    }
  });

  test("saves and reloads provider configuration without mobile overflow", async ({ page }) => {
    await signIn(page);
    await page.getByRole("button", { name: "Settings" }).click();
    const displayName = await page.getByLabel("Display name").inputValue();
    const putResponsePromise = page.waitForResponse((response) =>
      response.request().method() === "PUT" && response.url().endsWith("/coach/provider"),
    );
    await page.getByRole("button", { name: "Save provider settings" }).click();
    const putResponse = await putResponsePromise;
    const saved = await jsonResponse<ProviderConfiguration>(putResponse, "provider settings save");
    expect(saved.working_hours).toHaveLength(7);
    expect(saved.display_name).toBe(displayName);
    await expect(page.locator("[data-provider-save-status]")).toContainText("Provider settings saved");

    await page.reload();
    await page.getByRole("button", { name: "Settings" }).click();
    await expect(page.getByLabel("Display name")).toHaveValue(displayName);
    await expect(page.locator("[data-provider-form]").getByRole("switch")).toHaveCount(7);

    for (const width of [375, 320]) {
      await page.setViewportSize({ width, height: 720 });
      // Read one layout while background requests can rerender Settings.
      const { overflow, controlHeights } = await page.evaluate(() => ({
        overflow: Math.max(
          document.documentElement.scrollWidth - document.documentElement.clientWidth,
          document.body.scrollWidth - document.body.clientWidth,
        ),
        controlHeights: Array.from(
          document.querySelectorAll("[data-provider-form] :is(input, select, button)"),
          (control) => control.getBoundingClientRect().height,
        ),
      }));
      expect(overflow).toBeLessThanOrEqual(1);
      expect(controlHeights.length).toBeGreaterThan(0);
      expect(Math.min(...controlHeights)).toBeGreaterThanOrEqual(44);
    }
  });

  test("saves policy, changes live availability, reloads it, and restores the original", async ({ page }) => {
    await signIn(page);
    const coachRequest = page.context().request;
    const original = await getJson<SchedulingPolicy>(
      coachRequest,
      `${liveApiBase}/coach/scheduling-policy`,
      "original scheduling policy",
    );
    const provider = await getJson<ProviderConfiguration>(
      coachRequest,
      `${liveApiBase}/coach/provider`,
      "provider configuration for policy verification",
    );
    const requestedDate = nextEnabledWorkingDate(provider.working_hours);
    const anchorWindow = policyAnchorWindow(provider, requestedDate);
    const anchorResponse = await coachRequest.post(`${liveApiBase}/coach/blockers`, {
      headers: {
        "X-CSRF-Protection": "1",
        "Idempotency-Key": `live-policy-anchor-${Date.now().toString(36)}`,
      },
      data: {
        kind: "personal",
        title: "Live policy route anchor",
        date: requestedDate,
        start_time: anchorWindow.start,
        end_time: anchorWindow.end,
        location_address: "100 Main St, Austin, TX",
      },
    });
    const anchor = await jsonResponse<ProviderBlocker>(anchorResponse, "policy route anchor create");
    const searchPayload = {
      client_name: "Policy browser verification",
      client_address: "450 North Blvd, Austin, TX",
      requested_date: requestedDate,
      duration_mins: 60,
      is_instructor_facility: false,
    };
    const before = await postCoachJson<{ available_slots: LiveSlot[] }>(
      coachRequest,
      `${liveApiBase}/coach/availability`,
      searchPayload,
      "availability before policy save",
    );
    expect(before.available_slots.length, "route anchor needs at least one baseline slot").toBeGreaterThan(0);
    const targetDistanceBuffersEnabled = true;
    const targetMinutes = original.distance_buffers_enabled
      && original.distance_buffer_tiers.every(({ buffer_mins }) => buffer_mins === 240)
      ? 0
      : 240;
    const targetTierMinutes = new Map(
      original.distance_buffer_tiers.map((tier) => [tier.id, targetMinutes]),
    );

    try {
      await page.getByRole("button", { name: "Settings" }).click();
      const form = page.locator("[data-scheduling-policy-form]");
      await form.getByRole("switch", { name: "Distance-based buffers" }).setChecked(targetDistanceBuffersEnabled);
      for (const tier of original.distance_buffer_tiers) {
        await form.locator(`[data-policy-minute="tier.${tier.id}.buffer_mins"]`).fill(
          String(targetTierMinutes.get(tier.id)),
        );
      }
      const putResponsePromise = page.waitForResponse((response) =>
        response.request().method() === "PUT" && response.url().endsWith("/coach/scheduling-policy"),
      );
      await form.getByRole("button", { name: "Save scheduling policy" }).click();
      const putResponse = await putResponsePromise;
      const saved = await jsonResponse<SchedulingPolicy>(putResponse, "scheduling policy save");
      expect(saved.revision).toBe(original.revision + 1);

      const after = await postCoachJson<{ available_slots: LiveSlot[] }>(
        coachRequest,
        `${liveApiBase}/coach/availability`,
        searchPayload,
        "availability after policy save",
      );
      expect(after.available_slots.map(({ start_iso }) => start_iso)).not.toEqual(
        before.available_slots.map(({ start_iso }) => start_iso),
      );

      await page.reload();
      await page.getByRole("button", { name: "Settings" }).click();
      for (const tier of original.distance_buffer_tiers) {
        await expect(form.locator(`[data-policy-minute="tier.${tier.id}.buffer_mins"]`)).toHaveValue(
          String(targetTierMinutes.get(tier.id)),
        );
      }
    } finally {
      try {
        const latest = await getJson<SchedulingPolicy>(
          coachRequest,
          `${liveApiBase}/coach/scheduling-policy`,
          "latest scheduling policy before restore",
        );
        const restore = await coachRequest.put(`${liveApiBase}/coach/scheduling-policy`, {
          headers: { "X-CSRF-Protection": "1" },
          data: {
            expected_revision: latest.revision,
            distance_buffers_enabled: original.distance_buffers_enabled,
            post_break_recovery_mins: original.post_break_recovery_mins,
            distance_buffer_tiers: original.distance_buffer_tiers.map(({ id, buffer_mins }) => ({ id, buffer_mins })),
          },
        });
        const restored = await jsonResponse<SchedulingPolicy>(restore, "scheduling policy restore");
        expect(restored.distance_buffers_enabled).toBe(original.distance_buffers_enabled);
        expect(restored.post_break_recovery_mins).toBe(original.post_break_recovery_mins);
        expect(restored.distance_buffer_tiers).toEqual(original.distance_buffer_tiers);
      } finally {
        const cleanup = await coachRequest.delete(
          `${liveApiBase}/coach/blockers/${encodeURIComponent(anchor.id)}`
          + `?expected_revision=${anchor.revision}`,
          { headers: { "X-CSRF-Protection": "1" } },
        );
        expect([204, 404]).toContain(cleanup.status());
      }
    }
  });

  test("books a safe slot and independently reads back its exact appointment ID", async ({ page }) => {
    await signIn(page);
    await page.getByRole("button", { name: "Find", exact: true }).click();

    const bookingResponsePromise = page.waitForResponse((response) =>
      response.request().method() === "POST" && response.url().endsWith("/coach/bookings"),
    );
    await page.getByRole("button", { name: "Book lesson" }).first().click();
    const bookingResponse = await bookingResponsePromise;
    const bookingBody = await bookingResponse.text();
    expect(bookingResponse.ok(), bookingBody).toBeTruthy();
    const booking = JSON.parse(bookingBody) as { appointment_id: string };
    const bookingRequest = bookingResponse.request().postDataJSON() as { start_time: string; duration_mins: number };
    const endTime = new Date(Date.parse(bookingRequest.start_time) + bookingRequest.duration_mins * 60_000).toISOString();

    const dialog = page.getByRole("dialog", { name: "Ready for your calendar" });
    await expect(dialog).toBeVisible();
    await expect(dialog.getByRole("link", { name: /Google Calendar/ })).toHaveAttribute(
      "href",
      googleCalendarGuardUrl(booking.appointment_id, bookingRequest.start_time, endTime),
    );

    const scheduleResponse = await page.context().request.get(
      `${liveApiBase}/coach/schedule?date=${encodeURIComponent(bookingRequest.start_time.slice(0, 10))}`,
    );
    const scheduleBody = await scheduleResponse.text();
    expect(scheduleResponse.ok(), scheduleBody).toBeTruthy();
    const schedule = JSON.parse(scheduleBody) as { appointments: Array<{ id: string }> };
    expect(schedule.appointments.map((appointment) => appointment.id)).toContain(booking.appointment_id);

    const downloadPromise = page.waitForEvent("download");
    await dialog.getByRole("button", { name: "Download .ics" }).click();
    const download = await downloadPromise;
    expect(download.suggestedFilename()).toBe("appointment.ics");
    await expect(dialog.getByRole("status")).toContainText(/downloaded/i);
  });

  test("cancels a confirmed appointment in Schedule and shows its cancelled client status", async ({
    browser, page, request,
  }) => {
    await page.setViewportSize({ width: 393, height: 851 });
    await signIn(page);
    const coach = page.context().request;
    const clientName = `Live cancellation ${Date.now().toString(36)}`;
    const intake = await browser.newPage({ viewport: { width: 393, height: 851 } });
    let token: string;
    try {
      token = await requestAppointmentFromInvite(intake, coach, clientName);
    } finally {
      await intake.close();
    }
    const submitted = await getPublicLessonRequest(request, token);
    const booking = await postCoachJson<CoachLessonRequestConfirmResponse>(
      coach,
      `${liveApiBase}/coach/lesson-requests/${encodeURIComponent(token)}/confirm`,
      { expected_requested_slot_id: submitted.slot.id },
      "confirm the synthetic client's appointment",
    );
    expect(booking.appointment_id).toBeTruthy();
    expect(booking.appointment_ids).toEqual([booking.appointment_id]);
    const appointmentId = booking.appointment_id!;
    const calendarGuard = googleCalendarGuardUrl(appointmentId, submitted.slot.start_iso, submitted.slot.end_iso);
    expect((await coach.get(calendarGuard, { maxRedirects: 0 })).status()).toBe(303);
    const date = submitted.slot.start_iso.slice(0, 10);
    const agendaPath = "/api/coach/agenda";
    const snapshotPath = "/api/coach/command-center/snapshot";
    const cancelPath = `/api/coach/appointments/${encodeURIComponent(appointmentId)}/cancel`;
    const agendaRead = page.waitForResponse((response) => new URL(response.url()).pathname === agendaPath);
    await page.goto(`/?date=${date}`);
    const agenda = await jsonResponse<CoachAgenda>(await agendaRead, "agenda before cancellation");
    const appointment = agenda.items.find((item) => item.id === appointmentId);
    expect(appointment).toMatchObject({ kind: "lesson", status: "scheduled", revision: expect.any(Number) });

    const row = page.locator(`[data-agenda-row="${appointmentId}"]`);
    await row.getByRole("button", { name: `Edit ${clientName}` }).click();
    await page.getByRole("dialog", { name: "Edit appointment" })
      .getByRole("button", { name: "Cancel appointment" }).click();
    const dialog = page.getByRole("dialog", { name: "Cancel appointment?" });
    await expect(dialog).toContainText(clientName);
    await expect(dialog).toContainText(formatTime(submitted.slot.start_iso, agenda.timezone));
    await expect(dialog).toContainText(formatTime(submitted.slot.end_iso, agenda.timezone));

    const cancellation = page.waitForResponse((response) => (
      new URL(response.url()).pathname === cancelPath && response.request().method() === "POST"
    ));
    const updatedAgenda = page.waitForResponse((response) => new URL(response.url()).pathname === agendaPath);
    const updatedSnapshot = page.waitForResponse((response) => new URL(response.url()).pathname === snapshotPath);
    await dialog.getByRole("button", { name: "Cancel appointment" }).click();
    const cancelled = await cancellation;
    expect(cancelled.status()).toBe(204);
    expect(cancelled.request().postDataJSON()).toEqual({ expected_revision: appointment!.revision });
    expect(await cancelled.request().headerValue("x-expected-instructor-id")).toBe("inst_001");
    await expect(dialog).toHaveCount(0);
    await expect(page.getByText("Appointment cancelled.", { exact: true })).toBeVisible();
    const [refreshedAgenda, refreshedSnapshot] = await Promise.all([
      jsonResponse<CoachAgenda>(await updatedAgenda, "agenda after cancellation"),
      jsonResponse<CommandCenterSnapshot>(await updatedSnapshot, "snapshot after cancellation"),
    ]);
    expect(refreshedAgenda.items.some((item) => item.id === appointmentId)).toBeFalsy();
    expect(refreshedSnapshot.schedule.some((item) => item.id === appointmentId)).toBeFalsy();
    await expect(row).toHaveCount(0);
    const staleCalendar = await coach.get(calendarGuard, { maxRedirects: 0 });
    expect(staleCalendar.status()).toBe(409);
    expect(await staleCalendar.json()).toMatchObject({ error: { code: "CALENDAR_LINKS_UNAVAILABLE" } });

    const clientStatus = await browser.newPage();
    try {
      await clientStatus.goto(`http://127.0.0.1:3001/#request_token=${encodeURIComponent(token)}`);
      await expect(clientStatus.getByRole("heading", { name: "Appointment cancelled", exact: true })).toBeVisible();
      await expect(clientStatus.getByRole("button", { name: /add to calendar|download \.ics/i })).toHaveCount(0);
      await expect(clientStatus.getByRole("link", { name: /Google Calendar|Apple Calendar|Outlook Calendar/i })).toHaveCount(0);
    } finally {
      await clientStatus.close();
    }
  });

  test("reschedules a confirmed appointment, replays the move, and updates the same client status link", async ({
    browser, page, request,
  }) => {
    await page.setViewportSize({ width: 393, height: 851 });
    await signIn(page);
    const coach = page.context().request;
    const provider = await getJson<ProviderConfiguration>(coach, `${liveApiBase}/coach/provider`, "rescheduling provider");
    const clientName = `Live reschedule ${Date.now().toString(36)}`;
    const clientPage = await browser.newPage({ viewport: { width: 393, height: 851 } });
    let activeAppointment: { id: string; date: string } | undefined;
    try {
      const token = await requestAppointmentFromInvite(clientPage, coach, clientName);
      const original = (await getPublicLessonRequest(request, token)).slot;
      const booking = await postCoachJson<CoachLessonRequestConfirmResponse>(
        coach,
        `${liveApiBase}/coach/lesson-requests/${encodeURIComponent(token)}/confirm`,
        { expected_requested_slot_id: original.id },
        "confirm the appointment before rescheduling",
      );
      expect(booking.appointment_ids).toEqual([booking.appointment_id]);
      const appointmentId = booking.appointment_id!;
      const originalDate = dateKeyInTimeZone(new Date(original.start_iso), provider.timezone);
      activeAppointment = { id: appointmentId, date: originalDate };
      const statusUrl = `http://127.0.0.1:3001/#request_token=${encodeURIComponent(token)}`;
      const statusTimes = clientPage.getByRole("status").locator(".confirmed-occurrences time");
      await expect(clientPage).toHaveURL(statusUrl);
      await clientPage.reload();
      await expect(clientPage.getByRole("heading", { level: 1, name: "Appointment confirmed", exact: true })).toBeVisible();
      await expect(statusTimes.first()).toHaveAttribute("datetime", /.+/);
      expect(canonicalInstant((await statusTimes.first().getAttribute("datetime"))!)).toBe(canonicalInstant(original.start_iso));

      const moveUrl = `${liveApiBase}/coach/appointments/${encodeURIComponent(appointmentId)}/reschedule`;
      const oldRow = page.locator(`[data-agenda-row="${appointmentId}"]`);
      await page.goto(`/?date=${originalDate}`);
      await oldRow.getByRole("button", { name: `Edit ${clientName}` }).click();
      const search = page.waitForResponse((response) => response.url() === `${moveUrl}/search` && response.request().method() === "POST");
      await page.getByRole("dialog", { name: "Edit appointment" }).getByRole("button", { name: "Reschedule", exact: true }).click();
      const searchResponse = await search;
      const options = await jsonResponse<AppointmentRescheduleOptions>(searchResponse, "search for recommended times");
      expect(options.client_name).toBe(clientName);
      expect(await searchResponse.request().headerValue("x-expected-instructor-id")).toBe(provider.id);
      expect(await searchResponse.request().headerValue("x-csrf-protection")).toBe("1");
      const revision = searchResponse.request().postDataJSON().expected_revision;
      const slot = options.slots[0];
      expect(slot, "the confirmed client should have a replacement time in the search window").toBeTruthy();
      expect(canonicalInstant(slot.start_iso)).not.toBe(canonicalInstant(original.start_iso));
      const dialog = page.getByRole("dialog", { name: "Reschedule appointment" });
      await expect(dialog).toContainText(options.location_address);
      await expect(dialog).toContainText(`${options.duration_mins} min`);
      await dialog.getByRole("group", { name: "Recommended times" }).getByRole("button").first().click();
      const confirm = page.getByRole("dialog", { name: "Confirm new time" });
      await expect(confirm).toContainText(formatTime(slot.start_iso, options.timezone, true));
      await expect(confirm).toContainText(formatTime(slot.end_iso, options.timezone, true));

      let persisted: AppointmentRescheduleResult | undefined;
      await page.route(moveUrl, async (route) => {
        if (persisted || route.request().method() !== "POST") return route.continue();
        persisted = await jsonResponse<AppointmentRescheduleResult>(await route.fetch(), "commit the move before losing the response");
        activeAppointment = { id: persisted.appointment_id, date: dateKeyInTimeZone(new Date(persisted.start_iso), options.timezone) };
        await route.abort("failed");
      });
      await confirm.getByRole("button", { name: "Confirm reschedule" }).click();
      await expect(confirm.getByRole("alert")).toContainText("Retry this exact time");
      const replay = page.waitForResponse((response) => response.url() === moveUrl && response.request().method() === "POST");
      await confirm.getByRole("button", { name: "Retry reschedule" }).click();
      const replayResponse = await replay;
      const moved = await jsonResponse<AppointmentRescheduleResult>(replayResponse, "replay the committed move");
      expect(moved).toEqual(persisted);
      expect(replayResponse.request().postDataJSON()).toEqual({ expected_revision: revision, slot_id: slot.id });
      expect(moved.appointment_id).not.toBe(appointmentId);
      expect(eventInstants(moved)).toEqual(eventInstants(slot));
      await expect(page.getByText("Appointment rescheduled.", { exact: true })).toBeVisible();
      await expect(page.locator(`[data-agenda-row="${moved.appointment_id}"]`)).toBeVisible();
      await expect(oldRow).toHaveCount(0);
      const oldCalendar = await coach.get(googleCalendarGuardUrl(appointmentId, original.start_iso, original.end_iso), { maxRedirects: 0 });
      expect(oldCalendar.status()).toBe(409);

      await clientPage.getByRole("button", { name: "Refresh status" }).click();
      await expect(clientPage).toHaveURL(statusUrl);
      await expect(clientPage.getByRole("heading", { level: 1, name: "Appointment confirmed", exact: true })).toBeVisible();
      await expect.poll(async () => (
        (await statusTimes.evaluateAll((times) => times.map((time) => time.getAttribute("datetime")!))).map(canonicalInstant)
      )).toEqual([canonicalInstant(moved.start_iso), canonicalInstant(moved.end_iso)]);
      await clientPage.getByRole("button", { name: "Add to calendar" }).click();
      const google = clientPage.getByRole("link", { name: "Google Calendar", exact: true });
      const clientGuard = new URL(`${publicApiBase}/lesson-requests/${encodeURIComponent(token)}/calendar/google`);
      clientGuard.search = new URL(googleCalendarGuardUrl(moved.appointment_id, moved.start_iso, moved.end_iso)).search;
      await expect(google).toHaveAttribute("href", clientGuard.href);
      expect((await request.get(clientGuard.href, { maxRedirects: 0 })).status()).toBe(303);
    } finally {
      await clientPage.close();
      if (activeAppointment) {
        const { id, date } = activeAppointment;
        const expectedProvider = { "X-Expected-Instructor-Id": encodeURIComponent(provider.id) };
        const agenda = await jsonResponse<CoachAgenda>(await coach.get(
          `${liveApiBase}/coach/agenda?date=${encodeURIComponent(date)}`, { headers: expectedProvider },
        ), "read the live test appointment for cleanup");
        const appointment = agenda.items.find((item) => item.id === id);
        if (appointment?.revision) {
          const cleanup = await coach.post(`${liveApiBase}/coach/appointments/${encodeURIComponent(appointment.id)}/cancel`, {
            data: { expected_revision: appointment.revision },
            headers: { "X-CSRF-Protection": "1", ...expectedProvider },
          });
          expect(cleanup.status()).toBe(204);
        }
      }
    }
  });

  test("creates both kinds of invite, emails the saved client, and revokes only the selected link", async ({ browser, page }) => {
    await page.setViewportSize({ width: 360, height: 800 });
    const copiedLinks: string[] = [];
    await page.exposeFunction("captureInviteLink", (url: string) => { copiedLinks.push(url); });
    await page.addInitScript(() => {
      const testWindow = window as Window & { captureInviteLink(url: string): Promise<void> };
      Object.defineProperty(navigator, "clipboard", {
        value: { writeText: (url: string) => testWindow.captureInviteLink(url) },
      });
    });
    await signIn(page);
    await page.getByRole("button", { name: "Clients", exact: true }).click();
    const panel = page.getByRole("region", { name: "Invite a client" });
    const history = panel.getByRole("list", { name: "Invite history" });
    const recipient = panel.getByLabel("Invite for");
    const create = panel.getByRole("button", { name: "Create link" });
    await expect(create).toBeEnabled();

    const createAndCopy = async (clientId: string | null, name: string) => {
      await recipient.selectOption(clientId ?? "");
      const pending = page.waitForResponse((response) =>
        response.request().method() === "POST" && response.url().endsWith("/api/coach/invites"),
      );
      await create.click();
      const response = await pending;
      expect(response.request().postDataJSON()).toEqual({ client_id: clientId });
      const invite = await jsonResponse<ClientInvite>(response, "create live invite");
      expect(invite).toMatchObject({ client_id: clientId, status: "active", share_url: expect.any(String) });

      const newest = history.getByRole("listitem").first();
      await expect(newest.getByRole("heading", { name, exact: true })).toBeVisible();
      await expect(newest).toContainText("Expires");
      await newest.getByRole("button", { name: "Copy link" }).click();
      await expect(newest.getByRole("status")).toHaveText("Invite link copied.");
      expect(copiedLinks.at(-1)).toBe(invite.share_url);
      const url = new URL(copiedLinks.at(-1)!);
      expect(url.searchParams.get("invite_token")).toBe(invite.id);
      return { id: invite.id, url: url.href };
    };

    const clients = await getJson<{ clients: Array<{ id: string; name: string }> }>(
      page.context().request, `${liveApiBase}/coach/clients`, "existing invite recipient",
    );
    const existing = clients.clients.find(({ id }) => id === "client_sofia");
    expect(existing).toBeDefined();
    const newLink = await createAndCopy(null, "New client");
    const linked = await createAndCopy(existing!.id, existing!.name);
    const clientPage = await browser.newPage({ viewport: { width: 393, height: 851 } });
    try {
      const inviteEmail = page.waitForResponse((response) =>
        response.request().method() === "POST" && response.url().endsWith(`/invites/${linked.id}/notifications`),
      );
      const linkedRow = history.getByRole("listitem").first();
      await linkedRow.getByRole("button", { name: "Email invite" }).click();
      const queued = await jsonResponse<{ email_delivery: CoachEmailDelivery }>(await inviteEmail, "queue saved client email");
      expect(queued.email_delivery).toMatchObject({ kind: "invite", status: "queued", client_id: existing!.id });
      expect(queued.email_delivery).not.toHaveProperty("recipient");
      await expect(linkedRow.getByRole("status")).toContainText("Queued to send.");

      await clientPage.goto(newLink.url);
      await expect(clientPage.getByLabel("Client name")).toHaveValue("");
      await clientPage.getByLabel("Client name").fill("Live invite client");
      await clientPage.getByLabel("Phone number").fill("+15125550120");
      await clientPage.getByRole("button", { name: "Provider location" }).click();
      await expect(clientPage.getByLabel("Service location")).not.toHaveValue("");
      await clientPage.getByRole("button", { name: "Continue to availability" }).click();
      const availableTimes = clientPage.getByRole("button", { name: "Show available times" });
      await expect(availableTimes).toBeVisible();

      const newRow = history.getByRole("listitem").nth(1);
      await expect(newRow.getByRole("heading", { name: "New client", exact: true })).toBeVisible();
      await newRow.getByRole("button", { name: "Revoke", exact: true }).click();
      const confirmation = newRow.getByRole("group", { name: "Confirm revocation" });
      await confirmation.getByRole("button", { name: "Cancel" }).click();
      await expect(newRow.getByRole("button", { name: "Copy link" })).toBeEnabled();
      await newRow.getByRole("button", { name: "Revoke", exact: true }).click();
      const pending = page.waitForResponse((response) =>
        response.request().method() === "POST" && response.url().endsWith(`/invites/${newLink.id}/revoke`),
      );
      await confirmation.getByRole("button", { name: "Revoke invite" }).click();
      const revoked = await jsonResponse<ClientInvite>(await pending, "revoke live invite");
      expect(revoked).toMatchObject({ id: newLink.id, status: "revoked", share_url: null });
      await expect(newRow.getByText("Revoked", { exact: true })).toBeVisible();
      await expect(newRow.getByRole("button", { name: "Copy link" })).toHaveCount(0);

      await availableTimes.click();
      await expect(clientPage.getByRole("heading", { name: "Invitation unavailable" })).toBeVisible();
      await clientPage.reload();
      await expect(clientPage.getByRole("heading", { name: "Invitation unavailable" })).toBeVisible();

      await clientPage.goto(linked.url);
      await expect(clientPage.getByLabel("Client name")).toHaveValue("");
      await expect(clientPage.getByLabel("Email")).toHaveValue("");
      await clientPage.getByLabel("Client name").fill(existing!.name);
      await clientPage.getByLabel("Phone number").fill("+15125550121");
      await clientPage.getByLabel("Appointment address").fill("820 Lakeview Dr, Austin, TX");
      await clientPage.getByRole("button", { name: "Continue to availability" }).click();
      await clientPage.getByLabel("Weekdays time availability").getByRole("button", { name: "10 AM-12 PM" }).click();
      await clientPage.getByRole("button", { name: "Show available times" }).click();
      await expect(clientPage.getByRole("button", { name: "Request this time" })).toBeEnabled();
      await expect(clientPage.getByText(/travel|buffer|safe to book/i)).toHaveCount(0);

      await panel.getByRole("button", { name: "Refresh invites" }).click();
      await expect(history.getByRole("listitem").first().getByText("Active", { exact: true })).toBeVisible();
      await expect(history.getByRole("listitem").nth(1).getByText("Revoked", { exact: true })).toBeVisible();
    } finally {
      await clientPage.close();
      await page.context().request.post(`${liveApiBase}/coach/invites/${linked.id}/revoke`, {
        headers: { "X-CSRF-Protection": "1" },
      });
    }
  });

  test("offers multiple times, receives the client's replacement, and confirms the exact occurrence", async ({
    browser,
    page,
    request,
  }) => {
    await signIn(page);
    const coachRequest = page.context().request;
    const clientPage = await browser.newPage({ viewport: { width: 393, height: 851 } });
    const emailPage = await browser.newPage({ viewport: { width: 393, height: 851 } });
    const staleCoachPage = await browser.newPage({ baseURL: "http://127.0.0.1:5174" });
    const clientName = `Live alternative ${Date.now().toString(36)}`;
    let requestToken: string;
    let selectedSlot: LiveSlot;
    try {
      requestToken = await requestAppointmentFromInvite(
        clientPage, coachRequest, clientName, "live-new-times@example.com",
      );
      await signIn(staleCoachPage);
      await staleCoachPage.getByRole("button", { name: "Requests", exact: true }).click();
      const staleConfirm = staleCoachPage.locator("article.request-card").filter({ hasText: clientName })
        .getByRole("button", { name: "Confirm", exact: true });
      await expect(staleConfirm).toBeEnabled();
      await page.getByRole("button", { name: "Requests", exact: true }).click();
      await page.getByRole("button", { name: "Refresh requests" }).click();
      const requestCard = page.locator("article.request-card").filter({ hasText: clientName });
      await requestCard.getByRole("button", { name: "Alternatives" }).click();
      const picker = page.getByRole("dialog", { name: "Offer alternative times" });
      await expect(picker).toContainText("Uses the client’s saved availability.");
      const times = picker.getByRole("checkbox");
      await times.nth(0).check();
      await times.nth(1).check();
      await expect(picker.getByRole("status")).toContainText("2 of 5 selected");
      const published = page.waitForResponse((response) =>
        response.request().method() === "POST" && response.url().endsWith(`/${requestToken}/alternatives`),
      );
      await picker.getByRole("button", { name: "Offer selected times" }).click();
      const publication = await published;
      expect(publication.ok(), await publication.text()).toBeTruthy();
      expect(publication.request().postDataJSON()).toEqual({ slot_ids: [expect.any(String), expect.any(String)] });
      await expect(picker).toBeHidden();

      const deliveries = await getJson<CoachEmailDelivery[]>(
        coachRequest, `${liveApiBase}/coach/email-deliveries`, "queued new times email",
      );
      const newTimesEmails = deliveries.filter((row) => row.kind === "alternatives" && row.request_token === requestToken);
      expect(newTimesEmails).toHaveLength(1);
      expect(newTimesEmails[0]).toMatchObject({ status: "queued", source_state: "active" });

      const statusRead = clientPage.waitForResponse((response) =>
        response.request().method() === "GET" && response.url().endsWith(`/lesson-requests/${requestToken}`),
      );
      await clientPage.getByRole("button", { name: "Check confirmation" }).click();
      const publicOptions = await jsonResponse<LiveLessonRequest>(await statusRead, "current client options");
      expect(publicOptions.alternative_slots).toHaveLength(2);
      selectedSlot = publicOptions.alternative_slots[1];

      const statusUrl = new URL("/", clientPage.url());
      statusUrl.hash = new URLSearchParams({ request_token: requestToken }).toString();
      await emailPage.goto(statusUrl.href);
      const alternatives = emailPage.getByRole("group", { name: "Alternative appointment times" }).getByRole("button");
      await expect(alternatives).toHaveCount(2);
      await expect(emailPage.getByText(/travel|buffer|safe to book/i)).toHaveCount(0);
      const selection = emailPage.waitForResponse((response) =>
        response.request().method() === "POST" && response.url().endsWith("/select-alternative"),
      );
      await alternatives.last().click();
      const selected = await selection;
      expect(selected.request().postDataJSON()).toMatchObject({ slot_id: selectedSlot.id });
      const replacement = await jsonResponse<LiveLessonRequest>(selected, "client replacement selection");
      expect(replacement.status).toBe("requested");
      expect(replacement.alternative_slots).toEqual([]);
      expect(replacement.slot).toMatchObject(selectedSlot);
      await expect(emailPage.getByRole("button", { name: "Check confirmation" })).toBeEnabled();

      const staleConfirmation = staleCoachPage.waitForResponse((response) =>
        response.request().method() === "POST" && response.url().endsWith(`/${requestToken}/confirm`),
      );
      await staleConfirm.click();
      const refused = await staleConfirmation;
      expect(refused.status()).toBe(409);
      expect(await refused.json()).toMatchObject({ error: { code: "LESSON_REQUEST_CHANGED" } });
      await expect(staleCoachPage.getByRole("alert")).toContainText("Refresh requests");
      await expect(staleConfirm).toBeDisabled();
      await expect(staleCoachPage.getByRole("dialog", { name: "Ready for your calendar" })).toHaveCount(0);
    } finally {
      await Promise.all([clientPage.close(), emailPage.close(), staleCoachPage.close()]);
    }

    await page.getByRole("button", { name: "Refresh requests" }).click();
    const requestCard = page.locator("article.request-card").filter({ hasText: clientName });
    await expect(requestCard).toHaveCount(1);
    await expect(requestCard).toContainText("Client selected a replacement time.");

    const confirmResponsePromise = page.waitForResponse((response) =>
      response.request().method() === "POST"
      && new URL(response.url()).pathname.endsWith(
        `/api/coach/lesson-requests/${encodeURIComponent(requestToken)}/confirm`,
      ),
    );
    await requestCard.getByRole("button", { name: "Confirm", exact: true }).click();
    const confirmResponse = await confirmResponsePromise;
    const confirmation = await jsonResponse<CoachLessonRequestConfirmResponse>(
      confirmResponse,
      "UI confirmation",
    );

    expect(confirmResponse.request().postDataJSON()).toEqual({
      slot_id: selectedSlot.id, expected_requested_slot_id: selectedSlot.id,
    });
    expect(confirmation.status).toBe("confirmed");
    expect(confirmation.appointment_id).toBeTruthy();
    expect(confirmation.appointment_ids).toEqual([confirmation.appointment_id]);
    expect(confirmation.calendar_links).not.toBeNull();

    const dialog = page.getByRole("dialog", { name: "Ready for your calendar" });
    await expect(dialog).toBeVisible();
    await expect(dialog.getByRole("link", { name: /Google Calendar/ })).toHaveAttribute(
      "href",
      googleCalendarGuardUrl(confirmation.appointment_id!, selectedSlot.start_iso, selectedSlot.end_iso),
    );
    await expect(dialog).toContainText("does not add the appointment automatically");

    const selectedStart = canonicalInstant(selectedSlot.start_iso);
    const selectedEnd = canonicalInstant(selectedSlot.end_iso);
    const occurrenceDate = selectedSlot.start_iso.slice(0, 10);
    const schedule = await getJson<{
      appointments: Array<{ id: string; start_time: string; end_time: string }>;
    }>(
      coachRequest,
      `${liveApiBase}/coach/schedule?date=${encodeURIComponent(occurrenceDate)}`,
      "coach schedule read-back",
    );
    const appointment = schedule.appointments.find(({ id }) => id === confirmation.appointment_id);
    expect(appointment, "confirmation appointment must be independently readable from coach schedule").toBeTruthy();
    expect(canonicalInstant(appointment!.start_time)).toBe(selectedStart);
    expect(canonicalInstant(appointment!.end_time)).toBe(selectedEnd);

    const coachCalendar = await getJson<CalendarLinks>(
      coachRequest,
      `${liveApiBase}/coach/appointments/${encodeURIComponent(confirmation.appointment_id!)}/calendar-links`,
      "coach calendar read-back",
    );
    expect(coachCalendar.google_events.map(eventInstants)).toEqual([
      { start: selectedStart, end: selectedEnd },
    ]);
    expect(confirmation.calendar_links!.google_events.map(eventInstants)).toEqual(
      coachCalendar.google_events.map(eventInstants),
    );

    const publicStatus = await getPublicLessonRequest(request, requestToken);
    expect(publicStatus.status).toBe("confirmed");
    expect(canonicalInstant(publicStatus.slot.start_iso)).toBe(selectedStart);
    expect(canonicalInstant(publicStatus.slot.end_iso)).toBe(selectedEnd);
    expect(publicStatus.confirmation).not.toBeNull();
    expect(publicStatus.confirmation!.calendar_links.google_events.map(eventInstants)).toEqual([
      { start: selectedStart, end: selectedEnd },
    ]);
  });

  test("shows a declined request and lets the client request the same opening again", async ({ browser, page }) => {
    await signIn(page);
    const coach = page.context().request;
    const client = await browser.newPage({ viewport: { width: 393, height: 851 } });
    try {
      const token = await requestAppointmentFromInvite(client, coach, `Live decline ${Date.now().toString(36)}`);
      const first = await getPublicLessonRequest(client.request, token);
      await expect(client.getByText(/Someone else may book this time/)).toBeVisible();
      const decline = await coach.post(`${liveApiBase}/coach/lesson-requests/${encodeURIComponent(token)}/decline`, {
        headers: { "X-CSRF-Protection": "1" },
      });
      expect(decline.ok(), await decline.text()).toBeTruthy();
      await client.getByRole("button", { name: "Check confirmation" }).click();
      await expect(client.getByRole("heading", { name: "Request declined", exact: true }).first()).toBeVisible();
      await expect(client.getByRole("button", { name: "Add to calendar" })).toHaveCount(0);
      await expect(client.getByRole("group", { name: "Alternative appointment times" })).toHaveCount(0);

      await client.getByRole("button", { name: "Request a different time" }).click();
      await client.getByRole("button", { name: "Show available times" }).click();
      const submission = client.waitForResponse((response) =>
        response.request().method() === "POST" && response.url().endsWith("/lesson-requests"),
      );
      await client.getByRole("button", { name: "Request this time" }).click();
      const second = await jsonResponse<LiveLessonRequest>(await submission, "replacement request");
      expect(second.status).toBe("requested");
      expect(second.slot.id).toBe(first.slot.id);
      expect(second.id).not.toBe(token);
      await expect(client.getByRole("button", { name: "Check confirmation" })).toBeEnabled();
      expect((await getPublicLessonRequest(client.request, token)).status).toBe("declined");
    } finally {
      await client.close();
    }
  });

  test("persists invite intake before booking and updates the same client from a linked invite", async ({ browser, page }) => {
    await signIn(page);
    const coach = page.context().request;
    const clientName = `Live intake ${Date.now().toString(36)}`;
    const address = "450 North Blvd, Austin, TX";
    const readClients = async () => {
      const { clients } = await getJson<{ clients: Array<{ id: string; name: string; revision: number }> }>(
        coach, `${liveApiBase}/coach/clients`, "provider client list",
      );
      return clients;
    };
    const originalClients = await readClients();
    const first = await createLiveClientInvite(coach, null);
    const client = await browser.newPage({ viewport: { width: 393, height: 851 } });
    const offerTimes = client.getByRole("button", { name: "Show available times" });
    const starts = client.getByRole("button", { name: "Request this time" });
    const savedDetails = client.getByRole("region", { name: "Saved details" });
    const showProviderRecord = async (id: string, locationLabel: string, expectedAddress: string) => {
      await page.reload();
      await page.getByRole("button", { name: "Find", exact: true }).click();
      const finder = page.locator(".finder-form");
      await finder.getByRole("combobox", { name: "Client", exact: true }).selectOption(id, { timeout: 5_000 });
      await expect(finder.getByRole("heading", { name: clientName, exact: true })).toBeVisible();
      await expect(finder.getByLabel(locationLabel, { exact: true })).toHaveValue(expectedAddress);
      await expect(finder.getByLabel("Availability windows")).toHaveValue(/tuesday 10:00-12:00/);
    };

    try {
      await client.goto(first.share_url!);
      await client.getByLabel("Client name").fill(clientName);
      await client.getByLabel("Phone number").fill("+15125550142");
      await client.getByLabel("Appointment address").fill(address);
      await client.getByLabel(/should know/).fill("Use the side entrance.");
      await client.getByRole("button", { name: "Continue to availability" }).click();
      await chooseLiveIntakePreferences(client, 60);
      expect(await readClients()).toEqual(originalClients);

      let completions = 0;
      let searches = 0;
      client.on("request", (request) => {
        if (request.url().endsWith("/availability/search")) searches++;
      });
      await client.route(`${publicApiBase}/client-invites/${first.id}/intake/complete`, async (route) => {
        completions++;
        if (completions === 1) {
          const saved = await route.fetch();
          expect(saved.status()).toBe(200);
          await route.abort();
        } else {
          await route.continue();
        }
      });

      await offerTimes.click();
      await expect(client.getByRole("alert")).toBeVisible();
      expect(searches).toBe(0);
      const profiles = (await readClients()).filter(({ name }) => name === clientName);
      expect(profiles).toHaveLength(1);
      const [created] = profiles;
      expect(created).toMatchObject({
        phone: "+15125550142", email: null, notes: "Use the side entrance.",
        location_mode: "client_location", client_location: { address },
        default_duration_mins: 60, revision: 1,
        availability: expect.arrayContaining([expect.objectContaining({
          days: ["tuesday"], start_time: "10:00", end_time: "12:00",
        })]),
      });

      await offerTimes.click();
      await expect(starts).toBeEnabled();
      expect(completions).toBe(2);
      expect((await readClients()).filter(({ name }) => name === clientName)).toEqual(profiles);
      await client.reload();
      await expect(offerTimes).toBeVisible();
      await expect(savedDetails.getByText(clientName, { exact: true })).toBeVisible();
      await expect(savedDetails.getByText(address, { exact: true })).toBeVisible();
      await expect(client.getByRole("button", { name: "60 min", exact: true })).toHaveAttribute("aria-pressed", "true");
      await showProviderRecord(created.id, "Client location", address);

      const linked = await createLiveClientInvite(coach, created.id);
      try {
        await client.goto(linked.share_url!);
        await expect(client.getByLabel("Client name")).toHaveValue("");
        await client.getByLabel("Client name").fill(clientName);
        await client.getByLabel("Email", { exact: true }).fill("client-intake@example.com");
        await client.getByRole("button", { name: "Provider location" }).click();
        const serviceAddress = await client.getByLabel("Service location").inputValue();
        await client.getByRole("button", { name: "Continue to availability" }).click();
        await chooseLiveIntakePreferences(client, 30);
        await offerTimes.click();
        await expect(starts).toBeEnabled();
        const current = (await readClients()).filter(({ name }) => name === clientName);
        expect(current).toHaveLength(1);
        expect(current[0]).toMatchObject({
          id: created.id, revision: created.revision + 1,
          phone: null, email: "client-intake@example.com",
          location_mode: "service_location", client_location: null,
          effective_location: { address: serviceAddress }, default_duration_mins: 30,
        });
        await client.reload();
        await expect(savedDetails.getByText(clientName, { exact: true })).toBeVisible();
        await expect(savedDetails.getByText(serviceAddress, { exact: true })).toBeVisible();
        await showProviderRecord(created.id, "Facility location", serviceAddress);
      } finally {
        await coach.post(`${liveApiBase}/coach/invites/${linked.id}/revoke`, { headers: { "X-CSRF-Protection": "1" }, timeout: 3_000 });
      }
    } finally {
      await client.close();
      await coach.post(`${liveApiBase}/coach/invites/${first.id}/revoke`, { headers: { "X-CSRF-Protection": "1" }, timeout: 3_000 });
    }
  });
});

async function createLiveClientInvite(coach: APIRequestContext, clientId: string | null): Promise<ClientInvite> {
  const response = await coach.post(`${liveApiBase}/coach/invites`, {
    headers: { "X-CSRF-Protection": "1" },
    data: { client_id: clientId },
  });
  const invite = await jsonResponse<ClientInvite>(response, "create live invite");
  expect(invite.share_url).toBeTruthy();
  return invite;
}

async function chooseLiveIntakePreferences(page: Page, duration: number): Promise<void> {
  await page.getByRole("button", { name: `${duration} min`, exact: true }).click();
  const weekdays = page.getByLabel("Weekdays days");
  for (const name of ["Mon", "Tue", "Wed", "Thu", "Fri"]) {
    const day = weekdays.getByRole("button", { name, exact: true });
    const selected = await day.getAttribute("aria-pressed") === "true";
    if (selected !== (name === "Tue")) await day.click();
  }
  await page.getByLabel("Weekdays time availability").getByRole("button", { name: "10 AM-12 PM" }).click();
}

async function requestAppointmentFromInvite(
  page: Page, coach: APIRequestContext, clientName: string, email?: string,
): Promise<string> {
  const inviteToken = process.env.VITE_INSTRUCTOR_E2E_INVITE_TOKEN;
  const url = inviteToken
    ? `http://127.0.0.1:3001/?invite_token=${encodeURIComponent(inviteToken)}`
    : (await createLiveClientInvite(coach, null)).share_url!;
  await page.goto(url);
  await expect(page.locator("html")).toHaveAttribute("data-data-mode", "http");
  await page.getByLabel("Client name").fill(clientName);
  await page.getByLabel("Phone number").fill("+15125550143");
  if (email) await page.getByLabel("Email", { exact: true }).fill(email);
  await page.getByRole("button", { name: "Provider location" }).click();
  await page.getByRole("button", { name: "Continue to availability" }).click();
  await page.getByLabel("Weekdays time availability").getByRole("button", { name: "10 AM-12 PM" }).click();
  await page.getByRole("button", { name: "Show available times" }).click();
  const creation = page.waitForResponse((response) =>
    response.request().method() === "POST" && response.url().endsWith("/lesson-requests"),
  );
  await page.getByRole("button", { name: "Request this time" }).click();
  const created = await jsonResponse<LiveLessonRequest>(await creation, "client request creation");
  expect(created.status).toBe("requested");
  return created.id;
}

async function getPublicLessonRequest(
  request: APIRequestContext,
  requestToken: string,
): Promise<LiveLessonRequest> {
  return getJson<LiveLessonRequest>(
    request,
    `${publicApiBase}/lesson-requests/${encodeURIComponent(requestToken)}`,
    "public lesson-request read-back",
  );
}

async function getJson<T>(
  request: APIRequestContext,
  url: string,
  label: string,
): Promise<T> {
  const response = await request.get(url);
  return jsonResponse<T>(response, label);
}

async function postCoachJson<T = unknown>(
  request: APIRequestContext,
  url: string,
  data: unknown,
  label: string,
): Promise<T> {
  const response = await request.post(url, {
    data,
    headers: { "X-CSRF-Protection": "1" },
  });
  return jsonResponse<T>(response, label);
}

async function jsonResponse<T>(response: APIResponse, label: string): Promise<T> {
  const body = await response.text();
  expect(response.ok(), `${label} failed (${response.status()}): ${body}`).toBeTruthy();
  return JSON.parse(body) as T;
}

function eventInstants(event: { start_iso: string; end_iso: string }): { start: string; end: string } {
  return {
    start: canonicalInstant(event.start_iso),
    end: canonicalInstant(event.end_iso),
  };
}

function canonicalInstant(value: string): string {
  const parsed = new Date(value);
  expect(Number.isNaN(parsed.getTime()), `invalid ISO timestamp: ${value}`).toBeFalsy();
  return parsed.toISOString();
}

function googleCalendarGuardUrl(appointmentId: string, start: string, end: string): string {
  const calendarTime = (value: string) => canonicalInstant(value).replace(/[-:]/g, "").replace(/\.\d{3}Z$/, "Z");
  const guard = new URL(`${liveApiBase}/coach/appointments/${encodeURIComponent(appointmentId)}/calendar/google`);
  guard.searchParams.set("dates", `${calendarTime(start)}/${calendarTime(end)}`);
  return guard.href;
}

function nextEnabledWorkingDate(
  workingHours: ProviderConfiguration["working_hours"],
): string {
  const enabledDays = new Set(
    workingHours.filter(({ enabled }) => enabled).map(({ weekday }) => weekday),
  );
  const weekdays = [
    "sunday",
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
  ] as const;
  const candidate = new Date();
  candidate.setUTCHours(12, 0, 0, 0);
  candidate.setUTCDate(candidate.getUTCDate() + 14);
  for (let offset = 0; offset < 14; offset += 1) {
    if (enabledDays.has(weekdays[candidate.getUTCDay()])) {
      return candidate.toISOString().slice(0, 10);
    }
    candidate.setUTCDate(candidate.getUTCDate() + 1);
  }
  throw new Error("Provider has no enabled working day for live policy verification.");
}

function policyAnchorWindow(
  provider: ProviderConfiguration,
  date: string,
): { start: string; end: string } {
  const weekdays = [
    "sunday",
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
  ] as const;
  const day = weekdays[new Date(`${date}T12:00:00Z`).getUTCDay()];
  const hours = provider.working_hours.find((row) => row.weekday === day);
  if (!hours?.enabled || !hours.start_time || !hours.end_time) {
    throw new Error(`No working hours are configured for ${date}.`);
  }
  const opening = timeLabelToMinute(hours.start_time);
  const closing = timeLabelToMinute(hours.end_time);
  const start = opening + 60;
  if (start + 90 > closing) {
    throw new Error(`Working hours on ${date} are too short for policy verification.`);
  }
  return { start: minuteLabel(start), end: minuteLabel(start + 30) };
}

function timeLabelToMinute(value: string): number {
  const [hours, minutes] = value.split(":").map(Number);
  return hours * 60 + minutes;
}

function firstOpenWindow(
  appointments: Array<{ start_time: string; end_time: string }>,
  date: string,
  durationMinutes: number,
): { start: string; end: string } {
  const occupied = appointments.map((appointment) => ({
    start: localMinuteOnDate(appointment.start_time, date, "start"),
    end: localMinuteOnDate(appointment.end_time, date, "end"),
  }));
  for (let start = 0; start + durationMinutes < 24 * 60; start += 15) {
    const end = start + durationMinutes;
    if (occupied.every((item) => end <= item.start || start >= item.end)) {
      return { start: minuteLabel(start), end: minuteLabel(end) };
    }
  }
  throw new Error(`No ${durationMinutes}-minute blocker window is open on ${date}.`);
}

function localMinuteOnDate(
  value: string,
  date: string,
  boundary: "start" | "end",
): number {
  const localDate = value.slice(0, 10);
  if (localDate < date) return 0;
  if (localDate > date) return 24 * 60;
  const [hours, minutes] = value.slice(11, 16).split(":").map(Number);
  const result = hours * 60 + minutes;
  return boundary === "end" && result === 0 && value.slice(0, 10) > date ? 24 * 60 : result;
}

function minuteLabel(minutes: number): string {
  return `${String(Math.floor(minutes / 60)).padStart(2, "0")}:${String(minutes % 60).padStart(2, "0")}`;
}

function shiftIsoDate(value: string, days: number): string {
  const date = new Date(`${value}T12:00:00Z`);
  if (Number.isNaN(date.getTime())) throw new Error(`Invalid ISO date: ${value}`);
  date.setUTCDate(date.getUTCDate() + days);
  return date.toISOString().slice(0, 10);
}

async function signIn(page: Page): Promise<{ cookie: SessionCookie }> {
  await page.goto("/");
  await expect(page.getByRole("heading", { name: /locked|sign in/i })).toBeVisible();
  const signInResponsePromise = page.waitForResponse((response) =>
    response.request().method() === "POST" && response.url().endsWith("/auth/coach/sign-in"),
  );
  await page.getByLabel("Email").fill(process.env.VITE_INSTRUCTOR_E2E_EMAIL ?? "coach@example.com");
  await page.getByLabel("Password").fill(process.env.VITE_INSTRUCTOR_E2E_PASSWORD ?? "swim-dev-pass");
  await page.getByRole("button", { name: "Sign in" }).click();
  const signInResponse = await signInResponsePromise;
  const signInBody = await signInResponse.text();
  expect(signInResponse.ok(), signInBody).toBeTruthy();
  const session = JSON.parse(signInBody) as Record<string, unknown>;
  expect(session).toMatchObject({ authenticated: true, coach: { instructor_id: "inst_001" } });
  expect(session).not.toHaveProperty("access_token");
  expect(session).not.toHaveProperty("token_type");

  const setCookie = (await signInResponse.allHeaders())["set-cookie"] ?? "";
  expect(setCookie).toContain("swim_session=");
  expect(setCookie).toMatch(/HttpOnly/i);
  expect(setCookie).toMatch(/SameSite=Strict/i);
  expect(setCookie).toMatch(/Path=\/api/i);
  expect(setCookie).toMatch(/Max-Age=/i);
  expect(setCookie).toMatch(/Expires=/i);

  const cookies = await page.context().cookies(`${new URL(liveApiBase).origin}/api`);
  const cookie = cookies.find(({ name }) => name === "swim_session") as SessionCookie | undefined;
  expect(cookie).toBeDefined();
  expect(cookie!.httpOnly).toBeTruthy();
  expect(cookie!.sameSite).toBe("Strict");
  expect(cookie!.path).toBe("/api");
  expect(cookie!.secure).toBe(new URL(liveApiBase).protocol === "https:");
  expect(cookie!.domain.startsWith(".")).toBeFalsy();
  expect(cookie!.expires).toBeGreaterThan(Date.now() / 1000);

  const browserSecrets = await page.evaluate(() => ({
    cookie: document.cookie,
    legacySession: window.localStorage.getItem("swim-command:coach-session:v1"),
    localValues: Object.values(window.localStorage),
    sessionValues: Object.values(window.sessionStorage),
  }));
  expect(browserSecrets.cookie).not.toContain("swim_session");
  expect(browserSecrets.legacySession).toBeNull();
  expect([...browserSecrets.localValues, ...browserSecrets.sessionValues]).not.toContain(cookie!.value);

  return { cookie: cookie! };
}

function readLiveApiBase(): string {
  const value = process.env.VITE_INSTRUCTOR_API_URL?.trim();
  if (!value) {
    throw new Error("Instructor live Playwright requires VITE_INSTRUCTOR_API_URL.");
  }
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    throw new Error("Instructor live Playwright requires an absolute HTTP(S) VITE_INSTRUCTOR_API_URL.");
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    throw new Error("Instructor live Playwright requires an absolute HTTP(S) VITE_INSTRUCTOR_API_URL.");
  }
  return value.replace(/\/+$/, "");
}
