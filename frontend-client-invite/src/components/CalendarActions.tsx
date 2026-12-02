import { useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { CalendarIcon, DownloadIcon } from "@radix-ui/react-icons";
import type { LessonConfirmation } from "../api/types";
import { fetchCalendarDownload, guardedGoogleCalendarUrl, trustedCalendarUrl } from "../api/calendar";
import { formatCalendarDateTime } from "./ConfirmedOccurrences";

type CalendarActionsProps = {
  confirmation: LessonConfirmation;
  checkingStatus: boolean;
  requestToken?: string;
};

export function CalendarActions({ confirmation, checkingStatus, requestToken }: CalendarActionsProps) {
  const [showOccurrences, setShowOccurrences] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const activeDownload = useRef<AbortController | null>(null);
  const links = confirmation.calendar_links;
  const apiBase = import.meta.env.VITE_CLIENT_INVITE_API_URL?.trim() ?? "";
  const documentUrl = window.location.href;

  // Invalidate the old download during commit, before a pending result can save.
  useLayoutEffect(() => {
    setDownloading(false);
    setError(null);
    return () => {
      activeDownload.current?.abort();
      activeDownload.current = null;
    };
  }, [checkingStatus, confirmation, requestToken]);

  const googleHref = (value: string) => {
    if (checkingStatus) return undefined;
    try {
      if (requestToken !== undefined) {
        return guardedGoogleCalendarUrl(value, requestToken, apiBase, documentUrl);
      }
      if (!apiBase) return trustedCalendarUrl(value, "google", apiBase, documentUrl);
    } catch {
      return undefined;
    }
  };

  const download = async (provider: "apple" | "ics") => {
    if (checkingStatus || activeDownload.current) return;
    const controller = new AbortController();
    activeDownload.current = controller;
    setError(null);
    setDownloading(true);
    try {
      const url = trustedCalendarUrl(links[provider], provider, apiBase, documentUrl);
      const blob = await fetchCalendarDownload(url, controller.signal);
      if (activeDownload.current !== controller || controller.signal.aborted) return;

      const downloadUrl = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = downloadUrl;
      anchor.download = "dayweave-appointments.ics";
      anchor.rel = "noreferrer noopener";
      document.body.append(anchor);
      anchor.click();
      anchor.remove();
      window.setTimeout(() => URL.revokeObjectURL(downloadUrl), 1000);
    } catch (cause) {
      if (activeDownload.current === controller) {
        setError(cause instanceof Error ? cause.message : "Calendar download failed.");
      }
    } finally {
      if (activeDownload.current === controller) {
        activeDownload.current = null;
        setDownloading(false);
      }
    }
  };

  const events = links.google_events ?? [];
  return <>
    <div className="calendar-button-row" aria-label="Add confirmed appointment to calendar">
      {events.length > 1 ? (
        <button
          className="calendar-save-button"
          type="button"
          disabled={checkingStatus}
          aria-expanded={showOccurrences}
          onClick={() => setShowOccurrences(!showOccurrences)}
        >
          <span className="calendar-mark google" aria-hidden="true">G</span>Google Calendar
        </button>
      ) : (
        <GoogleCalendarLink className="calendar-save-button" href={googleHref(events[0]?.url ?? links.google)}>
          <span className="calendar-mark google" aria-hidden="true">G</span>Google Calendar
        </GoogleCalendarLink>
      )}
      <button className="calendar-save-button" type="button" disabled={checkingStatus || downloading} onClick={() => void download("apple")}>
        <span className="calendar-mark apple"><CalendarIcon /></span>Apple Calendar
      </button>
      <button className="calendar-save-button wide" type="button" disabled={checkingStatus || downloading} onClick={() => void download("ics")}>
        <span className="calendar-mark ics"><DownloadIcon /></span>{downloading ? "Downloading" : "Download .ics"}
      </button>
    </div>
    {showOccurrences && events.length > 1 && (
      <ul aria-label="Google Calendar occurrences">
        {events.map((event) => (
          <li key={event.start_iso}>
            <GoogleCalendarLink href={googleHref(event.url)}>{formatCalendarDateTime(event.start_iso)}</GoogleCalendarLink>
          </li>
        ))}
      </ul>
    )}
    {error && <p role="alert" className="error-strip">{error}</p>}
    <p className="calendar-handoff-note">Calendar entries are snapshots. Save each Google occurrence or import the downloaded file in your calendar.</p>
  </>;
}

function GoogleCalendarLink({ href, className, children }: { href?: string; className?: string; children: ReactNode }) {
  return (
    <a className={className} href={href} role="link" target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer" aria-disabled={!href}>
      {children}
    </a>
  );
}
