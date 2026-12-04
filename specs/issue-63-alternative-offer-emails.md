# Issue 63 — Email clients when new times are offered

- Stage one outbox row for the published batch in the same transaction as the new choices and request update.
- Identify retries by the request, sorted server-issued candidate IDs, and optional offer message. Replaying the current batch preserves it. A superseded submission returns a conflict until a fresh search issues new candidates or refreshes every selected legacy slot after the latest publication.
- Send concise appointment copy and a canonical request status link. The client page presents the currently bookable choices.
- Resolve the recipient from the active client profile linked to the request. Skip the email for an unlinked request and still publish the choices. The worker verifies the pinned source, current address, active request, and available choices before dispatch.
- Show delivery progress in the provider’s email delivery list. Verify rollback, replay, a newer batch, and accepted and failed delivery using PostgreSQL and synthetic mail transport.
