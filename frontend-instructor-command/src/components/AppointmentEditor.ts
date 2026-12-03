import type { AppointmentRescheduleOptions, AppointmentRescheduleSlot, AvailabilityDateRange } from "../api/types.js";
import { slotExplanation, slotSafetyFacts, type EditableAppointment } from "../domain/screenModels.js";
import { formatShortDate, formatTime, minutesBetween } from "../lib/format.js";
import { escapeHtml } from "../lib/html.js";

export type AppointmentRescheduleModel = {
  requestedDate: string;
  bounds: AvailabilityDateRange | null;
  result: AppointmentRescheduleOptions | null;
  step:
    | { status: "searching" | "ready" }
    | { status: "retry-search" | "refresh-schedule"; message: string }
    | { status: "confirm" | "saving"; slot: AppointmentRescheduleSlot }
    | { status: "retry-confirm"; slot: AppointmentRescheduleSlot; message: string };
};

export type AppointmentEditorModel = {
  appointment: EditableAppointment;
  instructorId: string;
  timeZone: string;
  view:
    | { status: "options" | "confirm" | "pending" }
    | { status: "error"; message: string; refresh: boolean }
    | { status: "reschedule"; picker: AppointmentRescheduleModel };
};

export function renderAppointmentEditor({ appointment, timeZone, view }: AppointmentEditorModel): string {
  if (view.status === "reschedule") return renderReschedule(appointment, timeZone, view.picker);

  const confirming = view.status !== "options";
  const pending = view.status === "pending";
  const error = view.status === "error" ? view.message : "";
  const needsRefresh = view.status === "error" && view.refresh;
  return renderEditorSheet(`
        <div class="blocker-delete-confirmation">
          <h2 id="appointment-editor-title">${confirming ? "Cancel appointment?" : "Edit appointment"}</h2>
          <p id="appointment-editor-description" class="appointment-editor-details">
            <strong>${escapeHtml(appointment.title)}</strong>
            <span>${escapeHtml(appointmentInterval(appointment.start_time, appointment.end_time, timeZone))}</span>
          </p>
          ${renderEditorStatus(pending ? "Cancelling appointment…" : error, Boolean(error))}
          <div class="blocker-confirm-actions${confirming ? "" : " appointment-options-actions"}">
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
            ${confirming ? "" : `
              <button class="primary-action" type="button" data-appointment-reschedule data-appointment-focus="reschedule">
                Reschedule
              </button>`}
          </div>
        </div>
  `, pending || Boolean(error));
}

function renderReschedule(
  appointment: EditableAppointment,
  timeZone: string,
  { bounds, requestedDate, result, step }: AppointmentRescheduleModel,
): string {
  const zone = result?.timezone ?? timeZone;
  const selected = "slot" in step ? step.slot : null;
  const saving = step.status === "saving";
  const needsSchedule = step.status === "refresh-schedule" || step.status === "retry-confirm";
  const canFilter = bounds && !selected && !needsSchedule;
  const error = "message" in step ? step.message : "";
  const status = error || (step.status === "searching" ? "Finding recommended times…"
    : saving ? "Rescheduling appointment…"
    : step.status === "ready" && !result?.slots.length ? "No recommended times found." : "");

  return renderEditorSheet(`
    <div class="appointment-reschedule-content" data-appointment-scroll>
      <header class="blocker-editor-heading">
        <div>
          <h2 id="appointment-editor-title">${selected ? "Confirm new time" : "Reschedule appointment"}</h2>
          <p id="appointment-editor-description" class="appointment-editor-details">
            <strong>${escapeHtml(result?.client_name ?? appointment.title)}</strong>
            <span>${escapeHtml(result?.location_address ?? appointment.location.address)}</span>
            <span>${result?.duration_mins ?? minutesBetween(appointment.start_time, appointment.end_time)} min</span>
            <span>Current time · ${escapeHtml(appointmentInterval(appointment.start_time, appointment.end_time, zone))}</span>
          </p>
        </div>
      </header>
      ${canFilter ? `
        <div class="appointment-reschedule-filter">
          <label>
            Filter by date
            <input type="date" value="${escapeHtml(requestedDate)}" min="${escapeHtml(bounds.start_date)}" max="${escapeHtml(bounds.end_date)}"
              data-appointment-reschedule-date data-appointment-focus="date">
          </label>
          ${requestedDate ? '<button class="secondary-action" type="button" data-appointment-reschedule-all>All dates</button>' : ""}
        </div>` : ""}
      ${selected ? `
        <p class="appointment-reschedule-new-time" id="appointment-new-time"><span>New time</span>
          <strong>${escapeHtml(appointmentInterval(selected.start_iso, selected.end_iso, zone))}</strong>
        </p>` : ""}
      ${renderEditorStatus(status, Boolean(error))}
      ${step.status === "ready" && result?.slots.length ? `
        <div class="appointment-reschedule-slots" role="group" aria-label="Recommended times">
          ${result.slots.map((slot, index) => renderRescheduleSlot(slot, index, appointment, zone)).join("")}
        </div>` : ""}
    </div>
    <div class="blocker-confirm-actions appointment-reschedule-actions">
      ${needsSchedule ? `
        ${step.status === "refresh-schedule" ? '<button class="secondary-action" type="button" data-appointment-dismiss data-appointment-focus="dismiss">Close</button>' : ""}
        <button class="${selected ? "secondary-action" : "primary-action"}" type="button" data-appointment-refresh data-appointment-focus="refresh">Refresh schedule</button>
      ` : selected ? `
        <button class="secondary-action" type="button" data-appointment-reschedule-back data-appointment-focus="back" ${saving ? "disabled" : ""}>Back to times</button>
      ` : '<button class="secondary-action" type="button" data-appointment-dismiss data-appointment-focus="dismiss">Close</button>'}
      ${selected ? `
        <button class="primary-action" type="button" data-appointment-reschedule-confirm data-appointment-focus="save"
          aria-describedby="appointment-new-time" ${saving ? "disabled" : ""}>
          ${saving ? "Rescheduling…" : step.status === "retry-confirm" ? "Retry reschedule" : "Confirm reschedule"}
        </button>` : ""}
      ${step.status === "retry-search" || (step.status === "ready" && !result?.slots.length) ? `
        <button class="primary-action" type="button" data-appointment-reschedule-retry data-appointment-focus="retry">Refresh times</button>` : ""}
    </div>
  `, Boolean(status), true);
}

function renderRescheduleSlot(
  slot: AppointmentRescheduleSlot, index: number, appointment: EditableAppointment, timeZone: string,
): string {
  const labelId = `appointment-reschedule-time-${index}`;
  const facts = slotSafetyFacts({ ...slot, target_location: appointment.location });
  const evidence = slotExplanation({ start_time: slot.start_iso, evidence: slot.evidence }, timeZone);
  return `
    <button class="appointment-reschedule-slot" type="button" data-appointment-reschedule-slot="${escapeHtml(slot.id)}"
      data-appointment-focus="slot:${escapeHtml(slot.id)}" aria-labelledby="${labelId}" aria-describedby="${labelId}-facts ${labelId}-evidence">
      <strong id="${labelId}">${escapeHtml(appointmentInterval(slot.start_iso, slot.end_iso, timeZone))}</strong>
      <span id="${labelId}-facts">${escapeHtml(facts)}</span>
      <span id="${labelId}-evidence">${escapeHtml(evidence)}</span>
    </button>
  `;
}

function appointmentInterval(start: string, end: string, timeZone: string): string {
  const startDate = formatShortDate(start, timeZone);
  const endDate = formatShortDate(end, timeZone);
  const startTime = formatTime(start, timeZone, true);
  const endTime = formatTime(end, timeZone, true);
  return startDate === endDate
    ? `${startDate}, ${startTime} – ${endTime}`
    : `${startDate}, ${startTime} to ${endDate}, ${endTime}`;
}

function renderEditorStatus(message: string, error: boolean): string {
  return message ? `
    <p id="appointment-editor-status" class="blocker-editor-status${error ? " error" : ""}" role="${error ? "alert" : "status"}">
      ${escapeHtml(message)}
    </p>` : "";
}

function renderEditorSheet(content: string, hasStatus: boolean, reschedule = false): string {
  return `
    <div class="blocker-modal-backdrop" data-appointment-backdrop>
      <section
        class="blocker-editor-sheet appointment-editor-sheet${reschedule ? " appointment-reschedule-sheet" : ""}"
        role="dialog"
        aria-modal="true"
        aria-labelledby="appointment-editor-title"
        aria-describedby="appointment-editor-description${hasStatus ? " appointment-editor-status" : ""}"
        tabindex="-1"
        data-appointment-dialog
      >
        ${content}
      </section>
    </div>
  `;
}
