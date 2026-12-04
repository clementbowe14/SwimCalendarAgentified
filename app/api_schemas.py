from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import math
import re
import unicodedata
from typing import Annotated, Literal, Optional

from pydantic import (
    AliasChoices, AwareDatetime, BaseModel, ConfigDict, EmailStr, Field,
    computed_field, field_validator, model_validator,
)

from app import timezones
from app.api_errors import UnsupportedRecurrence
from app.models import SlotFeasibilityEvidence


class HealthResponse(BaseModel):
    status: Literal["ok"]


class RoutingReadinessResponse(BaseModel):
    provider: Literal["haversine", "mapbox"]
    mode: Literal["synthetic", "external"]
    configured: Literal[True]


class ReadinessResponse(BaseModel):
    status: Literal["ready"]
    routing: RoutingReadinessResponse


class CoachContext(BaseModel):
    instructor_id: str
    display_name: str


class CoachLoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=256)


class CoachAuthResponse(BaseModel):
    authenticated: Literal[True] = True
    expires_at: datetime
    coach: CoachContext


class CoachSessionResponse(BaseModel):
    authenticated: Literal[True] = True
    expires_at: datetime
    coach: CoachContext


class CoachLogoutResponse(BaseModel):
    success: bool
    message: str


class LocationResponse(BaseModel):
    address: str
    lat: float
    lng: float
    is_instructor_facility: bool = False


ProviderWeekday = Literal[
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
]
PROVIDER_WEEKDAYS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)
_UNSAFE_PLAIN_TEXT_CHARACTERS = frozenset(
    {
        "\u061c",
        "\u200e",
        "\u200f",
        "\u2028",
        "\u2029",
        "\u202a",
        "\u202b",
        "\u202c",
        "\u202d",
        "\u202e",
        "\u2066",
        "\u2067",
        "\u2068",
        "\u2069",
        "\ufeff",
    }
)


def _contains_unsafe_plain_text_character(value: str) -> bool:
    return any(
        unicodedata.category(character) in {"Cc", "Cf", "Cs"}
        or character in _UNSAFE_PLAIN_TEXT_CHARACTERS
        for character in value
    )


class CoachProviderLocationResponse(BaseModel):
    address: str
    lat: float
    lng: float


class CoachProviderWorkingHours(BaseModel):
    model_config = ConfigDict(extra="forbid")

    weekday: ProviderWeekday
    enabled: bool
    start_time: Optional[str] = None
    end_time: Optional[str] = None

    @field_validator("start_time", "end_time", mode="before")
    @classmethod
    def normalize_time(cls, value: object) -> object:
        if value is None:
            return None
        if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value.strip()):
            raise ValueError("Time must use 24-hour HH:MM format.")
        return value.strip()

    @model_validator(mode="after")
    def validate_interval(self) -> "CoachProviderWorkingHours":
        if not self.enabled:
            if self.start_time is not None or self.end_time is not None:
                raise ValueError("Disabled weekdays cannot include opening or closing times.")
            return self
        if self.start_time is None or self.end_time is None:
            raise ValueError("Enabled weekdays require opening and closing times.")
        if self.end_time <= self.start_time:
            raise ValueError("Closing time must be later than opening time.")
        return self


class CoachProviderServiceResponse(BaseModel):
    name: Optional[str] = None
    default_duration_mins: Optional[int] = None
    location: Optional[CoachProviderLocationResponse] = None


class CoachProviderSettingsResponse(BaseModel):
    id: str
    display_name: str
    business_name: Optional[str] = None
    timezone: str
    base_location: Optional[CoachProviderLocationResponse] = None
    service: CoachProviderServiceResponse
    working_hours: list[CoachProviderWorkingHours]
    setup_complete: bool
    setup_missing_fields: list[str]


class CoachCalendarConnectionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Literal["google"]
    state: Literal["disconnected", "connected", "authorization_required"]
    connected_at: Optional[AwareDatetime]
    updated_at: Optional[AwareDatetime]
    authorization_required_at: Optional[AwareDatetime]


class CoachGoogleCalendarAuthorizationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    authorization_url: str = Field(repr=False)


class CoachProviderSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(min_length=1, max_length=160)
    business_name: Optional[str] = Field(default=None, max_length=160)
    timezone: str = Field(min_length=1, max_length=120)
    base_address: str = Field(min_length=1, max_length=300)
    service_address: str = Field(min_length=1, max_length=300)
    service_name: str = Field(min_length=1, max_length=160)
    default_duration_mins: int = Field(ge=15, le=240, multiple_of=15)
    working_hours: list[CoachProviderWorkingHours] = Field(min_length=7, max_length=7)

    @field_validator(
        "display_name",
        "timezone",
        "base_address",
        "service_address",
        "service_name",
        mode="before",
    )
    @classmethod
    def trim_required_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("business_name", mode="before")
    @classmethod
    def normalize_optional_business_name(cls, value: object) -> object:
        if value is None:
            return None
        if not isinstance(value, str):
            return value
        normalized = value.strip()
        return normalized or None

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            timezones.get_zone(value)
        except timezones.InvalidTimezoneError as exc:
            raise ValueError("Timezone must be a valid IANA identifier.") from exc
        return value

    @field_validator("working_hours")
    @classmethod
    def validate_complete_week(
        cls,
        value: list[CoachProviderWorkingHours],
    ) -> list[CoachProviderWorkingHours]:
        weekdays = [row.weekday for row in value]
        if len(set(weekdays)) != len(weekdays):
            raise ValueError("Each weekday may appear only once.")
        if set(weekdays) != set(PROVIDER_WEEKDAYS):
            raise ValueError("Working hours must include Monday through Sunday.")
        return sorted(value, key=lambda row: PROVIDER_WEEKDAYS.index(row.weekday))


class InstructorProfileResponse(BaseModel):
    id: str
    name: str
    main_address: str
    lat: float
    lng: float
    work_start_time: str
    work_end_time: str
    timezone: str


class CoachInstructorProfileResponse(InstructorProfileResponse):
    business_name: str
    base_location: Optional[CoachProviderLocationResponse] = None
    service: CoachProviderServiceResponse
    working_hours: list[CoachProviderWorkingHours]
    setup_complete: bool
    setup_missing_fields: list[str]


class AppointmentResponse(BaseModel):
    id: str
    title: str
    start_time: datetime
    end_time: datetime
    location_address: Optional[str] = None
    lat: Optional[float] = None
    lng: Optional[float] = None
    is_break: bool
    blocker_kind: Optional[Literal["break", "personal", "unavailable"]] = None
    revision: int = Field(default=1, ge=1)


class CoachAppointmentCancellation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1, strict=True)


class CoachAppointmentRescheduleSearch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1, strict=True)
    requested_date: date | None = None


class CoachAppointmentReschedule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1, strict=True)
    slot_id: str = Field(min_length=1, max_length=80)


class CoachAppointmentRescheduleResponse(BaseModel):
    appointment_id: str
    start_iso: AwareDatetime
    end_iso: AwareDatetime


CoachBlockerKind = Literal["break", "personal", "unavailable"]


class CoachBlockerMutation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: CoachBlockerKind
    title: str = Field(min_length=1, max_length=160)
    date: date
    start_time: str
    end_time: str
    location_address: Optional[str] = Field(default=None, max_length=300)
    expected_timezone: str | None = Field(default=None, min_length=1, max_length=100)

    @field_validator("title", mode="before")
    @classmethod
    def trim_title(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("start_time", "end_time", mode="before")
    @classmethod
    def normalize_time(cls, value: object) -> object:
        if not isinstance(value, str) or not re.fullmatch(
            r"(?:[01]\d|2[0-3]):[0-5]\d",
            value.strip(),
        ):
            raise ValueError("Time must use 24-hour HH:MM format.")
        return value.strip()

    @field_validator("location_address", mode="before")
    @classmethod
    def normalize_location(cls, value: object) -> object:
        if value is None:
            return None
        if not isinstance(value, str):
            return value
        normalized = value.strip()
        return normalized or None

    @model_validator(mode="after")
    def validate_blocker(self) -> "CoachBlockerMutation":
        if self.end_time <= self.start_time:
            raise ValueError("End time must be later than start time on the same date.")
        if self.kind != "personal" and self.location_address is not None:
            raise ValueError("Only personal events may include a location.")
        return self


class CoachBlockerUpdate(CoachBlockerMutation):
    expected_revision: int = Field(ge=1, strict=True)


class CoachBlockerResponse(BaseModel):
    id: str
    kind: CoachBlockerKind
    title: str
    start_time: datetime
    end_time: datetime
    local_date: date
    local_start_time: str
    local_end_time: str
    timezone: str
    revision: int = Field(ge=1)
    location: Optional[LocationResponse]


class CoachScheduleResponse(BaseModel):
    instructor: InstructorProfileResponse
    date: date
    appointments: list[AppointmentResponse]


class CoachClientLocationResponse(BaseModel):
    address: str
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class CoachClientLocationMutation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    address: str = Field(min_length=1, max_length=300, strict=True)

    @field_validator("address", mode="before")
    @classmethod
    def trim_address(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        if _contains_unsafe_plain_text_character(value):
            raise ValueError("Address cannot contain control characters.")
        return value.strip()


class CoachClientAvailabilityWindowMutation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    days: list[ProviderWeekday] = Field(min_length=1, max_length=7)
    start_time: str = Field(strict=True, pattern=r"^ *(?:[01]\d|2[0-3]):[0-5]\d *$")
    end_time: str = Field(strict=True, pattern=r"^ *(?:[01]\d|2[0-3]):[0-5]\d *$")

    @field_validator("days")
    @classmethod
    def normalize_days(
        cls,
        value: list[ProviderWeekday],
    ) -> list[ProviderWeekday]:
        if len(set(value)) != len(value):
            raise ValueError("Each weekday may appear only once per availability window.")
        return sorted(value, key=PROVIDER_WEEKDAYS.index)

    @field_validator("start_time", "end_time", mode="before")
    @classmethod
    def normalize_time(cls, value: object) -> object:
        if not isinstance(value, str) or not re.fullmatch(
            r" *(?:[01]\d|2[0-3]):[0-5]\d *",
            value,
            flags=re.ASCII,
        ):
            raise ValueError("Time must use 24-hour HH:MM format.")
        return value.strip(" ")

    @model_validator(mode="after")
    def validate_interval(self) -> "CoachClientAvailabilityWindowMutation":
        if self.end_time <= self.start_time:
            raise ValueError("End time must be later than start time on the same day.")
        return self


CLIENT_PHONE_MAX_LENGTH = 64


class CoachClientMutation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120, strict=True)
    phone: Optional[str] = Field(max_length=CLIENT_PHONE_MAX_LENGTH, strict=True)
    email: Optional[EmailStr] = Field(max_length=254)
    notes: str = Field(max_length=4000, strict=True)
    location_mode: Literal["client_location", "service_location"]
    client_location: Optional[CoachClientLocationMutation] = None
    default_duration_mins: int = Field(
        ge=15,
        le=240,
        multiple_of=15,
        strict=True,
    )
    availability: list[CoachClientAvailabilityWindowMutation] = Field(
        max_length=64,
    )

    @field_validator("name", "notes", mode="before")
    @classmethod
    def trim_text(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        if _contains_unsafe_plain_text_character(value):
            raise ValueError("Text cannot contain control characters.")
        return value.strip()

    @field_validator("phone", mode="before")
    @classmethod
    def normalize_phone(cls, value: object) -> object:
        if value is None or not isinstance(value, str):
            return value
        if len(value) > CLIENT_PHONE_MAX_LENGTH:
            raise ValueError("Phone number is too long.")
        if _contains_unsafe_plain_text_character(value):
            raise ValueError("Phone number cannot contain control characters.")
        normalized = value.strip(" ")
        if not normalized:
            return None
        extension = re.search(
            r" *(?:(?:x|ext\.?)|#) *([0-9]+)$",
            normalized,
            flags=re.IGNORECASE,
        )
        base_number = (
            normalized[: extension.start()].rstrip()
            if extension
            else normalized
        )
        if not re.fullmatch(r"\+?[0-9() .\-]+", base_number):
            raise ValueError("Phone number contains unsupported characters.")
        local_number = (
            base_number[1:].lstrip()
            if base_number.startswith("+")
            else base_number
        )
        if (
            not local_number
            or local_number[0] not in "(0123456789"
            or base_number[-1] not in ")0123456789"
            or re.search(r"[.\-]{2,}", base_number)
            or re.search(r"\([^0-9]*\)", base_number)
        ):
            raise ValueError("Phone number punctuation is invalid.")
        parenthesis_depth = 0
        for character in base_number:
            if character == "(":
                parenthesis_depth += 1
                if parenthesis_depth > 1:
                    raise ValueError("Phone number parentheses are invalid.")
            elif character == ")":
                parenthesis_depth -= 1
                if parenthesis_depth < 0:
                    raise ValueError("Phone number parentheses are invalid.")
        if parenthesis_depth:
            raise ValueError("Phone number parentheses are invalid.")
        base_digit_count = sum(character.isdigit() for character in base_number)
        total_digit_count = sum(character.isdigit() for character in normalized)
        if base_digit_count < 7 or total_digit_count > 20:
            raise ValueError("Phone number must contain between 7 and 20 digits.")
        return normalized

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value: object) -> object:
        if value is None or not isinstance(value, str):
            return value
        normalized = value.strip()
        return normalized or None

    @model_validator(mode="after")
    def validate_profile(self) -> "CoachClientMutation":
        if self.phone is None and self.email is None:
            raise ValueError("At least one phone number or email address is required.")
        if self.location_mode == "client_location" and self.client_location is None:
            raise ValueError("Client location mode requires a client address.")

        intervals_by_day: dict[str, list[tuple[str, str]]] = {
            weekday: [] for weekday in PROVIDER_WEEKDAYS
        }
        for window in self.availability:
            for weekday in window.days:
                intervals_by_day[weekday].append(
                    (window.start_time, window.end_time)
                )
        for intervals in intervals_by_day.values():
            intervals.sort()
            for previous, current in zip(intervals, intervals[1:]):
                if current[0] < previous[1]:
                    raise ValueError(
                        "Availability windows cannot overlap on the same weekday."
                    )
        return self


class CoachClientAvailabilityWindowResponse(BaseModel):
    id: str
    days: list[ProviderWeekday] = Field(min_length=1, max_length=7)
    start_time: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    end_time: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")


class CoachClientProfileResponse(BaseModel):
    id: str
    name: str
    phone: Optional[str]
    email: Optional[str]
    notes: str
    location_mode: Literal["client_location", "service_location"]
    client_location: Optional[CoachClientLocationResponse]
    effective_location: Optional[CoachClientLocationResponse]
    default_duration_mins: int = Field(ge=15, le=240, multiple_of=15)
    availability: list[CoachClientAvailabilityWindowResponse] = Field(
        default_factory=list
    )
    revision: int = Field(ge=1)


class CoachClientListResponse(BaseModel):
    clients: list[CoachClientProfileResponse]


class CoachInviteCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_id: str | None = Field(default=None, min_length=1, max_length=160)


class CoachInviteResponse(BaseModel):
    id: str
    client_id: str | None
    client_name: str | None
    share_url: str | None
    status: Literal["active", "expired", "revoked"]
    created_at: AwareDatetime
    expires_at: AwareDatetime
    revoked_at: AwareDatetime | None


class CoachInviteListResponse(BaseModel):
    invites: list[CoachInviteResponse]


class CoachAvailabilityWindow(BaseModel):
    id: str
    days: list[str]
    start_time: str
    end_time: str


class CoachClientResponse(BaseModel):
    id: str
    name: str
    phone: str = ""
    email: str = ""
    guardian_name: Optional[str] = None
    default_location: LocationResponse
    location_mode: Literal["client_home", "instructor_facility"]
    availability: list[CoachAvailabilityWindow] = Field(default_factory=list)
    lesson_duration_mins: int = Field(default=45, ge=15, le=240, multiple_of=15)
    notes: str = ""
    history_summary: str = ""
    progress_focus: str = ""


class CoachTimeSlotResponse(BaseModel):
    id: str
    start_time: datetime
    end_time: datetime
    travel_time_mins: int
    buffer_mins: int
    distance_miles: float
    target_location: LocationResponse
    previous_event_id: Optional[str] = None
    next_event_id: Optional[str] = None


class CoachLessonRequestAlternativeOption(CoachTimeSlotResponse):
    evidence: SlotFeasibilityEvidence | None


class CoachLessonRequestAlternativeOptionsResponse(BaseModel):
    id: str
    timezone: str
    client_availability_known: bool
    slots: list[CoachLessonRequestAlternativeOption]


class CoachScheduleItemBase(BaseModel):
    id: str
    title: str
    start_time: datetime
    end_time: datetime
    travel_time_mins: Optional[int] = None
    buffer_mins: Optional[int] = None
    note: Optional[str] = None
    revision: Optional[int] = Field(default=None, ge=1)


class CoachLessonScheduleItemResponse(CoachScheduleItemBase):
    kind: Literal["lesson"]
    client_id: str
    location: LocationResponse
    status: Literal["scheduled", "rescheduled", "canceled"]


class CoachBlockerScheduleItemResponse(CoachScheduleItemBase):
    kind: Literal["break", "personal", "unavailable"]
    revision: int = Field(ge=1)
    client_id: None = None
    location: Optional[LocationResponse]
    status: None = None


class CoachUtilityScheduleItemResponse(CoachScheduleItemBase):
    kind: Literal["travel", "buffer", "open_gap"]
    client_id: Optional[str] = None
    location: Optional[LocationResponse] = None
    status: Optional[Literal["scheduled", "rescheduled", "canceled"]] = None


CoachScheduleItemResponse = Annotated[
    CoachLessonScheduleItemResponse
    | CoachBlockerScheduleItemResponse
    | CoachUtilityScheduleItemResponse,
    Field(discriminator="kind"),
]


class CoachCalendarBusyScheduleItemResponse(CoachScheduleItemBase):
    kind: Literal["calendar_busy"] = "calendar_busy"
    title: Literal["Calendar busy"] = "Calendar busy"
    location: None = None
    client_id: None = None
    travel_time_mins: None = None
    buffer_mins: None = None
    note: None = None
    revision: None = None
    status: None = None


class CoachAgendaTransitionScheduleItemResponse(CoachUtilityScheduleItemResponse):
    kind: Literal["travel", "buffer"]


class CoachAgendaOpeningScheduleItemResponse(CoachUtilityScheduleItemResponse):
    kind: Literal["open_gap"] = "open_gap"
    start_times: list[AwareDatetime]


CoachAgendaItemResponse = Annotated[
    CoachLessonScheduleItemResponse
    | CoachBlockerScheduleItemResponse
    | CoachAgendaTransitionScheduleItemResponse
    | CoachAgendaOpeningScheduleItemResponse
    | CoachCalendarBusyScheduleItemResponse,
    Field(discriminator="kind"),
]


class CoachAgendaNextUp(BaseModel):
    appointment_id: str
    leave_by: AwareDatetime | None = None
    travel_time_mins: int | None = None
    buffer_mins: int | None = None


CoachAgendaStatus = Literal["ready", "setup_required", "calendar_unavailable", "routing_unavailable", "schedule_changed"]


class CoachDailyAgendaResponse(BaseModel):
    instructor_id: str
    date: date
    today: date
    timezone: str
    status: CoachAgendaStatus
    items: list[CoachAgendaItemResponse]
    next_up: CoachAgendaNextUp | None


class CoachLessonRequestResponse(BaseModel):
    id: str
    client_id: str
    client_name: str
    requested_slot: CoachTimeSlotResponse
    source: Literal["client_invite", "manual_intake", "reschedule"]
    status: Literal["pending", "approved", "needs_alternatives", "declined", "expired"]
    risk: Literal["clear", "at_risk"]
    submitted_at: datetime
    note: str
    alternative_slots: list[CoachTimeSlotResponse] = Field(default_factory=list)


class CoachEmailDeliveryResponse(BaseModel):
    id: str
    kind: Literal["invite", "confirmation", "rescheduled", "cancelled", "alternatives"]
    status: Literal["queued", "processing", "accepted", "delivered", "failed", "skipped"]
    updated_at: AwareDatetime
    client_id: Optional[str] = None
    client_name: str
    request_token: Optional[str] = None
    issue: Optional[
        Literal[
            "invalid_address",
            "missing_address",
            "address_changed",
            "temporary_failure",
            "permanent_failure",
            "delivery_uncertain",
            "retries_exhausted",
        ]
    ] = None
    source_state: Literal["active", "invite_inactive", "appointment_inactive", "alternatives_inactive"]
    can_resend: bool
    can_edit_contact: bool

    @field_validator("updated_at")
    @classmethod
    def normalize_utc(cls, value: datetime) -> datetime:
        return value.astimezone(timezone.utc)


class CoachEmailContactUpdateRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)


class CoachDistanceBufferTier(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=120)
    min_miles: float = Field(ge=0, le=10_000, allow_inf_nan=False, strict=True)
    max_miles: Optional[float] = Field(
        default=None,
        ge=0,
        le=10_000,
        allow_inf_nan=False,
        strict=True,
    )
    buffer_mins: int = Field(ge=0, le=240, strict=True)

    @field_validator("id", "label", mode="before")
    @classmethod
    def trim_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("id")
    @classmethod
    def validate_id(cls, value: str) -> str:
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", value):
            raise ValueError("Tier id must start with a lowercase letter and contain only lowercase letters, numbers, '_' or '-'.")
        return value

    @model_validator(mode="after")
    def validate_bounds(self) -> "CoachDistanceBufferTier":
        if not math.isfinite(self.min_miles) or (
            self.max_miles is not None and not math.isfinite(self.max_miles)
        ):
            raise ValueError("Tier bounds must be finite numbers.")
        if self.max_miles is not None and self.max_miles < self.min_miles:
            raise ValueError("Tier max_miles must be greater than or equal to min_miles.")
        return self


def _validate_complete_distance_coverage(
    tiers: list[CoachDistanceBufferTier],
) -> None:
    ids = [tier.id for tier in tiers]
    if len(ids) != len(set(ids)):
        raise ValueError("Distance buffer tier ids must be unique.")
    if Decimal(str(tiers[0].min_miles)) != Decimal("0"):
        raise ValueError("The first distance buffer tier must start at 0 miles.")

    for index, tier in enumerate(tiers):
        is_last = index == len(tiers) - 1
        if is_last and tier.max_miles is not None:
            raise ValueError("The last distance buffer tier must have max_miles set to null.")
        if not is_last and tier.max_miles is None:
            raise ValueError("Only the last distance buffer tier may have max_miles set to null.")
        if not is_last:
            current_max = Decimal(str(tier.max_miles))
            next_min = Decimal(str(tiers[index + 1].min_miles))
            if next_min <= current_max:
                raise ValueError("Distance buffer tiers must not overlap.")
            last_hundredth = int(
                (current_max * 100).to_integral_value(rounding=ROUND_FLOOR)
            )
            next_hundredth = int(
                (next_min * 100).to_integral_value(rounding=ROUND_CEILING)
            )
            if last_hundredth + 1 != next_hundredth:
                raise ValueError(
                    "Distance buffer tiers must cover every hundredth of a mile exactly once."
                )


class CoachSchedulerPayments(BaseModel):
    enabled_methods: list[Literal["card", "ach", "cash", "wallet"]] = Field(default_factory=list)
    cancellation_window_hours: int = Field(default=24, ge=0, le=168)
    require_payment_method_for_new_clients: bool = False


class CoachSchedulerRules(BaseModel):
    buffers_enabled: bool = True
    apply_distance_buffer_at_shift_start: bool = False
    rounding_increment_mins: Literal[5, 10, 15, 30] = 15
    post_break_buffer_mins: int = Field(default=15, ge=0, le=240)
    distance_buffer_tiers: list[CoachDistanceBufferTier] = Field(min_length=1, max_length=10)
    payments: CoachSchedulerPayments = Field(default_factory=CoachSchedulerPayments)

    @model_validator(mode="after")
    def validate_complete_distance_coverage(self) -> "CoachSchedulerRules":
        _validate_complete_distance_coverage(self.distance_buffer_tiers)
        return self


class CoachSchedulingPolicyTierUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=64)
    buffer_mins: int = Field(ge=0, le=240, strict=True)

    @field_validator("id", mode="before")
    @classmethod
    def trim_id(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("id")
    @classmethod
    def validate_id(cls, value: str) -> str:
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", value):
            raise ValueError(
                "Tier id must start with a lowercase letter and contain only lowercase letters, numbers, '_' or '-'."
            )
        return value


class CoachSchedulingPolicyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=0, strict=True)
    distance_buffers_enabled: bool = Field(strict=True)
    post_break_recovery_mins: int = Field(ge=0, le=240, strict=True)
    distance_buffer_tiers: list[CoachSchedulingPolicyTierUpdate] = Field(
        min_length=1,
        max_length=10,
    )

    @model_validator(mode="after")
    def validate_unique_tier_ids(self) -> "CoachSchedulingPolicyUpdate":
        ids = [tier.id for tier in self.distance_buffer_tiers]
        if len(ids) != len(set(ids)):
            raise ValueError("Distance buffer tier ids must be unique.")
        return self


class CoachSchedulingPolicyResponse(BaseModel):
    revision: int = Field(ge=0, strict=True)
    distance_buffers_enabled: bool = Field(strict=True)
    post_break_recovery_mins: int = Field(ge=0, le=240, strict=True)
    distance_buffer_tiers: list[CoachDistanceBufferTier] = Field(
        min_length=1,
        max_length=10,
    )

    @model_validator(mode="after")
    def validate_complete_distance_coverage(self) -> "CoachSchedulingPolicyResponse":
        _validate_complete_distance_coverage(self.distance_buffer_tiers)
        return self


class CoachCommandCenterSnapshot(BaseModel):
    instructor: CoachInstructorProfileResponse
    date: date
    clients: list[CoachClientResponse]
    schedule: list[CoachScheduleItemResponse]
    requests: list[CoachLessonRequestResponse]
    email_deliveries: list[CoachEmailDeliveryResponse] = Field(default_factory=list)
    rules: CoachSchedulerRules
    scheduling_policy: CoachSchedulingPolicyResponse


class OneTimeBookingRequest(BaseModel):
    @model_validator(mode="before")
    @classmethod
    def validate_legacy_recurrence(cls, values: object) -> object:
        legacy_fields = {"recurrence", "recurrence_count"}
        if not isinstance(values, dict) or legacy_fields.isdisjoint(values):
            return values
        if values.get("recurrence", "single") != "single" or values.get("recurrence_count", 1) not in (1, "1"):
            raise UnsupportedRecurrence()
        return {key: value for key, value in values.items() if key not in legacy_fields}


class AvailabilitySearchRequest(OneTimeBookingRequest):
    client_name: str = Field(min_length=1, max_length=120)
    client_address: str = Field(min_length=1, max_length=300)
    requested_date: date
    is_instructor_facility: bool = False
    duration_mins: int = Field(default=60, ge=15, le=240, multiple_of=15)


class TimeSlotResponse(BaseModel):
    start_iso: datetime
    end_iso: datetime
    display: str
    travel_time_mins: int
    buffer_mins: int
    distance_miles: float


class PublicTimeSlotResponse(BaseModel):
    start_iso: datetime
    end_iso: datetime
    display: str


class AvailabilitySearchResponse(BaseModel):
    status: Literal["PRESENTING"]
    client_name: str
    requested_date: date
    duration_mins: int
    location: LocationResponse
    available_slots: list[TimeSlotResponse]


PILOT_AVAILABILITY_DAYS = 14
AvailabilityEmptyReason = Literal["no_working_hours", "outside_client_windows", "no_safe_slots"]


class OneTimeAvailabilityCriteria(OneTimeBookingRequest):
    model_config = ConfigDict(extra="forbid")

    start_date: date | None = None
    end_date: date | None = None
    windows: list[CoachClientAvailabilityWindowMutation] = Field(default_factory=list, max_length=64)
    duration_mins: int = Field(default=60, ge=15, le=240, multiple_of=15)
    limit: int = Field(default=24, ge=1, le=48)

    @model_validator(mode="after")
    def validate_date_range(self) -> "OneTimeAvailabilityCriteria":
        if self.start_date is None and self.end_date is None:
            return self
        if self.start_date is None or self.end_date is None:
            raise ValueError("Provide both the start and end dates.")
        if not 0 <= (self.end_date - self.start_date).days < PILOT_AVAILABILITY_DAYS:
            raise ValueError("Choose a date range of 1 to 14 days.")
        return self


class OneTimeAvailabilityRequest(OneTimeAvailabilityCriteria):
    client_address: str | None = Field(default=None, max_length=300)
    is_instructor_facility: bool = False

    @model_validator(mode="after")
    def validate_location(self) -> "OneTimeAvailabilityRequest":
        if not self.is_instructor_facility:
            self.client_address = CoachClientLocationMutation(address=self.client_address or "").address
        return self


class CoachAvailabilityRangeRequest(OneTimeAvailabilityRequest):
    start_date: date = Field()
    end_date: date = Field()


class CoachAvailabilitySlotResponse(TimeSlotResponse):
    evidence: SlotFeasibilityEvidence | None


class CoachAppointmentRescheduleSlot(CoachAvailabilitySlotResponse):
    id: str


class CoachAppointmentRescheduleOptions(BaseModel):
    client_name: str
    location_address: str
    duration_mins: int
    timezone: str
    start_date: date
    end_date: date
    slots: list[CoachAppointmentRescheduleSlot]


class CoachAvailabilityRangeResponse(BaseModel):
    start_date: date
    end_date: date
    duration_mins: int
    timezone: str
    location: LocationResponse
    available_slots: list[CoachAvailabilitySlotResponse]
    empty_reason: AvailabilityEmptyReason | None


class GoogleCalendarEvent(BaseModel):
    start_iso: datetime
    end_iso: datetime
    url: str


class ClientInviteCalendarLinks(BaseModel):
    google_events: list[GoogleCalendarEvent] = Field(default_factory=list)
    google: str
    apple: str
    ics: str


class CoachBookLessonRequest(OneTimeBookingRequest):
    client_id: Optional[str] = Field(default=None, min_length=1, max_length=120)
    client_name: str = Field(min_length=1, max_length=120)
    client_address: str = Field(min_length=1, max_length=300)
    start_time: datetime
    duration_mins: int = Field(default=60, ge=15, le=240, multiple_of=15)
    is_instructor_facility: bool = False
    idempotency_key: Optional[str] = Field(default=None, min_length=8, max_length=160)


class BookLessonResponse(BaseModel):
    success: bool
    appointment_id: str
    message: str
    calendar_links: Optional[ClientInviteCalendarLinks] = None
    appointment_cancelled: bool = False
    appointment_rescheduled: bool = False


class CoachLessonRequestActionResponse(BaseModel):
    id: str
    status: Literal["approved", "needs_alternatives", "declined"]
    appointment_id: Optional[str] = None
    message: str


class CoachLessonRequestConfirmResponse(BaseModel):
    id: str
    status: Literal["confirmed"]
    appointment_id: Optional[str] = None
    appointment_ids: list[str] = Field(default_factory=list)
    message: str
    calendar_links: Optional[ClientInviteCalendarLinks] = None
    email_delivery: Optional[CoachEmailDeliveryResponse] = None


class CoachLessonRequestConfirmRequest(OneTimeBookingRequest):
    slot_id: Optional[str] = Field(default=None, min_length=1, max_length=160)
    expected_requested_slot_id: Optional[str] = Field(default=None, min_length=1, max_length=160)
    idempotency_key: Optional[str] = Field(default=None, min_length=8, max_length=160)


class CoachLessonRequestAlternativesRequest(OneTimeBookingRequest):
    slot_ids: list[Annotated[str, Field(min_length=1, max_length=160)]] = Field(min_length=1, max_length=5)
    message: Optional[str] = Field(default=None, max_length=500)
    search_revision: Optional[str] = Field(
        default=None, pattern=r"^[0-9a-f]{32}$",
        description="The revision returned by the same-day search for these slots.",
    )

    @field_validator("slot_ids")
    @classmethod
    def validate_distinct_options(cls, slot_ids: list[str]) -> list[str]:
        if len(slot_ids) != len(set(slot_ids)):
            raise ValueError("Choose distinct appointment times.")
        return slot_ids


class PublicAppointmentAddress(BaseModel):
    address: str = Field(min_length=1, max_length=300)


class PublicInviteResponse(BaseModel):
    invite_token: str
    instructor_name: str
    business_name: str
    location_label: str
    service_name: Optional[str] = None
    service_location: PublicAppointmentAddress | None = None
    preferred_duration_mins: int
    allowed_durations_mins: list[int]
    expires_at: datetime


class PublicAvailabilitySearchRequest(OneTimeBookingRequest):
    client_name: str = Field(min_length=1, max_length=120)
    client_address: str = Field(min_length=1, max_length=300)
    requested_date: date
    location_type: Literal["home", "facility"] = "home"
    duration_mins: int = Field(default=60, ge=15, le=240, multiple_of=15)


class PublicAvailabilitySearchResponse(BaseModel):
    status: Literal["PRESENTING"]
    requested_date: date
    duration_mins: int
    location_label: str
    available_slots: list[PublicTimeSlotResponse]


class PublicLessonRequestCreate(OneTimeBookingRequest):
    client_name: str = Field(min_length=1, max_length=120)
    client_address: str = Field(min_length=1, max_length=300)
    requested_date: date
    slot_start: datetime
    duration_mins: int = Field(default=60, ge=15, le=240, multiple_of=15)
    location_type: Literal["home", "facility"] = "home"
    idempotency_key: Optional[str] = Field(default=None, min_length=8, max_length=160)


class NotificationStatus(BaseModel):
    kind: Literal["invite", "confirmation"]
    channel: Literal["email"]
    status: Literal["queued", "processing", "accepted", "delivered", "failed", "skipped"]
    updated_at: AwareDatetime

    @field_validator("updated_at")
    @classmethod
    def normalize_utc(cls, value: datetime) -> datetime:
        return value.astimezone(timezone.utc)


class InviteNotificationResponse(BaseModel):
    notifications: list[NotificationStatus]
    email_delivery: Optional[CoachEmailDeliveryResponse] = None


class PublicLessonRequestResponse(BaseModel):
    notifications: list[NotificationStatus] = Field(default_factory=list)
    request_token: str
    status: Literal["pending"]
    selected_slot: PublicTimeSlotResponse
    message: str


class PublicRequestStatusResponse(BaseModel):
    notifications: list[NotificationStatus] = Field(default_factory=list)
    request_token: str
    status: Literal["pending", "confirmed", "needs_new_times", "awaiting_alternatives", "declined", "cancelled", "expired"]
    message: str


class PublicClientInviteLocation(PublicAppointmentAddress):
    is_instructor_facility: bool = False


class ClientInviteLocation(PublicClientInviteLocation):
    lat: Optional[float] = None
    lng: Optional[float] = None


class ClientInviteIntakeResponse(BaseModel):
    client_name: str
    phone: str = ""
    email: str = ""
    notes: str = ""
    location_type: Literal["home", "facility"] = "home"
    location: PublicClientInviteLocation

    @computed_field(deprecated="Use phone.")
    @property
    def guardian_phone(self) -> str:
        return self.phone

    @computed_field(deprecated="Use email.")
    @property
    def guardian_email(self) -> str:
        return self.email


class ClientInviteIntake(ClientInviteIntakeResponse):
    client_name: str = Field(min_length=1, max_length=120)
    # Older bundles spread the envelope and edit its guardian-named fields.
    phone: str = Field(default="", validation_alias=AliasChoices("guardian_phone", "phone"))
    email: str = Field(default="", validation_alias=AliasChoices("guardian_email", "email"))
    location: ClientInviteLocation


class ClientInviteCompletion(CoachClientMutation):
    @model_validator(mode="after")
    def validate_provider_location(self) -> "ClientInviteCompletion":
        if self.location_mode == "service_location" and self.client_location is not None:
            raise ValueError("Choose the provider location or enter your own address.")
        return self


class ClientInviteCompletedPreferences(BaseModel):
    duration_mins: int
    windows: list[CoachClientAvailabilityWindowMutation]


class ClientInviteEnvelopeResponse(BaseModel):
    invite_token: str
    instructor_name: str
    business_name: str
    service_name: Optional[str] = None
    service_location: PublicAppointmentAddress | None = None
    expires_at_iso: datetime
    intake: ClientInviteIntakeResponse
    completed_preferences: ClientInviteCompletedPreferences | None = None
    preferred_duration_mins: int
    allowed_durations_mins: list[int]


class ClientInviteAvailabilityWindow(BaseModel):
    id: str
    days: list[str]
    start_time: str
    end_time: str


class ClientInviteAvailabilityRequest(OneTimeBookingRequest):
    model_config = ConfigDict(extra="ignore")

    invite_token: Optional[str] = None
    instructor_id: Optional[str] = None
    client_id: Optional[str] = None
    client_name: str = Field(min_length=1, max_length=120)
    location: ClientInviteLocation
    requested_date: date
    duration_mins: int = Field(default=60, ge=15, le=240, multiple_of=15)
    windows: list[ClientInviteAvailabilityWindow] = Field(default_factory=list)


class ClientInviteUnavailableWindow(BaseModel):
    id: str
    label: str


class ClientInviteAvailabilityRangeRequest(OneTimeAvailabilityRequest):
    client_name: str = Field(min_length=1, max_length=120)


class ClientInviteSlot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    start_iso: datetime
    end_iso: datetime
    display: str
    duration_mins: int
    location_address: str


class ClientInviteAvailabilityRangeResponse(BaseModel):
    start_date: date
    end_date: date
    duration_mins: int
    slots: list[ClientInviteSlot]


class ClientInviteAvailabilityResponse(BaseModel):
    status: Literal["PRESENTING", "FAILED"]
    dialogue_response: str
    slots: list[ClientInviteSlot]
    unavailable_windows: list[ClientInviteUnavailableWindow]
    search_revision: Optional[str] = None


class ClientInviteLessonRequestCreate(OneTimeBookingRequest):
    slot_id: str = Field(min_length=1, max_length=120)
    idempotency_key: Optional[str] = Field(default=None, min_length=8, max_length=160)


class ClientInviteLessonConfirmation(BaseModel):
    appointment_id: str
    appointment_ids: list[str] = Field(default_factory=list)
    message: str
    confirmed_at_iso: datetime
    calendar_links: ClientInviteCalendarLinks


ClientInviteRequestStatus = Literal[
    "requested", "confirmed", "needs_new_times", "awaiting_alternatives", "declined", "cancelled", "expired",
]


class ClientInviteExpiredSlot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display: str


class ClientInviteLessonRequestResponse(BaseModel):
    notifications: list[NotificationStatus] = Field(default_factory=list)
    id: str
    slot: ClientInviteSlot | ClientInviteExpiredSlot
    status: ClientInviteRequestStatus
    requested_at_iso: datetime | None
    refresh_in_ms: int | None = None
    alternative_slots: list[ClientInviteSlot] = Field(default_factory=list)
    confirmation: Optional[ClientInviteLessonConfirmation] = None


class ClientInviteAlternativeSelectionRequest(OneTimeBookingRequest):
    slot_id: str = Field(min_length=1, max_length=160)
    idempotency_key: Optional[str] = Field(default=None, min_length=8, max_length=160)


class ErrorBody(BaseModel):
    code: str
    message: str
    details: Optional[dict] = None


class ErrorResponse(BaseModel):
    error: ErrorBody
