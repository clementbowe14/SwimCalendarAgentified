export type LessonLocationType = "home" | "facility";
export type RequestStatus =
  | "requested"
  | "confirmed"
  | "needs_new_times"
  | "awaiting_alternatives"
  | "declined"
  | "cancelled"
  | "expired";
export type CalendarProvider = "google" | "apple" | "ics";

export type DayKey = "monday" | "tuesday" | "wednesday" | "thursday" | "friday" | "saturday" | "sunday";

export type LocationInfo = {
  address: string;
  is_instructor_facility: boolean;
};

export type AvailabilityWindowInput = {
  days: DayKey[];
  start_time: string;
  end_time: string;
};

export type AvailabilityWindow = AvailabilityWindowInput & { id: string };

export type ClientIntake = {
  client_name: string;
  phone: string;
  email: string;
  notes: string;
  location_type: LessonLocationType;
  location: LocationInfo;
};

export type ClientIntakeCompletionRequest = {
  name: string;
  phone: string | null;
  email: string | null;
  notes: string;
  default_duration_mins: number;
  availability: AvailabilityWindowInput[];
} & (
  | { location_mode: "client_location"; client_location: { address: string } }
  | { location_mode: "service_location"; client_location: null }
);

export type ClientAvailabilitySearchRequest = {
  client_name: string;
  client_address?: string;
  is_instructor_facility: boolean;
  duration_mins: number;
  limit?: number;
  windows?: AvailabilityWindowInput[];
};

export type AvailabilitySlot = {
  id: string;
  start_iso: string;
  end_iso: string;
  display: string;
  duration_mins: number;
  location_address: string;
};

export type AvailabilitySearchResponse = {
  start_date: string;
  end_date: string;
  duration_mins: number;
  slots: AvailabilitySlot[];
};

export type LessonRequest = {
  notifications: NotificationStatus[];
  id: string;
  invite_token: string;
  slot: AvailabilitySlot;
  status: RequestStatus;
  requested_at_iso: string;
  refreshAt?: number;
  alternative_slots: AvailabilitySlot[];
  confirmation: LessonConfirmation | null;
};

export type LessonConfirmation = {
  appointment_id: string;
  appointment_ids: string[];
  message: string;
  confirmed_at_iso: string;
  calendar_links: Record<CalendarProvider, string> & { google_events: Array<{ start_iso: string; end_iso: string; url: string }> };
};

export type NotificationStatus = {
  kind: "invite" | "confirmation";
  channel: "sms" | "email";
  status: "queued" | "processing" | "accepted" | "delivered" | "failed" | "skipped";
  updated_at: string;
};

export type ClientInviteEnvelope = {
  invite_token: string;
  instructor_name: string;
  business_name: string;
  service_name: string | null;
  service_location: { address: string } | null;
  expires_at_iso: string;
  expiresAt?: number;
  intake: ClientIntake;
  completed_preferences: { duration_mins: number; windows: AvailabilityWindowInput[] } | null;
  preferred_duration_mins: number;
  allowed_durations_mins: number[];
};

export interface ClientInviteApi {
  getInvite(inviteToken: string): Promise<ClientInviteEnvelope>;
  submitIntake(inviteToken: string, intake: ClientIntake): Promise<ClientInviteEnvelope>;
  completeIntake(inviteToken: string, request: ClientIntakeCompletionRequest): Promise<ClientInviteEnvelope>;
  findAvailableSlots(inviteToken: string, request: ClientAvailabilitySearchRequest): Promise<AvailabilitySearchResponse>;
  requestLessonSlot(inviteToken: string, slotId: string, idempotencyKey?: string): Promise<LessonRequest>;
  getLessonRequestStatus(requestId: string): Promise<LessonRequest>;
  selectAlternativeSlot(requestId: string, slotId: string, idempotencyKey?: string): Promise<LessonRequest>;
  getCalendarLinks(requestId: string): Promise<LessonConfirmation["calendar_links"]>;
}
