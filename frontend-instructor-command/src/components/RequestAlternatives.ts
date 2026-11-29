import type { CoachLessonRequestAlternativeSearchResponse, Id, LessonRequest, TimeSlotDTO } from "../api/types.js";
import { MAX_REQUEST_ALTERNATIVES, isValidAlternativeSelection } from "../domain/requestAlternatives.js";
import { requestDateLabel, slotExplanation, slotSafetyFacts } from "../domain/screenModels.js";
import { formatShortDate, formatTime } from "../lib/format.js";
import { escapeHtml } from "../lib/html.js";

export type RequestAlternativesModel = {
  request: LessonRequest;
  instructorId: Id;
  view:
    | { status: "loading" }
    | { status: "retry" | "refresh" | "unavailable"; message: string }
    | { status: "ready" | "submitting"; result: CoachLessonRequestAlternativeSearchResponse; selectedIds: Id[] };
};

export function renderRequestAlternatives({ request, view }: RequestAlternativesModel): string {
  const result = "result" in view ? view.result : null;
  const selectedIds = "selectedIds" in view ? view.selectedIds : [];
  const submitting = view.status === "submitting";
  const hasFeedback = view.status !== "ready" || !result?.slots.length;
  return `
    <div class="calendar-modal-backdrop" data-alternatives-backdrop>
      <section
        class="calendar-handoff-modal request-alternatives-sheet"
        role="dialog"
        aria-modal="true"
        aria-labelledby="alternatives-title"
        aria-describedby="alternatives-description${hasFeedback ? " alternatives-feedback" : ""}"
        tabindex="-1"
        data-alternatives-dialog
      >
        <button class="calendar-modal-close" type="button" aria-label="Close alternative picker" data-close-alternatives data-alternative-focus="close">
          <span aria-hidden="true">×</span>
        </button>
        <header class="request-alternatives-heading">
          <h2 id="alternatives-title">Offer alternative times</h2>
          <p id="alternatives-description">Choose 1–${MAX_REQUEST_ALTERNATIVES} times for ${escapeHtml(request.client_name)}.</p>
          ${result ? `<p>Current request · ${escapeHtml(requestDateLabel(request, result.timezone))}</p>` : ""}
        </header>
        <div class="request-alternatives-results" data-alternatives-results>
          ${renderAlternativeResults(view)}
        </div>
        <footer class="request-alternatives-footer">
          ${result?.slots.length ? `
            <p data-alternatives-count role="status"${submitting ? ' id="alternatives-feedback"' : ""}>
              ${submitting ? "Making the selected times available…" : alternativeSelectionLabel(selectedIds.length)}
            </p>
          ` : ""}
          <button class="secondary-action" type="button" data-close-alternatives data-alternative-focus="cancel">${submitting ? "Close" : "Cancel"}</button>
          ${result?.slots.length ? `
            <button class="primary-action" type="button" data-offer-alternatives
              ${submitting || !isValidAlternativeSelection(selectedIds) ? "disabled" : ""}
            >${submitting ? "Offering times…" : "Offer selected times"}</button>
          ` : ""}
          ${view.status === "retry" || (result && !result.slots.length) ? `
            <button class="primary-action" type="button" data-retry-alternatives>Search again</button>
          ` : ""}
          ${view.status === "refresh" ? `
            <button class="primary-action" type="button" data-refresh-alternatives-request>Refresh requests</button>
          ` : ""}
        </footer>
      </section>
    </div>
  `;
}

export function alternativeSelectionLabel(count: number): string {
  return `${count} of ${MAX_REQUEST_ALTERNATIVES} selected${count === MAX_REQUEST_ALTERNATIVES ? " · Deselect a time to choose another." : ""}`;
}

function renderAlternativeResults(view: RequestAlternativesModel["view"]): string {
  if (view.status === "loading") {
    return `<p class="availability-state" id="alternatives-feedback" role="status">Checking for available times…</p>`;
  }
  if (!("result" in view)) {
    return `<p class="calendar-modal-alert" id="alternatives-feedback" role="alert">${escapeHtml(view.message)}</p>`;
  }
  const { result, selectedIds } = view;
  return `
    <p class="request-alternatives-context">
      ${result.client_availability_known ? "Uses the client’s saved availability." : "Client availability is unknown."}
      <span>${escapeHtml(result.timezone)}</span>
    </p>
    ${result.slots.length ? `
      <fieldset class="request-alternatives-options" aria-label="Available times" ${view.status === "submitting" ? "disabled" : ""}>
        ${result.slots.map((slot, index) => renderAlternativeSlot(slot, index, result.timezone, selectedIds)).join("")}
      </fieldset>
    ` : `<p class="availability-state" id="alternatives-feedback" role="status">No alternative times found.</p>`}
  `;
}

function renderAlternativeSlot(slot: TimeSlotDTO, index: number, timezone: string, selectedIds: Id[]): string {
  const checked = selectedIds.includes(slot.id);
  const labelId = `alternative-time-${index}`;
  const time = `${formatTime(slot.start_time, timezone, true)}–${formatTime(slot.end_time, timezone, true)}`;
  const distance = slot.target_location.is_instructor_facility ? ` | ${slot.distance_miles.toFixed(1)} mi` : "";
  return `
    <label class="request-alternative-option">
      <input
        type="checkbox"
        data-alternative-slot="${escapeHtml(slot.id)}"
        data-alternative-focus="slot:${escapeHtml(slot.id)}"
        aria-labelledby="${labelId}"
        aria-describedby="${labelId}-facts${slot.evidence ? ` ${labelId}-evidence` : ""}"
        ${checked ? "checked" : selectedIds.length >= MAX_REQUEST_ALTERNATIVES ? "disabled" : ""}
      />
      <span>
        <strong id="${labelId}">${escapeHtml(formatShortDate(slot.start_time, timezone))} · ${escapeHtml(time)}</strong>
        <span id="${labelId}-facts" class="request-alternative-facts">${escapeHtml(slotSafetyFacts(slot) + distance)} · ${escapeHtml(slot.target_location.address)}</span>
        ${slot.evidence ? `<span id="${labelId}-evidence" class="request-alternative-evidence">${escapeHtml(slotExplanation(slot, timezone))}</span>` : ""}
      </span>
    </label>
  `;
}
