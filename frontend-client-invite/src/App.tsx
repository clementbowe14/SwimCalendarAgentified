import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import type {
  AvailabilitySearchResponse,
  ClientIntake,
  ClientInviteApi,
  ClientInviteEnvelope,
  LessonRequest,
  RequestStatus,
} from "./api/types";
import { ClientInviteApiError, parseUtcTimestamp } from "./api/clientInviteApi";
import type { ClientInviteDataMode } from "./api/dataMode";
import { BrandHeader } from "./components/BrandHeader";
import { FlowProgress } from "./components/FlowProgress";
import { inviteEnvelope } from "./data/mockInvite";
import {
  buildIntakeCompletionRequest,
  buildSearchRequest,
  restoreAvailabilityWindows,
  type InviteFlowState,
  type InviteStep,
} from "./features/inviteFlow/flowModel";
import { AvailabilityPreferencesScreen } from "./screens/AvailabilityPreferencesScreen";
import { CalendarHandoffScreen } from "./screens/CalendarHandoffScreen";
import { InviteLandingScreen } from "./screens/InviteLandingScreen";
import { LessonRequestStatusScreen } from "./screens/LessonRequestStatusScreen";
import { SlotResultsScreen } from "./screens/SlotResultsScreen";

type AppProps = {
  api: ClientInviteApi;
  dataMode: ClientInviteDataMode["mode"];
  inviteToken: string | null;
  requestToken: string | null;
  showMockBadge: boolean;
};

type InactiveInviteStatus = "invite-expired" | "invite-unavailable";
type BootstrapStatus = InactiveInviteStatus | "loading" | "ready" | "error" | "missing-token" | "request-unavailable";

export default function App({ api, dataMode, inviteToken, requestToken, showMockBadge }: AppProps) {
  const directStatus = requestToken !== null;
  const initialEnvelope = dataMode === "mock" ? createMockEnvelope(inviteToken ?? inviteEnvelope.invite_token) : null;
  const [envelope, setEnvelope] = useState<ClientInviteEnvelope | null>(initialEnvelope);
  const [intake, setIntake] = useState<ClientIntake | null>(initialEnvelope?.intake ?? null);
  const [flow, setFlow] = useState<InviteFlowState>(() => createFlow(initialEnvelope));
  const [slotResponse, setSlotResponse] = useState<AvailabilitySearchResponse | null>(null);
  const [lessonRequest, setLessonRequest] = useState<LessonRequest | null>(null);
  const [loading, setLoading] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [bootstrapStatus, setBootstrapStatus] = useState<BootstrapStatus>(() => {
    if (dataMode === "mock") return "ready";
    if (directStatus && !requestToken) return "request-unavailable";
    return inviteToken || requestToken ? "loading" : "missing-token";
  });
  const [bootstrapError, setBootstrapError] = useState("");
  const [bootstrapAttempt, setBootstrapAttempt] = useState(0);
  const inviteExpiry = dataMode === "http" ? envelope?.expiresAt ?? envelope?.expires_at_iso : undefined;
  const inviteExpired = useDeadline(inviteExpiry);
  const openRequest = lessonRequest && ["requested", "needs_new_times", "awaiting_alternatives"].includes(lessonRequest.status);
  const requestDeadline = dataMode === "http" && openRequest
    ? lessonRequest.refreshAt ?? inviteExpiry
    : undefined;
  const requestDeadlineReached = useDeadline(requestDeadline);
  const refreshedDeadline = useRef<string | null>(null);
  const stepTitleRef = useRef<HTMLHeadingElement>(null);
  const previousStepRef = useRef<InviteStep>(flow.step);
  const previousRequestStatusRef = useRef<RequestStatus | null>(lessonRequest?.status ?? null);
  const intakeActionInFlight = useRef(false);
  const requestUpdateInFlight = useRef(false);
  const rejectedAlternatives = useRef(new Set<string>());
  const entryMounted = useRef(false);

  useLayoutEffect(() => {
    entryMounted.current = true;
    return () => {
      entryMounted.current = false;
    };
  }, []);

  useEffect(() => {
    if (dataMode !== "http" || (!requestToken && !inviteToken)) return;

    let active = true;
    setBootstrapStatus("loading");
    setBootstrapError("");
    setEnvelope(null);
    setIntake(null);
    setSlotResponse(null);
    setLessonRequest(null);
    setFlow(createFlow(null));

    async function loadLink() {
      if (requestToken) {
        const request = await api.getLessonRequestStatus(requestToken);
        if (!active) return;
        if (request.id !== requestToken) throw new Error("Request status mismatch");
        setLessonRequest(normalizeLessonRequest(request));
        setFlow({ ...createFlow(null), step: "request" });
      } else if (inviteToken) {
        const invite = await api.getInvite(inviteToken);
        if (!active) return;
        setEnvelope(invite);
        setIntake(invite.intake);
        setFlow(createFlow(invite));
      }
      setBootstrapStatus("ready");
    }

    void loadLink().catch((error: unknown) => {
      if (!active) return;
      if (directStatus) {
        if (error instanceof ClientInviteApiError && error.status === 404) {
          setBootstrapStatus("request-unavailable");
        } else {
          setBootstrapError("Try loading your appointment request again.");
          setBootstrapStatus("error");
        }
        return;
      }
      const inactive = getInactiveInviteStatus(error);
      if (!inactive) setBootstrapError(readApiError(error));
      setBootstrapStatus(inactive ?? "error");
    });

    return () => {
      active = false;
    };
  }, [api, bootstrapAttempt, dataMode, directStatus, inviteToken, requestToken]);

  useEffect(() => {
    const didStepChange = previousStepRef.current !== flow.step;
    const requestStatus = lessonRequest?.status ?? null;
    const didRequestStatusChange = previousRequestStatusRef.current !== requestStatus;
    previousStepRef.current = flow.step;
    previousRequestStatusRef.current = requestStatus;
    if (!didStepChange && !didRequestStatusChange) return;

    window.scrollTo({ top: 0, left: 0, behavior: "auto" });
    const frame = window.requestAnimationFrame(() => {
      stepTitleRef.current?.focus({ preventScroll: true });
    });
    return () => window.cancelAnimationFrame(frame);
  }, [flow.step, lessonRequest?.status]);

  const goToStep = (step: InviteStep) => setFlow((current) => ({ ...current, step }));
  const applyLessonRequest = useCallback((request: LessonRequest) => {
    const next = normalizeLessonRequest(request);
    setLessonRequest(next);
    if (!next.confirmation) {
      setFlow((current) => current.step === "calendar" ? { ...current, step: "request" } : current);
    }
  }, []);

  const handleInviteActionError = (error: unknown, message?: string) => {
    const inactive = getInactiveInviteStatus(error);
    if (inactive) {
      setEnvelope(null);
      setIntake(null);
      setSlotResponse(null);
      setLessonRequest(null);
      setFlow(createFlow(null));
      setBootstrapStatus(inactive);
      return;
    }
    setErrorMessage(message ?? readApiError(error));
  };

  const applyCompletedInvite = (nextEnvelope: ClientInviteEnvelope) => {
    if (!nextEnvelope.completed_preferences) {
      throw new Error("We couldn’t verify your saved details. Try again.");
    }
    const nextFlow = createFlow(nextEnvelope);
    setEnvelope(nextEnvelope);
    setIntake(nextEnvelope.intake);
    setFlow(nextFlow);
    return nextFlow;
  };

  const continueFromIntake = async () => {
    if (!envelope || !intake || intakeActionInFlight.current) return;
    intakeActionInFlight.current = true;
    setLoading(true);
    setErrorMessage(null);
    try {
      const nextEnvelope = await api.submitIntake(envelope.invite_token, intake);
      if (nextEnvelope.completed_preferences) {
        applyCompletedInvite(nextEnvelope);
        return;
      }
      setEnvelope(nextEnvelope);
      setIntake(nextEnvelope.intake);
      setFlow((current) => ({
        ...current,
        step: "preferences",
        duration_mins: nextEnvelope.allowed_durations_mins.includes(current.duration_mins)
          ? current.duration_mins
          : nextEnvelope.preferred_duration_mins,
      }));
    } catch (error) {
      handleInviteActionError(error);
    } finally {
      intakeActionInFlight.current = false;
      setLoading(false);
    }
  };

  const backToIntake = () => {
    setErrorMessage(null);
    goToStep("intake");
  };

  const findSlots = async () => {
    if (!envelope || !intake || intakeActionInFlight.current) return;
    intakeActionInFlight.current = true;
    setLoading(true);
    setErrorMessage(null);
    let searchInvite = envelope;
    let searchFlow = flow;
    try {
      if (!searchInvite.completed_preferences) {
        const completed = await api.completeIntake(
          envelope.invite_token,
          buildIntakeCompletionRequest(intake, flow.duration_mins, flow.windows),
        );
        searchFlow = applyCompletedInvite(completed);
        searchInvite = completed;
      }
      const response = await api.findAvailableSlots(
        searchInvite.invite_token,
        buildSearchRequest(searchInvite.intake, searchFlow.duration_mins, searchFlow.windows),
      );
      setSlotResponse(response);
      setFlow((current) => ({
        ...current,
        step: "results",
        selectedSlotId: response.slots[0]?.id ?? null,
      }));
    } catch (error) {
      if (searchInvite.completed_preferences) {
        handleInviteActionError(error);
      } else if (error instanceof ClientInviteApiError && error.status === 409 && error.code === "INTAKE_ALREADY_COMPLETED") {
        try {
          applyCompletedInvite(await api.getInvite(envelope.invite_token));
          setErrorMessage("Details are already saved for this invitation. Review the name and address before showing available times.");
        } catch (reloadError) {
          handleInviteActionError(reloadError, "We couldn’t load your saved details. Try again.");
        }
      } else {
        handleInviteActionError(error, intakeCompletionErrorMessage(error));
      }
    } finally {
      intakeActionInFlight.current = false;
      setLoading(false);
    }
  };

  const requestSelectedSlot = async () => {
    if (!envelope || !flow.selectedSlotId || loading) return;
    const entryUrl = window.location.href;
    setLoading(true);
    setErrorMessage(null);
    try {
      const restartId = window.history.state?.clientInviteRestartId;
      const idempotencyKey = typeof restartId === "string"
        ? `invite-request-retry:${restartId}:${flow.selectedSlotId}`
        : `invite-request:${envelope.invite_token}:${flow.selectedSlotId}`;
      const request = await api.requestLessonSlot(envelope.invite_token, flow.selectedSlotId, idempotencyKey);
      if (!entryMounted.current || window.location.href !== entryUrl) return;
      if (dataMode === "http") {
        const statusFragment = new URLSearchParams({ request_token: request.id });
        window.history.replaceState(window.history.state, "", `/#${statusFragment}`);
      }
      rejectedAlternatives.current.clear();
      applyLessonRequest(request);
      setFlow((current) => ({ ...current, step: "request" }));
    } catch (error) {
      handleInviteActionError(error);
    } finally {
      setLoading(false);
    }
  };

  const updateLessonRequest = useCallback(async (slotId?: string, openCalendar = false) => {
    if (!lessonRequest || requestUpdateInFlight.current) return;
    const requestId = lessonRequest.id;
    requestUpdateInFlight.current = true;
    setLoading(true);
    setErrorMessage(null);
    let temporarilyRejected: string | undefined;
    let oneTimeGuidance: string | undefined;
    try {
      if (slotId !== undefined) {
        try {
          const idempotencyKey = `invite-alternative:${requestId}:${slotId}`;
          applyLessonRequest(await api.selectAlternativeSlot(requestId, slotId, idempotencyKey));
          return;
        } catch (error) {
          if (isUnavailableRequest(error)) throw error;
          if (!shouldRefreshAfterAlternativeError(error)) {
            setErrorMessage("We couldn’t select that time. Try again or refresh status.");
            return;
          }
          if (error.code === "UNSUPPORTED_RECURRENCE") oneTimeGuidance = error.message;
          if (error.code === "INVALID_SCHEDULING_REQUEST" || error.code === "SCHEDULING_CONFLICT") {
            temporarilyRejected = slotId;
          } else {
            rejectedAlternatives.current.add(slotId);
          }
          applyLessonRequest({ ...lessonRequest, alternative_slots: [] });
        }
      }

      const nextRequest = await api.getLessonRequestStatus(requestId);
      // A manual refresh can recover a time that was temporarily unavailable.
      applyLessonRequest({
        ...nextRequest,
        alternative_slots: nextRequest.alternative_slots.filter(
          (slot) => slot.id !== temporarilyRejected && !rejectedAlternatives.current.has(slot.id),
        ),
      });
      if (openCalendar && nextRequest.status === "confirmed" && nextRequest.confirmation?.calendar_links) {
        setFlow((current) => ({ ...current, step: "calendar" }));
      }
      if (slotId !== undefined) {
        setErrorMessage(oneTimeGuidance ?? "We couldn’t select that time. We refreshed your request status.");
      }
    } catch (error) {
      if (isUnavailableRequest(error)) {
        setLessonRequest(null);
        setBootstrapStatus("request-unavailable");
        return;
      }
      setErrorMessage(oneTimeGuidance ?? (slotId === undefined
        ? "We couldn’t refresh your request status. Try again."
        : "We couldn’t select that time or refresh your request status. Please refresh status to try again."));
    } finally {
      requestUpdateInFlight.current = false;
      setLoading(false);
    }
  }, [api, lessonRequest, applyLessonRequest]);

  useEffect(() => {
    if (!requestDeadlineReached || !lessonRequest || requestUpdateInFlight.current) return;
    const key = `${lessonRequest.id}:${requestDeadline}`;
    if (refreshedDeadline.current === key) return;
    refreshedDeadline.current = key;
    void updateLessonRequest();
  }, [requestDeadline, requestDeadlineReached, lessonRequest, loading, updateLessonRequest]);

  const refreshStatus = () => updateLessonRequest();

  const findAnotherTime = async () => {
    if (!envelope || !lessonRequest || requestUpdateInFlight.current) return;
    const entryUrl = window.location.href;
    requestUpdateInFlight.current = true;
    setLoading(true);
    setErrorMessage(null);
    try {
      const latestInvite = await api.getInvite(envelope.invite_token);
      if (!entryMounted.current || window.location.href !== entryUrl) return;
      // Return to the invite URL and keep retries tied to this restart after reload.
      const inviteQuery = new URLSearchParams({ invite_token: envelope.invite_token });
      window.history.replaceState(
        { ...window.history.state, clientInviteRestartId: crypto.randomUUID() },
        "",
        dataMode === "http" ? `/?${inviteQuery}` : undefined,
      );
      setEnvelope(latestInvite);
      setIntake(latestInvite.intake);
      setSlotResponse(null);
      setLessonRequest(null);
      rejectedAlternatives.current.clear();
      setFlow((current) => ({
        ...current,
        step: "preferences",
        selectedSlotId: null,
        duration_mins: latestInvite.allowed_durations_mins.includes(current.duration_mins)
          ? current.duration_mins
          : latestInvite.preferred_duration_mins,
      }));
    } catch (error) {
      handleInviteActionError(error, "We couldn’t check your invitation. Try again.");
    } finally {
      requestUpdateInFlight.current = false;
      setLoading(false);
    }
  };

  const screenStatus = bootstrapStatus === "ready" && inviteExpired && !lessonRequest
    ? "invite-expired"
    : bootstrapStatus;
  const onRequestStep = flow.step === "request" || flow.step === "calendar";
  if (screenStatus !== "ready" || (onRequestStep ? !lessonRequest : !envelope || !intake)) {
    return (
      <BootstrapScreen
        status={screenStatus}
        directStatus={directStatus}
        error={bootstrapError}
        onRetry={() => setBootstrapAttempt((attempt) => attempt + 1)}
      />
    );
  }

  const heroContent = getHeroContent(flow.step, envelope?.instructor_name ?? "your provider", lessonRequest);
  return (
    <main className="client-page">
      {showMockBadge ? <div className="mock-data-badge">Mock data</div> : null}
      <BrandHeader
        eyebrow={heroContent.eyebrow}
        title={heroContent.title}
        copy={heroContent.copy}
        businessName={envelope?.business_name}
        showAvailabilityProof={!onRequestStep}
        titleRef={stepTitleRef}
      />
      {directStatus ? null : <FlowProgress currentStep={flow.step} />}
      {errorMessage && flow.step !== "intake" && flow.step !== "preferences" ? (
        <div className="error-strip" role="alert">
          {errorMessage}
        </div>
      ) : null}

      {flow.step === "intake" && envelope && intake ? (
        <InviteLandingScreen
          intake={intake}
          instructorName={envelope.instructor_name}
          serviceName={envelope.service_name}
          serviceLocation={envelope.service_location}
          onChange={setIntake}
          onContinue={continueFromIntake}
          errorMessage={errorMessage}
          saving={loading}
        />
      ) : null}

      {flow.step === "preferences" && envelope ? (
        <AvailabilityPreferencesScreen
          durationMins={flow.duration_mins}
          allowedDurationsMins={envelope.allowed_durations_mins}
          windows={flow.windows}
          onDurationChange={(duration) => setFlow((current) => ({ ...current, duration_mins: duration }))}
          onWindowsChange={(windows) => setFlow((current) => ({ ...current, windows }))}
          onFindSlots={findSlots}
          onBackToDetails={envelope.completed_preferences ? undefined : backToIntake}
          savedDetails={envelope.completed_preferences ? envelope.intake : undefined}
          errorMessage={errorMessage}
          searching={loading}
        />
      ) : null}

      {flow.step === "results" && envelope && slotResponse ? (
        <SlotResultsScreen
          response={slotResponse}
          instructorName={envelope.instructor_name}
          selectedSlotId={flow.selectedSlotId}
          onSelectSlot={(selectedSlotId) => setFlow((current) => ({ ...current, selectedSlotId }))}
          onRequestSlot={requestSelectedSlot}
          onBack={() => goToStep("preferences")}
          requesting={loading}
        />
      ) : null}

      {flow.step === "request" && lessonRequest && requestDeadlineReached ? (
        <div className="screen-stack">
          <p className="booking-note" role="status">
            {loading ? "Checking your request status…" : "Refresh to see the current status of your request."}
          </p>
          <button className="primary-button" type="button" onClick={refreshStatus} disabled={loading}>
            Refresh status
          </button>
        </div>
      ) : null}

      {flow.step === "request" && lessonRequest && !requestDeadlineReached ? (
        <LessonRequestStatusScreen
          lessonRequest={lessonRequest}
          instructorName={envelope?.instructor_name}
          onRefreshStatus={refreshStatus}
          onSelectAlternative={updateLessonRequest}
          onFindNewTimes={envelope ? findAnotherTime : undefined}
          onCalendar={() => void updateLessonRequest(undefined, true)}
          checkingStatus={loading}
        />
      ) : null}

      {flow.step === "calendar" && lessonRequest ? (
        <CalendarHandoffScreen
          lessonRequest={lessonRequest}
          requestToken={dataMode === "http" ? lessonRequest.id : undefined}
          onRefreshStatus={refreshStatus}
          checkingStatus={loading}
        />
      ) : null}
    </main>
  );
}

function BootstrapScreen({
  status,
  directStatus,
  error,
  onRetry,
}: {
  status: BootstrapStatus;
  directStatus: boolean;
  error: string;
  onRetry: () => void;
}) {
  if (status === "invite-expired" || status === "invite-unavailable") {
    const expired = status === "invite-expired";
    return (
      <main className="client-page bootstrap-page">
        <section className="bootstrap-card" role="alert">
          <p className="eyebrow">Client invitation</p>
          <h1>{expired ? "Invitation expired" : "Invitation unavailable"}</h1>
          <p>Ask your service provider for a new scheduling link.</p>
        </section>
      </main>
    );
  }

  if (status === "request-unavailable") {
    return (
      <main className="client-page bootstrap-page">
        <section className="bootstrap-card" role="status">
          <p className="eyebrow">Appointment request</p>
          <h1>Request unavailable</h1>
          <p>This request is no longer available. Ask your service provider for a new scheduling link.</p>
        </section>
      </main>
    );
  }

  if (status === "loading") {
    return (
      <main className="client-page bootstrap-page">
        <section className="bootstrap-card" role="status" aria-live="polite">
          <p className="eyebrow">{directStatus ? "Appointment request" : "Client invitation"}</p>
          <h1>{directStatus ? "Loading your request" : "Loading your invitation"}</h1>
          <p>We’re securely retrieving the appointment details from your scheduling link.</p>
          <div className="bootstrap-skeleton" aria-hidden="true"><span /><span /><span /></div>
        </section>
      </main>
    );
  }

  if (status === "missing-token") {
    return (
      <main className="client-page bootstrap-page">
        <section className="bootstrap-card" role="alert">
          <p className="eyebrow">Client invitation</p>
          <h1>Invitation link needed</h1>
          <p>Open the complete scheduling link your service provider sent you. This page cannot continue without it.</p>
        </section>
      </main>
    );
  }

  return (
    <main className="client-page bootstrap-page">
      <section className="bootstrap-card" role="alert">
        <p className="eyebrow">{directStatus ? "Appointment request" : "Client invitation"}</p>
        <h1>{directStatus ? "We couldn’t load this request" : "We couldn’t load this invitation"}</h1>
        <p>{error || "The scheduling service is unavailable right now."}</p>
        <button className="primary-button" type="button" onClick={onRetry}>Try again</button>
      </section>
    </main>
  );
}

function normalizeLessonRequest(request: LessonRequest): LessonRequest {
  const status = request.status === "needs_new_times" && request.alternative_slots.length === 0
    ? "awaiting_alternatives"
    : request.status;
  const confirmation = status === "confirmed" && request.confirmation?.calendar_links
    ? request.confirmation
    : null;
  return { ...request, status, confirmation };
}

function useDeadline(deadline: string | number | null | undefined): boolean {
  const [reachedAt, setReachedAt] = useState<string | number | null>(null);
  useEffect(() => {
    if (deadline == null) return;
    const serverRelative = typeof deadline === "number";
    // Request deadlines use the monotonic clock. Older invite deadlines are absolute UTC timestamps.
    const expiresAt = serverRelative
      ? deadline
      : parseUtcTimestamp(deadline);
    if (!Number.isFinite(expiresAt)) return;

    let timer: number | undefined;
    const checkExpiry = () => {
      window.clearTimeout(timer);
      const remaining = expiresAt - (serverRelative ? performance.now() : Date.now());
      if (remaining <= 0) {
        setReachedAt(deadline);
      } else {
        timer = window.setTimeout(checkExpiry, Math.min(remaining, 2_147_483_647));
      }
    };
    checkExpiry();
    document.addEventListener("visibilitychange", checkExpiry);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", checkExpiry);
    };
  }, [deadline]);

  return deadline != null && (reachedAt === deadline || (typeof deadline === "number" && deadline <= performance.now()));
}

function createFlow(envelope: ClientInviteEnvelope | null): InviteFlowState {
  const saved = envelope?.completed_preferences;
  return {
    step: saved ? "preferences" : "intake",
    selectedSlotId: null,
    duration_mins: saved && envelope.allowed_durations_mins.includes(saved.duration_mins)
      ? saved.duration_mins
      : envelope?.preferred_duration_mins ?? 0,
    windows: envelope ? restoreAvailabilityWindows(saved?.windows) : [],
  };
}

function intakeCompletionErrorMessage(error: unknown): string | undefined {
  if (error instanceof TypeError) {
    return "We couldn’t save your details. Try showing available times again.";
  }
  if (!(error instanceof ClientInviteApiError)) return;
  if (error.code === "GEOCODING_FAILED") {
    return "Check the appointment address in your details, then try again.";
  }
  if (error.code === "VALIDATION_ERROR") {
    return "Check your details and availability, then try again.";
  }
}

function createMockEnvelope(inviteToken: string): ClientInviteEnvelope {
  return {
    ...inviteEnvelope,
    invite_token: inviteToken,
    allowed_durations_mins: [...inviteEnvelope.allowed_durations_mins],
    intake: {
      ...inviteEnvelope.intake,
      location: { ...inviteEnvelope.intake.location },
    },
  };
}

function getHeroContent(step: InviteStep, instructorName: string, lessonRequest: LessonRequest | null) {
  if ((step === "request" || step === "calendar") && lessonRequest?.status === "confirmed") {
    return {
      eyebrow: step === "request" ? "Request status" : "Calendar handoff",
      title: "Appointment confirmed",
      copy: lessonRequest.confirmation
        ? "Your confirmed date and appointment details."
        : "This request was confirmed. There are no active calendar dates available.",
    };
  }

  if (step === "intake") {
    return {
      eyebrow: `Invite from ${instructorName}`,
      title: "Let’s find a time that works",
      copy: "Share the times that suit you, then choose from appointments that are genuinely open.",
    };
  }

  if (step === "preferences") {
    return {
      eyebrow: "Availability",
      title: "Choose the times that suit you",
      copy: "Choose any windows that work for you. We’ll show appointment times available to request.",
    };
  }

  if (step === "results") {
    return {
      eyebrow: "Available times",
      title: "Choose your preferred time",
    };
  }

  if (step === "request") {
    return {
      eyebrow: "Request status",
      title: "Your appointment request",
    };
  }

  return {
    eyebrow: "Calendar handoff",
    title: "Appointment confirmed",
    copy: "Add the confirmed appointment to the calendar you use most.",
  };
}

function getInactiveInviteStatus(error: unknown): InactiveInviteStatus | null {
  if (!(error instanceof ClientInviteApiError)) return null;
  if (error.status === 410 && error.code === "INVITE_EXPIRED") return "invite-expired";
  if (error.status === 404 && error.code === "INVITE_NOT_FOUND") return "invite-unavailable";
  return null;
}

function isUnavailableRequest(error: unknown): boolean {
  return error instanceof ClientInviteApiError && error.status === 404 && error.code === "LESSON_REQUEST_NOT_FOUND";
}

function shouldRefreshAfterAlternativeError(error: unknown): error is ClientInviteApiError {
  if (!(error instanceof ClientInviteApiError)) return false;
  const { status, code } = error;
  return (
    (status === 404 && code === "SLOT_OFFER_NOT_FOUND") ||
    (status === 400 && (code === "INVALID_SCHEDULING_REQUEST" || code === "UNSUPPORTED_RECURRENCE")) ||
    (status === 409 && (
      code === "ALTERNATIVE_SELECTION_CONFLICT" ||
      code === "LESSON_REQUEST_EXPIRED" ||
      code === "SCHEDULING_CONFLICT"
    ))
  );
}

function readApiError(error: unknown): string {
  if (error instanceof ClientInviteApiError) {
    return `${error.message} (${error.code})`;
  }
  if (error instanceof Error) {
    return error.message;
  }
  return "Something went wrong while talking to the scheduling API.";
}
