import type { LessonRequest } from "../api/types";
import { NotificationDelivery } from "../components/NotificationDelivery";
import { CalendarActions } from "../components/CalendarActions";
import { SectionCard } from "../components/SectionCard";
import { ConfirmedOccurrences } from "../components/ConfirmedOccurrences";

type CalendarHandoffScreenProps = {
  lessonRequest: LessonRequest;
  onRefreshStatus: () => void;
  checkingStatus: boolean;
  requestToken?: string;
};

export function CalendarHandoffScreen({
  lessonRequest,
  onRefreshStatus,
  checkingStatus,
  requestToken,
}: CalendarHandoffScreenProps) {
  const confirmation = lessonRequest.status === "confirmed" ? lessonRequest.confirmation : null;
  return (
    <div className="screen-stack calendar-screen">
      <SectionCard eyebrow="Confirmed appointment" title={confirmation ? "Ready for your calendar" : "Calendar unavailable"}>
        <section className="client-confirmed-card">
          <NotificationDelivery notifications={lessonRequest.notifications ?? []} />
          <div className="confirmed-message">
            <span>Appointment confirmed</span>
            <ConfirmedOccurrences confirmation={confirmation} />
            {confirmation ? <small>{lessonRequest.slot?.location_address}</small> : <p role="status">Calendar links are no longer available.</p>}
          </div>
          {confirmation && <CalendarActions
            confirmation={confirmation}
            checkingStatus={checkingStatus}
            requestToken={requestToken}
          />}
          <button className="primary-button" type="button" onClick={onRefreshStatus} disabled={checkingStatus}>{checkingStatus ? "Checking status" : "Refresh status"}</button>
        </section>
      </SectionCard>
    </div>
  );
}
