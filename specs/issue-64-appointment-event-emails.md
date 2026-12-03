# Issue 64 — Email clients about appointment changes

- Queue exactly one email event per committed cancellation or reschedule, keyed by the changed appointment and its post-mutation revision. The appointment write and outbox row share a transaction. Workers can claim the row only after commit.
- Use the saved client email for a verified client association. Record the client selection for a direct booking. Reject a replay that changes that selection. For linked appointments that predate client records, use the request and current intake. Keep missing or invalid addresses in the delivery ledger as skipped.
- Snapshot the provider name, service name, local time zone, appointment instants, and location. Use “appointment” when the provider has no service name.
- For a reschedule, use the replacement's persisted time for Google Calendar and the attached calendar file. The existing client status page also reflects the changed time. Cancellation email shows the cancelled time without calendar actions.
- Recheck the event's appointment and recipient before delivery. Skip obsolete reschedules and let providers correct a changed email address before the first attempt. The worker reports delivery failures through the existing ledger and keeps the schedule change committed.
- Keep the existing public request, cancel, and reschedule API responses. Display both new kinds in the instructor's email delivery list.
- Refuse a schema downgrade while appointment-change mail or recorded direct client selections exist, so a rollback keeps committed booking and email history.
