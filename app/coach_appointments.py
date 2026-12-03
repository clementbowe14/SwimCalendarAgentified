from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app import db
from app.api_errors import AppointmentNotCancellable, AppointmentStale, ResourceNotFound
from app.config import demo_data_access_enabled_from_env
from app.models import AppointmentDB, InstructorDB, InviteTokenDB, LessonRequestDB
from app.notifications import enqueue_appointment_change


def cancel_coach_appointment(instructor_id: str, appointment_id: str, expected_revision: int) -> None:
    with db.SessionLocal.begin() as session:
        appointment, request = load_coach_appointment(session, instructor_id, appointment_id, lock=True)

        if appointment.event_type != "lesson" or appointment.is_break:
            raise AppointmentNotCancellable()
        if appointment.status == "cancelled":
            return
        if appointment.status != "scheduled" or (request is not None and request.status != "confirmed"):
            raise AppointmentNotCancellable()
        if appointment.revision != expected_revision:
            raise AppointmentStale()

        timezone_name = session.query(InstructorDB.timezone).filter_by(id=instructor_id).scalar()
        db.lock_provider_schedule_starts(
            session, instructor_id, timezone_name, appointment.start_time, appointment.end_time,
        )
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        appointment.status = "cancelled"
        appointment.cancelled_at = appointment.cancelled_at or now
        appointment.updated_at = now
        appointment.revision += 1

        if request is not None:
            remaining = session.query(AppointmentDB.id).filter(
                AppointmentDB.instructor_id == instructor_id,
                AppointmentDB.request_id == request.id,
                AppointmentDB.id != appointment.id,
                AppointmentDB.event_type == "lesson",
                AppointmentDB.status == "scheduled",
                AppointmentDB.cancelled_at.is_(None),
            ).first()
            if remaining is None:
                request.status = "cancelled"
                request.updated_at = now
        enqueue_appointment_change(session, appointment, request)


def load_coach_appointment(
    session: Session, instructor_id: str, appointment_id: str, *, lock: bool = False,
) -> tuple[AppointmentDB, LessonRequestDB | None]:
    appointments = session.query(AppointmentDB).filter_by(id=appointment_id, instructor_id=instructor_id)
    anchor = appointments.with_entities(AppointmentDB.request_id).one_or_none()
    if anchor is None:
        raise ResourceNotFound("The appointment could not be found.")

    # The request link is immutable. Lock it before touching the appointment.
    request = _load_linked_request(session, instructor_id, anchor.request_id, lock=lock)
    appointments = appointments.filter_by(request_id=anchor.request_id)
    if lock:
        appointments = appointments.with_for_update()
    appointment = appointments.one_or_none()
    if appointment is None:
        raise ResourceNotFound("The appointment could not be found.")
    return appointment, request


def _load_linked_request(
    session: Session, instructor_id: str, request_id: str | None, *, lock: bool,
) -> LessonRequestDB | None:
    if request_id is None:
        return None

    query = session.query(LessonRequestDB).join(
        InviteTokenDB,
        LessonRequestDB.invite_token == InviteTokenDB.token,
    ).filter(
        LessonRequestDB.id == request_id,
        LessonRequestDB.instructor_id == instructor_id,
        InviteTokenDB.instructor_id == instructor_id,
    )
    if not demo_data_access_enabled_from_env():
        query = query.filter(InviteTokenDB.is_demo.is_(False))
    request = (query.with_for_update(of=LessonRequestDB) if lock else query).one_or_none()
    if request is None:
        raise ResourceNotFound("The appointment could not be found.")
    return request
