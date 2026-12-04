import type { CoachEmailDelivery, CommandCenterSnapshot, EmailDeliveryKind, LessonRequest } from "../api/types.js";
import {
  emailDeliveryLifecycleCopy,
  emailDeliveryPresentation,
} from "../domain/emailDelivery.js";
import { canOfferRequestAlternatives } from "../domain/requestAlternatives.js";
import { requestDateLabel, slotSafetyFacts, summarizeRequests } from "../domain/screenModels.js";
import { escapeHtml } from "../lib/html.js";

export type DeliveryCardPendingAction = "resend" | "contact" | null;

export type DeliveryCardUiState = {
  draft: string;
  pending: DeliveryCardPendingAction;
  result: string;
  error: string;
  fieldError: string;
};

export type DeliverySectionUiState = {
  deliveries: CoachEmailDelivery[];
  cards: Record<string, DeliveryCardUiState>;
  refreshPending: boolean;
  refreshResult: string;
  refreshError: string;
};

export type RequestsUiState = {
  pending: "refresh" | "offer" | "confirm" | null;
  needsRefresh: boolean;
  notice: string;
  error: string;
};

export function renderRequestManagement(
  snapshot: CommandCenterSnapshot,
  deliveryState: DeliverySectionUiState = defaultDeliveryState(snapshot.email_deliveries),
  schedulingReady = true,
  requests: RequestsUiState = { pending: null, needsRefresh: false, notice: "", error: "" },
): string {
  const summary = summarizeRequests(snapshot.requests);

  return `
    <section class="screen-grid requests-screen" aria-label="Request management">
      <div class="requests-toolbar">
        <button class="secondary-action" type="button" data-refresh-requests aria-disabled="${Boolean(requests.pending)}">
          <i class="ph ph-arrow-clockwise" aria-hidden="true"></i>
          ${requests.pending === "refresh" ? "Refreshing requests…" : "Refresh requests"}
        </button>
        <p role="status" tabindex="-1" data-requests-notice>${escapeHtml(requests.notice)}</p>
        ${requests.error ? `<p class="delivery-section-error" role="alert">${escapeHtml(requests.error)}</p>` : ""}
      </div>
      <section class="request-summary">
        <article><strong>${summary.clear}</strong><span>clear</span></article>
        <article><strong>${summary.atRisk}</strong><span>at risk</span></article>
        <article><strong>${summary.totalPending}</strong><span>pending</span></article>
      </section>
      ${schedulingReady ? "" : `
        <section class="setup-required-notice" role="status">
          <div><strong>Complete provider setup to schedule</strong><span>You can review requests now, but confirming or offering times needs saved locations and working hours.</span></div>
          <button class="secondary-action" type="button" data-open-provider-settings>Open settings</button>
        </section>
      `}
      <section class="request-list" aria-label="Lesson requests">
        ${snapshot.requests.map((request) => renderRequest(
          request, schedulingReady, snapshot.instructor.timezone, Boolean(requests.pending || requests.needsRefresh),
        )).join("")}
      </section>
      ${renderEmailDeliverySection(deliveryState)}
    </section>
  `;
}

function renderRequest(request: LessonRequest, schedulingReady: boolean, timeZone: string, actionsDisabled: boolean): string {
  const isPending = request.status === "pending";
  const requestId = escapeHtml(request.id);
  const selectedAlternativeId = request.alternative_slots.find(
    (slot) => slot.id === request.requested_slot.id,
  )?.id;
  const selectedAlternativeActionData = selectedAlternativeId
    ? ` data-confirm-slot-id="${escapeHtml(selectedAlternativeId)}"`
    : "";
  const actionDisabled = `aria-disabled="${actionsDisabled}"`;
  const gateClass = schedulingReady ? "" : " setup-gated";
  const confirmAction = schedulingReady
    ? `data-confirm-request="${requestId}"${selectedAlternativeActionData}
       data-requested-slot="${escapeHtml(request.requested_slot.id)}"
       data-requested-start="${escapeHtml(request.requested_slot.start_time)}"
       data-calendar-focus="request:${requestId}" ${actionDisabled}`
    : 'data-setup-required-action="confirm requests" title="Complete provider setup first"';
  const alternativesAction = schedulingReady
    ? `data-alternatives-request="${requestId}" aria-haspopup="dialog" ${actionDisabled}`
    : 'data-setup-required-action="offer alternative times" title="Complete provider setup first"';
  return `
    <article class="request-card ${request.risk === "at_risk" ? "warn" : "clear"}">
      <div class="request-head">
        <div>
          <p class="eyebrow">${escapeHtml(request.source.replaceAll("_", " "))}</p>
          <h2>${escapeHtml(request.client_name)}</h2>
          <span>${escapeHtml(requestDateLabel(request, timeZone))}</span>
        </div>
        <span class="status-chip">${escapeHtml(requestStatusLabel(request))}</span>
      </div>
      <p>${isPending && selectedAlternativeId ? "Client selected a replacement time." : escapeHtml(request.note)}</p>
      <div class="request-facts">${escapeHtml(slotSafetyFacts(request.requested_slot))}</div>
      ${
        canOfferRequestAlternatives(request.status)
          ? `<div class="request-actions">
              ${isPending ? `<button class="primary-action${gateClass}" type="button" ${confirmAction}>Confirm</button>` : ""}
              <button class="secondary-action${gateClass}" type="button" ${alternativesAction}>Alternatives</button>
            </div>`
          : ""
      }
    </article>
  `;
}

function renderEmailDeliverySection(state: DeliverySectionUiState): string {
  const refreshMessage = state.refreshError
    ? `<p class="delivery-section-error" role="alert">${escapeHtml(state.refreshError)}</p>`
    : `<p class="delivery-section-result" role="status" aria-live="polite">${escapeHtml(state.refreshResult)}</p>`;
  return `
    <section class="email-delivery-section" aria-labelledby="email-delivery-title">
      <header class="email-delivery-heading">
        <div>
          <p class="eyebrow">Client communication</p>
          <h2 id="email-delivery-title">Email delivery</h2>
          <p>Provider status only. Acceptance does not confirm delivery.</p>
        </div>
        <button
          class="secondary-action delivery-refresh-action"
          type="button"
          data-refresh-email-deliveries
          data-delivery-focus="refresh"
          ${state.refreshPending ? "disabled" : ""}
        >${state.refreshPending ? "Refreshing…" : "Refresh delivery status"}</button>
      </header>
      ${refreshMessage}
      ${
        state.deliveries.length
          ? `<ul class="email-delivery-list">${state.deliveries
              .map((delivery, index) => renderEmailDeliveryCard(delivery, state.cards[delivery.id], index))
              .join("")}</ul>`
          : `<p class="email-delivery-empty">No email delivery activity yet.</p>`
      }
    </section>
  `;
}

const emailDeliveryLabels: Record<EmailDeliveryKind, string> = {
  invite: "Invitation email",
  confirmation: "Confirmation email",
  alternatives: "New times email",
  rescheduled: "Reschedule email",
  cancelled: "Cancellation email",
};

function renderEmailDeliveryCard(
  delivery: CoachEmailDelivery,
  cardState: DeliveryCardUiState | undefined,
  index: number,
): string {
  const ui = cardState ?? emptyDeliveryCardState();
  const presentation = emailDeliveryPresentation(delivery);
  const lifecycleCopy = emailDeliveryLifecycleCopy(delivery);
  const cardId = `email-delivery-${index}`;
  const deliveryId = escapeHtml(delivery.id);
  const disabled = ui.pending ? "disabled" : "";
  const describedBy = `${cardId}-email-help${ui.fieldError ? ` ${cardId}-field-error` : ""}`;

  return `
    <li>
      <article
        class="email-delivery-card delivery-${presentation.tone}"
        aria-labelledby="${cardId}-title"
        aria-busy="${ui.pending ? "true" : "false"}"
        tabindex="-1"
        data-email-delivery-card="${deliveryId}"
        data-delivery-focus="card:${deliveryId}"
      >
        <div class="email-delivery-card-head">
          <div>
            <p class="eyebrow">${emailDeliveryLabels[delivery.kind]}</p>
            <h3 id="${cardId}-title">${escapeHtml(delivery.client_name)}</h3>
          </div>
          <span class="delivery-status delivery-status-${presentation.tone}">${escapeHtml(presentation.label)}</span>
        </div>
        <p class="delivery-status-detail">${escapeHtml(presentation.detail)}</p>
        ${lifecycleCopy ? `<p class="delivery-lifecycle-note">${escapeHtml(lifecycleCopy)}</p>` : ""}
        <p class="delivery-updated"><time datetime="${escapeHtml(delivery.updated_at)}">Updated ${escapeHtml(formatDeliveryUpdatedAt(delivery.updated_at))}</time></p>
        ${renderDeliveryActions(delivery, ui, cardId, describedBy, disabled)}
        <div class="delivery-card-feedback">
          ${ui.error ? `<p class="delivery-card-error" role="alert">${escapeHtml(ui.error)}</p>` : ""}
          <p class="delivery-card-result" role="status" aria-live="polite">${escapeHtml(ui.result)}</p>
        </div>
      </article>
    </li>
  `;
}

function renderDeliveryActions(
  delivery: CoachEmailDelivery,
  ui: DeliveryCardUiState,
  cardId: string,
  describedBy: string,
  disabled: string,
): string {
  if (delivery.can_resend) {
    return `
      <div class="email-delivery-actions">
        <button
          class="primary-action"
          type="button"
          data-resend-email-delivery="${escapeHtml(delivery.id)}"
          data-delivery-focus="resend:${escapeHtml(delivery.id)}"
          ${disabled}
        >${ui.pending === "resend" ? "Queueing…" : "Resend safely"}</button>
      </div>
    `;
  }
  if (delivery.can_edit_contact) {
    return `
      <form class="email-correction-form" data-email-contact-form="${escapeHtml(delivery.id)}" novalidate>
        <label for="${cardId}-email">
          <span>Corrected email address</span>
          <input
            id="${cardId}-email"
            name="email"
            type="email"
            inputmode="email"
            autocomplete="email"
            value="${escapeHtml(ui.draft)}"
            aria-describedby="${describedBy}"
            aria-invalid="${ui.fieldError ? "true" : "false"}"
            data-email-delivery-draft="${escapeHtml(delivery.id)}"
            data-delivery-focus="email:${escapeHtml(delivery.id)}"
            ${disabled}
          />
        </label>
        <p id="${cardId}-email-help" class="delivery-field-help">This updates the saved contact and queues this email.</p>
        ${
          ui.fieldError
            ? `<p id="${cardId}-field-error" class="delivery-field-error" role="alert">${escapeHtml(ui.fieldError)}</p>`
            : ""
        }
        <button
          class="primary-action"
          type="submit"
          data-delivery-focus="contact:${escapeHtml(delivery.id)}"
          ${disabled}
        >${ui.pending === "contact" ? "Updating…" : "Update email and queue"}</button>
      </form>
    `;
  }
  return "";
}

function requestStatusLabel(request: LessonRequest): string {
  if (request.status === "pending") return request.risk === "at_risk" ? "At risk" : "Clear";
  if (request.status === "approved") return "Confirmed";
  if (request.status === "needs_alternatives") return "Awaiting client choice";
  if (request.status === "expired") return "Expired";
  return "Declined";
}

function defaultDeliveryState(deliveries: CoachEmailDelivery[]): DeliverySectionUiState {
  return {
    deliveries,
    cards: {},
    refreshPending: false,
    refreshResult: "",
    refreshError: "",
  };
}

export function emptyDeliveryCardState(): DeliveryCardUiState {
  return {
    draft: "",
    pending: null,
    result: "",
    error: "",
    fieldError: "",
  };
}

function formatDeliveryUpdatedAt(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "recently";
  return new Intl.DateTimeFormat(undefined, {
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  }).format(date);
}
