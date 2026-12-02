import {
  createConfirmedLesson,
  createRequestedLesson,
  inviteEnvelope,
  schedulerSlots,
  slotResponse,
} from "../data/mockInvite.js";
import type {
  AvailabilitySearchResponse,
  AvailabilitySlot,
  ClientAvailabilitySearchRequest,
  ClientInviteApi,
  ClientInviteEnvelope,
  ClientIntake,
  ClientIntakeCompletionRequest,
  LessonConfirmation,
  LessonRequest,
} from "./types.js";
import {
  resolveClientInviteDataMode,
  type ClientInviteDataModeCommand,
  type ClientInviteDataModeEnvironment,
} from "./dataMode.js";

const wait = (ms: number) => new Promise((resolve) => globalThis.setTimeout(resolve, ms));

export function parseUtcTimestamp(value: string): number {
  return Date.parse(/(?:Z|[+-]\d{2}:\d{2})$/i.test(value) ? value : value + "Z");
}

type ApiErrorResponse = {
  error?: {
    code?: string;
    message?: string;
    details?: unknown;
  };
};

type InviteEnvelopeResponse = Omit<ClientInviteEnvelope, "intake" | "completed_preferences"> & {
  intake: Omit<ClientIntake, "phone" | "email"> & {
    phone?: string;
    email?: string;
    guardian_phone?: string;
    guardian_email?: string;
  };
  completed_preferences?: ClientInviteEnvelope["completed_preferences"];
};

export class ClientInviteApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    readonly details?: unknown,
  ) {
    super(message);
    this.name = "ClientInviteApiError";
  }
}

export class MockClientInviteApi implements ClientInviteApi {
  private readonly invites = new Map<string, ClientInviteEnvelope>();
  private lessonRequest: LessonRequest | null = null;
  private offeredSlots: AvailabilitySlot[] = [];

  async getInvite(inviteToken: string): Promise<ClientInviteEnvelope> {
    await wait(120);
    return this.readInvite(inviteToken);
  }

  async submitIntake(inviteToken: string, intake: ClientIntake): Promise<ClientInviteEnvelope> {
    await wait(120);
    const invite = this.readInvite(inviteToken);
    if (invite.completed_preferences) return invite;
    const draft = { ...invite, intake };
    this.invites.set(inviteToken, draft);
    return draft;
  }

  async completeIntake(inviteToken: string, request: ClientIntakeCompletionRequest): Promise<ClientInviteEnvelope> {
    await wait(120);
    const invite = this.readInvite(inviteToken);
    if (invite.completed_preferences) return invite;
    const facility = request.location_mode === "service_location";
    const completed: ClientInviteEnvelope = {
      ...invite,
      intake: {
        client_name: request.name,
        phone: request.phone ?? "",
        email: request.email ?? "",
        notes: request.notes,
        location_type: facility ? "facility" : "home",
        location: {
          address: request.client_location?.address ?? invite.service_location?.address ?? "",
          is_instructor_facility: facility,
        },
      },
      completed_preferences: { duration_mins: request.default_duration_mins, windows: request.availability },
    };
    this.invites.set(inviteToken, completed);
    return completed;
  }

  private readInvite(inviteToken: string): ClientInviteEnvelope {
    return this.invites.get(inviteToken) ?? { ...inviteEnvelope, invite_token: inviteToken };
  }

  async findAvailableSlots(
    _inviteToken: string,
    request: ClientAvailabilitySearchRequest,
  ): Promise<AvailabilitySearchResponse> {
    await wait(260);

    const locationAddress = request.is_instructor_facility
      ? inviteEnvelope.service_location?.address
      : request.client_address;
    this.offeredSlots = schedulerSlots.slice(0, request.limit).map((slot) => ({
      ...slot,
      end_iso: new Date(Date.parse(slot.start_iso) + request.duration_mins * 60_000).toISOString(),
      duration_mins: request.duration_mins,
      location_address: locationAddress ?? slot.location_address,
    }));

    return {
      ...slotResponse,
      duration_mins: request.duration_mins,
      slots: this.offeredSlots,
    };
  }

  async requestLessonSlot(_inviteToken: string, slotId: string, _idempotencyKey?: string): Promise<LessonRequest> {
    await wait(180);
    const slot = this.offeredSlots.find((item) => item.id === slotId)
      ?? schedulerSlots.find((item) => item.id === slotId)
      ?? schedulerSlots[0];
    this.lessonRequest = createRequestedLesson(slot);
    return this.lessonRequest;
  }

  async getLessonRequestStatus(requestId: string): Promise<LessonRequest> {
    await wait(160);
    const baseRequest = this.lessonRequest?.id === requestId ? this.lessonRequest : createRequestedLesson(schedulerSlots[0]);
    this.lessonRequest = createConfirmedLesson(baseRequest.slot ?? schedulerSlots[0]);
    return this.lessonRequest;
  }

  async selectAlternativeSlot(_requestId: string, slotId: string, _idempotencyKey?: string): Promise<LessonRequest> {
    await wait(160);
    const slot = schedulerSlots.find((item) => item.id === slotId) ?? schedulerSlots[0];
    this.lessonRequest = createRequestedLesson(slot);
    return this.lessonRequest;
  }

  async getCalendarLinks(requestId: string): Promise<LessonConfirmation["calendar_links"]> {
    const status = await this.getLessonRequestStatus(requestId);
    if (!status.confirmation) {
      throw new Error("Calendar links are unavailable until the lesson is confirmed.");
    }

    return status.confirmation.calendar_links;
  }
}

export class FetchClientInviteApi implements ClientInviteApi {
  private readonly baseUrl: string;

  constructor(baseUrl: string) {
    this.baseUrl = baseUrl.replace(/\/+$/, "");
  }

  getInvite(inviteToken: string): Promise<ClientInviteEnvelope> {
    return this.fetchInvite(`/client-invites/${encodeURIComponent(inviteToken)}`);
  }

  submitIntake(inviteToken: string, intake: ClientIntake): Promise<ClientInviteEnvelope> {
    return this.fetchInvite(`/client-invites/${encodeURIComponent(inviteToken)}/intake`, {
      method: "POST",
      // The draft is readable by both API versions during a rollout.
      body: JSON.stringify({ ...intake, guardian_phone: intake.phone, guardian_email: intake.email }),
    });
  }

  completeIntake(inviteToken: string, request: ClientIntakeCompletionRequest): Promise<ClientInviteEnvelope> {
    return this.fetchInvite(`/client-invites/${encodeURIComponent(inviteToken)}/intake/complete`, {
      method: "POST",
      body: JSON.stringify(request),
    });
  }

  findAvailableSlots(
    inviteToken: string,
    request: ClientAvailabilitySearchRequest,
  ): Promise<AvailabilitySearchResponse> {
    return this.fetchJson(`/client-invites/${encodeURIComponent(inviteToken)}/availability/search`, {
      method: "POST",
      body: JSON.stringify(request),
    });
  }

  requestLessonSlot(inviteToken: string, slotId: string, idempotencyKey?: string): Promise<LessonRequest> {
    return this.fetchLessonRequest(`/client-invites/${encodeURIComponent(inviteToken)}/lesson-requests`, {
      method: "POST",
      body: JSON.stringify({
        slot_id: slotId,
        ...(idempotencyKey ? { idempotency_key: idempotencyKey } : {}),
      }),
    });
  }

  getLessonRequestStatus(requestToken: string): Promise<LessonRequest> {
    return this.fetchLessonRequest(`/lesson-requests/${encodeURIComponent(requestToken)}`);
  }

  selectAlternativeSlot(requestToken: string, slotId: string, idempotencyKey?: string): Promise<LessonRequest> {
    return this.fetchLessonRequest(`/lesson-requests/${encodeURIComponent(requestToken)}/select-alternative`, {
      method: "POST",
      body: JSON.stringify({
        slot_id: slotId,
        ...(idempotencyKey ? { idempotency_key: idempotencyKey } : {}),
      }),
    });
  }

  getCalendarLinks(requestToken: string): Promise<LessonConfirmation["calendar_links"]> {
    return this.fetchJson(`/lesson-requests/${encodeURIComponent(requestToken)}/calendar-links`);
  }

  private async fetchLessonRequest(path: string, init?: RequestInit): Promise<LessonRequest> {
    const startedAt = performance.now();
    const { refresh_in_ms: delay, slot, ...payload } = await this.fetchJson<Omit<LessonRequest, "slot"> & {
      refresh_in_ms?: number | null;
      slot: AvailabilitySlot | { display: string } | null;
    }>(path, init);
    const request = {
      ...payload,
      slot: payload.status !== "expired" && slot && "id" in slot ? slot : null,
    };
    // Count response time against the server budget so a delayed response cannot restore an expired choice.
    return typeof delay === "number" && Number.isFinite(delay)
      ? { ...request, refreshAt: startedAt + Math.max(1, delay) }
      : request;
  }

  private async fetchInvite(path: string, init?: RequestInit): Promise<ClientInviteEnvelope> {
    const startedAt = performance.now();
    const response = await this.fetchResponse(path, init);
    const envelope: InviteEnvelopeResponse = await response.json();
    const delay = parseUtcTimestamp(envelope.expires_at_iso) - Date.parse(response.headers.get("Date") ?? "");
    const { guardian_phone, guardian_email, ...intake } = envelope.intake;
    return {
      ...envelope,
      ...(Number.isFinite(delay) ? { expiresAt: startedAt + Math.max(1, delay) } : {}),
      completed_preferences: envelope.completed_preferences ?? null,
      intake: {
        ...intake,
        phone: intake.phone ?? guardian_phone ?? "",
        email: intake.email ?? guardian_email ?? "",
      },
    };
  }

  private async fetchJson<T>(path: string, init?: RequestInit): Promise<T> {
    return (await this.fetchResponse(path, init)).json() as Promise<T>;
  }

  private async fetchResponse(path: string, init: RequestInit = {}): Promise<Response> {
    const response = await fetch(`${this.baseUrl}${path}`, {
      ...init,
      credentials: "omit",
      cache: "no-store",
      redirect: "error",
      referrerPolicy: "no-referrer",
      headers: {
        "content-type": "application/json",
        ...init.headers,
      },
    });

    if (!response.ok) {
      throw await toApiError(response);
    }

    return response;
  }
}

export const createClientInviteApi = (
  environment: ClientInviteDataModeEnvironment = import.meta.env ?? {},
  command: ClientInviteDataModeCommand = "serve",
): ClientInviteApi => {
  const dataMode = resolveClientInviteDataMode(environment, command);
  return dataMode.mode === "mock"
    ? new MockClientInviteApi()
    : new FetchClientInviteApi(dataMode.apiBaseUrl);
};

async function toApiError(response: Response): Promise<ClientInviteApiError> {
  let payload: ApiErrorResponse | null = null;
  try {
    payload = (await response.json()) as ApiErrorResponse;
  } catch {
    payload = null;
  }

  const code = payload?.error?.code ?? "REQUEST_FAILED";
  const message = payload?.error?.message ?? `Invite API request failed with ${response.status}.`;
  return new ClientInviteApiError(response.status, code, message, payload?.error?.details);
}
