import { expect, test, type Page, type Request, type Route } from "@playwright/test";
import { providerConfiguration, snapshot } from "../src/api/mockData";
import type {
  AppointmentRescheduleOptions, AppointmentRescheduleSlot, BlockerScheduleItem, CalendarLinks, CoachAgenda,
  LessonScheduleItem, ProviderBlocker, ScheduleItem,
} from "../src/api/types";
import { agendaResponse } from "./agenda-fixture";
import { finderClientList, finderSearchResult } from "./finder-fixture";

const day = "2026-08-27";
const providerId = "coach/É +1";
const timeZone = "America/Chicago";
const cookie = "swim_session=agenda-session";
const address = "100 Main St, Austin, TX";
const lessonLocation = { address, lat: 30, lng: -97, is_instructor_facility: true };
const finderClient = finderClientList.clients[0];
const finderAppointment = {
  ...appointment("cancel-lesson", finderClient.name, "18:00", "18:45"),
  client_id: finderClient.id,
  location: { ...finderClient.effective_location, is_instructor_facility: false },
  revision: 1,
};
const rescheduleDate = "2026-08-28";
const rescheduleSlot: AppointmentRescheduleSlot = {
  id: "server/move-option",
  start_iso: "2026-08-29T00:30:00Z",
  end_iso: "2026-08-29T01:15:00Z",
  display: "Fri at 7:30 PM",
  travel_time_mins: 12, buffer_mins: 11, distance_miles: 3.1,
  evidence: {
    free_at: "2026-08-29T00:02:00Z", from_shift_start: false, ready_at: "2026-08-29T00:25:00Z",
    search_start_at: null, rounded_start_at: "2026-08-29T00:30:00Z", gap_end_at: "2026-08-29T02:15:00Z",
    outbound: null,
  },
};

test.use({ timezoneId: "Asia/Tokyo" });

test("renders a populated day using the session owner and explicit zero travel", async ({ page }) => {
  const lesson = appointment("primary", "Morning lesson", "14:00", "14:45");
  const api = await mockApi(page, (date) => ({ json: agenda(date, {
    items: [lesson],
    next_up: { appointment_id: lesson.id, leave_by: lesson.start_time, travel_time_mins: 0, buffer_mins: 0 },
  }) }));
  await page.clock.setFixedTime(new Date(`${day}T13:00:00Z`));
  await page.goto(`/?date=${day}`);

  await expect(page.locator("[data-agenda-row]")).toHaveCount(1);
  await expect(page.locator("[data-agenda-row]")).toContainText("9:00 AM-9:45 AM");
  const next = page.getByRole("region", { name: "Next appointment" });
  await expect(next.getByRole("heading")).toHaveText("No travel needed");
  await expect(next).toContainText("0 min travel");
  await expect(next).toContainText("0 min recovery");
  expect(await api.agendaRequests[0].headerValue("x-expected-instructor-id")).toBe(encodeURIComponent(providerId));
  expect(await api.agendaRequests[0].headerValue("cookie")).toContain(cookie);
  expect(new URL(api.agendaRequests[0].url()).searchParams.get("date")).toBe(day);
});

test("shows an empty day with a working add-event action on mobile", async ({ page }) => {
  let added = false;
  const blocker: BlockerScheduleItem = {
    ...interval("blocker-1", "Lunch break", "17:00", "17:30"),
    kind: "break", revision: 1, location: null,
  };
  const api = await mockApi(page, (date) => ({ json: agenda(date, { items: added ? [blocker] : [] }) }), {
    mutateBlocker: async (route) => {
      expect(route.request().method()).toBe("POST");
      expect(route.request().postDataJSON()).toMatchObject({ title: blocker.title, date: day });
      added = true;
      await route.fulfill({ status: 201, json: savedBlocker(blocker, day, "12:00", "12:30") });
    },
  });
  await page.setViewportSize({ width: 320, height: 680 });
  await page.goto(`/?date=${day}`);

  await expect(page.getByRole("heading", { name: "Nothing on the route yet" })).toBeVisible();
  await expect(page.locator("[data-agenda-row]")).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(320);
  await page.getByRole("button", { name: "Add event from empty schedule" }).click();
  const editor = page.getByRole("dialog", { name: "Add schedule event" });
  await expect(editor.getByLabel("Date")).toHaveValue(day);
  await editor.getByLabel("Title").fill(blocker.title);
  await editor.getByRole("button", { name: "Add to schedule" }).click();
  await expect(page.getByRole("button", { name: "Edit Lunch break" })).toBeVisible();
  expect(api.blockerRequests.map((request) => request.method())).toEqual(["POST"]);
});

test("shows ordered multi-location rows and exact bookable starts with the API departure", async ({ page }) => {
  const first = appointment("first", "East pool lesson", "13:30", "14:05");
  const next = appointment("next", "West pool lesson", "15:10", "16:00", "500 West Ave, Austin, TX");
  const items: ScheduleItem[] = [
    first,
    {
      ...interval("starts", "Open gap", "14:05", "14:35"),
      kind: "open_gap", location: null, start_times: [`${day}T14:05:00Z`, `${day}T14:20:00Z`],
      note: "45 min appointments at the service location",
    },
    { ...interval("travel", "Drive to West pool", "14:35", "14:55"), kind: "travel", location: null, travel_time_mins: 20 },
    { ...interval("buffer", "Recovery", "14:55", "15:10"), kind: "buffer", location: null, buffer_mins: 15 },
    next,
  ];
  await mockApi(page, (date) => ({ json: agenda(date, {
    items,
    next_up: { appointment_id: next.id, leave_by: `${day}T14:30:00Z`, travel_time_mins: 25, buffer_mins: 15 },
  }) }));
  await page.clock.setFixedTime(new Date(`${day}T14:25:00Z`));
  await page.goto(`/?date=${day}`);

  await expect(page.locator(".route-content-copy strong")).toHaveText([
    "East pool lesson", "Bookable starts", "Drive to West pool", "Recovery", "West pool lesson",
  ]);
  await expect(page.locator(".agenda-start-times")).toHaveText("9:05 AM · 9:20 AM");
  await expect(page.locator('[data-agenda-row="starts"]')).toContainText("45 min appointments at the service location");
  await expect(page.locator('[data-agenda-row="starts"]')).not.toContainText("9:35 AM");
  const card = page.getByRole("region", { name: "Next appointment" });
  await expect(card.getByRole("heading")).toHaveText("Leave by 9:30 AM");
  await expect(card).toContainText("West pool lesson");
  await expect(card).toContainText("25 min travel");
  await expect(card).toContainText("15 min recovery");
  await expect(card.getByRole("link", { name: "Navigate" })).toHaveAttribute("href", /500%20West%20Ave/);

  await page.clock.setFixedTime(new Date(`${day}T14:45:00Z`));
  await page.getByRole("button", { name: "Schedule", exact: true }).click();
  await expect(card.getByRole("heading")).toHaveText("Leave-by time passed (9:30 AM)");
  await page.clock.setFixedTime(new Date(`${day}T15:20:00Z`));
  await page.getByRole("button", { name: "Schedule", exact: true }).click();
  await expect(page.getByRole("region", { name: "Current lesson" })).toContainText("In progress");
});

test("edits an agenda-only blocker in provider time and refreshes after save", async ({ page }) => {
  await simulateUnavailableTimezone(page, "America/Denver");
  let blocker = {
    id: "blocker-1",
    kind: "personal" as const,
    title: "School meeting",
    start_time: "2026-08-28T02:15:00Z",
    end_time: "2026-08-28T02:45:00Z",
    revision: 2,
    location: lessonLocation,
  };
  const api = await mockApi(page, (date) => ({ json: agenda(date, { items: [blocker] }) }), {
    blockers: () => [savedBlocker(blocker, day, "20:15", "20:45", "America/Denver")],
    failSnapshot: () => blocker.revision === 3,
    mutateBlocker: async (route) => {
      expect(route.request().method()).toBe("PUT");
      expect(route.request().postDataJSON()).toMatchObject({
        title: "School pickup", date: day, start_time: "20:15", end_time: "20:45",
        expected_revision: 2, expected_timezone: "America/Denver",
      });
      blocker = { ...blocker, title: "School pickup", revision: 3 };
      await route.fulfill({ json: savedBlocker(blocker, day, "20:15", "20:45", "America/Denver") });
    },
  });
  await page.goto(`/?date=${day}`);

  await page.getByRole("button", { name: "Edit School meeting" }).click();
  const editor = page.getByRole("dialog", { name: "Edit School meeting" });
  await expect(editor.getByLabel("Date")).toHaveValue(day);
  await expect(editor.getByLabel("Starts")).toHaveValue("20:15");
  await expect(editor.getByLabel("Ends")).toHaveValue("20:45");
  await editor.getByLabel("Title").fill("School pickup");
  await page.getByRole("button", { name: "Save changes" }).click();

  await expect(page.getByRole("button", { name: "Edit School pickup" })).toBeFocused();
  await expect(page.getByRole("button", { name: "Edit School meeting" })).toHaveCount(0);
  expect(api.agendaRequests).toHaveLength(2);
  expect(api.blockerRequests.map((request) => request.method())).toEqual(["GET", "PUT"]);
  expect(new URL(api.blockerRequests[0].url()).searchParams.get("date")).toBe(day);
});

test("prevents a title-only edit of a blocker clipped at local midnight", async ({ page }) => {
  const blocker: BlockerScheduleItem = {
    ...interval("blocker-1", "Overnight pool maintenance", "04:30", "05:30"),
    kind: "unavailable", location: null, revision: 2,
  };
  const clipped = { ...blocker, start_time: `${day}T05:00:00Z` };
  const api = await mockApi(page, (date) => ({ json: agenda(date, { items: [clipped] }) }), {
    blockers: () => [savedBlocker(blocker, "2026-08-26", "23:30", "00:30")],
  });
  await page.goto(`/?date=${day}`);

  await expect(page.locator('[data-agenda-row="blocker-1"]')).toContainText("12:00 AM-12:30 AM");
  await page.getByRole("button", { name: "Edit Overnight pool maintenance" }).click();
  const editor = page.getByRole("dialog", { name: "Edit Overnight pool maintenance" });
  await expect(editor).toContainText("This event spans two dates");
  await expect(editor.getByLabel("Date")).toHaveValue("2026-08-26");
  await expect(editor.getByLabel("Starts")).toHaveValue("23:30");
  await expect(editor.getByLabel("Ends")).toHaveValue("00:30");
  await expect(editor.getByLabel("Title")).toBeDisabled();
  await expect(editor.getByRole("button", { name: "Save changes" })).toBeDisabled();
  await expect(editor.getByRole("button", { name: "Remove event" })).toBeEnabled();
  expect(api.blockerRequests.map((request) => request.method())).toEqual(["GET"]);
  await editor.getByRole("button", { name: "Close schedule event editor" }).click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
});

test("does not open an obsolete blocker read after navigating away and back", async ({ page }) => {
  const blocker: BlockerScheduleItem = {
    ...interval("blocker-1", "Pool maintenance", "17:00", "17:30"),
    kind: "unavailable", location: null, revision: 2,
  };
  let respond!: () => void;
  const pending = new Promise<void>((resolve) => { respond = resolve; });
  const api = await mockApi(page, (date) => ({ json: agenda(date, {
    items: date === day ? [blocker] : [],
  }) }), {
    blockers: async () => {
      await pending;
      return [savedBlocker(blocker, day, "12:00", "12:30")];
    },
  });
  await page.goto(`/?date=${day}`);
  const edit = page.getByRole("button", { name: "Edit Pool maintenance" });
  await edit.click();
  await expect.poll(() => api.blockerRequests.length).toBe(1);
  await page.getByRole("button", { name: "Next", exact: true }).click();
  await page.getByRole("button", { name: "Previous", exact: true }).click();
  await expect(edit).toBeVisible();

  const response = page.waitForResponse((value) => new URL(value.url()).pathname === "/api/coach/blockers");
  respond();
  await (await response).finished();
  await page.evaluate(() => new Promise(requestAnimationFrame));
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await edit.click();
  await expect(page.getByRole("dialog", { name: "Edit Pool maintenance" })).toBeVisible();
});

test("keeps a deleted blocker out of the fallback when both refreshes fail", async ({ page }) => {
  let removed = false;
  const blocker: BlockerScheduleItem = {
    ...interval("blocker-1", "Pool maintenance", "17:00", "17:30"),
    kind: "unavailable", location: null, revision: 2,
  };
  const known = appointment("known", "Lesson on the same day", "18:00", "18:45");
  const schedule = [blocker, known];
  const api = await mockApi(page, (date) => removed
    ? { status: 503, json: error("Agenda unavailable") }
    : { json: agenda(date, { items: schedule }) }, {
    snapshotItems: () => schedule,
    blockers: () => [savedBlocker(blocker, day, "12:00", "12:30")],
    failSnapshot: () => removed,
    mutateBlocker: async (route) => {
      expect(route.request().method()).toBe("DELETE");
      expect(new URL(route.request().url()).searchParams.get("expected_revision")).toBe("2");
      removed = true;
      await route.fulfill({ status: 204 });
    },
  });
  await page.goto(`/?date=${day}`);
  const row = page.locator('[data-agenda-row="blocker-1"]');
  await expect(row).toBeVisible();
  await row.getByRole("button", { name: "Edit Pool maintenance" }).click();
  await page.getByRole("dialog", { name: "Edit Pool maintenance" })
    .getByRole("button", { name: "Remove event" }).click();

  const refreshes = ["/api/coach/agenda", "/api/coach/command-center/snapshot"].map((path) => (
    page.waitForResponse((response) => new URL(response.url()).pathname === path && response.status() === 503)
  ));
  await page.getByRole("dialog", { name: "Remove Pool maintenance?" })
    .getByRole("button", { name: "Remove event" }).click();
  await Promise.all(refreshes);

  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.getByRole("alert")).toContainText("Showing known appointments");
  await expect(row).toHaveCount(0);
  await expect(page.locator('[data-agenda-row="known"]')).toContainText(known.title);
  expect(api.blockerRequests.map((request) => request.method())).toEqual(["GET", "DELETE"]);
});

test("keeps appointment cancellation safe through a stale revision and failed refresh", async ({ page }) => {
  const lesson = appointment("cancel-lesson", "Lesson to cancel", "14:00", "14:45");
  const legacy = appointment("legacy", "Lesson without a revision", "17:00", "17:45");
  let revision = 2;
  let cancelled = false;
  let readsUnavailable = false;
  let finishCancellation!: () => void;
  const pending = new Promise<void>((resolve) => { finishCancellation = resolve; });
  const items = () => [{ ...lesson, revision }, legacy];
  const api = await mockApi(page, (date) => cancelled || readsUnavailable
    ? { status: 503, json: error("Agenda unavailable") }
    : { json: agenda(date, { items: items() }) }, {
    snapshotItems: items,
    failSnapshot: () => cancelled || readsUnavailable,
    finderSlotAvailable: () => true,
    mutateAppointment: async (route) => {
      expect(route.request().method()).toBe("POST");
      expect(route.request().postDataJSON()).toEqual({ expected_revision: revision });
      if (revision < 4) {
        return route.fulfill({ status: 409, json: error("Appointment changed", "APPOINTMENT_STALE") });
      }
      await pending;
      cancelled = true;
      return route.fulfill({ status: 204 });
    },
  });
  await page.setViewportSize({ width: 320, height: 680 });
  await page.clock.setFixedTime(new Date(`${day}T13:00:00Z`));
  await page.goto(`/?date=${day}`);
  await page.getByRole("button", { name: "Find", exact: true }).click();
  await expect(page.getByRole("button", { name: "Book lesson" })).toBeVisible();
  await page.getByRole("button", { name: "Schedule", exact: true }).click();

  const pencil = page.getByRole("button", { name: "Edit Lesson to cancel" });
  const lessonRow = page.locator('[data-agenda-row="cancel-lesson"]');
  const legacyRow = page.locator('[data-agenda-row="legacy"]');
  await expect(legacyRow).toBeVisible();
  await expect(legacyRow.getByRole("button")).toHaveCount(0);
  const hitTarget = await pencil.boundingBox();
  expect(hitTarget?.width).toBeGreaterThanOrEqual(44);
  expect(hitTarget?.height).toBeGreaterThanOrEqual(44);

  const dialog = page.getByRole("dialog", { name: "Cancel appointment?" });
  const confirm = dialog.getByRole("button", { name: "Cancel appointment" });
  const keep = dialog.getByRole("button", { name: "Keep appointment" });
  const openConfirmation = () => openAppointmentCancellation(page, lesson.title);
  const surface = page.locator("[data-command-surface]");
  await openConfirmation();
  await expect(surface).toHaveAttribute("inert", "");
  await expect(dialog).toContainText("Thu, Aug 27, 9:00 AM CDT – 9:45 AM CDT");
  await expect(keep).toBeFocused();
  await page.keyboard.press("Shift+Tab");
  await expect(confirm).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(keep).toBeFocused();
  await keep.click();
  await expect(pencil).toBeFocused();
  await expect(surface).not.toHaveAttribute("inert");
  expect(api.appointmentRequests).toHaveLength(0);

  await openConfirmation();
  await confirm.click();
  await expect(dialog.getByRole("alert")).toContainText("This appointment changed");
  await expect(confirm).toHaveCount(0);
  await keep.click();
  await expect(lessonRow).toBeVisible();
  await expect(pencil).toHaveCount(0);

  const schedule = page.getByRole("button", { name: "Schedule", exact: true });
  revision = 3;
  await schedule.click();
  await openConfirmation();
  await confirm.click();
  await expect(dialog.getByRole("alert")).toContainText("This appointment changed");

  readsUnavailable = true;
  const failedReads = ["/api/coach/agenda", "/api/coach/command-center/snapshot"].map((path) => (
    page.waitForResponse((response) => new URL(response.url()).pathname === path && response.status() === 503)
  ));
  await dialog.getByRole("button", { name: "Refresh schedule" }).click();
  await Promise.all(failedReads);
  const retry = page.getByRole("button", { name: "Retry agenda" });
  await expect(retry).toBeVisible();
  await expect(lessonRow).toBeVisible();
  await expect(pencil).toHaveCount(0);

  readsUnavailable = false;
  await retry.click();
  await expect(retry).toHaveCount(0);
  await expect(lessonRow).toBeVisible();
  await expect(pencil).toHaveCount(0);

  revision = 4;
  await schedule.click();
  await openConfirmation();
  await confirm.click();
  await expect(dialog.getByRole("status")).toContainText("Cancelling appointment");
  await expect(dialog.getByRole("button", { name: "Cancelling…" })).toBeDisabled();
  await expect(keep).toBeDisabled();
  await page.keyboard.press("Escape");
  await expect(dialog).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(320);
  finishCancellation();

  await expect(dialog).toHaveCount(0);
  await expect(page.getByText("The appointment was cancelled. Reload the page to get the latest schedule details.")).toBeVisible();
  await expect(pencil).toHaveCount(0);
  await expect(legacyRow).toBeVisible();
  await expect(page.locator('[data-schedule-date][aria-current="date"]')).toBeFocused();
  expect(api.appointmentRequests).toHaveLength(3);
  await page.getByRole("button", { name: "Find", exact: true }).click();
  await expect(page.getByRole("button", { name: "Retry safe starts" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Book lesson" })).toHaveCount(0);
});

test("reschedules an exact filtered time on mobile and safely retries a lost response", async ({ page }) => {
  const replacement = {
    appointment_id: "replacement-lesson", start_iso: rescheduleSlot.start_iso, end_iso: rescheduleSlot.end_iso,
  };
  let moved = false;
  let releaseFirstSave!: () => void;
  const firstSaveHeld = new Promise<void>((resolve) => { releaseFirstSave = resolve; });
  const items = (date: string) => date === day ? [finderAppointment] : moved && date === rescheduleDate
    ? [{ ...finderAppointment, id: replacement.appointment_id, start_time: replacement.start_iso, end_time: replacement.end_iso }]
    : [];
  const api = await mockApi(page, (date) => ({ json: agenda(date, { items: items(date) }) }), {
    snapshotItems: items,
    finderSlotAvailable: () => moved,
    mutateAppointment: async (route) => {
      const request = route.request();
      expect(request.method()).toBe("POST");
      if (request.url().endsWith("/search")) return route.fulfill({ json: rescheduleOptions(request) });
      expect(request.postDataJSON()).toEqual({ expected_revision: 1, slot_id: rescheduleSlot.id });
      if (!moved) {
        moved = true;
        await firstSaveHeld;
        return route.abort("failed");
      }
      return route.fulfill({ json: replacement });
    },
  });
  await page.setViewportSize({ width: 320, height: 568 });
  await page.clock.setFixedTime(new Date(`${day}T13:00:00Z`));
  await page.goto(`/?date=${day}`);
  await expect.poll(() => api.finderRequests.length).toBe(1);
  const dialog = await openAppointmentReschedule(page);
  const surface = page.locator("[data-command-surface]");
  await expect(surface).toHaveAttribute("inert", "");
  await expect(dialog).toContainText(finderAppointment.title);
  await expect(dialog).toContainText(finderAppointment.location.address);
  await expect(dialog).toContainText("45 min");
  const date = dialog.getByLabel("Filter by date");
  await expect(date).toHaveAttribute("min", day);
  await expect(date).toHaveAttribute("max", "2026-09-09");
  await date.fill(rescheduleDate);
  const option = dialog.getByRole("button", { name: "Fri, Aug 28, 7:30 PM CDT – 8:15 PM CDT" });
  await expect(option).toBeVisible();
  await expect(option).toContainText("Travel 12 min | Buffer 11 min | 3.1 mi");
  await expect(option).toContainText("Travel and buffer clear by 7:25 PM CDT.");
  await expect(date).toHaveAttribute("max", "2026-09-09");
  expect((await option.boundingBox())?.height).toBeGreaterThanOrEqual(44);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(320);

  await option.click();
  const confirm = page.getByRole("dialog", { name: "Confirm new time" });
  await expect(confirm).toContainText("Fri, Aug 28, 7:30 PM CDT – 8:15 PM CDT");
  await confirm.getByRole("button", { name: "Back to times" }).click();
  await expect(option).toBeFocused();
  expect(api.appointmentRequests.map((request) => request.postDataJSON())).toEqual([
    { expected_revision: 1 }, { expected_revision: 1, requested_date: rescheduleDate },
  ]);

  await option.click();
  await confirm.getByRole("button", { name: "Confirm reschedule" }).click();
  await expect(confirm.getByRole("button", { name: "Rescheduling…" })).toBeDisabled();
  await page.keyboard.press("Escape");
  await expect(confirm).toBeVisible();
  releaseFirstSave();
  await expect(confirm.getByRole("alert")).toContainText("Retry this exact time");
  await expect(confirm.getByRole("button", { name: "Back to times" })).toHaveCount(0);
  await confirm.getByRole("button", { name: "Retry reschedule" }).click();

  await expect(confirm).toHaveCount(0);
  await expect(surface).not.toHaveAttribute("inert");
  await expect(page.getByText("Appointment rescheduled.", { exact: true })).toBeVisible();
  await expect(page.locator('[data-agenda-row="replacement-lesson"]')).toContainText("7:30 PM-8:15 PM");
  await expect(page.locator('[data-schedule-date][aria-current="date"]')).toHaveAttribute("data-schedule-date", rescheduleDate);
  await expect(page.locator('[data-schedule-date][aria-current="date"]')).toBeFocused();
  await expect.poll(() => api.snapshotDates).toEqual([day, rescheduleDate]);
  expect(api.agendaRequests.map((request) => new URL(request.url()).searchParams.get("date"))).toEqual([day, rescheduleDate]);
  expect(api.appointmentRequests[3].postDataJSON()).toEqual(api.appointmentRequests[2].postDataJSON());

  await page.getByRole("button", { name: "Find", exact: true }).click();
  await expect(page.getByRole("button", { name: "Book lesson" })).toBeVisible();
  expect(api.finderRequests).toHaveLength(2);
  await page.getByRole("button", { name: "Schedule", exact: true }).click();
  await page.locator(`[data-schedule-date="${day}"]`).click();
  await expect(page.getByRole("button", { name: "Retry agenda" })).toBeVisible();
  await expect(page.locator(`[data-agenda-row="${finderAppointment.id}"]`)).toHaveCount(0);
});

test("refreshes changed reschedule options and requires Schedule refresh for a stale appointment", async ({ page }) => {
  let revision = 1;
  let searches = 0;
  const failures = ["RESCHEDULE_OPTION_UNAVAILABLE", "SCHEDULING_CONFLICT", "APPOINTMENT_STALE"];
  const items = () => [{ ...finderAppointment, revision }];
  const api = await mockApi(page, (date) => ({ json: agenda(date, { items: items() }) }), {
    snapshotItems: items,
    mutateAppointment: async (route) => {
      const request = route.request();
      if (request.url().endsWith("/search")) {
        expect(request.postDataJSON().expected_revision).toBe(revision);
        return route.fulfill({ json: rescheduleOptions(request, [{ ...rescheduleSlot, id: `option-${++searches}` }]) });
      }
      expect(request.postDataJSON()).toEqual({ expected_revision: 1, slot_id: `option-${searches}` });
      return route.fulfill({ status: 409, json: error("Appointment update failed", failures.shift()) });
    },
  });
  await page.goto(`/?date=${day}`);
  const dialog = await openAppointmentReschedule(page);
  await dialog.getByLabel("Filter by date").fill(rescheduleDate);
  const option = dialog.getByRole("group", { name: "Recommended times" }).getByRole("button");
  const confirm = page.getByRole("dialog", { name: "Confirm new time" });

  for (const refreshedId of ["option-3", "option-4"]) {
    await option.click();
    await confirm.getByRole("button", { name: "Confirm reschedule" }).click();
    await expect(dialog.getByRole("alert")).toContainText("That time is no longer available");
    await expect(option).toHaveCount(0);
    await expect(dialog.getByRole("button", { name: "Refresh schedule" })).toHaveCount(0);
    await dialog.getByRole("button", { name: "Refresh times" }).click();
    await expect(option).toHaveAttribute("data-appointment-reschedule-slot", refreshedId);
    expect(api.appointmentRequests.at(-1)?.postDataJSON()).toEqual({ expected_revision: 1, requested_date: rescheduleDate });
  }

  await option.click();
  await confirm.getByRole("button", { name: "Confirm reschedule" }).click();
  await expect(dialog.getByRole("alert")).toContainText("This appointment changed");
  await expect(dialog.getByRole("button", { name: "Refresh times" })).toHaveCount(0);
  await expect(option).toHaveCount(0);
  revision = 2;
  await dialog.getByRole("button", { name: "Refresh schedule" }).click();
  await openAppointmentReschedule(page);
  await expect(option).toBeVisible();
  expect(api.appointmentRequests.at(-1)?.postDataJSON()).toEqual({ expected_revision: 2 });
});

test("ignores superseded date searches and preserves cancellation for unsupported reschedules", async ({ page }) => {
  let releaseOldSearch!: () => void;
  const oldSearchHeld = new Promise<void>((resolve) => { releaseOldSearch = resolve; });
  let unsupported = false;
  const items = () => [finderAppointment];
  await mockApi(page, (date) => ({ json: agenda(date, { items: items() }) }), {
    snapshotItems: items,
    mutateAppointment: async (route) => {
      const request = route.request();
      if (unsupported) {
        return route.fulfill({ status: 409, json: error("Series unsupported", "APPOINTMENT_NOT_RESCHEDULABLE") });
      }
      if (request.postDataJSON().requested_date === day) {
        await oldSearchHeld;
        return route.fulfill({ status: 409, json: error("Old revision", "APPOINTMENT_STALE") });
      }
      return route.fulfill({ json: rescheduleOptions(request) });
    },
  });
  await page.goto(`/?date=${day}`);
  const picker = await openAppointmentReschedule(page);
  const filter = picker.getByLabel("Filter by date");
  const oldRequest = page.waitForRequest((request) => request.url().endsWith("/reschedule/search")
    && request.postDataJSON()?.requested_date === day);
  await filter.fill(day);
  const superseded = await oldRequest;
  await filter.fill(rescheduleDate);
  const option = picker.getByRole("group", { name: "Recommended times" }).getByRole("button");
  await expect(option).toBeVisible();
  const delayed = page.waitForResponse((response) => response.request() === superseded);
  releaseOldSearch();
  await (await delayed).finished();
  await page.evaluate(() => new Promise(requestAnimationFrame));
  await expect(option).toBeVisible();
  await expect(picker.getByRole("alert")).toHaveCount(0);
  await picker.getByRole("button", { name: "All dates" }).click();
  await expect(filter).toHaveValue("");
  await expect(option).toBeVisible();

  await page.keyboard.press("Escape");
  await expect(page.getByRole("button", { name: `Edit ${finderAppointment.title}` })).toBeFocused();
  unsupported = true;
  await openAppointmentReschedule(page);
  await expect(picker.getByRole("alert")).toContainText("Only scheduled one-time appointments can be rescheduled");
  await picker.getByRole("button", { name: "Close" }).click();
  await expect(await openAppointmentCancellation(page, finderAppointment.title)).toBeVisible();
});

test("ignores a reschedule response after the instructor session expires", async ({ page }) => {
  let expireSession!: () => void;
  let releaseMove!: () => void;
  const finderSearchHeld = new Promise<void>((resolve) => { expireSession = resolve; });
  const moveHeld = new Promise<void>((resolve) => { releaseMove = resolve; });
  const items = () => [finderAppointment];
  const api = await mockApi(page, (date) => ({ json: agenda(date, { items: items() }) }), {
    snapshotItems: items,
    mutateAppointment: async (route) => {
      if (route.request().url().endsWith("/search")) return route.fulfill({ json: rescheduleOptions(route.request()) });
      await moveHeld;
      return route.fulfill({ json: {
        appointment_id: "replacement-lesson", start_iso: rescheduleSlot.start_iso, end_iso: rescheduleSlot.end_iso,
      } });
    },
  });
  await page.route("**/api/coach/availability/search", async (route) => {
    await finderSearchHeld;
    return route.fulfill({ status: 401, json: error("Session expired", "INVALID_AUTH_TOKEN") });
  });
  await page.goto(`/?date=${day}`);
  const picker = await openAppointmentReschedule(page);
  await picker.getByRole("group", { name: "Recommended times" }).getByRole("button").click();
  const move = page.waitForResponse((response) => response.url().endsWith("/reschedule"));
  await page.getByRole("button", { name: "Confirm reschedule" }).click();
  await expect.poll(() => api.appointmentRequests.length).toBe(2);

  expireSession();
  await expect(page.getByRole("heading", { name: "Session expired" })).toBeVisible();
  releaseMove();
  expect((await move).status()).toBe(200);
  await page.evaluate(() => new Promise(requestAnimationFrame));
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.locator("[data-command-surface]")).toHaveCount(0);
  await expect(page.getByText("Appointment rescheduled.", { exact: true })).toHaveCount(0);
  expect(api.agendaRequests).toHaveLength(1);
  expect(api.snapshotDates).toEqual([day]);
});

test("keeps a rescheduled Finder booking replay and delayed success out of calendar handoff", async ({ page }) => {
  const bookingUrl = "**/api/coach/bookings";
  const attempts: Request[] = [];
  let releaseFirstResponse!: () => void;
  const firstResponseHeld = new Promise<void>((resolve) => { releaseFirstResponse = resolve; });
  const items = () => [finderAppointment];
  await mockApi(page, (date) => ({ json: agenda(date, { items: items() }) }), {
    snapshotItems: items,
    finderSlotAvailable: () => true,
  });
  await page.route(bookingUrl, async (route) => {
    attempts.push(route.request());
    const response = finderBookingResponse(finderAppointment.id, finderCalendarLinks(finderAppointment.id));
    if (attempts.length === 1) {
      await firstResponseHeld;
      return route.fulfill({ json: response });
    }
    return route.fulfill({ json: { ...response, appointment_rescheduled: true, calendar_links: null } });
  });
  await page.clock.setFixedTime(new Date(`${day}T13:00:00Z`));
  await page.goto(`/?date=${day}`);
  await page.getByRole("button", { name: "Find", exact: true }).click();
  const book = page.getByRole("button", { name: "Book lesson", exact: true });
  const originalRequest = page.waitForRequest(bookingUrl);
  await book.click();
  const original = await originalRequest;
  await book.click();
  await expect(page.getByRole("alert")).toContainText("The previous booking was rescheduled. Check Schedule");
  expect(attempts[1].postDataJSON()).toEqual(original.postDataJSON());

  const delayed = page.waitForResponse((response) => response.request() === original);
  releaseFirstResponse();
  await (await delayed).finished();
  await page.evaluate(() => new Promise(requestAnimationFrame));
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await page.getByRole("button", { name: "Schedule", exact: true }).click();
  await expect(page.locator(`[data-agenda-row="${finderAppointment.id}"]`)).toHaveCount(0);
});

for (const { label, acknowledge = false, remote = false, delay = false } of [
  { label: "a lost booking response" },
  { label: "an acknowledged booking response", acknowledge: true },
  { label: "cancellation in another tab", remote: true },
  { label: "a delayed success from before cross-tab cancellation", remote: true, delay: true },
]) {
  test(`rebooks the same time after ${label}`, async ({ page }) => {
    let appointmentId: string | null = null;
    const items = () => appointmentId ? [{ ...finderAppointment, id: appointmentId }] : [];
    await mockApi(page, (date) => ({ json: agenda(date, { items: items() }) }), {
      snapshotItems: items,
      finderSlotAvailable: () => appointmentId === null,
      mutateAppointment: (route) => {
        appointmentId = null;
        return route.fulfill({ status: 204 });
      },
    });
    const bookingUrl = "**/api/coach/bookings";
    const attempts: Request[] = [];
    const committed = new Map<string, string>();
    let releaseFirstResponse!: () => void;
    const firstResponseHeld = new Promise<void>((resolve) => { releaseFirstResponse = resolve; });
    await page.route(bookingUrl, async (route) => {
      const request = route.request();
      attempts.push(request);
      const key: string = request.postDataJSON().idempotency_key;
      let saved = committed.get(key);
      if (!saved) {
        saved = committed.size === 0 ? finderAppointment.id : "rebooked-lesson";
        committed.set(key, saved);
        appointmentId = saved;
      }
      if (attempts.length === 1) {
        if (!delay) return route.abort("failed");
        const originalResponse = finderBookingResponse(saved, finderCalendarLinks(saved));
        await firstResponseHeld;
        return route.fulfill({ json: originalResponse });
      }
      if (saved !== appointmentId) {
        return route.fulfill({
          json: {
            ...finderBookingResponse(saved),
            appointment_cancelled: true,
            message: "This appointment has been cancelled.",
          },
        });
      }
      return route.fulfill({ json: finderBookingResponse(saved, finderCalendarLinks(saved)) });
    });
    await page.clock.setFixedTime(new Date(`${day}T13:00:00Z`));
    await page.goto(`/?date=${day}`);

    const find = page.getByRole("button", { name: "Find", exact: true });
    const book = page.getByRole("button", { name: "Book lesson", exact: true });
    const handoff = page.getByRole("dialog", { name: "Ready for your calendar" });
    await find.click();
    const firstRequest = page.waitForRequest(bookingUrl);
    await book.click();
    const originalRequest = await firstRequest;
    if (!delay) await expect(page.getByRole("alert")).toBeVisible();
    const first = originalRequest.postDataJSON();
    expect(first).toMatchObject({
      client_id: finderClient.id,
      start_time: finderAppointment.start_time,
      idempotency_key: expect.stringMatching(/^command:[0-9a-f-]+$/i),
    });

    if (acknowledge) {
      await book.click();
      await handoff.getByRole("button", { name: "Done" }).click();
      expect(attempts[1].postDataJSON()).toEqual(first);
    }

    if (remote) {
      appointmentId = null;
      await book.click();
      await expect(page.getByRole("alert")).toContainText("The previous booking was cancelled.");
      await expect(page.getByRole("dialog")).toHaveCount(0);
      expect(attempts[1].postDataJSON()).toEqual(first);
      if (delay) {
        const response = page.waitForResponse((result) => result.request() === originalRequest);
        releaseFirstResponse();
        await (await response).finished();
        await page.evaluate(() => new Promise<void>((resolve) => {
          requestAnimationFrame(() => requestAnimationFrame(() => resolve()));
        }));
        await expect(page.getByRole("dialog")).toHaveCount(0);
      }
    } else {
      await page.getByRole("button", { name: "Schedule", exact: true }).click();
      const dialog = await openAppointmentCancellation(page, finderAppointment.title);
      await dialog.getByRole("button", { name: "Cancel appointment", exact: true }).click();
      await expect(page.getByText("Appointment cancelled.", { exact: true })).toBeVisible();
      await find.click();
    }
    await page.getByRole("button", { name: "Retry safe starts", exact: true }).click();
    const nextBooking = page.waitForRequest(bookingUrl);
    await book.click();
    const rebook = (await nextBooking).postDataJSON();
    expect(rebook).toEqual({ ...first, idempotency_key: expect.stringMatching(/^command:[0-9a-f-]+$/i) });
    expect(rebook.idempotency_key).not.toBe(first.idempotency_key);
    await expect(handoff).toBeVisible();
    expect(appointmentId).toBe("rebooked-lesson");
  });
}

for (const cancel of [false, true]) {
  test(`a late Finder handoff ${cancel ? "is discarded when its appointment is cancelled" : "waits for the cancellation dialog to close"}`, async ({ page }) => {
    let booked = false;
    const items = () => booked ? [finderAppointment] : [];
    await mockApi(page, (date) => ({ json: agenda(date, { items: items() }) }), {
      snapshotItems: items,
      finderSlotAvailable: () => !booked,
      mutateAppointment: (route) => {
        booked = false;
        return route.fulfill({ status: 204 });
      },
    });
    await page.route("**/api/coach/bookings", (route) => {
      booked = true;
      return route.fulfill({ json: finderBookingResponse(finderAppointment.id) });
    });
    let releaseLinks!: () => void;
    const links = new Promise<void>((resolve) => { releaseLinks = resolve; });
    const calendarPath = `**/api/coach/appointments/${finderAppointment.id}/calendar-links`;
    await page.route(calendarPath, async (route) => {
      await links;
      return route.fulfill({ json: finderCalendarLinks(finderAppointment.id) });
    });
    await page.clock.setFixedTime(new Date(`${day}T13:00:00Z`));
    await page.goto(`/?date=${day}`);
    await page.getByRole("button", { name: "Find", exact: true }).click();
    const linksRequested = page.waitForRequest(calendarPath);
    await page.getByRole("button", { name: "Book lesson", exact: true }).click();
    await linksRequested;

    await page.getByRole("button", { name: "Schedule", exact: true }).click();
    const dialog = await openAppointmentCancellation(page, finderAppointment.title);
    const keep = dialog.getByRole("button", { name: "Keep appointment" });
    const finderRefreshed = page.waitForResponse("**/api/coach/availability/search");
    releaseLinks();
    await finderRefreshed;
    await expect(page.getByRole("dialog", { includeHidden: true })).toHaveCount(1);
    await expect(keep).toBeFocused();

    if (cancel) {
      await dialog.getByRole("button", { name: "Cancel appointment", exact: true }).click();
      await expect(page.getByText("Appointment cancelled.", { exact: true })).toBeVisible();
      await expect(page.getByRole("dialog", { includeHidden: true })).toHaveCount(0);
      await expect(page.locator("[data-command-surface]")).not.toHaveAttribute("inert");
    } else {
      await keep.click();
      const handoff = page.getByRole("dialog", { name: "Ready for your calendar" });
      await expect(handoff).toBeFocused();
      await expect(page.getByRole("dialog")).toHaveCount(1);
    }
  });
}

test("waits for the matching full snapshot before editing a lesson clipped at 1 AM", async ({ page }) => {
  const transitionDate = "2026-09-06";
  const timezone = "America/Santiago";
  const full = { ...appointment("overnight", "Overnight lesson", "03:30", "04:45", address, transitionDate), revision: 2 };
  const clipped = { ...full, start_time: `${transitionDate}T04:00:00Z` };
  let snapshotReads = 0;
  let releaseSnapshot!: () => void;
  const snapshotReady = new Promise<void>((resolve) => { releaseSnapshot = resolve; });
  const api = await mockApi(page, (date) => ({ json: agenda(date, { timezone, items: [clipped] }) }), {
    today: transitionDate,
    snapshotTimezone: () => timezone,
    snapshotItems: async () => {
      if (++snapshotReads === 1) return [{ ...full, revision: 1 }];
      await snapshotReady;
      return [full];
    },
  });
  await page.goto(`/?date=${transitionDate}`);
  await expect(page.locator('[data-agenda-row="overnight"]')).toContainText("1:00 AM-1:45 AM");
  await page.getByRole("button", { name: "Edit Overnight lesson" }).click();
  await expect.poll(() => api.snapshotDates).toEqual([transitionDate, transitionDate]);
  await expect(page.getByRole("dialog")).toHaveCount(0);
  releaseSnapshot();

  const editor = page.getByRole("dialog", { name: "Edit appointment" });
  await expect(editor).toContainText("Sat, Sep 5, 11:30 PM");
  await expect(editor).toContainText("Sun, Sep 6, 1:45 AM");
});

test("ignores cancellation success after the instructor session expires", async ({ page }) => {
  const lesson = { ...appointment("cancel-lesson", "Protected lesson", "14:00", "14:45"), revision: 1 };
  let finishSearch!: () => void;
  let finishCancellation!: () => void;
  const search = new Promise<void>((resolve) => { finishSearch = resolve; });
  const cancellation = new Promise<void>((resolve) => { finishCancellation = resolve; });
  const api = await mockApi(page, (date) => ({ json: agenda(date, { items: [lesson] }) }), {
    snapshotItems: () => [lesson],
    mutateAppointment: async (route) => {
      await cancellation;
      await route.fulfill({ status: 204 });
    },
  });
  await page.route("**/api/coach/availability/search", async (route) => {
    await search;
    await route.fulfill({ status: 401, json: error("Session expired", "INVALID_AUTH_TOKEN") });
  });
  await page.goto(`/?date=${day}`);
  await page.getByRole("button", { name: "Edit Protected lesson" }).click();
  await page.getByRole("dialog", { name: "Edit appointment" })
    .getByRole("button", { name: "Cancel appointment" }).click();
  const response = page.waitForResponse((result) => result.url().endsWith("/appointments/cancel-lesson/cancel"));
  await page.getByRole("dialog", { name: "Cancel appointment?" })
    .getByRole("button", { name: "Cancel appointment" }).click();
  await expect.poll(() => api.appointmentRequests.length).toBe(1);

  finishSearch();
  await expect(page.getByRole("heading", { name: "Session expired" })).toBeVisible();
  finishCancellation();
  expect((await response).status()).toBe(204);
  await page.evaluate(() => new Promise(requestAnimationFrame));

  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.locator("[data-command-surface]")).toHaveCount(0);
  await expect(page.getByText("Appointment cancelled.", { exact: true })).toHaveCount(0);
  expect(api.agendaRequests).toHaveLength(1);
  expect(api.snapshotDates).toEqual([day]);
});

test("renders an opaque Google busy interval across a daylight-saving change", async ({ page }) => {
  const dstDay = "2026-11-01";
  await mockApi(page, (date) => ({ json: agenda(date, {
    items: [{
      id: "busy-1", kind: "calendar_busy", title: "Private event title", note: "Private event notes",
      start_time: `${dstDay}T05:30:00Z`, end_time: `${dstDay}T08:30:00Z`, location: null,
    }],
  }) }));
  await page.goto(`/?date=${dstDay}`);

  const busy = page.locator('[data-agenda-row="busy-1"]');
  await expect(busy).toContainText("Calendar busy");
  await expect(busy).toContainText("Busy on Google Calendar");
  await expect(busy).toContainText("12:30 AM-2:30 AM");
  await expect(busy).not.toContainText("Private event");
  await expect(busy.getByRole("button")).toHaveCount(0);
});

test("distinguishes repeated-hour starts and preserves keyboard focus while the agenda loads", async ({ page }) => {
  const dstDay = "2026-11-01";
  let respond!: () => void;
  const pending = new Promise<void>((resolve) => { respond = resolve; });
  await mockApi(page, async (date) => {
    await pending;
    return { json: agenda(date, { items: [{
      ...interval("opening", "Bookable at your service location", "06:30", "08:15", dstDay),
      kind: "open_gap", location: null,
      start_times: [`${dstDay}T06:30:00Z`, `${dstDay}T07:30:00Z`],
    }] }) };
  });
  await page.goto(`/?date=${dstDay}`);
  const addEvent = page.getByRole("button", { name: "Add schedule event" });
  await addEvent.focus();
  respond();

  const opening = page.locator('[data-agenda-row="opening"] .agenda-start-times');
  await expect(opening).toHaveText("1:30 AM CDT · 1:30 AM CST");
  await expect(addEvent).toBeFocused();
});

test("loads only on Schedule and keeps appointments visible when planning is unavailable", async ({ page }) => {
  let status: CoachAgenda["status"] = "setup_required";
  const lesson = appointment("primary", "Booked lesson", "14:00", "14:45");
  const api = await mockApi(page, (date) => ({ json: agenda(date, {
    status, items: [lesson],
    next_up: { appointment_id: lesson.id, leave_by: null, travel_time_mins: null, buffer_mins: null },
  }) }), { setupComplete: false });
  await page.clock.setFixedTime(new Date(`${day}T13:00:00Z`));
  await page.goto(`/?date=${day}`);

  await expect(page.getByRole("heading", { name: "Settings", exact: true })).toBeVisible();
  expect(api.agendaRequests).toHaveLength(0);
  const schedule = page.getByRole("button", { name: "Schedule", exact: true });
  await schedule.click();
  await expect(page.locator(".agenda-notice")).toContainText("Complete provider setup");
  await expect(page.locator("[data-agenda-row]")).toContainText("Booked lesson");
  await expect(page.getByRole("heading", { name: "Departure time unavailable" })).toBeVisible();
  await expect(page.getByText(/0 min travel|No travel needed|Bookable starts/)).toHaveCount(0);
  await page.getByRole("button", { name: "Open settings" }).click();
  await expect(page.getByRole("heading", { name: "Settings", exact: true })).toBeVisible();
  expect(api.agendaRequests).toHaveLength(1);

  status = "calendar_unavailable";
  await schedule.click();
  await expect(page.locator(".agenda-notice")).toContainText("Google Calendar couldn’t be checked");
  await expect(page.locator("[data-agenda-row]")).toContainText("Booked lesson");
  status = "routing_unavailable";
  await schedule.click();
  await expect(page.locator(".agenda-notice")).toContainText("Travel estimates and bookable starts are unavailable");
  await expect(page.locator("[data-agenda-row]")).toContainText("Booked lesson");
});

test("handles Previous, Next, and provider-local Today while discarding a late day's response", async ({ page }) => {
  const providerToday = "2026-08-26";
  const selected = "2026-08-28";
  let releasePrevious!: () => void;
  const previous = new Promise<void>((resolve) => { releasePrevious = resolve; });
  const api = await mockApi(page, async (date) => {
    if (date === day) await previous;
    return { json: agenda(date, {
      today: providerToday,
      items: [{
        ...interval("daily", `Row for ${date}`, "20:00", "20:30", date),
        kind: "break", location: null, revision: 1,
      }],
    }) };
  }, { today: providerToday });
  await page.clock.setFixedTime(new Date("2026-08-27T02:00:00Z"));
  await page.goto(`/?date=${selected}`);
  await expect(page.locator("[data-agenda-row]")).toContainText(`Row for ${selected}`);

  await page.getByRole("button", { name: "Previous", exact: true }).click();
  await expect.poll(() => api.agendaRequests.length).toBe(2);
  await expect(page.getByRole("heading", { name: "Thursday, August 27" })).toBeVisible();
  await page.getByRole("button", { name: "Next", exact: true }).click();
  await expect(page.locator("[data-agenda-row]")).toContainText(`Row for ${selected}`);
  const lateResponse = page.waitForResponse((response) => response.url().endsWith(`/agenda?date=${day}`));
  releasePrevious();
  await (await lateResponse).finished();
  await expect(page.locator("[data-agenda-row]")).toContainText(`Row for ${selected}`);
  await expect(page.getByRole("button", { name: "Next", exact: true })).toBeFocused();

  await page.getByRole("button", { name: "Today", exact: true }).click();
  await expect(page.locator("[data-agenda-row]")).toContainText(`Row for ${providerToday}`);
  await expect(page.getByRole("heading", { name: "Wednesday, August 26" })).toBeVisible();
  expect(new URL(api.agendaRequests.at(-1)!.url()).searchParams.has("date")).toBe(false);
});

test("uses provider-local today on unpinned boot and keeps the Playwright pin when set", async ({ page }) => {
  const providerToday = "2026-08-26";
  await page.clock.setFixedTime(new Date("2026-08-27T02:00:00Z"));
  const api = await mockApi(page, (date) => ({ json: agenda(date, { today: providerToday }) }), { today: providerToday });
  await page.goto("/");
  await expect(page.getByRole("heading", { name: "Nothing on the route yet" })).toBeVisible();

  const pin = (process.env.VITE_INSTRUCTOR_COMMAND_DATE ?? day).trim();
  expect(new URL(api.agendaRequests[0].url()).searchParams.get("date")).toBe(pin || null);
  expect(api.snapshotDates).toEqual([pin || providerToday]);
  expect(new URL(page.url()).searchParams.has("date")).toBe(false);
});

test("opens provider Settings when timezone setup is missing", async ({ page }) => {
  const providerToday = "2026-08-26";
  const api = await mockApi(page, (date) => ({ json: agenda(date, { today: providerToday }) }), {
    today: providerToday, missingTimezone: true,
  });
  await page.clock.setFixedTime(new Date("2026-08-27T02:00:00Z"));
  await page.goto("/");

  await expect(page.getByRole("heading", { name: "Settings", exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Complete your scheduling setup" })).toBeVisible();
  const timezone = page.getByRole("combobox", { name: "Timezone", exact: true });
  await expect(timezone).toBeEnabled();
  await expect(timezone).toHaveValue("");
  const pin = (process.env.VITE_INSTRUCTOR_COMMAND_DATE ?? day).trim();
  expect(api.snapshotDates).toEqual([pin || providerToday]);
  expect(api.agendaRequests).toHaveLength(0);
});

test("labels the same UTC fallback in the timeline and Next Up when the browser lacks the provider timezone", async ({ page }) => {
  const lesson = appointment("utc-fallback", "Booked lesson", "14:00", "14:45");
  await simulateUnavailableTimezone(page, "America/Denver");
  await mockApi(page, (date) => ({ json: agenda(date, {
    timezone: "America/Denver",
    items: [lesson],
    next_up: {
      appointment_id: lesson.id, leave_by: `${day}T13:30:00Z`, travel_time_mins: 15, buffer_mins: 15,
    },
  }) }));
  await page.clock.setFixedTime(new Date(`${day}T12:00:00Z`));
  await page.goto(`/?date=${day}`);

  await expect(page.getByText(/Times shown in UTC/)).toBeVisible();
  await expect(page.getByRole("heading", { name: "Leave by 1:30 PM" })).toBeVisible();
  await expect(page.locator('[data-agenda-row="utc-fallback"]')).toContainText("2:00 PM-2:45 PM");
});

test("does not fall back to rows selected in a previous provider timezone", async ({ page }) => {
  const previousZone = appointment("old-zone", "Moved to tomorrow", "04:30", "04:50", address, "2026-08-28");
  const currentZone = appointment("current-zone", "Still on the selected day", "13:00", "13:30");
  let saved = false;
  let fallbackAvailable = false;
  await mockApi(page, (date) => saved
    ? { status: 503, json: error("Agenda unavailable") }
    : { json: agenda(date, { items: [previousZone] }) }, {
    snapshotItems: () => saved ? [currentZone] : [previousZone],
    snapshotTimezone: () => saved ? "America/New_York" : timeZone,
    failSnapshot: () => saved && !fallbackAvailable,
    saveProvider: async (route) => {
      expect(route.request().postDataJSON()).toMatchObject({ timezone: "America/New_York" });
      saved = true;
      await route.fulfill({ json: {
        ...providerConfiguration, id: providerId, timezone: "America/New_York", setup_complete: true,
      } });
    },
  });
  await page.goto(`/?date=${day}`);
  await expect(page.locator('[data-agenda-row="old-zone"]')).toBeVisible();
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await page.getByRole("combobox", { name: "Timezone", exact: true }).selectOption("America/New_York");
  await page.getByRole("button", { name: "Save provider settings", exact: true }).click();
  await expect(page.locator("[data-provider-save-status]")).toContainText("Provider settings saved");

  await page.getByRole("button", { name: "Schedule", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("The agenda couldn’t load");
  await expect(page.locator('[data-agenda-row="old-zone"]')).toHaveCount(0);
  fallbackAvailable = true;
  await page.getByRole("button", { name: "Retry agenda" }).click();
  await expect(page.locator('[data-agenda-row="current-zone"]')).toBeVisible();
});

for (const rejectedSave of [true, false]) {
  test(`clears protected Settings when the save ${rejectedSave ? "rejects a changed provider" : "returns a different provider"}`, async ({ page }) => {
    await mockApi(page, (date) => ({ json: agenda(date) }), {
      saveProvider: (route) => rejectedSave
        ? route.fulfill({ status: 409, json: error("Provider changed", "CALENDAR_CONNECTION_OWNER_CHANGED") })
        : route.fulfill({ json: { ...providerConfiguration, id: "another-provider" } }),
    });
    await page.goto(`/?date=${day}`);
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    const save = page.waitForRequest((request) => new URL(request.url()).pathname === "/api/coach/provider"
      && request.method() === "PUT");
    await page.getByRole("button", { name: "Save provider settings", exact: true }).click();

    expect(await (await save).headerValue("x-expected-instructor-id")).toBe(encodeURIComponent(providerId));
    await expect(page.getByRole("heading", { name: "Session check unavailable" })).toBeVisible();
    await expect(page.getByRole("alert")).toContainText("Your signed-in provider changed");
    await expect(page.locator("[data-provider-form]")).toHaveCount(0);
  });
}

test("keeps a confirmed timezone from Settings before the first agenda read", async ({ page }) => {
  const moved = appointment("moved", "Different day in the saved timezone", "04:30", "04:50");
  let changedTimezone = false;
  const api = await mockApi(page, () => ({ status: 503, json: error("Agenda unavailable") }), {
    setupComplete: false,
    snapshotTimezone: () => changedTimezone ? "America/New_York" : timeZone,
    snapshotItems: () => changedTimezone ? [moved] : [],
    snapshotHasPendingRequests: () => changedTimezone,
    saveProvider: (route) => route.fulfill({
      json: { ...providerConfiguration, id: providerId, timezone: timeZone, setup_complete: true },
    }),
  });
  await page.goto(`/?date=${day}`);
  await page.getByRole("button", { name: "Save provider settings", exact: true }).click();
  await expect(page.locator("[data-provider-save-status]")).toContainText("Provider settings saved");
  expect(api.agendaRequests).toHaveLength(0);

  await page.getByRole("button", { name: "Schedule", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("The agenda couldn’t load");
  changedTimezone = true;
  await page.getByRole("button", { name: "Retry agenda" }).click();

  await expect(page.getByRole("region", { name: "Pending request from Sofia Martinez" })).toBeVisible();
  await expect(page.locator('[data-agenda-row="moved"]')).toHaveCount(0);
});

test("discards stale fallback after Schedule observes a timezone change in another tab", async ({ page }) => {
  const moved = appointment("moved", "Moved to tomorrow", "04:30", "04:50", address, "2026-08-28");
  const known = appointment("known", "Still on the selected day", "13:00", "13:30");
  let changedTimezone = false;
  let agendaUnavailable = false;
  let snapshotAvailable = false;
  const api = await mockApi(page, (date) => agendaUnavailable
    ? { status: 503, json: error("Agenda unavailable") }
    : { json: agenda(date, {
      timezone: changedTimezone ? "America/New_York" : timeZone,
      items: changedTimezone ? [known] : [moved],
    }) }, {
    snapshotItems: () => changedTimezone ? [known] : [moved],
    snapshotTimezone: () => changedTimezone ? "America/New_York" : timeZone,
    failSnapshot: () => changedTimezone && !snapshotAvailable,
  });

  await page.goto(`/?date=${day}`);
  await expect(page.locator('[data-agenda-row="moved"]')).toBeVisible();
  changedTimezone = true;
  await page.getByRole("button", { name: "Find", exact: true }).click();
  await page.getByRole("button", { name: "Schedule", exact: true }).click();
  await expect(page.locator('[data-agenda-row="known"]')).toBeVisible();

  agendaUnavailable = true;
  await page.getByRole("button", { name: "Find", exact: true }).click();
  await page.getByRole("button", { name: "Schedule", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("The agenda couldn’t load");
  await expect(page.locator('[data-agenda-row="moved"]')).toHaveCount(0);
  expect(api.snapshotDates).toEqual([day, day]);

  snapshotAvailable = true;
  await page.getByRole("button", { name: "Retry agenda" }).click();
  await expect(page.locator('[data-agenda-row="known"]')).toContainText("9:00 AM-9:30 AM");
  await expect(page.locator('[data-agenda-row="moved"]')).toHaveCount(0);
});

test("uses the new local day's known rows after midnight when an unpinned agenda fails", async ({ page }) => {
  const nextDay = "2026-08-28";
  const oldLesson = appointment("old", "Yesterday’s lesson", "14:00", "14:45");
  const newLesson = appointment("new", "Today’s lesson", "14:00", "14:45", address, nextDay);
  let unavailable = false;
  await mockApi(page, (date) => unavailable
    ? { status: 503, json: error("Agenda unavailable") }
    : { json: agenda(date, { today: day, items: [oldLesson] }) },
  { snapshotItems: (date) => date === day ? [oldLesson] : [newLesson] });
  await page.clock.setFixedTime(new Date("2026-08-28T04:59:00Z"));
  await page.goto(`/?date=${day}`);
  await page.getByRole("button", { name: "Today", exact: true }).click();
  await expect(page.locator('[data-agenda-row="old"]')).toBeVisible();

  unavailable = true;
  await page.clock.setFixedTime(new Date("2026-08-28T05:01:00Z"));
  await page.getByRole("button", { name: "Find", exact: true }).click();
  await page.getByRole("button", { name: "Schedule", exact: true }).click();

  await expect(page.getByRole("heading", { name: "Friday, August 28" })).toBeVisible();
  await expect(page.getByRole("alert")).toContainText("Showing known appointments");
  await expect(page.locator('[data-agenda-row="new"]')).toBeVisible();
  await expect(page.locator('[data-agenda-row="old"]')).toHaveCount(0);
});

for (const scenario of [
  { label: "arrives after local midnight", midnight: "05:00", timezone: timeZone, today: day },
  { label: "finishes after local midnight", midnight: "05:00", timezone: timeZone, today: "2026-08-28" },
  { label: "arrives after midnight in a newly observed timezone", midnight: "04:00", timezone: "America/New_York", today: day },
]) {
  test(`rechecks Today when a response ${scenario.label}`, async ({ page }) => {
    const pinnedDay = "2026-08-26";
    const nextDay = "2026-08-28";
    const midnight = Date.parse(`${nextDay}T${scenario.midnight}:00Z`);
    const oldLesson = appointment("old", "Yesterday’s lesson", "14:00", "14:45");
    const newLesson = appointment("new", "Today’s lesson", "14:00", "14:45", address, nextDay);
    let respond!: () => void;
    const pending = new Promise<void>((resolve) => { respond = resolve; });
    let requestsForToday = 0;
    const api = await mockApi(page, async (date) => {
      if (date === pinnedDay) return { json: agenda(date, { today: day }) };
      if (++requestsForToday === 1) {
        await pending;
        return { json: agenda(day, { today: scenario.today, timezone: scenario.timezone, items: [oldLesson] }) };
      }
      return { json: agenda(nextDay, { today: nextDay, timezone: scenario.timezone, items: [newLesson] }) };
    }, { today: day });
    await page.clock.setFixedTime(new Date(midnight - 60_000));
    await page.goto(`/?date=${pinnedDay}`);
    await expect(page.getByRole("heading", { name: "Nothing on the route yet" })).toBeVisible();
    await page.getByRole("button", { name: "Today", exact: true }).click();
    await expect.poll(() => requestsForToday).toBe(1);

    await page.clock.setFixedTime(new Date(midnight + 60_000));
    respond();

    await expect(page.getByRole("heading", { name: "Friday, August 28" })).toBeVisible();
    await expect(page.locator('[data-agenda-row="new"]')).toBeVisible();
    await expect(page.locator('[data-agenda-row="old"]')).toHaveCount(0);
    expect(api.agendaRequests).toHaveLength(3);
  });
}

test("uses same-day known appointments after an agenda error and retries concurrent changes", async ({ page }) => {
  const past = "2026-08-26";
  let pass = 0;
  const known = appointment("known", "Known in snapshot", "14:00", "14:45", address, past);
  const fakeTravel: ScheduleItem = {
    ...interval("old-travel", "Unverified drive", "13:30", "14:00", past),
    kind: "travel", location: null, travel_time_mins: 30,
  };
  await mockApi(page, (date) => {
    if (++pass === 1) return { status: 503, json: error("Unavailable agenda details") };
    if (pass === 2) return { json: agenda(date, { status: "schedule_changed", items: [known] }) };
    return { json: agenda(date, {
      items: [known],
      next_up: { appointment_id: known.id, leave_by: known.start_time, travel_time_mins: 0, buffer_mins: 0 },
    }) };
  }, { snapshotItems: (date) => date === past ? [known, fakeTravel] : [] });
  await page.clock.setFixedTime(new Date(`${day}T13:00:00Z`));
  await page.goto(`/?date=${past}`);

  const notice = page.getByRole("alert");
  await expect(notice).toContainText("Showing known appointments");
  await expect(notice).not.toContainText("Unavailable agenda details");
  await expect(page.locator("[data-agenda-row]")).toHaveCount(1);
  await expect(page.locator("[data-agenda-row]")).toContainText("Known in snapshot");
  await page.getByRole("button", { name: "Retry agenda" }).click();
  await expect(notice).toContainText("The schedule changed");
  await expect(page.locator("[data-agenda-row]")).toContainText("Known in snapshot");
  await page.getByRole("button", { name: "Retry agenda" }).click();
  await expect(notice).toHaveCount(0);
  await expect(page.getByText("Past schedule", { exact: true })).toBeVisible();
  await expect(page.locator(".departure-card")).toHaveCount(0);
});

test("clears the protected workspace when an agenda request detects a changed provider", async ({ page }) => {
  const known = appointment("known", "Previous provider lesson", "14:00", "14:45");
  let respond!: () => void;
  const waiting = new Promise<void>((resolve) => { respond = resolve; });
  const api = await mockApi(page, async () => {
    await waiting;
    return { status: 409, json: error("Provider changed", "CALENDAR_CONNECTION_OWNER_CHANGED") };
  }, {
    snapshotItems: () => [known],
  });
  await page.goto(`/?date=${day}`);
  await expect.poll(() => api.agendaRequests.length).toBe(1);
  await page.getByRole("button", { name: "Find", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Availability finder" })).toBeVisible();
  respond();

  await expect(page.getByRole("alert")).toContainText("Your signed-in provider changed");
  await expect(page.locator("[data-agenda-row]")).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "Availability finder" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Schedule", exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Retry session check" })).toBeVisible();
  expect(api.agendaRequests).toHaveLength(1);
});

test("skips the agenda when the signed-in snapshot belongs to another provider", async ({ page }) => {
  const api = await mockApi(page, (date) => ({ json: agenda(date) }), { snapshotOwner: "other-provider" });
  await page.goto(`/?date=${day}`);

  await expect(page.getByRole("button", { name: "Retry session check" })).toBeVisible();
  await expect(page.locator("[data-agenda-row]")).toHaveCount(0);
  expect(api.agendaRequests).toHaveLength(0);
});

function agenda(date: string, overrides: Partial<CoachAgenda> = {}): CoachAgenda {
  return agendaResponse({ date, instructor_id: providerId, timezone: timeZone, ...overrides });
}

async function simulateUnavailableTimezone(page: Page, timeZoneName: string): Promise<void> {
  await page.addInitScript((unavailable) => {
    const DateTimeFormat = Intl.DateTimeFormat;
    Intl.DateTimeFormat = new Proxy(DateTimeFormat, {
      construct(target, args) {
        if (args[1]?.timeZone === unavailable) throw new RangeError("Timezone unavailable in this browser");
        return Reflect.construct(target, args);
      },
    });
  }, timeZoneName);
}

function interval(id: string, title: string, start: string, end: string, date = day) {
  return { id, title, start_time: `${date}T${start}:00Z`, end_time: `${date}T${end}:00Z` };
}

function savedBlocker(
  blocker: BlockerScheduleItem, date: string, start: string, end: string, zone = timeZone,
): ProviderBlocker {
  const offset = zone === "America/Denver" ? "-06:00" : "-05:00";
  const boundary = new Date(`${date}T00:00:00Z`);
  if (end < start) boundary.setUTCDate(boundary.getUTCDate() + 1);
  return {
    ...blocker,
    start_time: `${date}T${start}:00${offset}`,
    end_time: `${boundary.toISOString().slice(0, 10)}T${end}:00${offset}`,
    local_date: date,
    local_start_time: start,
    local_end_time: end,
    timezone: zone,
  };
}

function appointment(id: string, title: string, start: string, end: string, at = address, date = day): LessonScheduleItem {
  return {
    ...interval(id, title, start, end, date),
    kind: "lesson", client_id: `client-${id}`, status: "scheduled", location: { ...lessonLocation, address: at },
  };
}

async function openAppointmentCancellation(page: Page, title: string) {
  await page.getByRole("button", { name: `Edit ${title}`, exact: true }).click();
  await page.getByRole("dialog", { name: "Edit appointment" })
    .getByRole("button", { name: "Cancel appointment", exact: true }).click();
  return page.getByRole("dialog", { name: "Cancel appointment?" });
}

async function openAppointmentReschedule(page: Page) {
  await page.getByRole("button", { name: `Edit ${finderAppointment.title}`, exact: true }).click();
  await page.getByRole("dialog", { name: "Edit appointment" }).getByRole("button", { name: "Reschedule", exact: true }).click();
  return page.getByRole("dialog", { name: "Reschedule appointment" });
}

function rescheduleOptions(request: Request, slots = [rescheduleSlot]): AppointmentRescheduleOptions {
  const { requested_date } = request.postDataJSON();
  return {
    client_name: finderAppointment.title, location_address: finderAppointment.location.address, duration_mins: 45,
    timezone: timeZone, start_date: requested_date ?? day, end_date: requested_date ?? "2026-09-09", slots,
  };
}

function finderBookingResponse(appointmentId: string, calendarLinks: CalendarLinks | null = null) {
  return { success: true, appointment_id: appointmentId, message: "Appointment booked.", calendar_links: calendarLinks };
}

function finderCalendarLinks(appointmentId: string): CalendarLinks {
  const google = "https://calendar.google.com/calendar/render?action=TEMPLATE&dates=20260827T180000Z%2F20260827T184500Z";
  const ics = `/api/coach/appointments/${appointmentId}/calendar.ics`;
  return {
    google, apple: ics, ics,
    google_events: [{ url: google, start_iso: finderAppointment.start_time, end_iso: finderAppointment.end_time }],
  };
}

function error(message: string, code = "AGENDA_TEST_ERROR") {
  return { error: { code, message } };
}

type AgendaReply = { status?: number; json: CoachAgenda | ReturnType<typeof error> };

async function mockApi(
  page: Page,
  reply: (date: string) => AgendaReply | Promise<AgendaReply>,
  options: {
    today?: string;
    setupComplete?: boolean;
    missingTimezone?: boolean;
    snapshotOwner?: string;
    snapshotItems?: (date: string) => ScheduleItem[] | Promise<ScheduleItem[]>;
    snapshotTimezone?: () => string;
    snapshotHasPendingRequests?: () => boolean;
    failSnapshot?: () => boolean;
    finderSlotAvailable?: () => boolean;
    saveProvider?: (route: Route) => Promise<void>;
    blockers?: () => ProviderBlocker[] | Promise<ProviderBlocker[]>;
    mutateBlocker?: (route: Route) => Promise<void>;
    mutateAppointment?: (route: Route) => Promise<void>;
  } = {},
) {
  const agendaRequests: Request[] = [];
  const snapshotDates: string[] = [];
  const blockerRequests: Request[] = [];
  const appointmentRequests: Request[] = [];
  const finderRequests: Request[] = [];
  const provider = {
    ...providerConfiguration,
    id: providerId,
    timezone: options.missingTimezone ? "" : timeZone,
    setup_complete: options.setupComplete ?? !options.missingTimezone,
    setup_missing_fields: options.missingTimezone ? ["timezone"] : providerConfiguration.setup_missing_fields,
  };
  await page.context().addCookies([{
    name: "swim_session", value: "agenda-session", domain: "127.0.0.1", path: "/api", httpOnly: true, sameSite: "Strict",
  }]);
  await page.route(/\/api\/(?:auth|coach)\//, async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const date = url.searchParams.get("date") ?? options.today ?? day;
    switch (url.pathname) {
      case "/api/auth/coach/session":
        return route.fulfill({ json: {
          authenticated: true, coach: { instructor_id: providerId, display_name: provider.display_name },
          expires_at: "2099-01-01T00:00:00Z",
        } });
      case "/api/coach/provider":
        if (request.method() === "PUT" && options.saveProvider) return options.saveProvider(route);
        return route.fulfill({ json: provider });
      case "/api/coach/command-center/snapshot":
        snapshotDates.push(date);
        if (options.failSnapshot?.()) return route.fulfill({ status: 503, json: error("Snapshot unavailable") });
        return route.fulfill({ json: {
          ...snapshot, date, instructor: {
            ...snapshot.instructor,
            id: options.snapshotOwner ?? providerId,
            timezone: options.snapshotTimezone?.() ?? provider.timezone,
          },
          schedule: (await options.snapshotItems?.(date)) ?? [],
          requests: options.snapshotHasPendingRequests?.() ? snapshot.requests : [],
          email_deliveries: [],
        } });
      case "/api/coach/agenda":
        agendaRequests.push(request);
        return route.fulfill(await reply(date));
      case "/api/coach/clients":
        return route.fulfill({ json: finderClientList });
      case "/api/coach/availability/search": {
        finderRequests.push(request);
        const available_slots = options.finderSlotAvailable?.() ? [{
          start_iso: finderAppointment.start_time, end_iso: finderAppointment.end_time,
          display: "1:00 PM", travel_time_mins: 0, buffer_mins: 0, distance_miles: 0,
        }] : [];
        return route.fulfill({ json: {
          ...finderSearchResult(request), available_slots, empty_reason: available_slots.length ? null : "no_safe_slots",
        } });
      }
      case "/api/coach/calendar-connections/google":
        return route.fulfill({ json: { provider: "google", state: "disconnected" } });
      case "/api/coach/appointments/cancel-lesson/cancel":
      case "/api/coach/appointments/cancel-lesson/reschedule":
      case "/api/coach/appointments/cancel-lesson/reschedule/search":
        appointmentRequests.push(request);
        expect(await request.headerValue("x-expected-instructor-id")).toBe(encodeURIComponent(providerId));
        expect(await request.headerValue("x-csrf-protection")).toBe("1");
        expect(await request.headerValue("cookie")).toContain(cookie);
        if (options.mutateAppointment) return options.mutateAppointment(route);
        break;
      case "/api/coach/blockers":
      case "/api/coach/blockers/blocker-1":
        blockerRequests.push(request);
        expect(await request.headerValue("x-expected-instructor-id")).toBe(encodeURIComponent(providerId));
        expect(await request.headerValue("cookie")).toContain(cookie);
        if (request.method() === "GET") return route.fulfill({ json: await options.blockers?.() ?? [] });
        if (options.mutateBlocker) return options.mutateBlocker(route);
        break;
    }
    return route.fulfill({ status: 404, json: error("Route not mocked") });
  });
  return { agendaRequests, snapshotDates, blockerRequests, appointmentRequests, finderRequests };
}
