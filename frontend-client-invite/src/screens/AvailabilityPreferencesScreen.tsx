import { ArrowLeftIcon, HomeIcon } from "@radix-ui/react-icons";
import type { AvailabilityWindow, ClientIntake, DayKey } from "../api/types";
import { SectionCard } from "../components/SectionCard";
import { ToggleButton } from "../components/ToggleButton";
import {
  availabilityGroups,
  dayLabel,
  formatTimeRange,
  summarizeAvailability,
  timeWindowPresets,
  upsertWindowDays,
  upsertWindowTime,
} from "../features/inviteFlow/flowModel";

type AvailabilityPreferencesScreenProps = {
  durationMins: number;
  allowedDurationsMins: number[];
  windows: AvailabilityWindow[];
  onDurationChange: (duration: number) => void;
  onWindowsChange: (windows: AvailabilityWindow[]) => void;
  onFindSlots: () => void;
  onBackToDetails?: () => void;
  savedDetails?: Pick<ClientIntake, "client_name" | "location">;
  errorMessage: string | null;
  searching: boolean;
};

const allDays = availabilityGroups.flatMap((group) => group.days);

export function AvailabilityPreferencesScreen({
  durationMins,
  allowedDurationsMins,
  windows,
  onDurationChange,
  onWindowsChange,
  onFindSlots,
  onBackToDetails,
  savedDetails,
  errorMessage,
  searching,
}: AvailabilityPreferencesScreenProps) {
  const toggleDay = (window: AvailabilityWindow, day: DayKey) => {
    const days = window.days.includes(day) ? window.days.filter((item) => item !== day) : [...window.days, day];
    onWindowsChange(upsertWindowDays(windows, window.id, days));
  };

  const standardGroups = availabilityGroups.flatMap(({ title, days, initialWindow }) => {
    const window = windows.find((item) => item.id === initialWindow.id);
    return window ? [{ title, days, window }] : [];
  });
  const savedGroups = windows
    .filter((window) => !standardGroups.some((group) => group.window === window))
    .map((window) => ({ title: "Saved window", days: allDays, window }));

  return (
    <div className="screen-stack preference-screen">
      <SectionCard eyebrow="Availability" title="Your open windows" meta={`${durationMins} min`}>
        <div className="session-grid" aria-label="Session length">
          {allowedDurationsMins.map((duration) => (
            <ToggleButton
              selected={durationMins === duration}
              key={duration}
              disabled={searching}
              onClick={() => onDurationChange(duration)}
            >
              {duration} min
            </ToggleButton>
          ))}
        </div>
      </SectionCard>

      {[...standardGroups, ...savedGroups].map(({ title, days, window }) => (
        <AvailabilityGroup
          key={window.id}
          title={title}
          days={days}
          window={window}
          disabled={searching}
          onToggleDay={(day) => toggleDay(window, day)}
          onTimeChange={(start, end) => onWindowsChange(upsertWindowTime(windows, window.id, start, end))}
        />
      ))}

      <div className="summary-strip icon-strip">
        <HomeIcon />
        <span>{summarizeAvailability(windows)}</span>
      </div>

      {errorMessage ? <div className="error-strip" role="alert">{errorMessage}</div> : null}
      {savedDetails ? (
        <section className="confirmation-strip saved-intake" aria-labelledby="saved-intake-title">
          <h2 id="saved-intake-title">Saved details</h2>
          <strong>{savedDetails.client_name}</strong>
          <span>{savedDetails.location.address}</span>
        </section>
      ) : null}
      <button className="primary-button" type="button" onClick={onFindSlots} disabled={searching}>
        {searching ? "Finding available times" : "Show available times"}
      </button>
      {onBackToDetails ? (
        <button className="back-link" type="button" onClick={onBackToDetails} disabled={searching}>
          <ArrowLeftIcon aria-hidden="true" />
          Back to details
        </button>
      ) : null}
    </div>
  );
}

type AvailabilityGroupProps = {
  title: string;
  days: DayKey[];
  window: AvailabilityWindow;
  disabled: boolean;
  onToggleDay: (day: DayKey) => void;
  onTimeChange: (startTime: string, endTime: string) => void;
};

function AvailabilityGroup({ title, days, window, disabled, onToggleDay, onTimeChange }: AvailabilityGroupProps) {
  return (
    <SectionCard title={title} meta={formatTimeRange(window.start_time, window.end_time)}>
      <div className={days.length === 2 ? "day-grid weekend" : "day-grid"} aria-label={`${title} days`}>
        {days.map((day) => (
          <ToggleButton
            selected={window.days.includes(day)}
            key={day}
            disabled={disabled}
            onClick={() => onToggleDay(day)}
          >
            {dayLabel(day)}
          </ToggleButton>
        ))}
      </div>
      <div className="window-grid" aria-label={`${title} time availability`}>
        {timeWindowPresets.map((preset) => (
          <ToggleButton
            selected={window.start_time === preset.start_time && window.end_time === preset.end_time}
            key={preset.id}
            disabled={disabled}
            onClick={() => onTimeChange(preset.start_time, preset.end_time)}
          >
            {preset.label}
          </ToggleButton>
        ))}
      </div>
    </SectionCard>
  );
}

