import { expect, type Page, type Request, type Route, test } from "@playwright/test";
import { providerConfiguration, snapshot } from "../src/api/mockData";
import type { Client, ClientInvite, CoachEmailDelivery } from "../src/api/types";
import { agendaResponse } from "./agenda-fixture";
import { finderClientList, finderSearchResult } from "./finder-fixture";

const invitePath = "/api/coach/invites";
const firstOwner = "test_provider /+%é";
const secondOwner = "test_provider_two";
const now = new Date("2026-08-27T17:00:00Z");
const client = { ...snapshot.clients[0], id: "client_example", name: "Example Client" };

test("creates and copies links on mobile, shows history, and confirmation-gates idempotent revoke", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 568 });
  await page.clock.install({ time: now });
  await page.addInitScript(() => {
    const copied: string[] = [];
    Reflect.set(window, "copiedInvites", copied);
    Object.defineProperty(navigator, "clipboard", {
      value: { write: async ([item]: ClipboardItem[]) => {
        if (Reflect.get(window, "blockInviteCopy")) throw new Error("Clipboard denied");
        copied.push(await (await item.getType("text/plain")).text());
      } },
    });
  });
  const session = deferred();
  const created = invite("new /+%", { share_url: "http://127.0.0.1:3001/?invite_token=new%20%2F%2B%25" });
  const associated = invite("associated", { client_id: client.id, client_name: client.name });
  let history = [
    invite("previously-revoked", { client_name: "Former client", status: "revoked", revoked_at: now.toISOString() }),
    invite("past-expiry", { client_name: "Expired client", expires_at: "2026-08-27T16:59:00Z" }),
    invite("missing-origin", { client_name: "Origin unavailable", share_url: null }),
    invite("expires-soon", { client_name: "Until expiry", expires_at: "2026-08-27T17:01:00Z" }),
  ];
  const revoked: ClientInvite = { ...created, status: "revoked", share_url: null, revoked_at: now.toISOString() };
  let revokeCalls = 0;
  const firstRevoke = deferred();
  const api = await mockProvider(page, async (route) => {
    const request = route.request();
    if (request.method() === "GET") return route.fulfill({ json: { invites: history } });
    expect(await request.headerValue("x-csrf-protection")).toBe("1");
    if (new URL(request.url()).pathname === invitePath) {
      const result = request.postDataJSON().client_id ? associated : created;
      history = [result, ...history];
      return route.fulfill({ status: 201, json: result });
    }
    expect(new URL(request.url()).pathname).toBe(`${invitePath}/${encodeURIComponent(created.id)}/revoke`);
    expect(request.postDataJSON()).toEqual({});
    revokeCalls++;
    if (revokeCalls === 1) {
      await firstRevoke.promise;
      return route.abort();
    }
    history = history.map((item) => item.id === revoked.id ? revoked : item);
    return route.fulfill({ json: revoked });
  }, { session: session.promise });

  await page.goto("/");
  await expect(page.getByRole("heading", { name: "Checking your session…" })).toBeVisible();
  await expect(invitePanel(page)).toHaveCount(0);
  expect(api.requests).toHaveLength(0);
  session.release();
  await expect(page.getByRole("region", { name: "Today schedule" })).toBeVisible();
  expect(api.requests).toHaveLength(0);
  await openClients(page);
  const panel = invitePanel(page);
  const picker = panel.getByLabel("Invite for");
  const create = panel.getByRole("button", { name: "Create link" });
  await expect(picker).toHaveValue("");
  await expect(picker.getByRole("option")).toHaveText(["New client", client.name]);
  await expect(inviteRow(page, "Former client").getByText("Revoked", { exact: true })).toBeVisible();
  expect(await api.requests[0].headerValue("x-expected-instructor-id")).toBe(encodeURIComponent(firstOwner));
  await expect(inviteRow(page, "Expired client").getByText("Expired", { exact: true })).toBeVisible();
  await expect(inviteRow(page, "Origin unavailable")).toContainText("Share link unavailable.");
  for (const name of ["Former client", "Expired client", "Origin unavailable"]) {
    await expect(inviteRow(page, name).getByRole("button", { name: "Copy link" })).toHaveCount(0);
  }
  const expiring = inviteRow(page, "Until expiry");
  await expect(expiring.getByRole("button", { name: "Copy link" })).toBeEnabled();
  const findTime = page.getByRole("button", { name: "Find new time" });
  await findTime.focus();
  await page.clock.fastForward(61_000);
  await expect(expiring.getByText("Expired", { exact: true })).toBeVisible();
  await expect(expiring.getByRole("button")).toHaveCount(0);
  await expect(findTime).toBeFocused();

  await create.click();
  const newInvite = inviteRow(page, "New client");
  await expect(newInvite.getByText("Active", { exact: true })).toBeVisible();
  await expect(newInvite.locator("time").first()).toHaveAttribute("datetime", created.created_at);
  await expect(newInvite.locator("time").last()).toHaveAttribute("datetime", created.expires_at);
  await picker.selectOption(client.id);
  await create.click();
  await expect(inviteRow(page, client.name)).toBeVisible();
  expect(api.requests.slice(1).map((request) => request.postDataJSON())).toEqual([
    { client_id: null }, { client_id: client.id },
  ]);
  expect(await page.evaluate(() => Reflect.get(window, "copiedInvites"))).toEqual([]);
  await expect(panel.locator("a")).toHaveCount(0);
  await expect(panel).not.toContainText("invite_token=");

  const copy = newInvite.getByRole("button", { name: "Copy link" });
  const providerUrl = page.url();
  await page.evaluate(() => Reflect.set(window, "blockInviteCopy", true));
  await copy.click();
  await expect(newInvite.getByRole("alert")).toContainText("Couldn’t copy the link");
  await page.evaluate(() => Reflect.set(window, "blockInviteCopy", false));
  await copy.click();
  await expect(newInvite.getByRole("status")).toHaveText("Invite link copied.");
  expect(await page.evaluate(() => Reflect.get(window, "copiedInvites"))).toEqual([created.share_url]);
  await expect(page).toHaveURL(providerUrl);

  const revoke = newInvite.getByRole("button", { name: "Revoke", exact: true });
  await revoke.click();
  const confirmation = newInvite.getByRole("group", { name: "Confirm revocation" });
  const cancel = confirmation.getByRole("button", { name: "Cancel" });
  const confirm = confirmation.getByRole("button", { name: "Revoke invite" });
  await expect(cancel).toBeFocused();
  await expect(confirmation).toContainText("This link will stop working immediately.");
  for (const control of [picker, create, cancel, confirm]) {
    const bounds = await control.boundingBox();
    expect(bounds?.height).toBeGreaterThanOrEqual(44);
    expect((bounds?.x ?? 0) + (bounds?.width ?? 0)).toBeLessThanOrEqual(320);
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);
  await page.keyboard.press("Escape");
  await expect(revoke).toBeFocused();
  expect(revokeCalls).toBe(0);
  await revoke.click();
  await confirm.click();
  await expect(confirm).toBeDisabled();
  await confirm.evaluate((button: HTMLButtonElement) => button.click());
  await expect.poll(() => revokeCalls).toBe(1);
  firstRevoke.release();
  await expect(newInvite.getByRole("alert")).toContainText("Couldn’t confirm revocation");
  await expect(newInvite.getByRole("button", { name: "Copy link" })).toHaveCount(0);
  await confirm.click();
  await expect(newInvite.getByText("Revoked", { exact: true })).toBeVisible();
  await expect(newInvite.getByRole("button")).toHaveCount(0);
  expect(revokeCalls).toBe(2);
});

test("New client stays keyboard-accessible when invites load and expire", async ({ page }) => {
  await page.clock.install({ time: now });
  const loading = deferred();
  const expiring = invite("topbar-focus", { client_name: "Expiring invite", expires_at: "2026-08-27T17:01:00Z" });
  await mockProvider(page, async (route) => {
    await loading.promise;
    return route.fulfill({ json: { invites: [expiring] } });
  });
  await page.goto("/");
  await openClients(page);

  const newClient = page.getByRole("button", { name: "New client", exact: true });
  const tabToNewClient = async () => {
    await page.locator(".topbar .request-pill").focus();
    await page.keyboard.press("Tab");
    await expect(newClient).toBeFocused();
  };
  const row = inviteRow(page, "Expiring invite");
  await expect(invitePanel(page).getByRole("status")).toHaveText("Loading invites…");
  await tabToNewClient();
  loading.release();
  await expect(row.getByText("Active", { exact: true })).toBeVisible();
  await expect(newClient).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("heading", { name: "Availability finder" })).toBeVisible();

  await openClients(page);
  await expect(row.getByText("Active", { exact: true })).toBeVisible();
  await tabToNewClient();
  await page.clock.fastForward(61_000);
  await expect(row.getByText("Expired", { exact: true })).toBeVisible();
  await expect(newClient).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("heading", { name: "Availability finder" })).toBeVisible();
});

test("emails a saved client's invite with one retry key and shows actual delivery status", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 568 });
  await page.clock.setFixedTime(now);
  const saved = invite("saved /+%", { client_id: client.id, client_name: client.name });
  const pending = deferred();
  const keys: string[] = [];
  await mockProvider(page, async (route) => {
    const request = route.request();
    if (request.method() === "GET") return route.fulfill({ json: { invites: [saved, invite("new-client")] } });
    expect(new URL(request.url()).pathname).toBe(`${invitePath}/${encodeURIComponent(saved.id)}/notifications`);
    expect(await request.headerValue("x-expected-instructor-id")).toBe(encodeURIComponent(firstOwner));
    expect(await request.headerValue("x-csrf-protection")).toBe("1");
    expect(request.postData()).toBeNull();
    const key = await request.headerValue("idempotency-key");
    expect(key).toMatch(/^invite-email-[a-f0-9]{64}$/);
    keys.push(key!);
    if (keys.length === 1) {
      await pending.promise;
      return route.abort();
    }
    return route.fulfill({ status: 202, json: { email_delivery: {
      id: "invite-delivery", kind: "invite", status: keys.length === 2 ? "queued" : "accepted",
      updated_at: now.toISOString(), client_id: client.id, client_name: client.name,
      issue: null, source_state: "active", can_resend: false, can_edit_contact: false,
    } } });
  });

  await page.goto("/");
  await openClients(page);
  const row = inviteRow(page, client.name);
  const email = row.getByRole("button", { name: "Email invite" });
  await expect(email).toBeEnabled();
  const bounds = await email.boundingBox();
  expect(bounds?.height).toBeGreaterThanOrEqual(44);
  expect((bounds?.x ?? 0) + (bounds?.width ?? 0)).toBeLessThanOrEqual(320);
  await expect(inviteRow(page, "New client").getByRole("button", { name: "Email invite" })).toHaveCount(0);
  await email.click();
  await expect(email).toBeDisabled();
  await expect(row.getByRole("status")).toContainText("Queuing invite email");
  pending.release();
  await expect(row.getByRole("alert")).toContainText("Couldn’t confirm the invite email");
  await email.click();
  await expect(row.getByRole("status")).toContainText("Queued to send.");
  await expect(row.getByRole("status")).toBeFocused();
  await page.reload();
  await openClients(page);
  await email.click();
  await expect(row.getByRole("status")).toContainText("Accepted by email service.");
  expect(keys).toHaveLength(3);
  expect(new Set(keys).size).toBe(1);
});

test("shows late invite email recovery in Requests after leaving Clients", async ({ page }) => {
  await page.clock.setFixedTime(now);
  const saved = invite("saved-missing-address", { client_id: client.id, client_name: client.name });
  const skipped: CoachEmailDelivery = {
    id: "late-invite", kind: "invite", status: "skipped", updated_at: now.toISOString(),
    client_id: client.id, client_name: client.name, issue: "missing_address",
    source_state: "active", can_resend: false, can_edit_contact: true,
  };
  const pending = deferred();
  await mockProvider(page, async (route) => {
    if (route.request().method() === "GET") return route.fulfill({ json: { invites: [saved] } });
    await pending.promise;
    return route.fulfill({ status: 202, json: { email_delivery: skipped } });
  });
  await page.goto("/");
  await openClients(page);
  const row = inviteRow(page, client.name);
  await row.getByRole("button", { name: "Email invite" }).click();
  await expect(row.getByRole("status")).toContainText("Queuing invite email");
  await page.getByRole("button", { name: "Requests", exact: true }).click();
  const delivery = page.getByRole("region", { name: "Email delivery" })
    .getByRole("article", { name: client.name });
  await expect(delivery).toHaveCount(0);
  pending.release();
  await expect(delivery).toContainText("Not sent");
  await expect(delivery.getByLabel("Corrected email address")).toBeVisible();
  await page.route("**/api/coach/email-deliveries", (route) =>
    route.fulfill({ json: [{ ...skipped, can_edit_contact: false }] }),
  );
  await page.getByRole("button", { name: "Refresh delivery status" }).click();
  await expect(delivery.getByLabel("Corrected email address")).toHaveCount(0);
  await expect(delivery).toContainText("contact editing is unavailable");
});

for (const { status, code, message } of [
  { status: 401, code: "INVALID_AUTH_TOKEN", message: "Your session expired." },
  { status: 409, code: "CALENDAR_CONNECTION_OWNER_CHANGED", message: "Your signed-in provider changed." },
]) {
  test(`late invite email response clears the protected workspace on ${code}`, async ({ page }) => {
    await page.clock.setFixedTime(now);
    const saved = invite("authorization-changed", { client_id: client.id, client_name: client.name });
    const pending = deferred();
    await mockProvider(page, async (route) => {
      if (route.request().method() === "GET") return route.fulfill({ json: { invites: [saved] } });
      await pending.promise;
      return route.fulfill({ status, json: apiError(code) });
    });
    await page.goto("/");
    await openClients(page);
    const row = inviteRow(page, client.name);
    await row.getByRole("button", { name: "Email invite" }).click();
    await expect(row.getByRole("status")).toContainText("Queuing invite email");
    await page.getByRole("button", { name: "Requests", exact: true }).click();
    const delivery = page.getByRole("region", { name: "Email delivery" });
    await expect(delivery).toBeVisible();
    pending.release();
    await expect(page.getByRole("alert")).toContainText(message);
    await expect(delivery).toHaveCount(0);
  });
}

test("a missing share origin leaves existing invites revocable", async ({ page }) => {
  await page.clock.setFixedTime(now);
  const existing = invite("no-origin", { client_name: "Existing invite", share_url: null });
  await mockProvider(page, (route) => {
    const path = new URL(route.request().url()).pathname;
    if (route.request().method() === "GET") return route.fulfill({ json: { invites: [existing] } });
    if (path === invitePath) return route.fulfill({ status: 503, json: apiError("INVITE_LINK_UNAVAILABLE") });
    return route.fulfill({ json: { ...existing, status: "revoked", revoked_at: now.toISOString() } });
  });
  await page.goto("/");
  await openClients(page);

  const panel = invitePanel(page);
  await panel.getByRole("button", { name: "Create link" }).click();
  await expect(panel.getByRole("alert")).toContainText("Invite sharing is temporarily unavailable.");
  const row = inviteRow(page, "Existing invite");
  await expect(row.getByRole("button", { name: "Copy link" })).toHaveCount(0);
  await row.getByRole("button", { name: "Revoke", exact: true }).click();
  await row.getByRole("button", { name: "Revoke invite" }).click();
  await expect(row.getByText("Revoked", { exact: true })).toBeVisible();
});

test("requires a successful refresh before another create after a lost response", async ({ page }) => {
  await page.clock.setFixedTime(now);
  const firstCreate = deferred();
  const recovered = invite("recovered");
  let reads = 0;
  const api = await mockProvider(page, async (route) => {
    if (route.request().method() === "POST") {
      await firstCreate.promise;
      return route.abort();
    }
    reads++;
    if (reads === 1 || reads === 3) return route.fulfill({ status: 503, json: apiError("UNAVAILABLE") });
    return route.fulfill({ json: { invites: reads === 2 ? [] : [recovered] } });
  }, { clients: [] });

  await page.goto("/");
  await openClients(page);
  const panel = invitePanel(page);
  const create = panel.getByRole("button", { name: "Create link" });
  const refresh = panel.getByRole("button", { name: "Refresh invites" });
  await expect(page.getByText("No clients yet.")).toBeVisible();
  await expect(panel.getByRole("alert")).toContainText("Couldn’t load invites");
  await expect(create).toBeDisabled();
  await refresh.click();
  await expect(panel.getByText("No invites yet.")).toBeVisible();
  await create.click();
  await expect(create).toBeDisabled();
  await panel.locator("form").evaluate((form) => form.dispatchEvent(new Event("submit", { cancelable: true })));
  firstCreate.release();
  await expect(panel.getByRole("alert")).toContainText("Refresh invites and check the list before creating another link.");
  await expect(create).toBeDisabled();
  await refresh.click();
  await expect(panel.getByRole("alert")).toContainText("Couldn’t refresh invites");
  await expect(create).toBeDisabled();
  await refresh.click();
  await expect(inviteRow(page, "New client").getByRole("button", { name: "Copy link" })).toBeEnabled();
  await expect(create).toBeEnabled();
  expect(api.requests.map((request) => request.method())).toEqual(["GET", "GET", "POST", "GET", "GET"]);
});

test("ignores stale navigation reads and hydrates after a previous visit's pending write", async ({ page }) => {
  await page.clock.setFixedTime(now);
  const firstRead = deferred();
  const pendingWrite = deferred();
  const fresh = invite("fresh", { client_name: "Current list" });
  const created = invite("created");
  let reads = 0;
  const api = await mockProvider(page, async (route) => {
    if (route.request().method() === "POST") {
      await pendingWrite.promise;
      return route.fulfill({ status: 201, json: { ...created, client_name: "Previous visit write" } });
    }
    reads++;
    if (reads === 1) {
      await firstRead.promise;
      return route.fulfill({ json: { invites: [invite("stale", { client_name: "Previous visit list" })] } });
    }
    return route.fulfill({ json: { invites: reads === 2 ? [fresh] : [created, fresh] } });
  });
  await page.goto("/");
  await openClients(page);
  await expect.poll(() => api.requests.length).toBe(1);
  const firstResponse = page.waitForEvent("response", { predicate: (response) => response.request() === api.requests[0] });
  await page.getByRole("button", { name: "Schedule", exact: true }).click();
  await openClients(page);
  await expect(inviteRow(page, "Current list")).toBeVisible();
  firstRead.release();
  await (await firstResponse).finished();
  await expect(invitePanel(page).getByRole("listitem")).toHaveCount(1);
  await expect(inviteRow(page, "Previous visit list")).toHaveCount(0);

  const create = invitePanel(page).getByRole("button", { name: "Create link" });
  await create.click();
  await expect.poll(() => api.requests.length).toBe(3);
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await openClients(page);
  await expect(create).toBeDisabled();
  expect(reads).toBe(2);
  pendingWrite.release();
  await expect(inviteRow(page, "New client")).toBeVisible();
  await expect(inviteRow(page, "Previous visit write")).toHaveCount(0);
  expect(api.requests.map((request) => request.method())).toEqual(["GET", "GET", "POST", "GET"]);
});

test("copy verifies the current invite and never writes a revoked link", async ({ page }) => {
  await page.clock.setFixedTime(now);
  await forbidClipboardWrites(page);
  const active = invite("active-to-revoked", { client_name: "Client with a stale link" });
  let reads = 0;
  const api = await mockProvider(page, (route) => {
    const latest = reads++ === 0
      ? active
      : { ...active, share_url: null, status: "revoked", revoked_at: now.toISOString() };
    return route.fulfill({ json: { invites: [latest] } });
  });
  await page.goto("/");
  await openClients(page);
  const row = inviteRow(page, "Client with a stale link");
  await row.getByRole("button", { name: "Copy link" }).click();
  await expect(row.getByText("Revoked", { exact: true })).toBeVisible();
  await expect(row.getByRole("button", { name: "Copy link" })).toHaveCount(0);
  await expect(invitePanel(page).getByRole("alert")).toContainText("This invite’s share link is unavailable.");
  expect(api.requests.map((request) => request.method())).toEqual(["GET", "GET"]);
  expect(await page.evaluate(() => Reflect.get(window, "clipboardWrites"))).toBe(0);
});

test("clears protected invites on sign-out and on an expected-owner conflict", async ({ page }) => {
  await page.clock.setFixedTime(now);
  await forbidClipboardWrites(page);
  const oldRead = deferred();
  const api = await mockProvider(page, async (route, owner) => {
    if (owner === firstOwner) await oldRead.promise;
    const name = owner === firstOwner ? "First account invite" : "Second account invite";
    return route.fulfill({ json: { invites: [invite(owner, { client_name: name })] } });
  });
  await page.goto("/");
  await openClients(page);
  await expect.poll(() => api.requests.length).toBe(1);
  const oldResponse = page.waitForEvent("response", { predicate: (response) => response.request() === api.requests[0] });
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await page.getByRole("button", { name: "Sign out", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Dayweave locked" })).toBeVisible();
  await expect(invitePanel(page)).toHaveCount(0);

  api.changeOwner(secondOwner);
  await page.getByLabel("Email").fill("coach@example.test");
  await page.getByLabel("Password").fill("synthetic-password");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await openClients(page);
  await expect(inviteRow(page, "Second account invite")).toBeVisible();
  oldRead.release();
  await (await oldResponse).finished();
  await expect(inviteRow(page, "First account invite")).toHaveCount(0);
  expect(await api.requests[1].headerValue("x-expected-instructor-id")).toBe(secondOwner);

  api.changeOwner(firstOwner);
  await inviteRow(page, "Second account invite").getByRole("button", { name: "Copy link" }).click();
  await expect(page.getByRole("alert")).toContainText("Your signed-in provider changed");
  await expect(invitePanel(page)).toHaveCount(0);
  expect(await page.evaluate(() => Reflect.get(window, "clipboardWrites"))).toBe(0);
  await page.getByRole("button", { name: "Retry session check" }).click();
  await expect(inviteRow(page, "First account invite")).toBeVisible();
  await expect(inviteRow(page, "Second account invite")).toHaveCount(0);
});

function invite(id: string, overrides: Partial<ClientInvite> = {}): ClientInvite {
  return {
    id, client_id: null, client_name: null,
    share_url: `https://client.example.test/?invite_token=${encodeURIComponent(id)}`,
    status: "active", created_at: "2026-08-27T16:00:00Z", expires_at: "2026-09-03T17:00:00Z", revoked_at: null,
    ...overrides,
  };
}

function invitePanel(page: Page) {
  return page.getByRole("region", { name: "Invite a client" });
}

function inviteRow(page: Page, name: string) {
  return invitePanel(page).getByRole("listitem").filter({ has: page.getByRole("heading", { name, exact: true }) });
}

async function openClients(page: Page) {
  await page.getByRole("button", { name: "Clients", exact: true }).click();
}

async function forbidClipboardWrites(page: Page) {
  await page.addInitScript(() => {
    Reflect.set(window, "clipboardWrites", 0);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: async () => { Reflect.set(window, "clipboardWrites", 1); } },
    });
  });
}

function deferred() {
  let release!: () => void;
  const promise = new Promise<void>((resolve) => { release = resolve; });
  return { promise, release };
}

function apiError(code: string) {
  return { error: { code, message: "Synthetic API error" } };
}

async function mockProvider(
  page: Page,
  respondToInvite: (route: Route, owner: string) => Promise<void>,
  options: { session?: Promise<void>; clients?: Client[] } = {},
) {
  const requests: Request[] = [];
  const clients = options.clients ?? [client];
  let owner = firstOwner;
  let signedIn = true;
  const session = () => ({
    authenticated: true, coach: { instructor_id: owner, display_name: "Example Provider" },
    expires_at: "2026-09-03T17:00:00Z",
  });

  await page.route((url) => url.pathname.startsWith("/api/"), async (route) => {
    const request = route.request();
    const { pathname, searchParams } = new URL(request.url());
    if (pathname === "/api/auth/coach/session") {
      await options.session;
      if (signedIn) return route.fulfill({ json: session() });
    }
    if (pathname === "/api/auth/coach/sign-in") {
      signedIn = true;
      return route.fulfill({ json: session() });
    }
    if (pathname === "/api/auth/coach/sign-out") {
      signedIn = false;
      return route.fulfill({ status: 204 });
    }
    if (!signedIn) return route.fulfill({ status: 401, json: apiError("AUTHENTICATION_REQUIRED") });
    if (pathname === invitePath || pathname.startsWith(`${invitePath}/`)) {
      requests.push(request);
      const expected = await request.headerValue("x-expected-instructor-id");
      if (expected !== encodeURIComponent(owner)) {
        return route.fulfill({ status: 409, json: apiError("CALENDAR_CONNECTION_OWNER_CHANGED") });
      }
      return respondToInvite(route, owner);
    }

    const date = searchParams.get("date") ?? "2026-08-27";
    const data: Record<string, unknown> = {
      "/api/coach/provider": { ...providerConfiguration, id: owner },
      "/api/coach/command-center/snapshot": { ...snapshot, date, instructor: { ...snapshot.instructor, id: owner }, clients },
      "/api/coach/agenda": agendaResponse({ instructor_id: owner, date }),
      "/api/coach/clients": { clients: clients.map((item) => ({ ...finderClientList.clients[0], id: item.id, name: item.name })) },
      "/api/coach/calendar-connections/google": { provider: "google", state: "disconnected" },
    };
    if (pathname === "/api/coach/availability/search") {
      return route.fulfill({ json: { ...finderSearchResult(request), available_slots: [] } });
    }
    if (pathname in data) return route.fulfill({ json: data[pathname] });
    return route.fulfill({ status: 404, json: apiError("UNEXPECTED_ROUTE") });
  });

  return { requests, changeOwner: (id: string) => { owner = id; } };
}
