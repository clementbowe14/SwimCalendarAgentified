import type { Client, ClientInvite, Id } from "../api/types.js";
import { clientInviteShareUrl, clientInviteStatus } from "../domain/clientInvites.js";
import { scheduleTimeZone } from "../lib/format.js";
import { escapeHtml } from "../lib/html.js";

export type ClientInvitesUiState = {
  invites: ClientInvite[] | null;
  clientId: Id | null;
  confirmingInviteId: Id | null;
  pending: boolean;
  needsRefresh: boolean;
  feedback: { kind: "status" | "alert"; text: string; inviteId?: Id } | null;
};

export function emptyClientInvites(): ClientInvitesUiState {
  return {
    invites: null,
    clientId: null,
    confirmingInviteId: null,
    pending: false,
    needsRefresh: false,
    feedback: null,
  };
}

const statusLabels = { active: "Active", expired: "Expired", revoked: "Revoked" };

export function renderClientInvites(
  clients: Client[], timeZone: string, state: ClientInvitesUiState, now: number,
): string {
  const { invites, clientId, confirmingInviteId, pending, needsRefresh, feedback } = state;
  const formDisabled = pending || !invites || needsRefresh || confirmingInviteId !== null;
  const dateFormat = new Intl.DateTimeFormat("en-US", {
    timeZone: scheduleTimeZone(timeZone),
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
    timeZoneName: "short",
  });
  return `
    <section class="client-invites" aria-labelledby="client-invites-title" data-client-invites>
      <header>
        <h2 id="client-invites-title" data-invite-focus="title" tabindex="-1">Invite a client</h2>
        <p>Create a link to share with your client.</p>
      </header>
      <form class="client-invite-form" data-invite-form>
        <label>
          Invite for
          <select name="client_id" data-invite-focus="client"${formDisabled ? " disabled" : ""}>
            <option value=""${clientId === null ? " selected" : ""}>New client</option>
            ${clients.map((client) => `
              <option value="${escapeHtml(client.id)}"${clientId === client.id ? " selected" : ""}>${escapeHtml(client.name)}</option>
            `).join("")}
          </select>
        </label>
        <button class="primary-action" data-invite-focus="create" type="submit"${formDisabled ? " disabled" : ""}>Create link</button>
      </form>
      ${feedback && !feedback.inviteId ? renderFeedback(feedback) : ""}
      <div class="client-invite-heading">
        <h3 id="invite-history-title">Invite history</h3>
        <button class="secondary-compact" type="button" data-invite-action="refresh"
          data-invite-focus="refresh"${pending ? " disabled" : ""}>Refresh invites</button>
      </div>
      ${invites?.length ? `
        <ul class="client-invite-list" role="list" aria-labelledby="invite-history-title">
          ${invites.map((invite, index) => renderInvite(invite, index, state, dateFormat, now)).join("")}
        </ul>
      ` : invites ? `<p>No invites yet.</p>` : ""}
    </section>
  `;
}

function renderInvite(
  invite: ClientInvite, index: number, state: ClientInvitesUiState, dateFormat: Intl.DateTimeFormat, now: number,
): string {
  const status = clientInviteStatus(invite, now);
  const canCopy = clientInviteShareUrl(invite, now) !== null;
  const name = invite.client_name || (invite.client_id ? "Client name unavailable" : "New client");
  const confirming = status === "active" && state.confirmingInviteId === invite.id;
  const disabled = state.pending || state.confirmingInviteId !== null || state.needsRefresh ? " disabled" : "";
  return `
    <li class="client-invite-row" data-invite-index="${index}">
      <div class="client-invite-details">
        <div class="client-invite-name">
          <h4 id="client-invite-recipient-${index}">${escapeHtml(name)}</h4>
          <span class="${status === "active" ? "safe-chip" : "status-chip"} invite-status-${status}">${statusLabels[status]}</span>
        </div>
        <dl class="client-invite-dates">
          <div><dt>Created</dt><dd>${inviteTime(invite.created_at, dateFormat)}</dd></div>
          <div><dt>Expires</dt><dd>${inviteTime(invite.expires_at, dateFormat)}</dd></div>
        </dl>
        ${status === "active" && !canCopy ? "<p>Share link unavailable.</p>" : ""}
      </div>
      ${status === "active" && !confirming ? `
        <div class="client-invite-actions">
          ${canCopy ? `<button class="secondary-action" type="button" data-invite-action="copy"
            data-invite-focus="copy-${index}"
            aria-describedby="client-invite-recipient-${index}"${disabled}>Copy link</button>` : ""}
          ${canCopy && invite.client_id !== null ? `<button class="secondary-action" type="button" data-invite-action="email"
            data-invite-focus="email-${index}"
            aria-describedby="client-invite-recipient-${index}"${disabled}>Email invite</button>` : ""}
          <button class="secondary-compact" type="button" data-invite-action="revoke"
            data-invite-focus="revoke-${index}"
            aria-describedby="client-invite-recipient-${index}"${disabled}>Revoke</button>
        </div>
      ` : ""}
      ${confirming ? `
        <div class="client-invite-confirmation" role="group" aria-label="Confirm revocation">
          <p><strong>Revoke this invite?</strong> This link will stop working immediately.</p>
          <div class="client-invite-actions">
            <button class="secondary-action" type="button" data-invite-action="cancel"
              data-invite-focus="cancel-${index}"${state.pending ? " disabled" : ""}>Cancel</button>
            <button class="danger-action" type="button" data-invite-action="confirm"
              data-invite-focus="confirm-${index}"${state.pending ? " disabled" : ""}>Revoke invite</button>
          </div>
        </div>
      ` : ""}
      ${state.feedback?.inviteId === invite.id ? renderFeedback(state.feedback) : ""}
    </li>
  `;
}

function inviteTime(timestamp: string, dateFormat: Intl.DateTimeFormat): string {
  return `<time datetime="${escapeHtml(timestamp)}">${escapeHtml(dateFormat.format(new Date(timestamp)))}</time>`;
}

function renderFeedback(feedback: NonNullable<ClientInvitesUiState["feedback"]>): string {
  return `<p class="${feedback.kind === "alert" ? "error-banner" : "client-invite-feedback"}"
    role="${feedback.kind}" data-invite-focus="feedback" tabindex="-1">${escapeHtml(feedback.text)}</p>`;
}
