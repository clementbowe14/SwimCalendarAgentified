import { CalendarIcon, ChatBubbleIcon, CheckCircledIcon, ClockIcon, CrossCircledIcon } from "@radix-ui/react-icons";
import type { LessonRequest, RequestStatus } from "../api/types";
import { SectionCard } from "../components/SectionCard";
import { NotificationDelivery } from "../components/NotificationDelivery";
import { ConfirmedOccurrences } from "../components/ConfirmedOccurrences";

type LessonRequestStatusScreenProps = {
  lessonRequest: LessonRequest;
  instructorName?: string;
  onRefreshStatus: () => void;
  onSelectAlternative: (slotId: string) => void;
  onFindNewTimes?: () => void;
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
  const { status } = lessonRequest;
  const confirmed = status === "confirmed";
  const calendarAvailable = confirmed && Boolean(lessonRequest.confirmation);
  const hasAlternatives = status === "needs_new_times";
  const alternativeStatus = hasAlternatives || status === "awaiting_alternatives";
  const statusContent: Record<RequestStatus, { title: string; message: string; recoveryLabel?: string }> = {
    requested: {
      title: "Request sent",
      message: "Pending confirmation. Someone else may book this time.",
    },
    confirmed: {
      title: "Appointment confirmed",
      message: lessonRequest.confirmation?.message ?? "This request was confirmed. Calendar links are no longer available.",
    },
    needs_new_times: {
      title: "Choose a new time",
      message: `Choose a time for ${instructorName ?? "your provider"} to confirm. Someone else may book it first.`,
    },
    awaiting_alternatives: {
      title: "Waiting for new times",
      message: "No new appointment times to choose from right now. Refresh status to check for updates.",
    },
    declined: {
      title: "Request declined",
      message: `${instructorName ?? "Your provider"} declined your request for this time.`,
      recoveryLabel: "Request a different time",
    },
    cancelled: {
      title: "Appointment cancelled",
      message: "This appointment is no longer scheduled.",
      recoveryLabel: "Find a new appointment",
    },
    expired: {
      title: "Request expired",
      message: "This request expired before it could be confirmed.",
      recoveryLabel: "Find another time",
    },
  };
  const { title, message, recoveryLabel } = statusContent[status];
  const closed = status === "declined" || status === "cancelled";
  const StatusIcon = confirmed ? CheckCircledIcon : closed ? CrossCircledIcon : ClockIcon;
  const refreshLabel = status === "requested" ? "Check confirmation" : "Refresh status";
  const refreshButton = (
    <button className="primary-button" type="button" onClick={onRefreshStatus} disabled={checkingStatus}>
      {checkingStatus ? (alternativeStatus ? "Updating status" : "Checking status") : refreshLabel}
    </button>
  );

  return (
    <div className="screen-stack request-screen">
      <SectionCard eyebrow="Appointment request" title={title}>
        <div
          className={confirmed ? "status-panel confirmed" : "status-panel"}
          role="status"
          aria-live="polite"
          aria-atomic="true"
        >
          <span className="status-icon" aria-hidden="true"><StatusIcon /></span>
          <div>
            {confirmed ? <ConfirmedOccurrences confirmation={lessonRequest.confirmation} /> : null}
            {!confirmed && status !== "expired" && lessonRequest.slot ? (
              <strong>{status === "requested" ? "" : "Previously requested · "}{lessonRequest.slot.display}</strong>
            ) : null}
            <span>{message}</span>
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
        {alternativeStatus && refreshButton}
        {!recoveryLabel && (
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
        )}
        <NotificationDelivery notifications={lessonRequest.notifications ?? []} showHistoryLabel={!confirmed} />
      </SectionCard>

      {calendarAvailable ? (
        <button className="primary-button" type="button" onClick={onCalendar} disabled={checkingStatus}>
          Add to calendar
        </button>
      ) : null}
      {recoveryLabel && onFindNewTimes ? (
        <button className="primary-button" type="button" onClick={onFindNewTimes} disabled={checkingStatus}>
          {checkingStatus ? "Checking invitation" : recoveryLabel}
        </button>
      ) : null}
      {recoveryLabel && !onFindNewTimes ? (
        <p className="booking-note">Ask your provider for a new scheduling link.</p>
      ) : null}
      {!alternativeStatus && !recoveryLabel && refreshButton}
    </div>
  );
}
