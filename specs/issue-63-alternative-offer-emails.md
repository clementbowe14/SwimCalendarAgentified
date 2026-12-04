# Issue 63 — Email clients when new times are offered

- Stage one outbox row for the published batch in the same transaction as the new choices and request update.
- Identify retries by the request, sorted server-issued candidate IDs, optional offer message, and actual same-day search revision. Older callers can omit the revision and still replay the same receipt. A superseded submission returns a conflict even after a new search. To publish again, use new request-bound candidates or include the revision from a fresh same-day search.
- Send concise appointment copy and a canonical request status link. The client page presents the currently bookable choices.
- Resolve the recipient from the active client profile linked to the request. Skip the email for an unlinked request and still publish the choices. The worker verifies the pinned source, current address, active request, and available choices before dispatch.
- Show delivery progress in the provider’s email delivery list. Verify rollback, replay, a newer batch, and accepted and failed delivery using PostgreSQL and synthetic mail transport.
