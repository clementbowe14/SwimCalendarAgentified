export function trustedCalendarUrl(value: string, provider: "google" | "apple" | "ics", apiBase: string, documentUrl: string): string {
  if (!value.trim()) throw new Error("Calendar link is unavailable.");
  const backendOrigin = calendarBackendOrigin(apiBase, documentUrl);
  const url = new URL(value, `${backendOrigin}/`);
  if (url.username || url.password || !["https:", "http:"].includes(url.protocol)) throw new Error("Calendar link is unavailable.");
  if (provider === "google") {
    if (url.protocol !== "https:" || url.hostname !== "calendar.google.com" || url.port || !url.pathname.startsWith("/calendar/")) throw new Error("Calendar link is unavailable.");
  } else if (url.origin !== backendOrigin) throw new Error("Calendar download is unavailable.");
  return url.href;
}

export function guardedGoogleCalendarUrl(value: string, requestToken: string, apiBase: string, documentUrl: string): string {
  const googleUrl = new URL(trustedCalendarUrl(value, "google", apiBase, documentUrl));
  const dates = googleUrl.searchParams.get("dates");
  if (!requestToken || !dates || !/^\d{8}T\d{6}Z\/\d{8}T\d{6}Z$/.test(dates)) throw new Error("Calendar link is unavailable.");
  const base = apiBase.replace(/\/+$/, "");
  const url = new URL(`${base}/lesson-requests/${encodeURIComponent(requestToken)}/calendar/google`, documentUrl);
  if (url.username || url.password || !["https:", "http:"].includes(url.protocol)) throw new Error("Calendar link is unavailable.");
  url.searchParams.set("dates", dates);
  return url.href;
}

function calendarBackendOrigin(apiBase: string, documentUrl: string): string {
  return new URL(apiBase || "/", documentUrl).origin;
}

export async function fetchCalendarDownload(url: string, signal?: AbortSignal): Promise<Blob> {
  const response = await fetch(url, { signal, referrerPolicy: "no-referrer", redirect: "error", credentials: "omit", cache: "no-store" });
  if (!response.ok || response.headers.get("content-type")?.split(";")[0].trim().toLowerCase() !== "text/calendar") throw new Error("Calendar download failed. Please refresh and try again.");
  return response.blob();
}
