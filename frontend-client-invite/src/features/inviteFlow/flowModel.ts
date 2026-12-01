import type {
  AvailabilityWindow,
  AvailabilityWindowInput,
  ClientAvailabilitySearchRequest,
  ClientIntake,
  ClientIntakeCompletionRequest,
  DayKey,
} from "../../api/types.js";

export type InviteStep = "intake" | "preferences" | "results" | "request" | "calendar";

export type InviteFlowState = {
  step: InviteStep;
  selectedSlotId: string | null;
  duration_mins: number;
  windows: AvailabilityWindow[];
};

export const dayLabel = (day: DayKey): string => day[0].toUpperCase() + day.slice(1, 3);

export const availabilityGroups: { title: string; days: DayKey[]; initialWindow: AvailabilityWindow }[] = [
  {
    title: "Weekdays",
    days: ["monday", "tuesday", "wednesday", "thursday", "friday"],
    initialWindow: {
      id: "weekday_after_school",
      days: ["tuesday", "thursday"],
      start_time: "16:00",
      end_time: "18:00",
    },
  },
  {
    title: "Weekend",
    days: ["saturday", "sunday"],
    initialWindow: {
      id: "weekend_late_morning",
      days: ["saturday"],
      start_time: "10:00",
      end_time: "12:00",
    },
  },
];

export function restoreAvailabilityWindows(saved?: AvailabilityWindowInput[]): AvailabilityWindow[] {
  if (!saved) {
    return availabilityGroups.map(({ initialWindow }) => ({ ...initialWindow, days: [...initialWindow.days] }));
  }

  const windows = saved.map((window, index) => ({ ...window, id: `saved-${index}`, days: [...window.days] }));
  for (const { days, initialWindow } of availabilityGroups) {
    const match = windows.find((window) => window.days.length > 0 && window.days.every((day) => days.includes(day)));
    if (match) {
      match.id = initialWindow.id;
    } else {
      windows.push({ ...initialWindow, days: [] });
    }
  }
  return windows;
}

export const timeWindowPresets = [
  { id: "early", label: "6 AM-8 AM", start_time: "06:00", end_time: "08:00" },
  { id: "morning", label: "8 AM-10 AM", start_time: "08:00", end_time: "10:00" },
  { id: "late_morning", label: "10 AM-12 PM", start_time: "10:00", end_time: "12:00" },
  { id: "midday", label: "12 PM-2 PM", start_time: "12:00", end_time: "14:00" },
  { id: "afternoon", label: "2 PM-4 PM", start_time: "14:00", end_time: "16:00" },
  { id: "after_school", label: "4 PM-6 PM", start_time: "16:00", end_time: "18:00" },
  { id: "evening", label: "6 PM-8 PM", start_time: "18:00", end_time: "20:00" },
  { id: "late", label: "8 PM-10 PM", start_time: "20:00", end_time: "22:00" },
];

export const summarizeAvailability = (windows: AvailabilityWindow[]): string => {
  return windows
    .filter((window) => window.days.length > 0)
    .map((window) => `${window.days.map(dayLabel).join(", ")} ${formatTimeRange(window.start_time, window.end_time)}`)
    .join(" / ") || "Any available time";
};

export const formatTimeRange = (startTime: string, endTime: string): string => {
  const format = (value: string) => {
    const [hoursText, minutes] = value.split(":");
    const hours = Number(hoursText);
    const suffix = hours >= 12 ? "PM" : "AM";
    const displayHour = hours % 12 || 12;
    return minutes === "00" ? `${displayHour} ${suffix}` : `${displayHour}:${minutes} ${suffix}`;
  };

  return `${format(startTime)}-${format(endTime)}`;
};

export const buildSearchRequest = (
  intake: ClientIntake,
  durationMins: number,
  windows: AvailabilityWindow[],
): ClientAvailabilitySearchRequest => {
  const { address, is_instructor_facility } = intake.location;
  return {
    client_name: intake.client_name,
    ...(is_instructor_facility ? {} : { client_address: address }),
    is_instructor_facility,
    duration_mins: durationMins,
    windows: serializeWindows(windows),
  };
};

export function buildIntakeCompletionRequest(
  intake: ClientIntake,
  durationMins: number,
  windows: AvailabilityWindow[],
): ClientIntakeCompletionRequest {
  const details = {
    name: intake.client_name.trim(),
    phone: intake.phone.trim() || null,
    email: intake.email.trim() || null,
    notes: intake.notes.trim(),
    default_duration_mins: durationMins,
    availability: serializeWindows(windows),
  };
  return intake.location_type === "facility"
    ? { ...details, location_mode: "service_location", client_location: null }
    : { ...details, location_mode: "client_location", client_location: { address: intake.location.address.trim() } };
}

function serializeWindows(windows: AvailabilityWindow[]): AvailabilityWindowInput[] {
  return windows
    .filter((window) => window.days.length > 0)
    .map(({ days, start_time, end_time }) => ({ days, start_time, end_time }));
}

export const upsertWindowDays = (
  windows: AvailabilityWindow[],
  windowId: string,
  days: DayKey[],
): AvailabilityWindow[] =>
  windows.map((window) => (window.id === windowId ? { ...window, days } : window));

export const upsertWindowTime = (
  windows: AvailabilityWindow[],
  windowId: string,
  startTime: string,
  endTime: string,
): AvailabilityWindow[] =>
  windows.map((window) =>
    window.id === windowId
      ? {
          ...window,
          start_time: startTime,
          end_time: endTime,
        }
      : window,
  );
