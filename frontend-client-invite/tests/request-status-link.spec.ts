import { expect, test } from "@playwright/test";
import type { LessonRequest, RequestStatus } from "../src/api/types";
import { createConfirmedLesson, createRequestedLesson, schedulerSlots } from "../src/data/mockInvite";

const apiBase = "http://127.0.0.1:3109/api/public";
const token = "request / status token";
const request = { ...createRequestedLesson(schedulerSlots[0]), id: token };
const requestPath = `${apiBase}/lesson-requests/${encodeURIComponent(token)}`;
const link = `/#${new URLSearchParams({ request_token: token })}`;

for (const [status, heading] of [
  ["requested", "Request sent"],
  ["awaiting_alternatives", "Waiting for new times"],
  ["declined", "Request declined"],
  ["cancelled", "Appointment cancelled"],
  ["expired", "Request expired"],
] as const satisfies ReadonlyArray<readonly [RequestStatus, string]>) {
  test(`fresh status link opens ${status} and restores it on reload`, async ({ page }) => {
    const payload = status === "expired"
      ? { ...request, status, slot: { display: "Time unavailable" } }
      : { ...request, status };
    const paths: string[] = [];
    await page.route(`${apiBase}/**`, async (route) => {
      paths.push(route.request().url());
      return route.fulfill({ json: payload });
    });

    await page.goto(link);
    await expect(page.getByRole("heading", { name: heading, exact: true })).toBeVisible();
    await expect(page.getByLabel("Client name")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Add to calendar" })).toHaveCount(0);
    await expect(page.getByRole("group", { name: "Alternative appointment times" })).toHaveCount(0);
    if (status === "expired" || status === "declined" || status === "cancelled") {
      await expect(page.getByText("Ask your provider for a new scheduling link.")).toBeVisible();
    }
    if (status === "expired") {
      await expect(page.getByText(schedulerSlots[0].display)).toHaveCount(0);
      await expect(page.getByText("Time unavailable", { exact: true })).toHaveCount(0);
    }

    await page.reload();
    await expect(page.getByRole("heading", { name: heading, exact: true })).toBeVisible();
    expect(paths.length).toBeGreaterThanOrEqual(2);
    expect(paths.every((path) => path === requestPath)).toBe(true);
    expect(await page.evaluate(() => [localStorage.length, sessionStorage.length])).toEqual([0, 0]);
  });
}

test("a direct alternative link offers the current choices and submits the selected slot", async ({ page }) => {
  const selected = schedulerSlots[2];
  const available: LessonRequest = {
    ...request,
    status: "needs_new_times",
    alternative_slots: schedulerSlots.slice(1),
  };
  await page.route(requestPath, (route) => route.fulfill({ json: available }));
  await page.route(`${requestPath}/select-alternative`, (route) => {
    expect(route.request().postDataJSON()).toMatchObject({ slot_id: selected.id });
    return route.fulfill({ json: { ...request, slot: selected } });
  });

  await page.goto(link);
  const options = page.getByRole("group", { name: "Alternative appointment times" });
  await expect(options.getByRole("button")).toHaveCount(2);
  await expect(options).not.toContainText(/travel|buffer|distance/i);
  await options.getByRole("button").last().click();
  await expect(page.getByRole("heading", { name: "Request sent" })).toBeVisible();
  await expect(page.getByRole("status")).toContainText(selected.display);
  await expect(options).toHaveCount(0);
});

test("a direct confirmed link opens Google and downloads the request ICS", async ({ page }) => {
  const confirmation = createConfirmedLesson(schedulerSlots[0]);
  const dates = "20260829T173000Z/20260829T181500Z";
  confirmation.confirmation!.calendar_links.google = `https://calendar.google.com/calendar/render?action=TEMPLATE&dates=${encodeURIComponent(dates)}`;
  confirmation.confirmation!.calendar_links.google_events[0].url = confirmation.confirmation!.calendar_links.google;
  const ics = "/api/public/calendar/current-request.ics";
  confirmation.confirmation!.calendar_links.apple = ics;
  confirmation.confirmation!.calendar_links.ics = ics;
  await page.route(requestPath, (route) =>
    route.fulfill({ json: { ...confirmation, id: token } }),
  );
  await page.route(`http://127.0.0.1:3109${ics}`, (route) =>
    route.fulfill({ contentType: "text/calendar", body: "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n" }),
  );

  await page.goto(link);
  await page.getByRole("button", { name: "Add to calendar" }).click();
  const google = page.getByRole("link", { name: "Google Calendar" });
  await expect(google).toHaveAttribute("rel", "noopener noreferrer");
  await expect(google).toHaveAttribute("href", `${requestPath}/calendar/google?dates=${encodeURIComponent(dates)}`);
  const downloadPromise = page.waitForEvent("download");
  await page.getByRole("button", { name: "Download .ics" }).click();
  expect((await downloadPromise).suggestedFilename()).toBe("dayweave-appointments.ics");
});

for (const reason of ["invalid", "revoked"]) {
  test(`shows neutral recovery for a status link with a token marked ${reason}`, async ({ page }) => {
    let inviteReads = 0;
    await page.route(`${apiBase}/client-invites/**`, (route) => {
      inviteReads++;
      return route.abort();
    });
    await page.route(requestPath, (route) =>
      route.fulfill({ status: 404, json: { error: {
        code: "LESSON_REQUEST_NOT_FOUND", message: "Private upstream detail",
      } } }),
    );
    await page.goto(link.replace("/#", "/?invite_token=other-invite#"));
    await expect(page.getByRole("heading", { name: "Request unavailable" })).toBeVisible();
    await expect(page).toHaveURL(link);
    await expect(page.getByText(/private upstream detail|other-invite|request \/ status token/i)).toHaveCount(0);
    expect(inviteReads).toBe(0);
  });
}

test("opening a second status fragment in the same tab loads that request", async ({ page }) => {
  await page.route(requestPath, (route) => route.fulfill({ json: request }));
  await page.route(`${apiBase}/lesson-requests/next-token`, (route) =>
    route.fulfill({ json: { ...request, id: "next-token", status: "declined" } }),
  );
  await page.goto(link);
  await expect(page.getByRole("heading", { name: "Request sent" })).toBeVisible();
  await page.goto("/#request_token=next-token");
  await expect(page.getByRole("heading", { name: "Request declined" })).toBeVisible();
});

test("a direct pending link rechecks at the server deadline without an invite", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-08-27T12:00:00Z") });
  let shouldExpire = false;
  await page.route(requestPath, (route) =>
    route.fulfill({ json: shouldExpire
      ? { ...request, status: "expired", slot: { display: "Time unavailable" }, requested_at_iso: null, refresh_in_ms: null }
      : { ...request, refresh_in_ms: 60_000 } }),
  );

  await page.goto(link);
  await expect(page.getByRole("heading", { name: "Request sent" })).toBeVisible();
  shouldExpire = true;
  await page.clock.fastForward(61_000);
  await expect(page.getByRole("heading", { name: "Request expired" })).toBeVisible();
  await expect(page.getByText(schedulerSlots[0].display)).toHaveCount(0);
  await expect(page.getByText("Ask your provider for a new scheduling link.")).toBeVisible();
});
