import { CalendarIcon, ChatBubbleIcon, CheckCircledIcon, ClockIcon } from "@radix-ui/react-icons";
import type { LessonRequest } from "../api/types";
import { SectionCard } from "../components/SectionCard";
import { NotificationDelivery } from "../components/NotificationDelivery";
import { ConfirmedOccurrences } from "../components/ConfirmedOccurrences";

type LessonRequestStatusScreenProps = {
  lessonRequest: LessonRequest;
  instructorName: string;
  onRefreshStatus: () => void;
  onSelectAlternative: (slotId: string) => void;
  onFindNewTimes: () => void;
  onCalendar: () => void;
  checkingStatus: boolean;
};

export function LessonRequestStatusScreen({
  lessonRequest,
  instructorName,
  onRefreshStatus,
  onSelectAlternative,
  onFindNewTimes,
  onCalendar,
  checkingStatus,
}: LessonRequestStatusScreenProps) {
  const confirmed = lessonRequest.status === "confirmed";
  const calendarAvailable = confirmed && Boolean(lessonRequest.confirmation);
  const needsNewTimes = lessonRequest.status === "needs_new_times";
  const expired = lessonRequest.status === "expired";
  const hasAlternatives = needsNewTimes && lessonRequest.alternative_slots.length > 0;
  const newTimesTitle = hasAlternatives ? "Choose a new time" : "Waiting for new times";
  const newTimesCopy = hasAlternatives
    ? `Choose a time for ${instructorName} to confirm. Someone else may book it first.`
    : "No new appointment times to choose from right now. Refresh status to check for updates.";
  const refreshLabel = confirmed || needsNewTimes ? "Refresh status" : "Check confirmation";
  const refreshButton = (
    <button className="primary-button" type="button" onClick={onRefreshStatus} disabled={checkingStatus}>
      {checkingStatus ? (needsNewTimes ? "Updating status" : "Checking status") : refreshLabel}
    </button>
  );

  return (
    <div className="screen-stack request-screen">
      <SectionCard eyebrow="Appointment request" title={confirmed ? "Appointment confirmed" : needsNewTimes ? newTimesTitle : expired ? "Request expired" : "Request sent"}>
        <div
          className={confirmed ? "status-panel confirmed" : "status-panel"}
          role="status"
          aria-live="polite"
          aria-atomic="true"
        >
          <span className="status-icon">{confirmed ? <CheckCircledIcon /> : <ClockIcon />}</span>
          <div>
            {confirmed ? <ConfirmedOccurrences confirmation={lessonRequest.confirmation} /> : (
              <strong>{needsNewTimes ? "Previously requested · " : ""}{lessonRequest.slot.display}</strong>
            )}
            <span>
              {confirmed
                ? lessonRequest.confirmation?.message ?? "This request was confirmed. Calendar links are no longer available."
                : expired
                  ? "This request expired before it could be confirmed. Please choose another time from your invite."
                  : needsNewTimes
                    ? newTimesCopy
                    : "Pending confirmation. Someone else may book this time."}
            </span>
          </div>
        </div>
        {hasAlternatives ? (
          <div className="alternative-slot-list" role="group" aria-label="Alternative appointment times">
            {lessonRequest.alternative_slots.map((slot) => (
              <button
                className="slot-option compact"
                type="button"
                key={slot.id}
                disabled={checkingStatus}
                onClick={() => onSelectAlternative(slot.id)}
              >
                <strong><time dateTime={slot.start_iso}>{slot.display}</time></strong>
                <span>{slot.duration_mins ? `${slot.duration_mins} min · ` : ""}{slot.location_address}</span>
              </button>
            ))}
          </div>
        ) : null}
        {needsNewTimes && refreshButton}
        <div className="request-timeline">
          <span className="done">
            <ChatBubbleIcon />
            Appointment request received
          </span>
          <span className={confirmed ? "done" : ""}>
            <CheckCircledIcon />
            Provider confirms the appointment
          </span>
          <span className={calendarAvailable ? "done" : ""}>
            <CalendarIcon />
            {confirmed && !calendarAvailable ? "Calendar links unavailable" : "Calendar links unlock for the client"}
          </span>
        </div>
        <NotificationDelivery notifications={lessonRequest.notifications ?? []} />
      </SectionCard>

      {calendarAvailable ? (
        <button className="primary-button" type="button" onClick={onCalendar}>
          Add to calendar
        </button>
      ) : null}
      {expired && (
        <button className="primary-button" type="button" onClick={onFindNewTimes} disabled={checkingStatus}>
          {checkingStatus ? "Checking invitation" : "Find another time"}
        </button>
      )}
      {!needsNewTimes && !expired && refreshButton}
    </div>
  );
}
