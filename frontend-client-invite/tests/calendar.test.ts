import assert from "node:assert/strict";
import test from "node:test";
import { trustedCalendarUrl, guardedGoogleCalendarUrl, fetchCalendarDownload } from "../src/api/calendar.js";

test("calendar paths use backend origin without duplicating API prefixes", () => {
  for (const base of ["https://api.example/api/public", "https://api.example/api/public/"]) {
    assert.equal(trustedCalendarUrl("/api/public/requests/token/calendar.ics", "ics", base, "https://ui.example/?invite=secret"), "https://api.example/api/public/requests/token/calendar.ics");
    assert.equal(trustedCalendarUrl("api/public/requests/token/calendar.ics", "apple", base, "https://ui.example"), "https://api.example/api/public/requests/token/calendar.ics");
  }
});

test("calendar links reject unsafe schemes, credentials and untrusted origins", () => {
  for (const value of ["javascript:alert(1)", "data:text/calendar,hello", "//evil.example/file", "https://api.example.evil/file", "https://user@api.example/file"]) {
    let rejected = false;
    try { trustedCalendarUrl(value, "ics", "https://api.example/api/public", "https://ui.example"); } catch { rejected = true; }
    assert.equal(rejected, true, value);
  }
  for (const value of ["http://calendar.google.com/calendar/render", "https://calendar.google.com.evil/calendar/render", "https://calendar.google.com:444/calendar/render", "https://calendar.google.com/other"]) {
    let rejected = false;
    try { trustedCalendarUrl(value, "google", "https://api.example", "https://ui.example"); } catch { rejected = true; }
    assert.equal(rejected, true, value);
  }
  assert.equal(trustedCalendarUrl("https://calendar.google.com/calendar/render?action=TEMPLATE", "google", "https://api.example", "https://ui.example"), "https://calendar.google.com/calendar/render?action=TEMPLATE");
});

test("guarded Google links send only a request token and occurrence dates to the API origin", () => {
  const dates = "20260829T173000Z/20260829T181500Z";
  const google = `https://calendar.google.com/calendar/render?action=TEMPLATE&dates=${encodeURIComponent(dates)}&location=Pool`;
  const guard = new URL(guardedGoogleCalendarUrl(google, "request:token", "http://127.0.0.1:3109/api/public", "http://127.0.0.1:3003/?invite_token=secret"));
  assert.equal(guard.origin, "http://127.0.0.1:3109");
  assert.equal(guard.pathname, "/api/public/lesson-requests/request%3Atoken/calendar/google");
  assert.deepEqual([...guard.searchParams], [["dates", dates]]);
  for (const base of ["/preview/api/public/", "https://ui.example/preview/api/public"]) {
    const prefixed = new URL(guardedGoogleCalendarUrl(google, "request-token", base, "https://ui.example/"));
    assert.equal(prefixed.origin, "https://ui.example");
    assert.equal(prefixed.pathname, "/preview/api/public/lesson-requests/request-token/calendar/google");
  }
  assert.throws(() => guardedGoogleCalendarUrl("https://calendar.google.com/calendar/render", "request-token", "/", "http://127.0.0.1:3003"));
});

test("download refuses HTTP errors and non-calendar payloads and suppresses referrers/redirects", async () => {
  const original = globalThis.fetch;
  try {
    const { signal } = new AbortController();
    for (const [status, contentType] of [[409, "text/calendar"], [200, "text/html"], [200, "text/calendar;charset=utf-8"]] as const) {
      globalThis.fetch = async (_url, init) => {
        assert.equal(init?.signal, signal);
        assert.equal(init?.referrerPolicy, "no-referrer");
        assert.equal(init?.redirect, "error");
        return new Response("BEGIN:VCALENDAR", { status, headers: { "content-type": contentType } });
      };
      let rejected = false;
      try { assert.equal(await (await fetchCalendarDownload("https://api.example/calendar", signal)).text(), "BEGIN:VCALENDAR"); } catch { rejected = true; }
      assert.equal(rejected, status !== 200 || contentType === "text/html");
    }
  } finally { globalThis.fetch = original; }
});
