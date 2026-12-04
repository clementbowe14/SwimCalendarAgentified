"""Plain text email rendered from a persisted notification snapshot."""

from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from urllib.parse import parse_qs

from app import timezones
from app.client_invite_links import client_email_link, email_link_parts
from app.notifications import NotificationMessage, parse_occurrences


_APPOINTMENT_COPY = {
    "confirmation": ("confirmed", "Your appointment is confirmed."),
    "rescheduled": ("rescheduled", "Your appointment was rescheduled. The new time is below."),
    "cancelled": ("cancelled", "Your appointment was cancelled."),
}


@dataclass(frozen=True)
class EmailContent:
    subject: str
    text: str
    ics: str | None = None


def _single_line(value: object) -> str:
    if not isinstance(value, str):
        return ""
    printable = "".join(char if char.isprintable() else " " for char in value)
    return " ".join(printable.split())


def _google_calendar_link(value: object) -> str | None:
    parts = email_link_parts(value)
    if (
        parts is None
        or parts.scheme != "https"
        or parts.netloc.lower() != "calendar.google.com"
        or parts.path != "/calendar/render"
        or parts.fragment
        or parse_qs(parts.query).get("action") != ["TEMPLATE"]
    ):
        return None
    return parts.geturl()


def _display_zone(value: object) -> tzinfo:
    if isinstance(value, str) and value:
        try:
            return timezones.get_zone(value)
        except ValueError:
            pass
    return timezone.utc


def _format_occurrence(start: datetime, end: datetime, zone: tzinfo) -> str:
    start, end = start.astimezone(zone), end.astimezone(zone)
    date_time = "%a, %b %d, %Y at %I:%M %p %Z"
    end_format = "%I:%M %p %Z" if start.date() == end.date() else date_time
    return f"{start:{date_time}} to {end:{end_format}}"


def render_email(message: NotificationMessage) -> EmailContent:
    context = message.context if isinstance(message.context, dict) else {}
    provider = _single_line(context.get("provider_name"))
    title = _single_line(context.get("title"))
    if "provider_name" not in context and title in {"Swim lesson", "Swim lesson invitation"}:
        title = ""

    details = []
    if provider:
        details.append(f"Provider\n{provider}")
    if title and title != "Appointment":
        details.append(f"Service\n{title}")

    if message.kind == "invite":
        paragraphs = ["You're invited to schedule an appointment.", *details]
        invite = client_email_link(context.get("invite_url"), token_field="invite_token")
        if invite is None:
            raise ValueError("An invitation email requires a valid booking link.")
        paragraphs.append(f"Open your invitation\n{invite}")
        subject = f"Appointment invitation from {provider}" if provider else "Appointment invitation"
        return EmailContent(subject[:200].rstrip(), "\n\n".join(paragraphs))

    if message.kind == "alternatives":
        status = client_email_link(context.get("request_status_url"), token_field="request_token")
        if status is None:
            raise ValueError("An alternative times email requires a valid request status link.")
        subject = f"New appointment times from {provider}" if provider else "New appointment times"
        paragraphs = [
            "Your provider offered new times for your appointment.",
            *details,
            f"View and choose a time\n{status}",
        ]
        return EmailContent(subject[:200].rstrip(), "\n\n".join(paragraphs))

    appointment_copy = _APPOINTMENT_COPY.get(message.kind)
    if appointment_copy is None:
        raise ValueError("Unsupported email notification kind.")
    state, introduction = appointment_copy
    subject = f"{(title or 'Appointment')[:160].rstrip()} {state}"

    paragraphs = [introduction, *details]
    occurrences = parse_occurrences(context.get("occurrences"))
    if occurrences:
        zone = _display_zone(context.get("timezone"))
        dates = "\n".join(_format_occurrence(start, end, zone) for start, end in occurrences)
        paragraphs.append(f"When\n{dates}")
    address = _single_line(context.get("address"))
    if address:
        paragraphs.append(f"Location\n{address}")
    if message.kind == "cancelled":
        return EmailContent(subject, "\n\n".join(paragraphs))

    if message.kind == "confirmation":
        status = client_email_link(context.get("request_status_url"), token_field="request_token")
        if status:
            paragraphs.append(f"View your request and calendar options\n{status}")
    google = _google_calendar_link(context.get("google_calendar_url"))
    if google:
        label = "Add the first appointment to Google Calendar" if len(occurrences) > 1 else "Add to Google Calendar"
        paragraphs.append(f"{label}\n{google}")
    attachment = context.get("ics")
    ics = attachment if isinstance(attachment, str) and attachment.strip() else None
    if ics:
        paragraphs.append("You can also use the attached calendar file.")
    return EmailContent(subject, "\n\n".join(paragraphs), ics)
