import { DrawingPinIcon, EnvelopeClosedIcon, HomeIcon } from "@radix-ui/react-icons";
import { useRef } from "react";
import type { ClientIntake, ClientInviteEnvelope, LessonLocationType } from "../api/types";
import { SectionCard } from "../components/SectionCard";
import { ToggleButton } from "../components/ToggleButton";

const EMPTY_HOME_LOCATION_SENTINEL = "Enter home pool address";
const CLIENT_LOCATION_ADDRESS_PROMPT = "Enter appointment address";
const nonBlankPattern = ".*\\S.*";

type InviteLandingScreenProps = {
  intake: ClientIntake;
  instructorName: string;
  serviceName: string | null;
  serviceLocation: ClientInviteEnvelope["service_location"];
  onChange: (intake: ClientIntake) => void;
  onContinue: () => void;
  errorMessage: string | null;
  saving: boolean;
};

export function InviteLandingScreen({
  intake,
  instructorName,
  serviceName,
  serviceLocation,
  onChange,
  onContinue,
  errorMessage,
  saving,
}: InviteLandingScreenProps) {
  const homeLocationDraft = useRef({
    ...(intake.location_type === "home"
      ? intake.location
      : { address: "", is_instructor_facility: false }),
    is_instructor_facility: false,
  });
  const needsHomePoolAddress =
    intake.location_type === "home" && intake.location.address === EMPTY_HOME_LOCATION_SENTINEL;

  const updateField = (field: "client_name" | "phone" | "email" | "notes", value: string) => {
    onChange({ ...intake, [field]: value });
  };

  const updateLocationType = (type: LessonLocationType) => {
    if (type === intake.location_type) return;

    if (intake.location_type === "home") {
      homeLocationDraft.current = { ...intake.location, is_instructor_facility: false };
    }

    onChange({
      ...intake,
      location_type: type,
      location:
        type === "facility"
          ? {
              address: serviceLocation?.address ?? "Provider location unavailable",
              is_instructor_facility: true,
            }
          : { ...homeLocationDraft.current, is_instructor_facility: false },
    });
  };

  return (
    <form
      className="screen-stack intake-screen"
      onSubmit={(event) => {
        event.preventDefault();
        onContinue();
      }}
    >
      <SectionCard eyebrow="Your details" title="A few basics">
        <label>
          <span>Client name</span>
          <input
            autoComplete="name"
            required
            pattern={nonBlankPattern}
            disabled={saving}
            value={intake.client_name}
            onChange={(event) => updateField("client_name", event.target.value)}
          />
        </label>
        <label>
          <span>Phone number</span>
          <input
            type="tel"
            autoComplete="tel"
            required={!intake.email.trim()}
            pattern={intake.email.trim() ? undefined : nonBlankPattern}
            aria-describedby="contact-hint"
            disabled={saving}
            value={intake.phone}
            onChange={(event) => updateField("phone", event.target.value)}
          />
        </label>
        <label>
          <span>Email</span>
          <input
            type="email"
            autoComplete="email"
            aria-describedby="contact-hint"
            disabled={saving}
            value={intake.email}
            onChange={(event) => updateField("email", event.target.value)}
          />
        </label>
        <small className="contact-hint" id="contact-hint">Enter a phone number or email.</small>
        <div className="segmented-control" aria-label="Appointment location">
          <ToggleButton selected={intake.location_type === "home"} disabled={saving} onClick={() => updateLocationType("home")}>
            <HomeIcon />
            My location
          </ToggleButton>
          <ToggleButton selected={intake.location_type === "facility"} disabled={saving} onClick={() => updateLocationType("facility")}>
            <DrawingPinIcon />
            Provider location
          </ToggleButton>
        </div>
        <label>
          <span>{intake.location_type === "home" ? "Appointment address" : "Service location"}</span>
          <input
            value={needsHomePoolAddress ? "" : intake.location.address}
            placeholder={intake.location_type === "home" ? CLIENT_LOCATION_ADDRESS_PROMPT : undefined}
            required={intake.location_type === "home"}
            pattern={nonBlankPattern}
            autoComplete={intake.location_type === "home" ? "street-address" : undefined}
            readOnly={intake.location_type === "facility"}
            disabled={saving}
            onChange={(event) => {
              const location = {
                ...intake.location,
                address: event.target.value,
                is_instructor_facility: false,
              };
              homeLocationDraft.current = location;
              onChange({
                ...intake,
                location,
              });
            }}
          />
          {intake.location_type === "facility" && serviceName ? <small>{serviceName}</small> : null}
        </label>
      </SectionCard>

      <SectionCard eyebrow="Invite" title={`From ${instructorName}`}>
        <div className="summary-strip icon-strip">
          <EnvelopeClosedIcon />
          <span>
            Confirm your details once, then choose from appointment times that fit both your preferences and {instructorName}'s schedule.
          </span>
        </div>
        <label>
          <span>Anything {instructorName} should know?</span>
          <input disabled={saving} value={intake.notes} onChange={(event) => updateField("notes", event.target.value)} />
        </label>
      </SectionCard>

      {errorMessage ? <div className="error-strip" role="alert">{errorMessage}</div> : null}
      <button className="primary-button" type="submit" disabled={saving}>
        {saving ? "Saving details" : "Continue to availability"}
      </button>
    </form>
  );
}
