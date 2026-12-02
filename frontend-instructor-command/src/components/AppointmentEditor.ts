import type { EditableAppointment } from "../domain/screenModels.js";
import { formatShortDate, formatTime } from "../lib/format.js";
import { escapeHtml } from "../lib/html.js";

export type AppointmentEditorModel = {
  appointment: EditableAppointment;
  instructorId: string;
  timeZone: string;
  view:
    | { status: "options" | "confirm" | "pending" }
    | { status: "error"; message: string; refresh: boolean };
};

export function renderAppointmentEditor({ appointment, timeZone, view }: AppointmentEditorModel): string {
  const confirming = view.status !== "options";
  const pending = view.status === "pending";
  const error = view.status === "error" ? view.message : "";
  const needsRefresh = view.status === "error" && view.refresh;
  const startDate = formatShortDate(appointment.start_time, timeZone);
  const endDate = formatShortDate(appointment.end_time, timeZone);
  const startTime = formatTime(appointment.start_time, timeZone, true);
  const endTime = formatTime(appointment.end_time, timeZone, true);
  const interval = startDate === endDate
    ? `${startDate}, ${startTime} – ${endTime}`
    : `${startDate}, ${startTime} to ${endDate}, ${endTime}`;

  return `
    <div class="blocker-modal-backdrop" data-appointment-backdrop>
      <section
        class="blocker-editor-sheet appointment-editor-sheet"
        role="dialog"
        aria-modal="true"
        aria-labelledby="appointment-editor-title"
        aria-describedby="appointment-editor-description${pending || error ? " appointment-editor-status" : ""}"
        tabindex="-1"
        data-appointment-dialog
      >
        <div class="blocker-delete-confirmation">
          <h2 id="appointment-editor-title">${confirming ? "Cancel appointment?" : "Edit appointment"}</h2>
          <p id="appointment-editor-description" class="appointment-editor-details">
            <strong>${escapeHtml(appointment.title)}</strong>
            <span>${escapeHtml(interval)}</span>
          </p>
          ${pending || error ? `
            <p id="appointment-editor-status" class="blocker-editor-status${error ? " error" : ""}" role="${error ? "alert" : "status"}">
              ${escapeHtml(error || "Cancelling appointment…")}
            </p>
          ` : ""}
          <div class="blocker-confirm-actions">
            <button class="secondary-action" type="button" data-appointment-dismiss data-appointment-focus="dismiss" ${pending ? "disabled" : ""}>
              ${confirming ? "Keep appointment" : "Close"}
            </button>
            ${needsRefresh
              ? '<button class="primary-action" type="button" data-appointment-refresh data-appointment-focus="refresh">Refresh schedule</button>'
              : `<button class="${confirming ? "danger-action" : "blocker-remove-action"}" type="button"
                    ${confirming ? 'data-appointment-confirm data-appointment-focus="confirm"' : 'data-appointment-option data-appointment-focus="option"'}
                    ${pending ? "disabled" : ""}>
                  ${pending ? "Cancelling…" : "Cancel appointment"}
                </button>`}
          </div>
        </div>
      </section>
    </div>
  `;
}
