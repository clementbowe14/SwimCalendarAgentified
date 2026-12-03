import "./styles.css";
import "./dayweave-theme.css";
import "./dayweave-schedule.css";
import "@phosphor-icons/web/regular";
import {
  clearLegacyInstructorAuthState,
  createInstructorCommandApi,
  InstructorCommandApiError,
} from "./api/instructorApi.js";
import type {
  AppointmentRescheduleSlot,
  AvailabilityDateRange,
  AvailabilityRangeRequest,
  AvailabilityRangeResult,
  BlockerMutation,
  CalendarLinks,
  ClientInvite,
  CoachEmailDelivery,
  CommandCenterSnapshot,
  FinderClient,
  ProviderBlocker,
  InstructorAuthSession,
  ProviderConfiguration,
  ProviderConfigurationUpdate,
  ScheduleItem,
  SchedulingPolicy,
} from "./api/types.js";
import { resolveInstructorDataMode } from "./config/dataMode.js";
import {
  renderAppointmentEditor,
  type AppointmentEditorModel,
  type AppointmentRescheduleModel,
} from "./components/AppointmentEditor.js";
import { renderAvailabilityFinder, renderAvailabilityResults } from "./components/AvailabilityFinder.js";
import {
  renderBlockerEditor,
  type BlockerEditorModel,
} from "./components/BlockerEditor.js";
import {
  renderCalendarHandoffModal,
  type CalendarHandoffModalModel,
} from "./components/CalendarHandoffModal.js";
import { renderClientDetail } from "./components/ClientDetail.js";
import { emptyClientInvites, renderClientInvites, type ClientInvitesUiState } from "./components/ClientInvites.js";
import {
  renderGoogleCalendarSettings,
  renderGoogleCalendarSettingsContent,
  type GoogleCalendarAction,
  type GoogleCalendarReturn,
  type GoogleCalendarSettingsState,
} from "./components/GoogleCalendarSettings.js";
import { renderShell, type ScreenId } from "./components/Layout.js";
import {
  alternativeSelectionLabel,
  renderRequestAlternatives,
  type RequestAlternativesModel,
} from "./components/RequestAlternatives.js";
import {
  emptyDeliveryCardState,
  renderRequestManagement,
  type DeliveryCardUiState,
  type RequestsUiState,
} from "./components/RequestManagement.js";
import {
  providerDraftWithField,
  renderProviderSettings,
} from "./components/ProviderSettings.js";
import { renderSettingsRules } from "./components/SettingsRules.js";
import { agendaTimeZone, renderTodaySchedule, scheduleItems, type AgendaLoadState } from "./components/TodaySchedule.js";
import { buildAvailabilityRangeRequest, isEditableAppointment, isScheduleBlocker, type EditableAppointment } from "./domain/screenModels.js";
import { clientInviteShareUrl, clientInviteStatus } from "./domain/clientInvites.js";
import { emailDeliveryPresentation, mergeEmailDeliveries } from "./domain/emailDelivery.js";
import {
  canOfferRequestAlternatives,
  isValidAlternativeSelection,
  MAX_REQUEST_ALTERNATIVES,
  sameRequestForAlternativeSearch,
} from "./domain/requestAlternatives.js";
import {
  availabilityAfterPolicySave,
  availabilityRefreshFailed,
  compareSchedulingPolicyRevision,
  MonotonicRequestGate,
  schedulingPolicyDraftMatchesPolicy,
  schedulingPolicyDraftFromPolicy,
  schedulingPolicyDraftWithMinute,
  schedulingPolicyDraftWithToggle,
  schedulingPolicyUpdateFromDraft,
  stepSchedulingPolicyDraft,
  type AvailabilityUiState,
  type SchedulingPolicyDraft,
  type SchedulingPolicyMinuteField,
} from "./domain/schedulingPolicy.js";
import {
  firstProviderErrorField,
  normalizeProviderDraft,
  projectProviderOntoInstructor,
  providerDraftFromConfiguration,
  providerFieldErrorsFromApi,
  validateProviderDraft,
  type ProviderFieldErrors,
} from "./domain/providerSettings.js";
import { dateKeyInTimeZone, formatShortDate, scheduleLocalFields, scheduleTimeZone, shiftDateKey, supportedScheduleTimeZone } from "./lib/format.js";
import { escapeHtml } from "./lib/html.js";

const root = document.querySelector<HTMLDivElement>("#app");

if (!root) {
  throw new Error("App root was not found.");
}

const app = root;
const instructorRuntimeConfig = resolveInstructorDataMode(import.meta.env);
const instructorCommandApi = createInstructorCommandApi(import.meta.env);

exposeDevelopmentDataMode(instructorRuntimeConfig.mode);

type FinderSearchContext = {
  instructorId: string;
  clientId: string;
  clientName: string;
  request: AvailabilityRangeRequest;
  bookingAttempts: Map<number, { key: string; address: string; atFacility: boolean }>;
};

type AppState = {
  activeScreen: ScreenId;
  selectedClientId: string;
  clientInvites: ClientInvitesUiState;
  authStatus:
    | "checking"
    | "unavailable"
    | "locked"
    | "expired"
    | "signing_in"
    | "signed_in"
    | "signing_out"
    | "sign_out_failed";
  authSession: InstructorAuthSession | null;
  snapshot: CommandCenterSnapshot | null;
  scheduleDate: string | null;
  agendaToday: { date: string; observedLocalDate: string } | null;
  agenda: AgendaLoadState;
  requests: RequestsUiState;
  requestAlternatives: RequestAlternativesModel | null;
  emailDeliveries: CoachEmailDelivery[];
  deliveryCards: Record<string, DeliveryCardUiState>;
  deliveryRefreshPending: boolean;
  deliveryRefreshResult: string;
  deliveryRefreshError: string;
  deliveryFocus: { primary: string; fallback?: string } | null;
  finderClients: FinderClient[] | null;
  finderRange: AvailabilityDateRange | null;
  availabilityResult: AvailabilityRangeResult | null;
  availabilityContext: FinderSearchContext | null;
  availability: AvailabilityUiState;
  calendarHandoff: CalendarHandoffModalModel | null;
  appointmentEditor: AppointmentEditorModel | null;
  blockerEditor: BlockerEditorModel | null;
  blockerReturnFocus: { kind: "add" | "edit"; id?: string } | null;
  blockerFocusPending: { kind: "add" | "edit"; id?: string } | null;
  toast: string;
  error: string;
  schedulingPolicy: SchedulingPolicy | null;
  schedulingPolicyDraft: SchedulingPolicyDraft | null;
  policyPending: boolean;
  policyError: string;
  policySuccess: string;
  policyConflict: boolean;
  policyFocus: string | null;
  provider: ProviderConfiguration | null;
  providerDraft: ProviderConfigurationUpdate | null;
  providerPending: boolean;
  providerError: string;
  providerFieldErrors: ProviderFieldErrors;
  providerSuccess: string;
  providerSetupPrompt: string;
  googleCalendar: GoogleCalendarSettingsState;
};

const initialGoogleCalendarSettings: GoogleCalendarSettingsState = {
  connection: null,
  pending: null,
  error: "",
  returnResult: null,
};

const initialRequestsUiState: RequestsUiState = { pending: null, needsRefresh: false, notice: "", error: "" };
const changedRequestMessage = "This request changed or is no longer available. Refresh requests to see its latest status.";

const googleCalendarActionErrors: Record<GoogleCalendarAction, string> = {
  status: "We couldn’t check your Google Calendar connection. Retry status.",
  authorize: "We couldn’t open Google Calendar authorization. Try again.",
  disconnect: "We couldn’t confirm the disconnect. Try disconnecting again.",
};

const state: AppState = {
  activeScreen: "today",
  selectedClientId: "client_maya",
  clientInvites: emptyClientInvites(),
  authStatus: instructorCommandApi.authMode === "live" ? "checking" : "signed_in",
  authSession: null,
  snapshot: null,
  scheduleDate: null,
  agendaToday: null,
  agenda: { status: "loading" },
  requests: { ...initialRequestsUiState },
  requestAlternatives: null,
  emailDeliveries: [],
  deliveryCards: {},
  deliveryRefreshPending: false,
  deliveryRefreshResult: "",
  deliveryRefreshError: "",
  deliveryFocus: null,
  finderClients: null,
  finderRange: null,
  availabilityResult: null,
  availabilityContext: null,
  availability: { status: "idle", message: "" },
  calendarHandoff: null,
  appointmentEditor: null,
  blockerEditor: null,
  blockerReturnFocus: null,
  blockerFocusPending: null,
  toast: "",
  error: "",
  schedulingPolicy: null,
  schedulingPolicyDraft: null,
  policyPending: false,
  policyError: "",
  policySuccess: "",
  policyConflict: false,
  policyFocus: null,
  provider: null,
  providerDraft: null,
  providerPending: false,
  providerError: "",
  providerFieldErrors: {},
  providerSuccess: "",
  providerSetupPrompt: "",
  googleCalendar: { ...initialGoogleCalendarSettings },
};

const instructorId = import.meta.env?.VITE_INSTRUCTOR_ID || "inst_riley_001";
const configuredCommandDate = parseCommandDate(import.meta.env?.VITE_INSTRUCTOR_COMMAND_DATE)
  ?? (instructorCommandApi.authMode === "mock" ? "2026-08-27" : null);
const instructorApiBaseUrl = instructorRuntimeConfig.mode === "http"
  ? instructorRuntimeConfig.apiBaseUrl
  : "";
let authGeneration = 0;
let clientInviteWrite: Promise<unknown> | null = null;
let clientInviteExpiryTimer: number | undefined;
const availabilityRequestGate = new MonotonicRequestGate();
const policyRequestGate = new MonotonicRequestGate();
const agendaRequestGate = new MonotonicRequestGate();
const scheduleSnapshotRequestGate = new MonotonicRequestGate();
const scheduleEditorRequestGate = new MonotonicRequestGate();
const inactiveAppointmentIds = new Set<string>();
const rejectedAppointmentRevisions = new Map<string, number>();

window.addEventListener("pageshow", (event) => {
  if (
    event.persisted
    && instructorCommandApi.authMode === "live"
    && (state.activeScreen === "client" || window.history.state?.googleCalendarAuthorizationPending === true)
  ) {
    void validateLiveSession();
  }
});

void boot();

function exposeDevelopmentDataMode(mode: "mock" | "http"): void {
  if (!import.meta.env.DEV) return;

  document.documentElement.dataset.dataMode = mode;
  document.querySelector<HTMLElement>("[data-mock-data-badge]")?.remove();
  if (mode !== "mock") return;

  const badge = document.createElement("div");
  badge.className = "mock-data-badge";
  badge.dataset.mockDataBadge = "";
  badge.setAttribute("role", "status");
  badge.textContent = "Mock data";
  document.body.append(badge);
}

async function boot(): Promise<void> {
  if (instructorCommandApi.authMode === "live") {
    clearLegacyInstructorAuthState();
    await validateLiveSession();
    return;
  }

  state.authStatus = "signed_in";
  await loadCommandCenter(authGeneration);
}

async function validateLiveSession(): Promise<void> {
  const generation = nextAuthGeneration();
  clearProtectedState();
  state.authStatus = "checking";
  state.error = "";
  state.toast = "";
  render();

  try {
    const session = await instructorCommandApi.validateSession();
    if (!isCurrentGeneration(generation)) return;
    state.authSession = session;
    state.authStatus = "signed_in";
    await loadCommandCenter(generation);
  } catch (error) {
    if (!isCurrentGeneration(generation)) return;
    clearProtectedState();
    if (isAuthenticationFailure(error)) {
      state.authStatus = "locked";
      state.error = "";
    } else {
      state.authStatus = "unavailable";
      state.error = "We could not verify your session. Check your connection and try again.";
    }
    render();
  }
}

async function loadCommandCenter(generation: number): Promise<void> {
  try {
    const provider = await instructorCommandApi.getProvider();
    if (!isCurrentSignedInGeneration(generation)) return;
    if (instructorCommandApi.authMode === "live" && provider.id !== state.authSession?.coach.instructor_id) {
      invalidateChangedProvider();
      return;
    }
    state.provider = provider;
    state.providerDraft = providerDraftFromConfiguration(provider);
    state.scheduleDate = initialCommandDate();
    const date = activeScheduleDate();
    const snapshot = await instructorCommandApi.getSnapshot(instructorId, date);
    if (!isCurrentSignedInGeneration(generation)) return;
    if (snapshot.date !== date) throw new Error("We couldn’t load the requested schedule date.");
    if (!applySnapshot(snapshot)) return;
    const calendarReturn = instructorCommandApi.authMode === "live" ? consumeGoogleCalendarReturn() : null;
    if (!state.snapshot) return;
    if (!state.snapshot.clients.some((client) => client.id === state.selectedClientId)) {
      state.selectedClientId = state.snapshot.clients[0]?.id ?? "client_new";
    }
    state.googleCalendar.returnResult = calendarReturn;
    if (calendarReturn || !provider.setup_complete || state.activeScreen === "settings") openSettings();
    if (state.activeScreen === "client") void refreshClientInvites();
    void refreshAgenda(generation);
    if (!provider.setup_complete) {
      clearAvailability("idle");
    } else {
      await refreshSlots(generation);
    }
  } catch (error) {
    if (!isCurrentGeneration(generation)) return;
    if (!handleAuthFailure(error, undefined, generation) && !handleProviderSetupRequired(error)) {
      state.error = formatApiError(error);
    }
  }
  if (isCurrentGeneration(generation)) render();
}

function render(): void {
  window.clearTimeout(clientInviteExpiryTimer);
  if (instructorCommandApi.authMode === "live" && state.authStatus !== "signed_in") {
    document.body.classList.remove("calendar-modal-open");
    app.innerHTML = renderLockedScreen();
    wireAuthEvents();
    return;
  }

  if (!state.snapshot) {
    document.body.classList.remove("calendar-modal-open");
    app.innerHTML = `<main class="loading-screen">Loading Dayweave${renderError()}</main>`;
    return;
  }

  const now = Date.now();
  if (state.activeScreen === "client") scheduleClientInviteExpiry(now);
  const body = renderActiveScreen(state.snapshot, now);
  const focused = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  const alternativesScroll = app.querySelector<HTMLElement>("[data-alternatives-results]")?.scrollTop ?? 0;
  const appointmentScroll = app.querySelector<HTMLElement>("[data-appointment-scroll]")?.scrollTop ?? 0;
  const modal = state.calendarHandoff && !state.appointmentEditor && !state.blockerEditor
    ? renderCalendarHandoffModal(state.calendarHandoff, instructorApiBaseUrl, window.location.href)
    : "";
  const appointmentModal = state.appointmentEditor ? renderAppointmentEditor(state.appointmentEditor) : "";
  const blockerModal = state.blockerEditor ? renderBlockerEditor(state.blockerEditor) : "";
  if (modal || appointmentModal || blockerModal) state.requestAlternatives = null;
  const alternativesModal = state.requestAlternatives ? renderRequestAlternatives(state.requestAlternatives) : "";
  const hasModal = Boolean(modal || appointmentModal || blockerModal || alternativesModal);
  document.body.classList.toggle("calendar-modal-open", hasModal);
  app.innerHTML = `
    <div data-command-surface ${hasModal ? "inert" : ""}>
      ${renderShell(state.snapshot, state.activeScreen, `${renderError()}${body}`)}
      ${renderToast()}
    </div>
    ${modal}
    ${appointmentModal}
    ${blockerModal}
    ${alternativesModal}
  `;
  wireEvents();
  wireCalendarHandoffEvents();
  wireAppointmentEditorEvents(focused?.dataset.appointmentFocus, appointmentScroll);
  wireBlockerEditorEvents();
  wireRequestAlternativesEvents(focused?.dataset.alternativeFocus, alternativesScroll);
  restoreDeliveryFocus();
  restorePolicyFocus();
  restoreBlockerFocus();
  if (state.activeScreen === "client" && focused && !hasModal) {
    const { actionFocus, inviteFocus, screen } = focused.dataset;
    if (screen && focused.matches(".nav-item")) focusActiveScreenNavigation(screen as ScreenId);
    if (inviteFocus) focusClientInviteControl(inviteFocus);
    if (actionFocus) {
      app.querySelector<HTMLElement>(`[data-action-focus="${CSS.escape(actionFocus)}"]`)
        ?.focus({ preventScroll: true });
    }
  }
  if (state.activeScreen === "requests" && focused && !hasModal) {
    const { alternativesRequest: requestId, confirmRequest } = focused.dataset;
    if (requestId) focusRequestAlternativesTrigger(requestId);
    if (confirmRequest) app.querySelector<HTMLElement>(`[data-confirm-request="${CSS.escape(confirmRequest)}"]`)?.focus({ preventScroll: true });
    if (focused.hasAttribute("data-refresh-requests")) app.querySelector<HTMLElement>("[data-refresh-requests]")?.focus({ preventScroll: true });
    if (focused.hasAttribute("data-requests-notice")) app.querySelector<HTMLElement>("[data-requests-notice]")?.focus({ preventScroll: true });
  }
  if (state.activeScreen === "today" && focused && !hasModal) {
    const { scheduleDate, scheduleStep, editAppointment, editBlocker } = focused.dataset;
    if (scheduleDate) focusScheduleControl(`[data-schedule-date="${scheduleDate}"]`);
    if (scheduleStep) focusScheduleControl(`[data-schedule-step="${scheduleStep}"]`);
    if (editAppointment) focusScheduleControl(`[data-edit-appointment="${CSS.escape(editAppointment)}"]`);
    if (editBlocker) focusScheduleControl(`[data-edit-blocker="${CSS.escape(editBlocker)}"]`);
    if (focused.hasAttribute("data-add-blocker")) {
      const emptyAction = focused.closest(".empty-schedule-state")
        && app.querySelector<HTMLButtonElement>(".empty-schedule-state [data-add-blocker]");
      if (emptyAction) emptyAction.focus({ preventScroll: true });
      else focusScheduleControl(".schedule-add-button");
    }
    if (focused.matches('.nav-item[data-screen="today"]')) focusActiveScreenNavigation("today");
  }
}

function renderLockedScreen(): string {
  if (state.authStatus === "checking" || state.authStatus === "signing_in" || state.authStatus === "signing_out") {
    const isSignIn = state.authStatus === "signing_in";
    const isSignOut = state.authStatus === "signing_out";
    const heading = isSignIn ? "Signing you in…" : isSignOut ? "Signing out…" : "Checking your session…";
    const body = isSignIn
      ? "Securely opening your Dayweave workspace."
      : isSignOut
        ? "Revoking this browser session."
        : "Verifying this browser before any protected schedule data loads.";
    return renderAuthStatusScreen(heading, body);
  }

  if (state.authStatus === "unavailable") {
    return renderAuthStatusScreen(
      "Session check unavailable",
      "Your protected schedule remains hidden until the session can be verified.",
      `<button class="primary-action" data-retry-session type="button">Retry session check</button>`,
    );
  }

  if (state.authStatus === "sign_out_failed") {
    return renderAuthStatusScreen(
      "Sign-out could not be confirmed",
      "Your schedule is hidden, but the server may still recognize this browser. Retry to revoke the session.",
      `<button class="danger-action" data-retry-sign-out type="button">Retry sign out</button>`,
    );
  }

  const isExpired = state.authStatus === "expired";
  const heading = isExpired ? "Session expired" : "Dayweave locked";
  const body = isExpired
    ? "Sign in again to continue managing protected coach data."
    : "Sign in to open your Dayweave workspace.";

  return `
    <main class="auth-shell">
      <section class="auth-panel" aria-labelledby="auth-title">
        <div class="brand-lockup">
          <span class="brand-mark" aria-hidden="true"><img src="/assets/dayweave-mark.png" alt="" /></span>
          <div>
            <strong>Dayweave</strong>
            <span>Provider access</span>
          </div>
        </div>
        <div class="auth-copy">
          <p class="eyebrow">Protected workspace</p>
          <h1 id="auth-title">${escapeHtml(heading)}</h1>
          <p>${escapeHtml(body)}</p>
        </div>
        ${renderError()}
        <form class="auth-form" data-sign-in-form>
          <label>
            <span>Email</span>
            <input name="email" type="email" autocomplete="username" required />
          </label>
          <label>
            <span>Password</span>
            <input name="password" type="password" autocomplete="current-password" required />
          </label>
          <button class="primary-action" type="submit">Sign in</button>
        </form>
      </section>
    </main>
  `;
}

function renderAuthStatusScreen(heading: string, body: string, action = ""): string {
  return `
    <main class="auth-shell">
      <section class="auth-panel auth-status-panel" aria-labelledby="auth-title" aria-live="polite">
        <div class="brand-lockup">
          <span class="brand-mark" aria-hidden="true"><img src="/assets/dayweave-mark.png" alt="" /></span>
          <div><strong>Dayweave</strong><span>Provider access</span></div>
        </div>
        <div class="auth-copy">
          <p class="eyebrow">Protected workspace</p>
          <h1 id="auth-title">${escapeHtml(heading)}</h1>
          <p>${escapeHtml(body)}</p>
        </div>
        ${renderError()}
        ${action}
      </section>
    </main>
  `;
}

function renderActiveScreen(snapshot: CommandCenterSnapshot, now: number): string {
  if (state.activeScreen === "today") {
    return instructorCommandApi.authMode === "live"
      ? renderTodaySchedule(snapshot, activeScheduleDate(), state.agenda)
      : renderTodaySchedule(snapshot);
  }
  if (state.activeScreen === "finder") {
    const bounds = finderDateBounds();
    const range = state.finderRange ?? bounds;
    return renderAvailabilityFinder(snapshot, {
      clients: state.finderClients,
      selectedClient: selectedFinderClient(),
      range,
      bounds,
      rangeError: finderRangeError(range, bounds),
      result: state.availabilityResult,
      availability: state.availability,
    });
  }
  if (state.activeScreen === "client") {
    const invites = renderClientInvites(snapshot.clients, snapshot.instructor.timezone, state.clientInvites, now);
    return renderClientDetail(snapshot, state.selectedClientId, invites);
  }
  if (state.activeScreen === "requests") {
    return renderRequestManagement(snapshot, {
      deliveries: state.emailDeliveries,
      cards: state.deliveryCards,
      refreshPending: state.deliveryRefreshPending,
      refreshResult: state.deliveryRefreshResult,
      refreshError: state.deliveryRefreshError,
    }, isProviderSetupComplete(), state.requests);
  }
  const providerSettings = state.provider && state.providerDraft
    ? renderProviderSettings(state.provider, state.providerDraft, {
        pending: state.providerPending,
        error: state.providerError,
        fieldErrors: state.providerFieldErrors,
        success: state.providerSuccess,
        setupPrompt: state.providerSetupPrompt,
      })
    : `<section class="provider-settings-loading" aria-live="polite">Loading provider settings…</section>`;
  const policy = state.schedulingPolicy ?? snapshot.scheduling_policy;
  const draft = state.schedulingPolicyDraft ?? schedulingPolicyDraftFromPolicy(policy);
  const isLive = instructorCommandApi.authMode === "live";
  return renderSettingsRules(policy, draft, isLive, {
    pending: state.policyPending,
    error: state.policyError,
    success: state.policySuccess,
    conflict: state.policyConflict,
    availability: state.availability,
  }, providerSettings, isLive ? renderGoogleCalendarSettings(state.googleCalendar) : "");
}

function wireEvents(): void {
  app.querySelector<HTMLButtonElement>("[data-sign-out]")?.addEventListener("click", async () => {
    await signOut();
  });

  app.querySelectorAll<HTMLButtonElement>("[data-screen]").forEach((button) => {
    button.addEventListener("click", () => {
      const nextScreen = button.dataset.screen as ScreenId;
      const enteringClients = nextScreen === "client" && state.activeScreen !== "client";
      if (nextScreen !== state.activeScreen) scheduleEditorRequestGate.invalidate();
      if (nextScreen !== "requests") state.requestAlternatives = null;
      if (nextScreen === "settings") openSettings();
      else setActiveScreen(nextScreen);
      state.providerSetupPrompt = "";
      if (nextScreen === "today") void refreshAgenda(authGeneration);
      if (enteringClients) void refreshClientInvites();
      else render();
      if (nextScreen === "finder" && state.finderClients === null && state.availability.status === "idle") {
        void refreshSlots(authGeneration);
      }
      focusActiveScreenNavigation(nextScreen);
    });
  });

  app.querySelectorAll<HTMLButtonElement>("[data-schedule-date]").forEach((button) => {
    button.addEventListener("click", () => {
      const date = parseCommandDate(button.dataset.scheduleDate);
      if (date) void changeScheduleDate(date);
    });
  });

  app.querySelectorAll<HTMLButtonElement>("[data-schedule-step]").forEach((button) => {
    button.addEventListener("click", () => {
      const step = button.dataset.scheduleStep;
      void changeScheduleDate(step === "today" ? null : shiftDateKey(activeScheduleDate(), step === "previous" ? -1 : 1));
    });
  });

  app.querySelector<HTMLButtonElement>("[data-retry-agenda]")?.addEventListener("click", retrySchedule);
  app.querySelectorAll<HTMLButtonElement>("[data-add-blocker]").forEach((button) => {
    button.addEventListener("click", openCreateBlockerEditor);
  });

  app.querySelectorAll<HTMLButtonElement>("[data-edit-blocker]").forEach((button) => {
    button.addEventListener("click", () => {
      openEditBlockerEditor(button.dataset.editBlocker ?? "");
    });
  });

  app.querySelectorAll<HTMLButtonElement>("[data-edit-appointment]").forEach((button) => {
    button.addEventListener("click", () => {
      void openAppointmentEditor(button.dataset.editAppointment ?? "");
    });
  });

  app.querySelectorAll<HTMLButtonElement>("[data-setup-required-action], [data-open-provider-settings]").forEach((button) => {
    button.addEventListener("click", () => {
      const action = button.dataset.setupRequiredAction;
      openSettings();
      state.providerSetupPrompt = action
        ? `Save provider settings before you ${action}.`
        : "Complete provider setup to schedule new lesson times.";
      render();
      app.querySelector<HTMLElement>("[data-setup-status]")?.focus({ preventScroll: true });
      app.querySelector<HTMLElement>("[data-provider-field='display_name']")?.focus();
    });
  });

  app.querySelector<HTMLSelectElement>("[data-client-picker]")?.addEventListener("change", (event) => {
    const target = event.currentTarget as HTMLSelectElement;
    state.selectedClientId = target.value;
    state.error = "";
    void refreshSlots(authGeneration);
  });

  const finder = app.querySelector<HTMLFormElement>("[data-finder-form]");
  finder?.addEventListener("submit", (event) => {
    event.preventDefault();
    if (state.availability.status === "refreshing") return;
    state.error = "";
    void refreshSlots(authGeneration);
  });
  finder?.addEventListener("input", () => {
    const dates = new FormData(finder);
    const range = {
      start_date: String(dates.get("start_date") ?? ""),
      end_date: String(dates.get("end_date") ?? ""),
    };
    const bounds = finderDateBounds();
    const previous = state.finderRange ?? bounds;
    if (range.start_date === previous.start_date && range.end_date === previous.end_date) return;
    state.finderRange = range;
    clearAvailability();
    const message = finderRangeError(range, bounds);
    const error = finder.querySelector<HTMLElement>("#finder-date-error")!;
    error.hidden = !message;
    error.textContent = message;
    finder.querySelectorAll<HTMLInputElement>('input[type="date"]').forEach((field) => {
      field.setAttribute("aria-invalid", String(Boolean(message)));
    });
    const submit = finder.querySelector<HTMLButtonElement>("[data-refresh-slots]")!;
    submit.disabled = !isProviderSetupComplete() || (state.finderClients !== null && !selectedFinderClient()?.default_location);
    submit.textContent = "Find safe starts";
    app.querySelector<HTMLElement>("[data-finder-results]")!.innerHTML = renderAvailabilityResults(null, state.availability);
  });

  app.querySelectorAll<HTMLButtonElement>("[data-retry-availability]").forEach((button) => {
    button.addEventListener("click", async () => {
      await retryAvailability();
    });
  });

  app.querySelectorAll<HTMLButtonElement>("[data-slot-id]").forEach((button) => {
    button.addEventListener("click", async () => {
      await bookSlot(button.dataset.slotId ?? "", button.dataset.calendarFocus ?? "");
    });
  });

  app.querySelectorAll<HTMLButtonElement>("[data-confirm-request]").forEach((button) => {
    button.addEventListener("click", async () => {
      if (state.requests.pending || state.requests.needsRefresh || state.requestAlternatives) return;
      const requestId = button.dataset.confirmRequest;
      const current = state.snapshot?.requests.find((request) => request.id === requestId);
      if (current?.status !== "pending" || current.requested_slot.id !== button.dataset.requestedSlot
        || current.requested_slot.start_time !== button.dataset.requestedStart) {
        state.requests.error = changedRequestMessage;
        render();
        return;
      }
      const generation = authGeneration;
      state.requests.pending = "confirm";
      render();
      await runAction(async (generation) => {
        let confirmation;
        try {
          confirmation = await instructorCommandApi.confirmRequest(
            current.id, button.dataset.confirmSlotId, current.requested_slot.id,
          );
        } catch (error) {
          if (!isCurrentSignedInGeneration(generation)) return;
          if (error instanceof InstructorCommandApiError && error.code === "LESSON_REQUEST_CHANGED") {
            state.requests.needsRefresh = true;
            state.requests.error = changedRequestMessage;
            return;
          }
          throw error;
        }
        if (!isCurrentSignedInGeneration(generation)) return;
        if (confirmation.email_delivery) patchEmailDeliveries([confirmation.email_delivery]);
        const appointmentId = confirmation.appointment_id ?? confirmation.appointment_ids[0] ?? null;
        await completePersistedAction(
          appointmentId,
          confirmation.calendar_links ?? null,
          button.dataset.calendarFocus ?? "",
          "requests",
          generation,
        );
      });
      if (isCurrentSignedInGeneration(generation)) {
        state.requests.pending = null;
        if (state.activeScreen === "requests" && !state.calendarHandoff) render();
      }
    });
  });

  app.querySelectorAll<HTMLButtonElement>("[data-alternatives-request]").forEach((button) => {
    button.addEventListener("click", () => {
      openRequestAlternatives(button.dataset.alternativesRequest ?? "");
    });
  });
  app.querySelector<HTMLButtonElement>("[data-refresh-requests]")?.addEventListener("click", () => {
    void refreshRequests();
  });

  wireEmailDeliveryEvents();
  wireClientInviteEvents();
  wireGoogleCalendarSettingsEvents();
  wireProviderSettingsEvents();
  wireSchedulingPolicyEvents();
}

function focusActiveScreenNavigation(screen: ScreenId): void {
  const controls = [...app.querySelectorAll<HTMLButtonElement>(`.nav-item[data-screen="${screen}"]`)]
    .filter((control) => control.getClientRects().length > 0);
  controls.at(-1)?.focus({ preventScroll: true });
}

function setActiveScreen(screen: ScreenId): void {
  if (state.activeScreen === "client" && screen !== "client") state.clientInvites = emptyClientInvites();
  state.activeScreen = screen;
}

function clientInviteContext() {
  const { snapshot, clientInvites: view } = state;
  const generation = authGeneration;
  if (state.activeScreen !== "client" || !snapshot?.instructor.id
    || !isCurrentSignedInGeneration(generation) || !snapshotBelongsToSession(snapshot)) return null;
  const instructorId = snapshot.instructor.id;
  return {
    view,
    generation,
    instructorId,
    isCurrent: () => isCurrentSignedInGeneration(generation)
      && state.activeScreen === "client"
      && state.clientInvites === view
      && state.snapshot?.instructor.id === instructorId,
  };
}

function wireClientInviteEvents(): void {
  const panel = app.querySelector<HTMLElement>("[data-client-invites]");
  if (!panel) return;
  const form = panel.querySelector<HTMLFormElement>("[data-invite-form]");
  form?.addEventListener("change", (event) => {
    if (panel.isConnected && event.target instanceof HTMLSelectElement) {
      state.clientInvites.clientId = event.target.value || null;
    }
  });
  form?.addEventListener("submit", (event) => {
    event.preventDefault();
    if (panel.isConnected) void saveClientInvite();
  });
  panel.addEventListener("click", (event) => {
    const button = event.target instanceof Element
      ? event.target.closest<HTMLButtonElement>("[data-invite-action]")
      : null;
    if (!panel.isConnected || !button || button.disabled) return;
    const action = button.dataset.inviteAction;
    if (action === "refresh") {
      void refreshClientInvites(true);
      return;
    }
    const index = Number(button.closest<HTMLElement>("[data-invite-index]")?.dataset.inviteIndex);
    const invite = state.clientInvites.invites?.[index];
    if (!invite) return;
    if (action === "copy") void copyClientInvite(invite);
    if (action === "email") void emailClientInvite(invite);
    if (action === "revoke" || action === "cancel") toggleInviteRevocation(invite, index, action === "revoke");
    if (action === "confirm") void saveClientInvite(invite.id);
  });
  panel.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !(event.target instanceof Element)
      || !event.target.closest(".client-invite-confirmation")) return;
    const cancel = panel.querySelector<HTMLButtonElement>('[data-invite-action="cancel"]:enabled');
    if (cancel) {
      event.preventDefault();
      cancel.click();
    }
  });
}

function focusClientInviteControl(key: string): void {
  const target = app.querySelector<HTMLElement>(`[data-invite-focus="${CSS.escape(key)}"]:not(:disabled)`)
    ?? app.querySelector<HTMLElement>('[data-invite-focus="feedback"]')
    ?? app.querySelector<HTMLElement>('[data-invite-focus="title"]');
  target?.focus({ preventScroll: true });
}

function scheduleClientInviteExpiry(now: number): void {
  const view = state.clientInvites;
  let nextExpiry = Infinity;
  for (const invite of view.invites ?? []) {
    if (invite.status !== "active") continue;
    const expiresAt = Date.parse(invite.expires_at);
    if (expiresAt > now) nextExpiry = Math.min(nextExpiry, expiresAt);
    else if (view.confirmingInviteId === invite.id) view.confirmingInviteId = null;
  }
  if (Number.isFinite(nextExpiry)) {
    clientInviteExpiryTimer = window.setTimeout(render, Math.min(nextExpiry - Date.now(), 2_147_483_647));
  }
}

async function refreshClientInvites(manual = false): Promise<void> {
  const context = clientInviteContext();
  if (!context || context.view.pending) return;
  const { view, generation, instructorId, isCurrent } = context;
  view.pending = true;
  view.invites = null;
  view.confirmingInviteId = null;
  view.feedback = { kind: "status", text: "Loading invites…" };
  render();
  try {
    // Let a previous visit's write finish before reading the list again.
    if (clientInviteWrite) await clientInviteWrite.catch(() => undefined);
    if (!isCurrent()) return;
    const invites = await instructorCommandApi.listClientInvites(instructorId);
    if (!isCurrent()) return;
    view.invites = invites;
    view.needsRefresh = false;
    view.feedback = manual ? { kind: "status", text: "Invites refreshed." } : null;
  } catch (error) {
    if (!isCurrent() || handleAuthFailure(error, undefined, generation) || handleChangedProvider(error, generation)) return;
    view.feedback = {
      kind: "alert",
      text: view.needsRefresh
        ? "Couldn’t refresh invites. Refresh and check the list before creating another link."
        : "Couldn’t load invites. Use Refresh invites to try again.",
    };
  }
  view.pending = false;
  render();
}

function toggleInviteRevocation(invite: ClientInvite, index: number, open: boolean): void {
  const context = clientInviteContext();
  if (!context || context.view.pending || context.view.needsRefresh) return;
  const { view } = context;
  if (clientInviteStatus(invite) !== "active") {
    render();
    return;
  }
  if (!open && view.feedback?.kind === "alert") {
    void refreshClientInvites(true);
    return;
  }
  view.confirmingInviteId = open ? invite.id : null;
  view.feedback = null;
  render();
  focusClientInviteControl(`${open ? "cancel" : "revoke"}-${index}`);
}

async function saveClientInvite(revokeId?: string): Promise<void> {
  const context = clientInviteContext();
  if (!context || context.view.pending || context.view.needsRefresh || clientInviteWrite) return;
  const { view, generation, instructorId, isCurrent } = context;
  const { invites, clientId, confirmingInviteId } = view;
  if (!invites) return;
  if (revokeId !== undefined) {
    const invite = invites.find((item) => item.id === revokeId);
    if (!invite || confirmingInviteId !== revokeId) return;
    if (clientInviteStatus(invite) !== "active") {
      render();
      return;
    }
  } else {
    if (confirmingInviteId) return;
    if (clientId !== null && !state.snapshot?.clients.some((client) => client.id === clientId)) {
      view.feedback = { kind: "alert", text: "That client is unavailable. Choose another client." };
      view.clientId = null;
      render();
      return;
    }
  }

  view.pending = true;
  view.feedback = { kind: "status", text: revokeId ? "Revoking invite…" : "Creating invite…", inviteId: revokeId };
  const request = revokeId === undefined
    ? instructorCommandApi.createClientInvite(clientId, instructorId)
    : instructorCommandApi.revokeClientInvite(revokeId, instructorId);
  clientInviteWrite = request;
  render();

  try {
    const invite = await request;
    if (!isCurrent()) return;
    if (revokeId !== undefined) {
      view.invites = invites.map((item) => item.id === invite.id ? invite : item);
      view.confirmingInviteId = null;
      view.feedback = {
        kind: "status", text: "Invite revoked.", inviteId: invite.id,
      };
    } else {
      view.invites = [invite, ...invites.filter((item) => item.id !== invite.id)];
      view.feedback = { kind: "status", text: "Invite created." };
    }
  } catch (error) {
    if (!isCurrent() || handleAuthFailure(error, undefined, generation) || handleChangedProvider(error, generation)) return;
    if (revokeId !== undefined) {
      view.feedback = { kind: "alert", text: "Couldn’t confirm revocation. Try again or refresh invites.", inviteId: revokeId };
    } else if (error instanceof InstructorCommandApiError && error.status === 404 && clientId !== null) {
      view.feedback = { kind: "alert", text: "That client is unavailable. Choose another client or reload Dayweave." };
    } else if (error instanceof InstructorCommandApiError && error.code === "INVITE_LINK_UNAVAILABLE") {
      view.feedback = { kind: "alert", text: "Invite sharing is temporarily unavailable. Try again later." };
    } else {
      view.needsRefresh = true;
      view.feedback = {
        kind: "alert",
        text: "Couldn’t confirm the link was created. Refresh invites and check the list before creating another link.",
      };
    }
  } finally {
    if (clientInviteWrite === request) clientInviteWrite = null;
  }
  view.pending = false;
  render();
}

async function emailClientInvite(invite: ClientInvite): Promise<void> {
  const context = clientInviteContext();
  if (!context || context.view.pending || context.view.confirmingInviteId || context.view.needsRefresh
    || clientInviteWrite || invite.client_id === null || !clientInviteShareUrl(invite)) return;
  const { view, generation, instructorId, isCurrent } = context;
  view.pending = true;
  view.feedback = { kind: "status", text: "Queuing invite email…", inviteId: invite.id };
  const request = instructorCommandApi.emailClientInvite(invite.id, instructorId);
  clientInviteWrite = request;
  render();

  try {
    const delivery = await request;
    if (!isCurrentSignedInGeneration(generation) || state.snapshot?.instructor.id !== instructorId) return;
    if (delivery) {
      patchEmailDeliveries([delivery]);
      if (state.activeScreen === "requests") render();
    }
    if (!isCurrent()) return;
    if (delivery) {
      const { label, tone } = emailDeliveryPresentation(delivery);
      view.feedback = {
        kind: tone === "warning" || tone === "danger" ? "alert" : "status",
        text: `${label}. ${delivery.can_edit_contact ? "Update the email address in Requests." : "See Email delivery in Requests."}`,
        inviteId: invite.id,
      };
    } else {
      view.feedback = { kind: "alert", text: "No invite email is on record.", inviteId: invite.id };
    }
  } catch (error) {
    if (!isCurrentSignedInGeneration(generation)
      || handleAuthFailure(error, undefined, generation)
      || handleChangedProvider(error, generation)
      || !isCurrent()) return;
    view.feedback = { kind: "alert", text: "Couldn’t confirm the invite email. Try again.", inviteId: invite.id };
  } finally {
    if (clientInviteWrite === request) clientInviteWrite = null;
    view.pending = false;
    if (isCurrent()) {
      render();
      focusClientInviteControl("feedback");
    }
  }
}

async function copyClientInvite(invite: ClientInvite): Promise<void> {
  const context = clientInviteContext();
  if (!context || context.view.pending || context.view.confirmingInviteId || context.view.needsRefresh) return;
  const { view, generation, instructorId, isCurrent } = context;
  view.pending = true;
  view.feedback = { kind: "status", text: "Checking link…", inviteId: invite.id };

  const freshLink = instructorCommandApi.listClientInvites(instructorId).then((invites) => {
    if (!isCurrent()) return null;
    view.invites = invites;
    const latest = invites.find((item) => item.id === invite.id);
    return latest ? clientInviteShareUrl(latest) : null;
  });
  const text = freshLink.then((url) => {
    if (!url || !isCurrent()) throw new Error("Invite link is unavailable.");
    return url;
  });
  // A browser can deny clipboard permission before it reads the promised text.
  void text.catch(() => undefined);
  const writing = writeClientInviteLink(text);
  render();

  const [lookup, write] = await Promise.allSettled([freshLink, writing]);
  if (!isCurrent()) return;
  view.pending = false;
  if (lookup.status === "rejected") {
    const error = lookup.reason;
    if (handleAuthFailure(error, undefined, generation) || handleChangedProvider(error, generation)) return;
    view.feedback = { kind: "alert", text: "Couldn’t verify the invite. Try again.", inviteId: invite.id };
  } else if (!lookup.value) {
    view.feedback = { kind: "alert", text: "This invite’s share link is unavailable." };
  } else {
    view.feedback = write.status === "fulfilled"
      ? { kind: "status", text: "Invite link copied.", inviteId: invite.id }
      : { kind: "alert", text: "Couldn’t copy the link. Check your browser’s clipboard permission and try again.", inviteId: invite.id };
  }
  render();
}

async function writeClientInviteLink(text: Promise<string>): Promise<void> {
  const clipboard = navigator.clipboard;
  if (typeof clipboard?.write === "function" && typeof ClipboardItem === "function") {
    // Start the clipboard write in the click handler. The API supplies text after verifying ownership.
    await clipboard.write([new ClipboardItem({ "text/plain": text })]);
    return;
  }
  await clipboard.writeText(await text);
}

function focusScheduleControl(selector: string): void {
  app.querySelector<HTMLButtonElement>(selector)?.focus({ preventScroll: true });
}

function focusSelectedScheduleDate(): void {
  focusScheduleControl('[data-schedule-date][aria-current="date"]');
}

function retrySchedule(): void {
  scheduleEditorRequestGate.invalidate();
  state.error = "";
  void refreshAgenda(authGeneration);
  void refreshAgendaSnapshot(authGeneration, activeScheduleDate());
  render();
  focusSelectedScheduleDate();
}

function renderScheduleUpdate(): void {
  if (state.activeScreen === "today" && !state.appointmentEditor && !state.blockerEditor && !state.calendarHandoff) render();
}

async function changeScheduleDate(date: string | null): Promise<void> {
  if (date !== null && date === activeScheduleDate()) return;
  scheduleEditorRequestGate.invalidate();
  const generation = authGeneration;
  state.scheduleDate = date ?? (instructorCommandApi.authMode === "mock" ? providerLocalToday() : null);
  if (date === null) state.agendaToday = null;
  persistScheduleSelection();
  state.error = "";
  void refreshAgenda(generation);
  render();
  try {
    if (await refreshScheduleSnapshot(generation)) renderScheduleUpdate();
  } catch (error) {
    if (handleAuthFailure(error, undefined, generation)) return;
    if (instructorCommandApi.authMode === "mock" && state.snapshot) {
      state.scheduleDate = state.snapshot.date;
      persistScheduleSelection();
      state.error = formatApiError(error);
      renderScheduleUpdate();
    }
  }
}

async function refreshScheduleSnapshot(
  generation: number,
  date = activeScheduleDate(),
): Promise<boolean> {
  const token = scheduleSnapshotRequestGate.next();
  const current = () => (
    isCurrentSignedInGeneration(generation)
    && scheduleSnapshotRequestGate.isCurrent(token)
    && activeScheduleDate() === date
  );
  try {
    const snapshot = await instructorCommandApi.getSnapshot(instructorId, date);
    if (!isCurrentSignedInGeneration(generation)) return false;
    if (!snapshotBelongsToSession(snapshot)) {
      invalidateChangedProvider();
      return false;
    }
    if (!current()) return false;
    if (snapshot.date !== date) throw new Error("We couldn’t load the requested schedule date.");
    const applied = applySnapshot(snapshot);
    if (applied && state.activeScreen === "requests") render();
    return applied;
  } catch (error) {
    if (!current()) return false;
    throw error;
  }
}

async function refreshAgenda(
  generation: number, persistedMessage?: string, retryMidnight = true,
): Promise<boolean | undefined> {
  if (
    instructorCommandApi.authMode !== "live"
    || !isCurrentSignedInGeneration(generation)
    || state.activeScreen !== "today"
    || !state.snapshot
  ) return;
  const instructor = state.authSession?.coach.instructor_id;
  if (!instructor || instructor !== state.snapshot.instructor.id) {
    invalidateChangedProvider();
    return;
  }

  const token = agendaRequestGate.next();
  const date = state.scheduleDate;
  const previousTimeZone = agendaTimeZone(state.agenda);
  const requestedAt = new Date();
  const sameSession = () => (
    isCurrentSignedInGeneration(generation)
    && state.authSession?.coach.instructor_id === instructor
  );
  const current = () => (
    sameSession()
    && state.activeScreen === "today"
    && state.scheduleDate === date
    && agendaRequestGate.isCurrent(token)
  );
  state.agenda = { status: "loading", timezone: previousTimeZone };
  try {
    const agenda = await instructorCommandApi.getAgenda(instructor, date ?? undefined);
    if (!sameSession()) return;
    if (agenda.instructor_id !== instructor) {
      invalidateChangedProvider();
      return;
    }
    if (!current()) return;
    const responseTimeZone = supportedScheduleTimeZone(agenda.timezone);
    const localDate = dateKeyInTimeZone(new Date(), responseTimeZone ?? scheduleTimeZone());
    const rolledOver = agenda.date !== agenda.today
      || (responseTimeZone !== null && agenda.today !== localDate
        && dateKeyInTimeZone(requestedAt, responseTimeZone) !== localDate);
    if (date === null && retryMidnight && rolledOver) {
      state.agendaToday = null;
      return refreshAgenda(generation, persistedMessage, false);
    }
    if (
      agenda.date !== (date ?? agenda.today)
      || parseCommandDate(agenda.today) !== agenda.today
      || typeof agenda.timezone !== "string" || !agenda.timezone
      || !Array.isArray(agenda.items)
      || agenda.items.some((item) => item.kind === "lesson" && item.status === "scheduled" && inactiveAppointmentIds.has(item.id))
    ) {
      state.agenda = { status: "error", timezone: previousTimeZone };
    } else {
      state.agenda = { status: "loaded", response: { ...agenda, items: currentScheduleItems(agenda.items) } };
      state.agendaToday = { date: agenda.today, observedLocalDate: localDate };
      const snapshotTimeZoneChanged = agenda.timezone !== state.snapshot?.instructor.timezone;
      if (snapshotTimeZoneChanged || (date === null && agenda.date !== state.snapshot?.date)) {
        if (date === null) persistScheduleSelection();
        if (snapshotTimeZoneChanged) clearAvailability();
        void refreshAgendaSnapshot(generation, agenda.date, persistedMessage);
      }
    }
  } catch (error) {
    if (!sameSession() || handleAuthFailure(error, persistedMessage, generation)) return;
    if (handleChangedProvider(error, generation)) return;
    if (!current()) return;
    if (date === null) {
      state.agendaToday = null;
      const fallbackDate = activeScheduleDate();
      if (state.snapshot?.date !== fallbackDate) {
        void refreshAgendaSnapshot(generation, fallbackDate, persistedMessage);
      }
    }
    state.agenda = { status: "error", timezone: previousTimeZone };
  }
  renderScheduleUpdate();
  return state.agenda.status === "loaded" && state.agenda.response.status !== "schedule_changed";
}

async function refreshAgendaSnapshot(generation: number, date: string, persistedMessage?: string): Promise<void> {
  try {
    if (await refreshScheduleSnapshot(generation, date)) {
      if (state.activeScreen === "finder") render();
      else renderScheduleUpdate();
    }
  } catch (error) {
    handleAuthFailure(error, persistedMessage, generation);
  }
}

async function openAppointmentEditor(appointmentId: string): Promise<void> {
  const generation = authGeneration;
  const snapshot = state.snapshot;
  if (!snapshot || !isCurrentSignedInGeneration(generation) || state.activeScreen !== "today"
    || state.appointmentEditor || state.blockerEditor || state.calendarHandoff) return;
  const instructorId = state.authSession?.coach.instructor_id ?? state.provider?.id;
  if (!instructorId || !snapshotBelongsToSession(snapshot)) return;

  const date = activeScheduleDate();
  const agenda = instructorCommandApi.authMode === "live" ? state.agenda : undefined;
  const selected = scheduleItems(snapshot, date, agenda).find((item): item is EditableAppointment => (
    item.id === appointmentId && isEditableAppointment(item)
  ));
  if (!selected || inactiveAppointmentIds.has(appointmentId)) return;

  const token = scheduleEditorRequestGate.next();
  const providerTimeZone = supportedScheduleTimeZone(agendaTimeZone(agenda) ?? snapshot.instructor.timezone);
  const timeZone = providerTimeZone ?? (agenda ? "UTC" : scheduleTimeZone());
  const matchingSnapshotAppointment = () => state.snapshot?.date === date
    ? state.snapshot.schedule.find((item): item is EditableAppointment => (
      item.id === appointmentId && isEditableAppointment(item) && item.revision === selected.revision
    ))
    : undefined;
  let appointment = matchingSnapshotAppointment();

  // The agenda can clip an appointment at either edge of the selected day.
  if (!appointment && agenda?.status === "loaded") {
    try {
      if (await refreshScheduleSnapshot(generation, date)) appointment = matchingSnapshotAppointment();
    } catch (error) {
      if (handleAuthFailure(error, undefined, generation) || handleChangedProvider(error, generation)) return;
    }
    if (!isCurrentSignedInGeneration(generation) || !scheduleEditorRequestGate.isCurrent(token)
      || state.activeScreen !== "today" || activeScheduleDate() !== date) return;
    if (!appointment) {
      state.error = "The appointment’s full time couldn’t be loaded. Refresh Schedule before editing it.";
      render();
      return;
    }
  }

  state.error = "";
  state.appointmentEditor = { appointment: appointment ?? selected, instructorId, timeZone, view: { status: "options" } };
  render();
}

function wireAppointmentEditorEvents(previousFocus: string | undefined, scrollTop: number): void {
  const dialog = app.querySelector<HTMLElement>("[data-appointment-dialog]");
  const editor = state.appointmentEditor;
  if (!dialog || !editor) return;

  dialog.querySelector("[data-appointment-dismiss]")?.addEventListener("click", closeAppointmentEditor);
  dialog.querySelector("[data-appointment-option]")?.addEventListener("click", () => {
    if (editor.view.status !== "options") return;
    editor.view = { status: "confirm" };
    render();
  });
  dialog.querySelector("[data-appointment-confirm]")?.addEventListener("click", () => {
    void cancelAppointment();
  });
  dialog.querySelector("[data-appointment-reschedule]")?.addEventListener("click", () => {
    if (editor.view.status !== "options") return;
    const picker: AppointmentRescheduleModel = {
      requestedDate: "", bounds: null, result: null, step: { status: "searching" },
    };
    editor.view = { status: "reschedule", picker };
    void searchAppointmentReschedule(editor, picker, "");
  });
  if (editor.view.status === "reschedule") {
    const { picker } = editor.view;
    wireAppointmentRescheduleEvents(dialog, editor, picker);
    const content = dialog.querySelector<HTMLElement>("[data-appointment-scroll]")!;
    if (!("slot" in picker.step)) content.scrollTop = scrollTop;
  }
  dialog.querySelector("[data-appointment-refresh]")?.addEventListener("click", () => {
    state.appointmentEditor = null;
    retrySchedule();
  });
  app.querySelector("[data-appointment-backdrop]")?.addEventListener("click", (event) => {
    if (event.target === event.currentTarget) closeAppointmentEditor();
  });
  dialog.addEventListener("keydown", (event) => trapDialogFocus(event, dialog, closeAppointmentEditor));

  const previous = previousFocus
    ? dialog.querySelector<HTMLElement>(`[data-appointment-focus="${CSS.escape(previousFocus)}"]:not(:disabled)`)
    : null;
  const dismiss = editor.view.status === "options" || editor.view.status === "confirm"
    ? dialog.querySelector<HTMLButtonElement>("[data-appointment-dismiss]")
    : null;
  (previous ?? dismiss ?? dialog).focus({ preventScroll: true });
}

function closeAppointmentEditor(): void {
  const editor = state.appointmentEditor;
  if (!editor || editor.view.status === "pending") return;
  const rescheduleStep = editor.view.status === "reschedule" ? editor.view.picker.step.status : null;
  if (rescheduleStep === "saving") return;
  state.appointmentEditor = null;
  if (rescheduleStep === "retry-confirm") {
    retrySchedule();
    return;
  }
  render();
  if (state.calendarHandoff) return;
  const pencil = app.querySelector<HTMLButtonElement>(`[data-edit-appointment="${CSS.escape(editor.appointment.id)}"]`);
  if (pencil) pencil.focus({ preventScroll: true });
  else focusSelectedScheduleDate();
}

function wireAppointmentRescheduleEvents(
  dialog: HTMLElement,
  editor: AppointmentEditorModel,
  picker: AppointmentRescheduleModel,
): void {
  const date = dialog.querySelector<HTMLInputElement>("[data-appointment-reschedule-date]");
  date?.addEventListener("change", () => {
    if (date.value !== picker.requestedDate) void searchAppointmentReschedule(editor, picker, date.value);
  });
  dialog.querySelector("[data-appointment-reschedule-all]")?.addEventListener("click", () => {
    void searchAppointmentReschedule(editor, picker, "");
  });
  dialog.querySelector("[data-appointment-reschedule-retry]")?.addEventListener("click", () => {
    void searchAppointmentReschedule(editor, picker, picker.requestedDate);
  });
  dialog.querySelectorAll<HTMLButtonElement>("[data-appointment-reschedule-slot]").forEach((button) => {
    button.addEventListener("click", () => {
      if (picker.step.status !== "ready") return;
      const slot = picker.result?.slots.find((item) => item.id === button.dataset.appointmentRescheduleSlot);
      if (!slot) return;
      picker.step = { status: "confirm", slot };
      render();
    });
  });
  dialog.querySelector("[data-appointment-reschedule-back]")?.addEventListener("click", () => {
    if (picker.step.status !== "confirm") return;
    const slotId = picker.step.slot.id;
    picker.step = { status: "ready" };
    render();
    app.querySelector<HTMLElement>(`[data-appointment-reschedule-slot="${CSS.escape(slotId)}"]`)?.focus();
  });
  dialog.querySelector("[data-appointment-reschedule-confirm]")?.addEventListener("click", () => {
    void rescheduleAppointment(editor, picker);
  });
}

function isCurrentAppointmentEditor(editor: AppointmentEditorModel, generation: number): boolean {
  return isCurrentSignedInGeneration(generation)
    && state.appointmentEditor === editor
    && (state.authSession?.coach.instructor_id ?? state.provider?.id) === editor.instructorId;
}

async function searchAppointmentReschedule(
  editor: AppointmentEditorModel,
  picker: AppointmentRescheduleModel,
  requestedDate: string,
): Promise<void> {
  const generation = authGeneration;
  if (!isCurrentAppointmentEditor(editor, generation)) return;
  if (requestedDate && picker.bounds && (
    !parseCommandDate(requestedDate)
    || requestedDate < picker.bounds.start_date || requestedDate > picker.bounds.end_date
  )) {
    picker.requestedDate = requestedDate;
    picker.step = {
      status: "retry-search",
      message: `Choose a date from ${formatShortDate(picker.bounds.start_date)} through ${formatShortDate(picker.bounds.end_date)}.`,
    };
    render();
    return;
  }
  const pending = { status: "searching" } as const;
  picker.requestedDate = requestedDate;
  picker.step = pending;
  render();
  const current = () => isCurrentAppointmentEditor(editor, generation) && picker.step === pending;
  try {
    const result = await instructorCommandApi.searchAppointmentReschedule(editor.appointment.id, {
      expected_revision: editor.appointment.revision,
      ...(requestedDate ? { requested_date: requestedDate } : {}),
    }, editor.instructorId);
    if (!current()) return;
    if (
      typeof result?.client_name !== "string" || typeof result.location_address !== "string"
      || !Number.isSafeInteger(result.duration_mins) || result.duration_mins <= 0
      || !supportedScheduleTimeZone(result.timezone)
      || !parseCommandDate(result.start_date) || !parseCommandDate(result.end_date) || result.start_date > result.end_date
      || !Array.isArray(result.slots)
      || result.slots.some((slot) => (
        typeof slot?.id !== "string" || !slot.id || !(Date.parse(slot.start_iso) < Date.parse(slot.end_iso))
        || (requestedDate && dateKeyInTimeZone(new Date(slot.start_iso), result.timezone) !== requestedDate)
      ))
    ) throw new Error("Invalid reschedule options.");
    if (!requestedDate) picker.bounds = { start_date: result.start_date, end_date: result.end_date };
    picker.result = result;
    picker.step = { status: "ready" };
  } catch (error) {
    if (!current() || handleAuthFailure(error, undefined, generation) || handleChangedProvider(error, generation)) return;
    showRescheduleFailure(editor, picker, error);
  }
  render();
}

async function rescheduleAppointment(editor: AppointmentEditorModel, picker: AppointmentRescheduleModel): Promise<void> {
  const generation = authGeneration;
  if (!isCurrentAppointmentEditor(editor, generation) || !picker.result
    || (picker.step.status !== "confirm" && picker.step.status !== "retry-confirm")) return;
  const { slot } = picker.step;
  const { appointment, instructorId } = editor;
  const { timezone } = picker.result;
  const pending = { status: "saving", slot } as const;
  picker.step = pending;
  render();
  const current = () => isCurrentAppointmentEditor(editor, generation) && picker.step === pending;
  let replacementDate: string;
  try {
    const replacement = await instructorCommandApi.rescheduleAppointment(appointment.id, {
      expected_revision: appointment.revision, slot_id: slot.id,
    }, instructorId);
    if (!current()) return;
    if (
      typeof replacement?.appointment_id !== "string" || !replacement.appointment_id || replacement.appointment_id === appointment.id
      || Date.parse(replacement.start_iso) !== Date.parse(slot.start_iso)
      || Date.parse(replacement.end_iso) !== Date.parse(slot.end_iso)
    ) throw new Error("Unexpected reschedule confirmation.");
    replacementDate = dateKeyInTimeZone(new Date(replacement.start_iso), timezone);
  } catch (error) {
    if (!current() || handleAuthFailure(error, undefined, generation) || handleChangedProvider(error, generation)) return;
    showRescheduleFailure(editor, picker, error, slot);
    render();
    return;
  }

  retireAppointment(appointment, instructorId);
  state.appointmentEditor = null;
  if (replacementDate !== activeScheduleDate()) {
    state.scheduleDate = replacementDate;
    persistScheduleSelection();
  }
  state.toast = "Appointment rescheduled.";
  await refreshAfterAppointmentChange(generation, "rescheduled");
}

function showRescheduleFailure(
  { appointment }: AppointmentEditorModel, picker: AppointmentRescheduleModel, error: unknown, slot?: AppointmentRescheduleSlot,
): void {
  if (error instanceof InstructorCommandApiError) {
    const { code, status } = error;
    if (code === "APPOINTMENT_STALE" || status === 404) {
      rejectedAppointmentRevisions.set(appointment.id, appointment.revision);
      updateCurrentScheduleItems();
      picker.step = { status: "refresh-schedule", message: "This appointment changed. Refresh Schedule to see its latest details." };
      return;
    }
    if (code === "APPOINTMENT_NOT_RESCHEDULABLE") {
      picker.step = { status: "refresh-schedule", message: "Only scheduled one-time appointments can be rescheduled. Refresh Schedule to see its current status." };
      return;
    }
    if (code === "RESCHEDULE_OPTION_UNAVAILABLE" || code === "SCHEDULING_CONFLICT") {
      picker.step = { status: "retry-search", message: "That time is no longer available. Refresh times to choose another." };
      return;
    }
  }
  picker.step = slot
    ? { status: "retry-confirm", slot, message: "We couldn’t confirm the move. Retry this exact time or refresh Schedule to check." }
    : { status: "retry-search", message: "We couldn’t load recommended times. Refresh times to try again." };
}

async function cancelAppointment(): Promise<void> {
  const generation = authGeneration;
  const editor = state.appointmentEditor;
  if (!editor || !isCurrentSignedInGeneration(generation)) return;
  if (editor.view.status !== "confirm" && !(editor.view.status === "error" && !editor.view.refresh)) return;

  editor.view = { status: "pending" };
  render();
  const { appointment, instructorId } = editor;
  const current = () => isCurrentAppointmentEditor(editor, generation);
  try {
    await instructorCommandApi.cancelAppointment(appointment.id, appointment.revision, instructorId);
  } catch (error) {
    if (!current() || handleAuthFailure(error, undefined, generation) || handleChangedProvider(error, generation)) return;
    const failure = appointmentCancellationError(error);
    if (failure.refresh) {
      rejectedAppointmentRevisions.set(appointment.id, appointment.revision);
      updateCurrentScheduleItems();
    }
    editor.view = failure;
    render();
    return;
  }
  if (!current()) return;

  retireAppointment(appointment, instructorId);
  state.appointmentEditor = null;
  state.toast = "Appointment cancelled.";
  await refreshAfterAppointmentChange(generation, "cancelled");
}

function appointmentCancellationError(error: unknown): Extract<AppointmentEditorModel["view"], { status: "error" }> {
  if (error instanceof InstructorCommandApiError) {
    if (error.code === "APPOINTMENT_STALE") {
      return { status: "error", refresh: true, message: "This appointment changed. Refresh Schedule to see its latest details." };
    }
    if (error.code === "APPOINTMENT_NOT_CANCELLABLE") {
      return { status: "error", refresh: true, message: "This appointment can no longer be cancelled. Refresh Schedule to see its current status." };
    }
    if (error.status === 404) {
      return { status: "error", refresh: true, message: "This appointment is no longer available. Refresh Schedule to see the latest appointments." };
    }
  }
  return { status: "error", refresh: false, message: "We couldn’t confirm the cancellation. Try again." };
}

function currentScheduleItems(items: ScheduleItem[]): ScheduleItem[] {
  return items
    .filter((item) => item.kind !== "lesson" || (item.status !== "rescheduled" && !inactiveAppointmentIds.has(item.id)))
    .map((item) => {
      const rejectedRevision = rejectedAppointmentRevisions.get(item.id);
      if (isEditableAppointment(item) && rejectedRevision !== undefined && item.revision <= rejectedRevision) {
        return { ...item, revision: null };
      }
      return item;
    });
}

function updateCurrentScheduleItems(): void {
  if (state.snapshot) {
    state.snapshot = { ...state.snapshot, schedule: currentScheduleItems(state.snapshot.schedule) };
  }
  if (state.agenda.status === "loaded") {
    const agenda = state.agenda.response;
    state.agenda = { status: "loaded", response: { ...agenda, items: currentScheduleItems(agenda.items) } };
  }
}

function recordInactiveAppointment(appointmentId: string): void {
  inactiveAppointmentIds.add(appointmentId);
  if (state.calendarHandoff?.appointmentId === appointmentId) state.calendarHandoff = null;
  updateCurrentScheduleItems();
}

function retireAppointment(appointment: EditableAppointment, instructorId: string): void {
  recordInactiveAppointment(appointment.id);
  const context = state.availabilityContext;
  if (context?.instructorId === instructorId && context.clientId === appointment.client_id) {
    context.bookingAttempts.delete(Date.parse(appointment.start_time));
  }
  clearAvailability("stale");
}

async function refreshAfterAppointmentChange(generation: number, action: "cancelled" | "rescheduled"): Promise<void> {
  const selection = state.scheduleDate;
  const persistedMessage = `The appointment was ${action}. Sign in again to see the updated schedule.`;
  const agenda = refreshAgenda(generation, persistedMessage);
  const snapshotFailure = refreshScheduleSnapshot(generation).then(
    () => false,
    (error: unknown) => {
      if (!handleAuthFailure(error, persistedMessage, generation)) handleChangedProvider(error, generation);
      return true;
    },
  );
  render();
  if (!state.calendarHandoff) focusSelectedScheduleDate();

  const find = action === "rescheduled"
    ? refreshAvailabilityContext(state.availabilityContext, generation, false, persistedMessage)
    : undefined;
  const [agendaRefreshed, snapshotFailed] = await Promise.all([agenda, snapshotFailure, find]);
  if (!isCurrentSignedInGeneration(generation) || state.activeScreen !== "today" || state.scheduleDate !== selection) return;
  if (agendaRefreshed === false || snapshotFailed) {
    state.error = `The appointment was ${action}. Reload the page to get the latest schedule details.`;
  }
  renderScheduleUpdate();
}

function openCreateBlockerEditor(): void {
  if (!state.snapshot || state.appointmentEditor) return;
  scheduleEditorRequestGate.invalidate();
  const date = activeScheduleDate();
  state.blockerReturnFocus = { kind: "add" };
  const draft: BlockerMutation = {
    kind: "break",
    title: "Break",
    date,
    start_time: "12:00",
    end_time: "12:30",
    location_address: null,
  };
  state.blockerEditor = {
    mode: "create",
    instructorId: state.snapshot.instructor.id,
    timeZone: agendaTimeZone(state.agenda) ?? state.snapshot.instructor.timezone,
    blockerId: null,
    revision: null,
    crossesMidnight: false,
    idempotencyKey: newIdempotencyKey(`blocker:${date}`),
    draft: copyBlockerDraft(draft),
    initialDraft: copyBlockerDraft(draft),
    pending: false,
    error: "",
    deleteConfirm: false,
    discardConfirm: false,
  };
  render();
}

async function openEditBlockerEditor(blockerId: string): Promise<void> {
  const snapshot = state.snapshot;
  if (!snapshot || state.appointmentEditor) return;
  const generation = authGeneration;
  const token = scheduleEditorRequestGate.next();
  const agenda = instructorCommandApi.authMode === "live" ? state.agenda : undefined;
  const date = activeScheduleDate();
  const blocker = scheduleItems(snapshot, date, agenda).find((item) => item.id === blockerId);
  if (!blocker || !isScheduleBlocker(blocker)) return;
  if (!Number.isInteger(blocker.revision) || blocker.revision < 1) {
    state.error = "This schedule event is missing its revision. Reload before editing it.";
    render();
    return;
  }
  const current = () => (
    isCurrentSignedInGeneration(generation)
    && scheduleEditorRequestGate.isCurrent(token)
    && state.activeScreen === "today"
    && activeScheduleDate() === date
    && !state.blockerEditor
  );
  let saved: ProviderBlocker | undefined;
  // Agenda intervals may be clipped at midnight, so edit only the full saved event.
  if (agenda) {
    try {
      const blockers = await instructorCommandApi.getBlockers(date, snapshot.instructor.id);
      if (!current()) return;
      saved = blockers.find((item) => item.id === blockerId && item.revision === blocker.revision);
    } catch (error) {
      if (handleAuthFailure(error, undefined, generation) || handleChangedProvider(error, generation)) return;
      if (!current()) return;
    }
    if (!saved) {
      state.error = "The saved event couldn’t be loaded. Refresh Schedule before editing it.";
      render();
      return;
    }
  }
  const timeZone = saved?.timezone ?? snapshot.instructor.timezone;
  const start = saved
    ? { date: saved.local_date, time: saved.local_start_time }
    : scheduleLocalFields(blocker.start_time, scheduleTimeZone(timeZone));
  const end = saved
    ? { date: saved.end_time.slice(0, 10), time: saved.local_end_time }
    : scheduleLocalFields(blocker.end_time, scheduleTimeZone(timeZone));
  const draft: BlockerMutation = {
    kind: blocker.kind,
    title: blocker.title,
    date: start.date,
    start_time: start.time,
    end_time: end.time,
    location_address: blocker.location?.address ?? null,
  };
  state.blockerReturnFocus = { kind: "edit", id: blocker.id };
  state.blockerEditor = {
    mode: "edit",
    instructorId: snapshot.instructor.id,
    timeZone,
    blockerId: blocker.id,
    revision: blocker.revision,
    crossesMidnight: start.date !== end.date,
    idempotencyKey: "",
    draft: copyBlockerDraft(draft),
    initialDraft: copyBlockerDraft(draft),
    pending: false,
    error: "",
    deleteConfirm: false,
    discardConfirm: false,
  };
  render();
}

function wireBlockerEditorEvents(): void {
  const dialog = app.querySelector<HTMLElement>("[data-blocker-dialog]");
  const editor = state.blockerEditor;
  if (!dialog || !editor) return;

  app.querySelector<HTMLButtonElement>("[data-blocker-close]")?.addEventListener("click", closeBlockerEditor);
  app.querySelector<HTMLElement>("[data-blocker-backdrop]")?.addEventListener("click", (event) => {
    if (event.target === event.currentTarget && !editor.pending && !editor.deleteConfirm) {
      closeBlockerEditor();
    }
  });
  app.querySelectorAll<HTMLInputElement>('input[name="kind"]').forEach((control) => {
    control.addEventListener("change", () => {
      const form = app.querySelector<HTMLFormElement>("[data-blocker-form]");
      if (!form || !state.blockerEditor) return;
      state.blockerEditor.draft = blockerDraftFromForm(form);
      state.blockerEditor.error = "";
      render();
      app.querySelector<HTMLInputElement>(`input[name="kind"][value="${control.value}"]`)?.focus();
    });
  });
  app.querySelector<HTMLFormElement>("[data-blocker-form]")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (event.currentTarget instanceof HTMLFormElement) {
      await saveBlockerEditor(event.currentTarget);
    }
  });
  app.querySelector<HTMLButtonElement>("[data-blocker-remove]")?.addEventListener("click", () => {
    if (!state.blockerEditor || state.blockerEditor.pending) return;
    const form = app.querySelector<HTMLFormElement>("[data-blocker-form]");
    if (form && !state.blockerEditor.crossesMidnight) state.blockerEditor.draft = blockerDraftFromForm(form);
    state.blockerEditor.deleteConfirm = true;
    state.blockerEditor.error = "";
    render();
  });
  app.querySelector<HTMLButtonElement>("[data-blocker-keep]")?.addEventListener("click", () => {
    if (!state.blockerEditor || state.blockerEditor.pending) return;
    state.blockerEditor.deleteConfirm = false;
    state.blockerEditor.error = "";
    render();
  });
  app.querySelector<HTMLButtonElement>("[data-blocker-discard-keep]")?.addEventListener("click", () => {
    if (!state.blockerEditor || state.blockerEditor.pending) return;
    state.blockerEditor.discardConfirm = false;
    state.blockerEditor.error = "";
    render();
  });
  app.querySelector<HTMLButtonElement>("[data-blocker-confirm-discard]")?.addEventListener("click", () => {
    if (!state.blockerEditor || state.blockerEditor.pending) return;
    dismissBlockerEditor();
  });
  app.querySelector<HTMLButtonElement>("[data-blocker-confirm-remove]")?.addEventListener("click", async () => {
    await removeBlockerEditorEvent();
  });
  dialog.addEventListener("keydown", (event) => trapBlockerDialogFocus(event, dialog));
  dialog.focus();
}

function closeBlockerEditor(): void {
  if (!state.blockerEditor || state.blockerEditor.pending) return;
  if (state.blockerEditor.deleteConfirm) {
    state.blockerEditor.deleteConfirm = false;
    state.blockerEditor.error = "";
    render();
    return;
  }
  if (state.blockerEditor.discardConfirm) {
    state.blockerEditor.discardConfirm = false;
    state.blockerEditor.error = "";
    render();
    return;
  }
  const form = app.querySelector<HTMLFormElement>("[data-blocker-form]");
  if (form && !state.blockerEditor.crossesMidnight) {
    state.blockerEditor.draft = blockerDraftFromForm(form);
  }
  if (!sameBlockerDraft(state.blockerEditor.draft, state.blockerEditor.initialDraft)) {
    state.blockerEditor.discardConfirm = true;
    state.blockerEditor.error = "";
    render();
    return;
  }
  dismissBlockerEditor();
}

function dismissBlockerEditor(): void {
  state.blockerEditor = null;
  state.blockerFocusPending = state.blockerReturnFocus;
  state.blockerReturnFocus = null;
  render();
}

function copyBlockerDraft(draft: BlockerMutation): BlockerMutation {
  return { ...draft };
}

function sameBlockerDraft(left: BlockerMutation, right: BlockerMutation): boolean {
  return left.kind === right.kind
    && left.title === right.title
    && left.date === right.date
    && left.start_time === right.start_time
    && left.end_time === right.end_time
    && left.location_address === right.location_address;
}

function blockerDraftFromForm(form: HTMLFormElement): BlockerMutation {
  const data = new FormData(form);
  const kindValue = String(data.get("kind") ?? "break");
  const kind = isBlockerKind(kindValue) ? kindValue : "break";
  const location = kind === "personal" ? String(data.get("location_address") ?? "").trim() : "";
  return {
    kind,
    title: String(data.get("title") ?? "").trim(),
    date: String(data.get("date") ?? ""),
    start_time: String(data.get("start_time") ?? ""),
    end_time: String(data.get("end_time") ?? ""),
    location_address: location || null,
  };
}

function blockerDraftError(draft: BlockerMutation): string {
  if (!draft.title) return "Enter a title for this schedule event.";
  if (!draft.date || !draft.start_time || !draft.end_time) return "Choose a date, start time, and end time.";
  if (draft.end_time <= draft.start_time) return "End time must be later than start time.";
  return "";
}

async function saveBlockerEditor(form: HTMLFormElement): Promise<void> {
  const editor = state.blockerEditor;
  if (!editor || editor.pending || editor.crossesMidnight) return;
  editor.draft = blockerDraftFromForm(form);
  editor.error = blockerDraftError(editor.draft);
  if (editor.error) {
    render();
    app.querySelector<HTMLElement>("[data-blocker-status]")?.focus();
    return;
  }
  if (editor.mode === "edit" && editor.revision === null) {
    editor.error = "This schedule event is missing its revision. Reload before saving it.";
    render();
    app.querySelector<HTMLElement>("[data-blocker-status]")?.focus();
    return;
  }

  const generation = authGeneration;
  editor.pending = true;
  editor.error = "";
  render();
  let persisted = false;
  try {
    const payload = { ...editor.draft, expected_timezone: editor.timeZone || undefined };
    const saved = editor.mode === "create"
      ? await instructorCommandApi.createBlocker(payload, editor.idempotencyKey, editor.instructorId)
      : await instructorCommandApi.updateBlocker(editor.blockerId ?? "", {
          ...payload,
          expected_revision: editor.revision!,
        }, editor.instructorId);
    persisted = true;
    if (!isCurrentSignedInGeneration(generation)) return;
    await refreshAfterBlockerMutation(generation, saved.local_date, saved.id, "saved");
    if (!isCurrentSignedInGeneration(generation)) return;
    state.blockerEditor = null;
    state.blockerReturnFocus = null;
    state.blockerFocusPending = { kind: "edit", id: saved.id };
    state.toast = editor.mode === "create" ? "Schedule event added." : "Schedule event updated.";
    render();
  } catch (error) {
    if (!isCurrentGeneration(generation)) return;
    if (handleAuthFailure(
      error,
      persisted
        ? "The schedule event was saved, but your session expired before the agenda refreshed. Sign in again; do not save it again."
        : undefined,
      generation,
    ) || handleChangedProvider(error, generation)) return;
    if (persisted) {
      state.blockerEditor = null;
      state.blockerReturnFocus = null;
      state.blockerFocusPending = { kind: "add" };
      clearAvailability("stale");
      state.error = "The schedule event was saved, but the agenda could not refresh. Reload to see it; do not save it again.";
    } else if (state.blockerEditor) {
      state.blockerEditor.pending = false;
      state.blockerEditor.error = formatApiError(error);
    }
    render();
    if (!persisted && state.blockerEditor) {
      app.querySelector<HTMLElement>("[data-blocker-status]")?.focus();
    }
  }
}

async function removeBlockerEditorEvent(): Promise<void> {
  const editor = state.blockerEditor;
  if (
    !editor
    || editor.mode !== "edit"
    || editor.pending
    || !editor.blockerId
    || editor.revision === null
  ) return;
  const generation = authGeneration;
  const date = activeScheduleDate();
  editor.pending = true;
  editor.error = "";
  render();
  let persisted = false;
  try {
    await instructorCommandApi.deleteBlocker(editor.blockerId, editor.revision, editor.instructorId);
    persisted = true;
    if (!isCurrentSignedInGeneration(generation)) return;
    await refreshAfterBlockerMutation(generation, date, editor.blockerId, "removed");
    if (!isCurrentSignedInGeneration(generation)) return;
    state.blockerEditor = null;
    state.blockerReturnFocus = null;
    state.blockerFocusPending = { kind: "add" };
    state.toast = "Schedule event removed.";
    render();
  } catch (error) {
    if (!isCurrentGeneration(generation)) return;
    if (handleAuthFailure(
      error,
      persisted
        ? "The schedule event was removed, but your session expired before the agenda refreshed. Sign in again; do not remove it again."
        : undefined,
      generation,
    ) || handleChangedProvider(error, generation)) return;
    if (persisted) {
      state.blockerEditor = null;
      state.blockerReturnFocus = null;
      state.blockerFocusPending = { kind: "add" };
      clearAvailability("stale");
      state.error = "The schedule event was removed, but the agenda could not refresh. Reload to verify it; do not remove it again.";
    } else if (state.blockerEditor) {
      state.blockerEditor.pending = false;
      state.blockerEditor.error = formatApiError(error);
    }
    render();
    if (!persisted && state.blockerEditor) {
      app.querySelector<HTMLElement>("[data-blocker-status]")?.focus();
    }
  }
}

async function refreshAfterBlockerMutation(
  generation: number,
  date: string,
  updatedId: string,
  action: "saved" | "removed",
): Promise<void> {
  if (!isCurrentSignedInGeneration(generation)) return;
  if (date !== activeScheduleDate()) state.scheduleDate = date;
  persistScheduleSelection();
  clearAvailability("stale");
  if (state.snapshot && instructorCommandApi.authMode === "live") {
    state.snapshot.schedule = state.snapshot.schedule.filter((item) => item.id !== updatedId);
  }
  await Promise.all([
    refreshAgenda(generation, `The schedule event was ${action}. Sign in again to see the updated agenda.`),
    refreshScheduleSnapshot(generation, date).catch((error) => {
      if (instructorCommandApi.authMode === "mock" || isAuthenticationFailure(error)) throw error;
    }),
  ]);
}

function trapBlockerDialogFocus(event: KeyboardEvent, dialog: HTMLElement): void {
  if (event.key === "Escape") {
    event.preventDefault();
    closeBlockerEditor();
    return;
  }
  if (event.key !== "Tab") return;
  const focusable = [...dialog.querySelectorAll<HTMLElement>(
    'button:not([disabled]), input:not([disabled]), [tabindex]:not([tabindex="-1"])',
  )].filter((element) => !element.hasAttribute("hidden"));
  if (!focusable.length) {
    event.preventDefault();
    dialog.focus();
    return;
  }
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  const active = document.activeElement;
  if (active === dialog) {
    event.preventDefault();
    (event.shiftKey ? last : first).focus();
  } else if (event.shiftKey && (active === first || !dialog.contains(active))) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && active === last) {
    event.preventDefault();
    first.focus();
  }
}

function restoreBlockerFocus(): void {
  const target = state.blockerFocusPending;
  if (!target || state.blockerEditor || state.calendarHandoff) return;
  state.blockerFocusPending = null;
  if (target.kind === "edit" && target.id) {
    const edit = [...app.querySelectorAll<HTMLButtonElement>("[data-edit-blocker]")]
      .find((button) => button.dataset.editBlocker === target.id);
    if (edit) {
      edit.focus();
      return;
    }
  }
  app.querySelector<HTMLButtonElement>("[data-add-blocker]")?.focus();
}

function isBlockerKind(value: string): value is "break" | "personal" | "unavailable" {
  return value === "break" || value === "personal" || value === "unavailable";
}

function newIdempotencyKey(prefix: string): string {
  const random = globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  return `${prefix}:${random}`;
}

function wireSchedulingPolicyEvents(): void {
  const form = app.querySelector<HTMLFormElement>("[data-scheduling-policy-form]");
  if (!form || !state.schedulingPolicy || !state.schedulingPolicyDraft) return;

  form.querySelector<HTMLInputElement>("[data-policy-toggle]")?.addEventListener("change", (event) => {
    if (!state.schedulingPolicyDraft) return;
    const control = event.currentTarget as HTMLInputElement;
    state.schedulingPolicyDraft = schedulingPolicyDraftWithToggle(state.schedulingPolicyDraft, control.checked);
    clearPolicyFeedbackInPlace();
  });

  form.querySelectorAll<HTMLInputElement>("[data-policy-minute]").forEach((control) => {
    control.addEventListener("input", () => {
      if (!state.schedulingPolicyDraft) return;
      const field = policyMinuteField(control.dataset.policyMinute);
      if (!field) return;
      state.schedulingPolicyDraft = schedulingPolicyDraftWithMinute(
        state.schedulingPolicyDraft,
        field,
        control.value,
      );
      updatePolicyStepperAccessibleNames(control);
      clearPolicyFeedbackInPlace();
    });
  });

  form.querySelectorAll<HTMLButtonElement>("[data-policy-step]").forEach((button) => {
    button.addEventListener("click", () => {
      if (!state.schedulingPolicyDraft) return;
      const field = policyMinuteField(button.dataset.policyStep);
      const delta = button.dataset.policyStepDelta === "-1" ? -1 : 1;
      if (!field) return;
      state.schedulingPolicyDraft = stepSchedulingPolicyDraft(state.schedulingPolicyDraft, field, delta);
      state.policyError = "";
      state.policySuccess = "";
      state.policyFocus = `${field}:${delta === -1 ? "decrease" : "increase"}`;
      render();
    });
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (state.policyPending || state.policyConflict) return;
    await saveSchedulingPolicy(form);
  });

  form.querySelector<HTMLButtonElement>("[data-reload-scheduling-policy]")?.addEventListener("click", async () => {
    await reloadSchedulingPolicy();
  });
}

async function saveSchedulingPolicy(form: HTMLFormElement): Promise<void> {
  if (!state.schedulingPolicy || !state.schedulingPolicyDraft) return;
  state.schedulingPolicyDraft = schedulingPolicyDraftFromForm(form, state.schedulingPolicyDraft);
  const result = schedulingPolicyUpdateFromDraft(state.schedulingPolicy, state.schedulingPolicyDraft);
  state.policyError = "";
  state.policySuccess = "";
  state.policyConflict = false;
  if (!result.ok) {
    state.policyError = result.error;
    state.policyFocus = "error";
    render();
    return;
  }

  const generation = authGeneration;
  const requestToken = policyRequestGate.next();
  state.policyPending = true;
  render();

  let saved: SchedulingPolicy | null = null;
  try {
    const response = await instructorCommandApi.saveSchedulingPolicy(result.payload);
    if (
      !isCurrentSignedInGeneration(generation)
      || !policyRequestGate.isCurrent(requestToken)
    ) return;
    saved = response;
    if (!replaceSchedulingPolicy(response)) {
      state.policyConflict = true;
      state.policyFocus = "conflict";
      return;
    }
    state.policySuccess = "Scheduling policy saved.";
    state.toast = "Scheduling policy saved.";
    void refreshAgenda(generation);
  } catch (error) {
    if (!isCurrentGeneration(generation) || !policyRequestGate.isCurrent(requestToken)) return;
    if (handleAuthFailure(error, undefined, generation)) return;
    if (
      error instanceof InstructorCommandApiError
      && error.status === 409
      && error.code === "SCHEDULING_POLICY_STALE"
    ) {
      state.policyConflict = true;
      state.policyFocus = "conflict";
      if (state.availability.status !== "idle") {
        clearAvailability("stale", "The saved policy changed elsewhere. Reload it and retry safe starts before booking.");
      }
    } else {
      state.policyError = formatApiError(error);
      state.policyFocus = "error";
    }
  } finally {
    if (!isCurrentGeneration(generation) || !policyRequestGate.isCurrent(requestToken)) return;
    state.policyPending = false;
    render();
  }

  if (!saved || !state.availabilityContext || !isCurrentSignedInGeneration(generation)) return;
  await refreshAvailabilityContext(state.availabilityContext, generation, true);
}

async function reloadSchedulingPolicy(): Promise<void> {
  if (state.policyPending) return;
  const generation = authGeneration;
  const requestToken = policyRequestGate.next();
  state.policyPending = true;
  state.policyError = "";
  state.policySuccess = "";
  render();

  let reloaded = false;
  try {
    const policy = await instructorCommandApi.getSchedulingPolicy();
    if (
      !isCurrentSignedInGeneration(generation)
      || !policyRequestGate.isCurrent(requestToken)
    ) return;
    if (!replaceSchedulingPolicy(policy)) {
      state.policyConflict = true;
      state.policyFocus = "conflict";
      return;
    }
    state.policyConflict = false;
    state.policySuccess = "Latest saved policy loaded.";
    reloaded = true;
  } catch (error) {
    if (!isCurrentGeneration(generation) || !policyRequestGate.isCurrent(requestToken)) return;
    if (!handleAuthFailure(error, undefined, generation)) {
      state.policyError = formatApiError(error);
      state.policyFocus = "error";
    }
  } finally {
    if (!isCurrentGeneration(generation) || !policyRequestGate.isCurrent(requestToken)) return;
    state.policyPending = false;
    render();
  }

  if (!reloaded || !state.availabilityContext || !isCurrentSignedInGeneration(generation)) return;
  await refreshAvailabilityContext(state.availabilityContext, generation, false);
}

function schedulingPolicyDraftFromForm(
  form: HTMLFormElement,
  current: SchedulingPolicyDraft,
): SchedulingPolicyDraft {
  let draft = schedulingPolicyDraftWithToggle(
    current,
    form.querySelector<HTMLInputElement>("[data-policy-toggle]")?.checked ?? false,
  );
  form.querySelectorAll<HTMLInputElement>("[data-policy-minute]").forEach((control) => {
    const field = policyMinuteField(control.dataset.policyMinute);
    if (field) draft = schedulingPolicyDraftWithMinute(draft, field, control.value);
  });
  return draft;
}

function policyMinuteField(value: string | undefined): SchedulingPolicyMinuteField | null {
  if (value === "post_break_recovery_mins") return value;
  return value?.startsWith("tier.") && value.endsWith(".buffer_mins")
    ? value as SchedulingPolicyMinuteField
    : null;
}

function clearPolicyFeedbackInPlace(): void {
  state.policyError = "";
  state.policySuccess = "";
  app.querySelector<HTMLElement>("[data-policy-error]")?.remove();
  const success = app.querySelector<HTMLElement>("[data-policy-save-status]");
  if (success) success.textContent = "";
}

function updatePolicyStepperAccessibleNames(control: HTMLInputElement): void {
  const row = control.closest<HTMLElement>("[data-policy-minute-row]");
  const label = row?.querySelector<HTMLElement>(".policy-minute-copy strong")?.textContent?.trim();
  if (!row || !label) return;
  const current = control.value.trim();
  row.querySelectorAll<HTMLButtonElement>("[data-policy-step]").forEach((button) => {
    const action = button.dataset.policyStepDelta === "-1" ? "Decrease" : "Increase";
    const valueDescription = current ? `${current} minutes` : "no value";
    button.setAttribute("aria-label", `${action} ${label}, currently ${valueDescription}`);
  });
}

function replaceSchedulingPolicy(policy: SchedulingPolicy): boolean {
  if (compareSchedulingPolicyRevision(state.schedulingPolicy, policy) === "older") return false;
  state.schedulingPolicy = policy;
  state.schedulingPolicyDraft = schedulingPolicyDraftFromPolicy(policy);
  state.policyConflict = false;
  if (state.snapshot) state.snapshot = { ...state.snapshot, scheduling_policy: policy };
  return true;
}

function restorePolicyFocus(): void {
  const focus = state.policyFocus;
  if (!focus || state.activeScreen !== "settings" || state.calendarHandoff) return;
  state.policyFocus = null;
  const target = focus === "error"
    ? app.querySelector<HTMLElement>("[data-policy-error]")
    : focus === "conflict"
      ? app.querySelector<HTMLElement>("[data-policy-conflict]")
      : [...app.querySelectorAll<HTMLElement>("[data-policy-focus]")]
        .find((element) => element.dataset.policyFocus === focus);
  target?.focus({ preventScroll: true });
}

async function retryAvailability(): Promise<void> {
  if (state.availability.status === "refreshing") return;
  await refreshAvailabilityContext(state.availabilityContext, authGeneration, false);
}

function openSettings(): void {
  const calendar = state.googleCalendar;
  const refreshStatus = state.activeScreen !== "settings" || (!calendar.connection && !calendar.error);
  state.requestAlternatives = null;
  setActiveScreen("settings");
  if (refreshStatus) void runGoogleCalendarAction("status");
}

function consumeGoogleCalendarReturn(): GoogleCalendarReturn | null {
  const url = new URL(window.location.href);
  const results = url.pathname === "/"
    ? url.searchParams.getAll("calendar").filter(
        (value): value is "connected" | "failed" => value === "connected" || value === "failed",
      )
    : [];
  const result = results.length === 1 ? results[0] : null;
  const historyState = window.history.state;
  const resumeSettings = historyState?.googleCalendarAuthorizationPending === true;
  if (!result && !resumeSettings) return null;

  if (result) url.searchParams.delete("calendar", result);
  const updatedHistoryState = { ...historyState };
  delete updatedHistoryState.googleCalendarAuthorizationPending;
  window.history.replaceState(resumeSettings ? updatedHistoryState : historyState, "", url);
  return result ?? "back";
}

function openGoogleCalendarAuthorization(authorizationUrl: string): void {
  const historyState = window.history.state;
  // Returning with Back can reload this history entry.
  window.history.replaceState({ ...historyState, googleCalendarAuthorizationPending: true }, "");
  try {
    window.location.assign(authorizationUrl);
  } catch (error) {
    window.history.replaceState(historyState, "");
    throw error;
  }
}

function wireGoogleCalendarSettingsEvents(): void {
  const card = app.querySelector<HTMLElement>("[data-google-calendar-settings]");
  card?.addEventListener("click", (event) => {
    const button = event.target instanceof Element
      ? event.target.closest<HTMLButtonElement>("[data-google-calendar-action]")
      : null;
    const action = button?.dataset.googleCalendarAction;
    if (action === "status" || action === "authorize" || action === "disconnect") {
      void runGoogleCalendarAction(action);
    }
  });
}

function updateGoogleCalendarSettings(action: GoogleCalendarAction): void {
  const card = app.querySelector<HTMLElement>("[data-google-calendar-settings]");
  const content = card?.querySelector<HTMLElement>("[data-google-calendar-content]");
  if (!card || !content) return;

  const restoreFocus = card.contains(document.activeElement);
  content.innerHTML = renderGoogleCalendarSettingsContent(state.googleCalendar);
  if (restoreFocus) {
    const target = card.querySelector<HTMLButtonElement>(`[data-google-calendar-action="${action}"]:enabled`)
      ?? card.querySelector<HTMLButtonElement>("button:enabled")
      ?? card;
    target.focus({ preventScroll: true });
  }
}

async function runGoogleCalendarAction(action: GoogleCalendarAction): Promise<void> {
  const generation = authGeneration;
  const calendar = state.googleCalendar;
  const expectedInstructorId = state.authSession?.coach.instructor_id;
  if (
    instructorCommandApi.authMode !== "live"
    || !isCurrentSignedInGeneration(generation)
    || !expectedInstructorId
    || calendar.pending
  ) return;

  calendar.pending = action;
  calendar.error = "";
  if (action === "status") calendar.connection = null;
  updateGoogleCalendarSettings(action);

  try {
    if (action === "authorize") {
      const authorizationUrl = await instructorCommandApi.authorizeGoogleCalendar(expectedInstructorId);
      if (isCurrentSignedInGeneration(generation)) openGoogleCalendarAuthorization(authorizationUrl);
      return;
    }

    const connection = await (action === "status"
      ? instructorCommandApi.getGoogleCalendarConnection(expectedInstructorId)
      : instructorCommandApi.disconnectGoogleCalendar(expectedInstructorId));
    if (!isCurrentSignedInGeneration(generation)) return;

    calendar.connection = connection.state;
    if (action === "disconnect" || (calendar.returnResult === "connected" && connection.state === "connected")) {
      calendar.returnResult = null;
    }
    if (action === "disconnect" && connection.state === "disconnected") {
      clearAvailability();
      void refreshAgenda(generation);
      if (state.activeScreen === "finder") render();
    }
  } catch (error) {
    if (!isCurrentSignedInGeneration(generation) || handleAuthFailure(error, undefined, generation)) return;
    if (handleChangedProvider(error, generation)) return;
    calendar.error = googleCalendarActionErrors[action];
  }

  calendar.pending = null;
  updateGoogleCalendarSettings(action);
}

function wireProviderSettingsEvents(): void {
  const form = app.querySelector<HTMLFormElement>("[data-provider-form]");
  if (!form || !state.providerDraft) return;

  form.querySelectorAll<HTMLInputElement | HTMLSelectElement>("[data-provider-field]").forEach((control) => {
    const eventName = control instanceof HTMLInputElement && control.type === "text" ? "input" : "change";
    control.addEventListener(eventName, () => {
      if (!state.providerDraft) return;
      const field = control.dataset.providerField ?? "";
      const value = control instanceof HTMLInputElement && control.type === "checkbox"
        ? control.checked
        : control.value;
      state.providerDraft = providerDraftWithField(state.providerDraft, field, value);
      delete state.providerFieldErrors[field];
      if (control instanceof HTMLInputElement && control.type === "checkbox") {
        const weekdayPrefix = field.replace(/\.enabled$/, "");
        delete state.providerFieldErrors[`${weekdayPrefix}.start_time`];
        delete state.providerFieldErrors[`${weekdayPrefix}.end_time`];
      }
      state.providerError = "";
      state.providerSuccess = "";
      control.setAttribute("aria-invalid", "false");
      control.removeAttribute("aria-describedby");
      control.closest("label")?.querySelector(".provider-field-error")?.remove();
      const saveStatus = app.querySelector<HTMLElement>("[data-provider-save-status]");
      if (saveStatus) saveStatus.textContent = "";
      app.querySelector<HTMLElement>("[data-provider-error]")?.remove();

      if (control instanceof HTMLInputElement && control.type === "checkbox") {
        render();
        findProviderField(field)?.focus();
      }
    });
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (state.providerPending || !state.providerDraft) return;
    await saveProviderSettings(form);
  });
}

async function saveProviderSettings(form: HTMLFormElement): Promise<void> {
  const provider = state.provider;
  if (!state.providerDraft || !provider) return;
  const payload = normalizeProviderDraft(providerDraftFromForm(form, state.providerDraft));
  const errors = validateProviderDraft(payload);
  state.providerDraft = payload;
  state.providerFieldErrors = errors;
  state.providerError = "";
  state.providerSuccess = "";

  if (Object.keys(errors).length) {
    render();
    focusProviderField(firstProviderErrorField(errors));
    return;
  }

  const generation = authGeneration;
  state.providerPending = true;
  render();

  try {
    const saved = await instructorCommandApi.saveProvider(payload, provider.id);
    if (!isCurrentSignedInGeneration(generation)) return;
    if (saved.id !== provider.id) {
      invalidateChangedProvider();
      return;
    }
    const knownTimeZone = agendaTimeZone(state.agenda) ?? state.snapshot?.instructor.timezone ?? provider.timezone;
    const timezoneChanged = saved.timezone !== knownTimeZone;
    if (timezoneChanged) state.agendaToday = null;
    if (timezoneChanged || state.agenda.status !== "loaded") {
      agendaRequestGate.invalidate();
      state.agenda = { status: "loading", timezone: saved.timezone };
    }
    state.provider = saved;
    state.finderClients = null;
    state.providerDraft = providerDraftFromConfiguration(saved);
    state.providerFieldErrors = {};
    state.providerError = "";
    state.providerSuccess = "Provider settings saved.";
    state.providerSetupPrompt = "";
    if (state.snapshot) {
      state.snapshot = {
        ...state.snapshot,
        instructor: {
          ...projectProviderOntoInstructor(state.snapshot.instructor, saved),
          timezone: state.snapshot.instructor.timezone,
        },
        schedule: timezoneChanged ? [] : state.snapshot.schedule,
      };
    }
    if (timezoneChanged) void refreshAgendaSnapshot(generation, activeScheduleDate());
    void refreshAgenda(generation);

    if (saved.setup_complete) {
      try {
        await refreshSlots(generation);
      } catch (error) {
        if (!isCurrentGeneration(generation)) return;
        if (!handleAuthFailure(error, undefined, generation) && !handleProviderSetupRequired(error)) {
          state.error = "Settings were saved, but safe starts could not be refreshed. Try Find again.";
        }
      }
    } else {
      clearAvailability("idle");
    }
  } catch (error) {
    if (!isCurrentGeneration(generation)) return;
    if (handleChangedProvider(error, generation)) return;
    if (!handleAuthFailure(error, undefined, generation)) {
      const fieldErrors = providerFieldErrorsFromApi(error, payload);
      state.providerFieldErrors = fieldErrors;
      state.providerError = Object.keys(fieldErrors).length ? "" : formatApiError(error);
    }
  } finally {
    if (!isCurrentGeneration(generation)) return;
    state.providerPending = false;
    render();
    if (Object.keys(state.providerFieldErrors).length) {
      focusProviderField(firstProviderErrorField(state.providerFieldErrors));
    } else {
      app.querySelector<HTMLElement>("[data-provider-error]")?.focus();
    }
  }
}

function providerDraftFromForm(
  form: HTMLFormElement,
  current: ProviderConfigurationUpdate,
): ProviderConfigurationUpdate {
  let draft = current;
  form.querySelectorAll<HTMLInputElement>("input[type='checkbox'][data-provider-field]").forEach((control) => {
    draft = providerDraftWithField(draft, control.dataset.providerField ?? "", control.checked);
  });
  form.querySelectorAll<HTMLInputElement | HTMLSelectElement>("[data-provider-field]:not([type='checkbox'])").forEach((control) => {
    if (!control.disabled) {
      draft = providerDraftWithField(draft, control.dataset.providerField ?? "", control.value);
    }
  });
  return draft;
}

function findProviderField(field: string | null): HTMLElement | null {
  if (!field) return null;
  return [...app.querySelectorAll<HTMLElement>("[data-provider-field]")]
    .find((element) => element.dataset.providerField === field)
    ?? (field === "working_hours" ? app.querySelector<HTMLElement>(".working-hours-card") : null);
}

function focusProviderField(field: string | null): void {
  const target = findProviderField(field);
  if (!target) return;
  if (!target.hasAttribute("tabindex") && !(target instanceof HTMLInputElement) && !(target instanceof HTMLSelectElement)) {
    target.tabIndex = -1;
  }
  target.focus();
}

async function refreshRequests(): Promise<void> {
  if (state.requests.pending || state.requestAlternatives || state.activeScreen !== "requests") return;
  const generation = authGeneration;
  state.error = "";
  state.requests = { ...state.requests, pending: "refresh", notice: "", error: "" };
  render();
  try {
    const refreshed = await refreshScheduleSnapshot(generation);
    if (!isCurrentSignedInGeneration(generation)) return;
    if (refreshed) {
      state.requests.needsRefresh = false;
      state.requests.notice = "Requests refreshed.";
    } else if (state.activeScreen === "requests") {
      state.requests.error = "Refresh requests again to see the latest status.";
    }
  } catch (error) {
    if (!isCurrentSignedInGeneration(generation)
      || handleAuthFailure(error, undefined, generation) || handleChangedProvider(error, generation)) return;
    state.requests.error = "Couldn’t refresh requests. Try again to see the latest status.";
  } finally {
    if (isCurrentSignedInGeneration(generation)) {
      state.requests.pending = null;
      if (state.activeScreen === "requests") render();
    }
  }
}

function openRequestAlternatives(requestId: string): void {
  if (state.activeScreen !== "requests" || state.requests.pending || state.requests.needsRefresh || state.requestAlternatives
    || state.calendarHandoff || !isCurrentSignedInGeneration(authGeneration) || !isProviderSetupComplete()) return;
  const expectedInstructorId = state.authSession?.coach.instructor_id ?? state.provider?.id;
  const request = state.snapshot?.requests.find((candidate) => candidate.id === requestId);
  if (!expectedInstructorId || !request || !canOfferRequestAlternatives(request.status)) return;
  state.error = "";
  const picker: RequestAlternativesModel = {
    request,
    instructorId: expectedInstructorId,
    view: { status: "loading" },
  };
  state.requestAlternatives = picker;
  void searchRequestAlternatives(picker);
}

function requestAlternativesAreCurrent(picker: RequestAlternativesModel, generation: number): boolean {
  return isCurrentSignedInGeneration(generation)
    && state.activeScreen === "requests"
    && state.requestAlternatives === picker;
}

function requestStillMatches(picker: RequestAlternativesModel): boolean {
  return sameRequestForAlternativeSearch(picker.request, state.snapshot?.requests.find(
    (candidate) => candidate.id === picker.request.id,
  ));
}

async function searchRequestAlternatives(picker: RequestAlternativesModel): Promise<void> {
  const generation = authGeneration;
  if (!requestAlternativesAreCurrent(picker, generation)) return;
  if (!requestStillMatches(picker)) {
    picker.view = { status: "refresh", message: changedRequestMessage };
    render();
    return;
  }
  picker.view = { status: "loading" };
  render();
  try {
    const result = await instructorCommandApi.searchRequestAlternatives(picker.request.id, picker.instructorId);
    if (!requestAlternativesAreCurrent(picker, generation)) return;
    picker.view = requestStillMatches(picker)
      ? { status: "ready", result, selectedIds: [] }
      : { status: "refresh", message: changedRequestMessage };
  } catch (error) {
    if (!requestAlternativesAreCurrent(picker, generation)
      || handleAuthFailure(error, undefined, generation) || handleChangedProvider(error, generation)) return;
    if (!handleProviderSetupRequired(error)) {
      if (error instanceof InstructorCommandApiError && error.code === "UNSUPPORTED_RECURRENCE") {
        picker.view = { status: "unavailable", message: "New time search is available for one-time requests." };
      } else {
        picker.view = isLessonRequestUnavailable(error)
          ? { status: "refresh", message: changedRequestMessage }
          : { status: "retry", message: "Couldn’t check for available times." };
      }
    }
  }
  render();
}

async function offerRequestAlternatives(picker: RequestAlternativesModel): Promise<void> {
  const generation = authGeneration;
  const { view, request } = picker;
  if (!requestAlternativesAreCurrent(picker, generation) || state.requests.pending || state.requests.needsRefresh
    || view.status !== "ready" || !isValidAlternativeSelection(view.selectedIds)
    || !view.selectedIds.every((id) => view.result.slots.some((slot) => slot.id === id))) return;
  if (!requestStillMatches(picker)) {
    picker.view = { status: "refresh", message: changedRequestMessage };
    render();
    return;
  }
  state.requests = { ...state.requests, pending: "offer", notice: "Offering times…", error: "" };
  picker.view = { ...view, status: "submitting" };
  render();

  try {
    const response = await instructorCommandApi.requestAlternatives(request.id, view.selectedIds, picker.instructorId);
    if (!isCurrentSignedInGeneration(generation)) return;
    if (response.id !== request.id || response.status !== "needs_alternatives") {
      throw new Error("The alternatives response did not match this request.");
    }
    const snapshot = state.snapshot;
    if (snapshot && requestStillMatches(picker)) {
      state.snapshot = {
        ...snapshot,
        requests: snapshot.requests.map((candidate) => candidate.id === request.id
          ? { ...candidate, status: response.status }
          : candidate),
      };
    }
    const message = "Options are available for the client to choose.";
    state.requests.notice = message;
    if (requestAlternativesAreCurrent(picker, generation)) {
      state.requestAlternatives = null;
      render();
      app.querySelector<HTMLElement>("[data-requests-notice]")?.focus();
    } else if (state.activeScreen === "requests") {
      render();
    }
    try {
      await refreshScheduleSnapshot(generation);
    } catch (error) {
      if (!isCurrentSignedInGeneration(generation)
        || handleAuthFailure(error, `${message} Sign in again to refresh requests.`, generation)
        || handleChangedProvider(error, generation)) return;
      state.requests.error = "Couldn’t refresh the request. Use Refresh requests to check its latest status.";
    }
  } catch (error) {
    if (!isCurrentSignedInGeneration(generation)
      || handleAuthFailure(error, undefined, generation) || handleChangedProvider(error, generation)) return;
    state.requests.notice = "";
    if (handleProviderSetupRequired(error)) {
      render();
      return;
    }
    const unavailable = isLessonRequestUnavailable(error);
    const stale = !unavailable && error instanceof InstructorCommandApiError
      && (error.status === 409 || error.code === "SLOT_OFFER_NOT_FOUND");
    const message = unavailable ? changedRequestMessage
      : stale ? "One or more times are no longer available. Search again for current options."
        : "Couldn’t verify that the options were offered. Refresh requests to check the latest status.";
    if (!stale) {
      state.requests.needsRefresh = true;
      state.requests.error = message;
    }
    if (requestAlternativesAreCurrent(picker, generation)) {
      picker.view = { status: stale ? "retry" : "refresh", message };
    } else {
      state.requests.error = message;
    }
  } finally {
    if (isCurrentSignedInGeneration(generation)) {
      state.requests.pending = null;
      if (state.activeScreen === "requests") render();
    }
  }
}

function isLessonRequestUnavailable(error: unknown): boolean {
  return error instanceof InstructorCommandApiError && (
    (error.status === 404 && error.code !== "SLOT_OFFER_NOT_FOUND")
    || error.status === 410
    || error.code === "LESSON_REQUEST_EXPIRED"
    || error.code === "INVALID_SCHEDULING_REQUEST"
  );
}

function wireRequestAlternativesEvents(focusKey: string | undefined, scrollTop: number): void {
  const dialog = app.querySelector<HTMLElement>("[data-alternatives-dialog]");
  const picker = state.requestAlternatives;
  if (!dialog || !picker) return;
  dialog.querySelectorAll<HTMLButtonElement>("[data-close-alternatives]").forEach((button) => {
    button.addEventListener("click", closeRequestAlternatives);
  });
  app.querySelector<HTMLElement>("[data-alternatives-backdrop]")?.addEventListener("click", (event) => {
    if (event.target === event.currentTarget) closeRequestAlternatives();
  });
  dialog.querySelector<HTMLButtonElement>("[data-retry-alternatives]")?.addEventListener("click", () => {
    if (picker.view.status === "retry" || (picker.view.status === "ready" && !picker.view.result.slots.length)) {
      void searchRequestAlternatives(picker);
    }
  });
  dialog.querySelector<HTMLButtonElement>("[data-refresh-alternatives-request]")?.addEventListener("click", () => {
    closeRequestAlternatives();
    app.querySelector<HTMLElement>("[data-refresh-requests]")?.focus();
    void refreshRequests();
  });
  const offer = dialog.querySelector<HTMLButtonElement>("[data-offer-alternatives]");
  offer?.addEventListener("click", () => { void offerRequestAlternatives(picker); });
  const options = [...dialog.querySelectorAll<HTMLInputElement>("[data-alternative-slot]")];
  for (const option of options) {
    option.addEventListener("change", () => {
      if (state.requestAlternatives !== picker || picker.view.status !== "ready" || !offer) return;
      const selectedIds = options.filter((input) => input.checked).map((input) => input.dataset.alternativeSlot!);
      if (selectedIds.length && !isValidAlternativeSelection(selectedIds)) {
        option.checked = false;
        return;
      }
      picker.view.selectedIds = selectedIds;
      for (const input of options) input.disabled = !input.checked && selectedIds.length >= MAX_REQUEST_ALTERNATIVES;
      offer.disabled = !selectedIds.length;
      dialog.querySelector<HTMLElement>("[data-alternatives-count]")!.textContent = alternativeSelectionLabel(selectedIds.length);
    });
  }
  dialog.addEventListener("keydown", (event) => trapDialogFocus(event, dialog, closeRequestAlternatives));
  const previousFocus = [...dialog.querySelectorAll<HTMLElement>("[data-alternative-focus]")]
    .find((element) => element.dataset.alternativeFocus === focusKey && !element.matches(":disabled"));
  (previousFocus ?? dialog).focus({ preventScroll: true });
  dialog.querySelector<HTMLElement>("[data-alternatives-results]")!.scrollTop = scrollTop;
}

function closeRequestAlternatives(): void {
  const picker = state.requestAlternatives;
  if (!picker) return;
  state.requestAlternatives = null;
  render();
  if (state.activeScreen === "requests") focusRequestAlternativesTrigger(picker.request.id);
}

function focusRequestAlternativesTrigger(requestId: string): void {
  const trigger = app.querySelector<HTMLElement>(`[data-alternatives-request="${CSS.escape(requestId)}"]`)
    ?? app.querySelector<HTMLElement>("[data-refresh-requests]");
  trigger?.focus({ preventScroll: true });
}

function wireEmailDeliveryEvents(): void {
  app.querySelector<HTMLButtonElement>("[data-refresh-email-deliveries]")?.addEventListener("click", async () => {
    await refreshEmailDeliveries();
  });

  app.querySelectorAll<HTMLInputElement>("[data-email-delivery-draft]").forEach((input) => {
    input.addEventListener("input", () => {
      const deliveryId = input.dataset.emailDeliveryDraft ?? "";
      if (!deliveryId) return;
      deliveryCardState(deliveryId).draft = input.value;
    });
  });

  app.querySelectorAll<HTMLButtonElement>("[data-resend-email-delivery]").forEach((button) => {
    button.addEventListener("click", async () => {
      await resendEmailDelivery(button.dataset.resendEmailDelivery ?? "");
    });
  });

  app.querySelectorAll<HTMLFormElement>("[data-email-contact-form]").forEach((form) => {
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const deliveryId = form.dataset.emailContactForm ?? "";
      const email = String(new FormData(form).get("email") ?? "").trim();
      await updateEmailDeliveryContact(deliveryId, email);
    });
  });
}

async function refreshEmailDeliveries(): Promise<void> {
  if (state.deliveryRefreshPending) return;
  const generation = authGeneration;
  state.deliveryRefreshPending = true;
  state.deliveryRefreshResult = "";
  state.deliveryRefreshError = "";
  state.deliveryFocus = { primary: "refresh" };
  render();

  try {
    const deliveries = await instructorCommandApi.getEmailDeliveries();
    if (!isCurrentSignedInGeneration(generation)) return;
    patchEmailDeliveries(deliveries, { refreshRecovery: true });
    state.deliveryRefreshResult = "Delivery status refreshed.";
  } catch (error) {
    if (!isCurrentGeneration(generation)) return;
    if (!handleAuthFailure(error, undefined, generation)) {
      state.deliveryRefreshError = "Delivery status could not be refreshed. Your last-known statuses are still shown.";
    }
  } finally {
    if (!isCurrentGeneration(generation)) return;
    state.deliveryRefreshPending = false;
    if (state.authStatus === "signed_in") state.deliveryFocus = { primary: "refresh" };
    render();
  }
}

async function resendEmailDelivery(deliveryId: string): Promise<void> {
  if (!deliveryId) return;
  const generation = authGeneration;
  const card = deliveryCardState(deliveryId);
  if (card.pending) return;
  card.pending = "resend";
  card.result = "";
  card.error = "";
  card.fieldError = "";
  state.deliveryFocus = { primary: `card:${deliveryId}` };
  render();

  try {
    const delivery = await instructorCommandApi.resendEmailDelivery(deliveryId);
    if (!isCurrentSignedInGeneration(generation)) return;
    patchEmailDeliveries([delivery]);
    card.pending = null;
    card.result = delivery.status === "queued"
      ? "Queued to send again"
      : "Delivery status updated. No new email was queued.";
    state.deliveryFocus = { primary: `resend:${deliveryId}`, fallback: `card:${deliveryId}` };
  } catch (error) {
    if (!isCurrentGeneration(generation)) return;
    card.pending = null;
    if (!handleAuthFailure(error, undefined, generation)) {
      card.error = safeDeliveryActionError(error);
      state.deliveryFocus = { primary: `resend:${deliveryId}`, fallback: `card:${deliveryId}` };
    }
  }
  if (isCurrentGeneration(generation)) render();
}

async function updateEmailDeliveryContact(deliveryId: string, email: string): Promise<void> {
  if (!deliveryId) return;
  const generation = authGeneration;
  const card = deliveryCardState(deliveryId);
  if (card.pending) return;
  card.draft = email;
  card.result = "";
  card.error = "";

  if (!isValidEmailAddress(email)) {
    card.fieldError = "Enter a valid email address.";
    state.deliveryFocus = { primary: `email:${deliveryId}`, fallback: `card:${deliveryId}` };
    render();
    return;
  }

  card.fieldError = "";
  card.pending = "contact";
  state.deliveryFocus = { primary: `card:${deliveryId}` };
  render();

  try {
    const delivery = await instructorCommandApi.updateEmailDeliveryContact(deliveryId, email);
    if (!isCurrentSignedInGeneration(generation)) return;
    patchEmailDeliveries([delivery]);
    card.pending = null;
    card.draft = "";
    card.result = "Email updated and queued";
    state.deliveryFocus = { primary: `contact:${deliveryId}`, fallback: `card:${deliveryId}` };
  } catch (error) {
    if (!isCurrentGeneration(generation)) return;
    card.pending = null;
    if (handleAuthFailure(error, undefined, generation)) {
      render();
      return;
    }
    if (error instanceof InstructorCommandApiError && error.status === 422) {
      card.fieldError = "Enter a valid email address.";
      state.deliveryFocus = { primary: `email:${deliveryId}`, fallback: `card:${deliveryId}` };
    } else {
      card.error = safeDeliveryActionError(error);
      state.deliveryFocus = { primary: `contact:${deliveryId}`, fallback: `card:${deliveryId}` };
    }
  }
  if (isCurrentGeneration(generation)) render();
}

function safeDeliveryActionError(error: unknown): string {
  if (error instanceof InstructorCommandApiError && error.status === 409) {
    return "This delivery changed before the update completed. Refresh delivery status before trying again.";
  }
  if (error instanceof InstructorCommandApiError && error.status === 404) {
    return "This delivery is no longer available. Refresh delivery status to see the latest activity.";
  }
  return "We could not confirm that change. Your last-known delivery status is still shown; refresh before trying again.";
}

function deliveryCardState(deliveryId: string): DeliveryCardUiState {
  state.deliveryCards[deliveryId] ??= emptyDeliveryCardState();
  return state.deliveryCards[deliveryId];
}

function isValidEmailAddress(value: string): boolean {
  return /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(value);
}

function snapshotBelongsToSession(snapshot: CommandCenterSnapshot): boolean {
  return instructorCommandApi.authMode === "mock"
    || (snapshot.instructor.id === state.authSession?.coach.instructor_id
      && snapshot.instructor.id === state.provider?.id);
}

function applySnapshot(snapshot: CommandCenterSnapshot): boolean {
  if (!snapshotBelongsToSession(snapshot)) {
    invalidateChangedProvider();
    return false;
  }
  const currentPolicy = state.schedulingPolicy;
  const draft = state.schedulingPolicyDraft;
  const incomingPolicy = snapshot.scheduling_policy;
  const revisionOrder = compareSchedulingPolicyRevision(currentPolicy, incomingPolicy);
  if (!currentPolicy) {
    replaceSchedulingPolicy(incomingPolicy);
  } else if (revisionOrder === "newer") {
    if (state.availability.status !== "idle") {
      clearAvailability("stale", "The saved policy changed. Retry safe starts before booking.");
    }
    if (!draft || schedulingPolicyDraftMatchesPolicy(currentPolicy, draft)) {
      replaceSchedulingPolicy(incomingPolicy);
    } else {
      state.schedulingPolicy = incomingPolicy;
      state.policyConflict = true;
      state.policyError = "";
      state.policySuccess = "";
      if (state.activeScreen === "settings") state.policyFocus = "conflict";
    }
  }
  const mergedDeliveries = mergeEmailDeliveries(state.emailDeliveries, snapshot.email_deliveries ?? []);
  state.emailDeliveries = mergedDeliveries;
  state.snapshot = {
    ...snapshot,
    schedule: currentScheduleItems(snapshot.schedule),
    scheduling_policy: state.schedulingPolicy ?? incomingPolicy,
    instructor: state.provider
      ? {
          ...projectProviderOntoInstructor(snapshot.instructor, state.provider),
          // Keep the server timezone that determined which rows belong to the snapshot date.
          timezone: snapshot.instructor.timezone,
        }
      : snapshot.instructor,
    email_deliveries: mergedDeliveries,
  };
  return true;
}

function initialCommandDate(): string | null {
  return parseCommandDate(new URLSearchParams(window.location.search).get("date")) ?? configuredCommandDate;
}

function parseCommandDate(value?: string | null): string | null {
  const date = value?.trim() ?? "";
  if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) return null;
  const parsed = new Date(`${date}T00:00:00Z`);
  return !Number.isNaN(parsed.getTime()) && parsed.toISOString().slice(0, 10) === date ? date : null;
}

function persistScheduleSelection(): void {
  const url = new URL(window.location.href);
  const date = state.scheduleDate ?? (configuredCommandDate ? activeScheduleDate() : null);
  if (!date || date === configuredCommandDate) {
    url.searchParams.delete("date");
  } else {
    url.searchParams.set("date", date);
  }
  window.history.replaceState(window.history.state, "", `${url.pathname}${url.search}${url.hash}`);
}

function activeScheduleDate(): string {
  if (state.scheduleDate) return state.scheduleDate;
  const localDate = providerLocalToday();
  return state.agendaToday?.observedLocalDate === localDate ? state.agendaToday.date : localDate;
}

function providerLocalToday(): string {
  const timeZone = scheduleTimeZone(agendaTimeZone(state.agenda) ?? state.snapshot?.instructor.timezone ?? state.provider?.timezone);
  return dateKeyInTimeZone(new Date(), timeZone);
}

function patchEmailDeliveries(deliveries: CoachEmailDelivery[], options?: { refreshRecovery?: boolean }): void {
  state.emailDeliveries = mergeEmailDeliveries(state.emailDeliveries, deliveries, options);
  if (state.snapshot) {
    state.snapshot = { ...state.snapshot, email_deliveries: state.emailDeliveries };
  }
}

function clearEmailDeliveryState(): void {
  state.emailDeliveries = [];
  state.deliveryCards = {};
  state.deliveryRefreshPending = false;
  state.deliveryRefreshResult = "";
  state.deliveryRefreshError = "";
  state.deliveryFocus = null;
}

function restoreDeliveryFocus(): void {
  const request = state.deliveryFocus;
  if (!request || state.activeScreen !== "requests" || state.calendarHandoff) return;
  const candidates = [...app.querySelectorAll<HTMLElement>("[data-delivery-focus]")];
  const target = candidates.find((element) => element.dataset.deliveryFocus === request.primary)
    ?? candidates.find((element) => element.dataset.deliveryFocus === request.fallback);
  state.deliveryFocus = null;
  target?.focus();
}

function wireAuthEvents(): void {
  app.querySelector<HTMLButtonElement>("[data-retry-session]")?.addEventListener("click", async () => {
    await validateLiveSession();
  });
  app.querySelector<HTMLButtonElement>("[data-retry-sign-out]")?.addEventListener("click", async () => {
    await signOut();
  });
  app.querySelector<HTMLFormElement>("[data-sign-in-form]")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (event.currentTarget instanceof HTMLFormElement) {
      await signIn(event.currentTarget);
    }
  });
}

async function signIn(form: HTMLFormElement): Promise<void> {
  const formData = new FormData(form);
  const email = String(formData.get("email") ?? "").trim();
  const password = String(formData.get("password") ?? "");

  state.error = "";
  if (!email || !password) {
    state.error = "Email and password are required.";
    render();
    return;
  }

  const generation = nextAuthGeneration();
  clearProtectedState();
  state.authStatus = "signing_in";
  render();

  try {
    const session = await instructorCommandApi.signIn({ email, password });
    if (!isCurrentGeneration(generation)) return;
    state.authSession = session;
    state.authStatus = "signed_in";
    state.toast = "Signed in.";
    await loadCommandCenter(generation);
  } catch (error) {
    if (!isCurrentGeneration(generation)) return;
    clearProtectedState();
    state.authStatus = "locked";
    state.error = formatApiError(error);
    render();
  }
}

async function signOut(): Promise<void> {
  const generation = nextAuthGeneration();
  clearProtectedState();
  state.error = "";
  state.toast = "";
  state.authStatus = "signing_out";
  render();
  try {
    await instructorCommandApi.signOut();
    if (!isCurrentGeneration(generation)) return;
    state.authStatus = "locked";
  } catch (error) {
    if (!isCurrentGeneration(generation)) return;
    state.authStatus = "sign_out_failed";
    state.error = `Sign-out could not be confirmed. ${formatApiError(error)}`;
  }
  render();
}

function selectedFinderClient(): FinderClient | undefined {
  return state.finderClients?.find((client) => client.id === state.selectedClientId) ?? state.finderClients?.[0];
}

function finderDateBounds(): AvailabilityDateRange {
  const timezone = scheduleTimeZone(agendaTimeZone(state.agenda) ?? state.provider?.timezone);
  const start_date = instructorCommandApi.authMode === "mock" && configuredCommandDate
    ? configuredCommandDate : dateKeyInTimeZone(new Date(), timezone);
  return { start_date, end_date: shiftDateKey(start_date, 13) };
}

function finderRangeError(range: AvailabilityDateRange, bounds: AvailabilityDateRange): string {
  if (!parseCommandDate(range.start_date) || !parseCommandDate(range.end_date)) return "Enter a start date and an end date.";
  if (range.start_date > range.end_date) return "The end date must be on or after the start date.";
  if (range.start_date < bounds.start_date || range.end_date > bounds.end_date) {
    return `Choose dates from ${formatShortDate(bounds.start_date)} through ${formatShortDate(bounds.end_date)}, inclusive.`;
  }
  return "";
}

function refreshSlots(generation: number): Promise<void> {
  return refreshAvailabilityContext(null, generation, false);
}

async function refreshAvailabilityContext(
  context: FinderSearchContext | null,
  generation: number,
  afterPolicySave: boolean,
  persistedMessage?: string,
): Promise<void> {
  const instructorId = state.snapshot?.instructor.id;
  if (!instructorId || !isCurrentSignedInGeneration(generation) || !isProviderSetupComplete()) return;
  const bounds = finderDateBounds();
  const range = state.finderRange ?? bounds;
  if (finderRangeError(range, bounds)) {
    clearAvailability();
    render();
    return;
  }
  state.finderRange = range;
  state.availabilityContext = context;
  state.availabilityResult = null;
  state.availability = afterPolicySave ? availabilityAfterPolicySave(true)
    : { status: "refreshing", message: context ? "Rechecking safe starts…" : "Finding safe starts…" };
  const requestToken = availabilityRequestGate.next();
  const isCurrent = () => isCurrentSignedInGeneration(generation) && availabilityRequestGate.isCurrent(requestToken);
  render();

  try {
    if (!context) {
      const clients = await instructorCommandApi.getFinderClients(instructorId);
      if (!isCurrent()) return;
      state.finderClients = clients;
      const client = selectedFinderClient();
      if (!client?.default_location) {
        clearAvailability();
        render();
        return;
      }
      state.selectedClientId = client.id;
      context = {
        instructorId,
        clientId: client.id,
        clientName: client.name,
        request: buildAvailabilityRangeRequest(client, range),
        bookingAttempts: new Map(),
      };
      state.availabilityContext = context;
    }
    const result = await instructorCommandApi.searchAvailability(context.request, context.instructorId);
    if (!isCurrent()) return;
    state.availabilityResult = result;
    state.availability = { status: "current", message: "" };
  } catch (error) {
    if (!isCurrent() || handleAuthFailure(error, persistedMessage, generation) || handleChangedProvider(error, generation)) return;
    if (!handleProviderSetupRequired(error)) {
      state.availability = availabilityRefreshFailed(afterPolicySave);
      if (error instanceof Error && !(error instanceof TypeError)
        && (!afterPolicySave || (error instanceof InstructorCommandApiError && error.status < 500))) {
        state.availability.message = error.message;
      }
    }
  }
  render();
}

function clearAvailability(status: "idle" | "stale" = "idle", message = "Safe starts need to be refreshed before booking."): void {
  availabilityRequestGate.invalidate();
  state.availabilityResult = null;
  if (status === "idle") state.availabilityContext = null;
  state.availability = { status, message: status === "stale" ? message : "" };
}

async function bookSlot(slotId: string, returnFocusKey: string): Promise<void> {
  await runAction(async (generation) => {
    const context = state.availabilityContext;
    const slot = state.availabilityResult?.available_slots.find((item) => item.id === slotId);
    if (!context || !slot || state.availability.status !== "current" || state.policyPending || state.providerPending) return;
    if (finderRangeError(context.request, finderDateBounds())) {
      clearAvailability();
      return;
    }

    const start = Date.parse(slot.start_time);
    const { address, is_instructor_facility: atFacility } = slot.target_location;
    const priorAttempt = context.bookingAttempts.get(start);
    const attempt = priorAttempt?.address === address && priorAttempt.atFacility === atFacility
      ? priorAttempt
      : { key: newIdempotencyKey("command"), address, atFacility };
    context.bookingAttempts.set(start, attempt);
    const booking = await instructorCommandApi.bookLesson({
      instructor_id: context.instructorId,
      client_id: context.clientId,
      client_name: context.clientName,
      start_time_iso: slot.start_time,
      duration_mins: context.request.duration_mins,
      location_address: address,
      is_instructor_facility: atFacility,
      idempotency_key: attempt.key,
    });
    const ownsAttempt = context.bookingAttempts.get(start) === attempt;
    if (ownsAttempt) context.bookingAttempts.delete(start);
    if (!isCurrentSignedInGeneration(generation)) return;
    if (booking.appointment_rescheduled || booking.appointment_cancelled) {
      recordInactiveAppointment(booking.appointment_id);
      if (ownsAttempt && state.availabilityContext === context) {
        clearAvailability("stale", booking.appointment_rescheduled
          ? "The previous booking was rescheduled. Check Schedule for the updated appointment. Refresh safe starts to make another booking."
          : "The previous booking was cancelled. Refresh safe starts to book it again.");
      }
      return;
    }
    await completePersistedAction(
      booking.appointment_id,
      booking.calendar_links ?? null,
      returnFocusKey,
      "finder",
      generation,
    );
  });
}

async function completePersistedAction(
  appointmentId: string | null,
  mutationLinks: CalendarLinks | null,
  returnFocusKey: string,
  returnFocusFallback: "finder" | "requests",
  generation: number,
): Promise<void> {
  const current = () => (
    isCurrentSignedInGeneration(generation)
    && (appointmentId === null || !inactiveAppointmentIds.has(appointmentId))
  );
  if (!current()) return;
  let links = mutationLinks;

  if (!links && appointmentId) {
    try {
      links = await instructorCommandApi.getAppointmentCalendarLinks(appointmentId);
    } catch (error) {
      if (!current() || handleAuthFailure(error, persistedAuthMessage(), generation)) return;
    }
  }

  if (!current()) return;
  state.toast = "";
  state.calendarHandoff = links
    ? {
        status: "ready",
        appointmentId,
        links,
        returnFocusKey,
        returnFocusFallback,
        downloadStatus: "idle",
        inlineError: "",
      }
    : unavailableHandoff(appointmentId, returnFocusKey, returnFocusFallback);
  await refreshAfterPersistence(generation);
}

function unavailableHandoff(
  appointmentId: string | null,
  returnFocusKey: string,
  returnFocusFallback: "finder" | "requests",
): CalendarHandoffModalModel {
  return {
    status: "unavailable",
    appointmentId,
    links: null,
    returnFocusKey,
    returnFocusFallback,
    downloadStatus: "idle",
    inlineError: "",
  };
}

async function refreshAfterPersistence(generation: number): Promise<void> {
  if (!isCurrentSignedInGeneration(generation)) return;
  const context = state.availabilityContext;
  if (context) clearAvailability("stale");
  void refreshAgenda(generation, persistedRefreshAuthMessage());
  try {
    const refreshed = await refreshScheduleSnapshot(generation);
    if (refreshed && context && state.availabilityContext === context) {
      await refreshAvailabilityContext(context, generation, false);
    }
  } catch (error) {
    if (!isCurrentGeneration(generation)) return;
    if (
      !handleAuthFailure(error, persistedRefreshAuthMessage(), generation)
      && !handleProviderSetupRequired(error)
    ) {
      state.error = "The appointment was saved, but the schedule could not be refreshed. Reload to see the latest schedule.";
    }
  }
}

async function runAction(action: (generation: number) => Promise<void>): Promise<void> {
  const generation = authGeneration;
  state.error = "";
  try {
    await action(generation);
    if (!isCurrentGeneration(generation)) return;
    render();
  } catch (error) {
    if (!isCurrentGeneration(generation)) return;
    if (!handleAuthFailure(error, undefined, generation) && !handleChangedProvider(error, generation) && !handleProviderSetupRequired(error)) {
      state.error = formatApiError(error);
    }
    render();
  }
}

function handleAuthFailure(error: unknown, persistedMessage?: string, generation = authGeneration): boolean {
  if (instructorCommandApi.authMode !== "live") return false;
  if (!isAuthenticationFailure(error)) return false;
  if (!isCurrentGeneration(generation)) return true;

  nextAuthGeneration();
  clearProtectedState();
  state.authStatus = "expired";
  state.error = persistedMessage ?? "Your session expired. Sign in again to continue.";
  render();
  return true;
}

function invalidateChangedProvider(): void {
  nextAuthGeneration();
  clearProtectedState();
  state.authStatus = "unavailable";
  state.error = "Your signed-in provider changed. Verify your session to continue.";
  render();
}

function handleChangedProvider(error: unknown, generation: number): boolean {
  if (!(error instanceof InstructorCommandApiError) || error.code !== "CALENDAR_CONNECTION_OWNER_CHANGED") return false;
  if (isCurrentGeneration(generation)) invalidateChangedProvider();
  return true;
}

function isAuthenticationFailure(error: unknown): boolean {
  return error instanceof InstructorCommandApiError && error.isAuthFailure;
}

function handleProviderSetupRequired(error: unknown): boolean {
  if (!(error instanceof InstructorCommandApiError) || error.code !== "PROVIDER_SETUP_REQUIRED") return false;
  const details = typeof error.details === "object" && error.details !== null
    ? error.details as Record<string, unknown>
    : {};
  const missingFields = Array.isArray(details.missing_fields)
    ? details.missing_fields.filter((field): field is string => typeof field === "string")
    : state.provider?.setup_missing_fields ?? [];
  if (state.provider) {
    state.provider = {
      ...state.provider,
      setup_complete: false,
      setup_missing_fields: missingFields,
    };
  }
  if (state.snapshot) {
    state.snapshot = {
      ...state.snapshot,
      instructor: {
        ...state.snapshot.instructor,
        setup_complete: false,
        setup_missing_fields: missingFields,
      },
    };
  }
  clearAvailability("idle");
  openSettings();
  state.providerSetupPrompt = "Complete provider setup before scheduling new lesson times.";
  return true;
}

function nextAuthGeneration(): number {
  authGeneration += 1;
  return authGeneration;
}

function isCurrentGeneration(generation: number): boolean {
  return generation === authGeneration;
}

function isCurrentSignedInGeneration(generation: number): boolean {
  return isCurrentGeneration(generation) && state.authStatus === "signed_in";
}

function clearProtectedState(): void {
  clearAvailability();
  policyRequestGate.invalidate();
  agendaRequestGate.invalidate();
  scheduleSnapshotRequestGate.invalidate();
  scheduleEditorRequestGate.invalidate();
  inactiveAppointmentIds.clear();
  rejectedAppointmentRevisions.clear();
  state.authSession = null;
  state.clientInvites = emptyClientInvites();
  clientInviteWrite = null;
  state.snapshot = null;
  state.scheduleDate = null;
  state.agendaToday = null;
  state.agenda = { status: "loading" };
  state.requests = { ...initialRequestsUiState };
  state.requestAlternatives = null;
  state.finderClients = null;
  state.finderRange = null;
  state.calendarHandoff = null;
  state.appointmentEditor = null;
  state.blockerEditor = null;
  state.blockerReturnFocus = null;
  state.blockerFocusPending = null;
  state.schedulingPolicy = null;
  state.schedulingPolicyDraft = null;
  state.policyPending = false;
  state.policyError = "";
  state.policySuccess = "";
  state.policyConflict = false;
  state.policyFocus = null;
  state.provider = null;
  state.providerDraft = null;
  state.providerPending = false;
  state.providerError = "";
  state.providerFieldErrors = {};
  state.providerSuccess = "";
  state.providerSetupPrompt = "";
  state.googleCalendar = { ...initialGoogleCalendarSettings };
  clearEmailDeliveryState();
}

function isProviderSetupComplete(): boolean {
  return state.provider?.setup_complete ?? state.snapshot?.instructor.setup_complete ?? false;
}

function persistedAuthMessage(): string {
  return "The appointment was saved, but calendar options could not load before your session expired. Sign in again; do not book it again.";
}

function persistedRefreshAuthMessage(): string {
  return "The appointment was saved, but your session expired before the app finished refreshing. Sign in again; do not book it again.";
}

function wireCalendarHandoffEvents(): void {
  const dialog = app.querySelector<HTMLElement>("[data-calendar-dialog]");
  if (!dialog || !state.calendarHandoff) return;

  app.querySelectorAll<HTMLButtonElement>("[data-calendar-close]").forEach((button) => {
    button.addEventListener("click", closeCalendarHandoff);
  });
  app.querySelector<HTMLElement>("[data-calendar-backdrop]")?.addEventListener("click", (event) => {
    if (event.target === event.currentTarget) closeCalendarHandoff();
  });
  app.querySelector<HTMLButtonElement>("[data-calendar-ics]")?.addEventListener("click", async (event) => {
    const button = event.currentTarget as HTMLButtonElement;
    await downloadCalendarFile(button.dataset.calendarIcs ?? "");
  });
  dialog.addEventListener("keydown", (event) => trapDialogFocus(event, dialog, closeCalendarHandoff));
  dialog.focus();
}

function trapDialogFocus(event: KeyboardEvent, dialog: HTMLElement, close: () => void): void {
  if (event.key === "Escape") {
    event.preventDefault();
    close();
    return;
  }
  if (event.key !== "Tab") return;

  const focusable = [...dialog.querySelectorAll<HTMLElement>(
    'a[href], button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])',
  )].filter((element) => !element.hasAttribute("hidden"));
  if (!focusable.length) {
    event.preventDefault();
    dialog.focus();
    return;
  }

  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  const active = document.activeElement;
  if (active === dialog) {
    event.preventDefault();
    (event.shiftKey ? last : first).focus();
    return;
  }
  if (event.shiftKey && (active === first || !dialog.contains(active))) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && (active === last || !dialog.contains(active))) {
    event.preventDefault();
    first.focus();
  }
}

function closeCalendarHandoff(): void {
  const closing = state.calendarHandoff;
  if (!closing) return;
  state.calendarHandoff = null;
  render();

  const origin = [...app.querySelectorAll<HTMLElement>("[data-calendar-focus]")].find(
    (element) => element.dataset.calendarFocus === closing.returnFocusKey,
  );
  const fallback = closing.returnFocusFallback === "finder"
    ? app.querySelector<HTMLElement>("[data-refresh-slots]")
    : app.querySelector<HTMLElement>('[data-screen="requests"]');
  const target = origin ?? fallback ?? app.querySelector<HTMLElement>(".topbar h1");
  if (target && !target.matches("button, a, input, select, textarea, [tabindex]")) target.tabIndex = -1;
  target?.focus();
}

async function downloadCalendarFile(calendarUrl: string): Promise<void> {
  const generation = authGeneration;
  const appointmentId = state.calendarHandoff?.appointmentId;
  if (!state.calendarHandoff || state.calendarHandoff.status !== "ready") return;
  state.calendarHandoff.downloadStatus = "downloading";
  state.calendarHandoff.inlineError = "";
  render();

  try {
    const blob = await instructorCommandApi.downloadCalendarIcs(calendarUrl);
    if (!isCurrentSignedInGeneration(generation)) return;
    if (!state.calendarHandoff || state.calendarHandoff.appointmentId !== appointmentId) return;
    triggerCalendarDownload(blob);
    state.calendarHandoff.downloadStatus = "downloaded";
  } catch (error) {
    if (!isCurrentGeneration(generation)) return;
    if (handleAuthFailure(error, persistedAuthMessage(), generation)) return;
    if (!state.calendarHandoff || state.calendarHandoff.appointmentId !== appointmentId) return;
    if (error instanceof InstructorCommandApiError && error.code === "CALENDAR_LINKS_UNAVAILABLE") {
      state.calendarHandoff = unavailableHandoff(
        appointmentId ?? null,
        state.calendarHandoff.returnFocusKey,
        state.calendarHandoff.returnFocusFallback,
      );
    } else {
      state.calendarHandoff.downloadStatus = "idle";
      state.calendarHandoff.inlineError = formatApiError(error);
    }
  }
  if (isCurrentGeneration(generation)) render();
}

function triggerCalendarDownload(blob: Blob): void {
  const objectUrl = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = objectUrl;
  anchor.download = "appointment.ics";
  anchor.rel = "noopener noreferrer";
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1_000);
}

function renderToast(): string {
  if (!state.toast) return "";
  const message = state.toast;
  window.setTimeout(() => {
    state.toast = "";
    render();
  }, 1800);
  return `<div class="toast" role="status">${message}</div>`;
}

function renderError(): string {
  if (!state.error) return "";
  return `<div class="error-banner" role="alert">${escapeHtml(state.error)}</div>`;
}

function formatApiError(error: unknown): string {
  if (error instanceof InstructorCommandApiError) {
    return `${error.message} (${error.code})`;
  }
  if (error instanceof Error) {
    return error.message;
  }
  return "Something went wrong while talking to the scheduling API.";
}
