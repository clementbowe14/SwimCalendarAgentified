# Issue 59: Cancel scheduled appointments

- Schedule adds an edit control to scheduled appointments. The cancel action asks the provider to confirm the appointment and its time.
- The provider sends `POST /api/coach/appointments/{appointment_id}/cancel` with `{"expected_revision": 1}` and the existing signed-in provider header. Success and repeats return 204. Foreign and missing appointment IDs return the same 404.
- Cancellation saves the status, timestamp, and next revision while retaining the original row, time, and calendar UID. A stale revision returns `APPOINTMENT_STALE`. Holds, blockers, completed appointments, and invalid linked states return `APPOINTMENT_NOT_CANCELLABLE`.
- The command locks the linked request before the appointment. When the last scheduled occurrence is cancelled, the linked request becomes cancelled in the same transaction. Older series retain their other scheduled occurrences.
- The provider agenda and availability release the cancelled interval. An outstanding Finder booking retry for the cancelled appointment is cleared, so booking the reopened time starts a fresh intent.
- A direct booking retry returns the original appointment ID and reports if that appointment was cancelled. The Finder prompts a stale tab to refresh available times before booking again.
- Existing client status routes read the cancelled request. The provider Google Calendar action checks the current appointment at navigation, and the calendar routes reject cancelled occurrences.
- Cancellation email and appointment rescheduling have their own issues.
