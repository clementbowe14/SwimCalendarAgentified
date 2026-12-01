# Issue 7: Replay a submitted appointment request

- Matching retries under an active invite return the request's current state, even after the submitted offer expires, is removed, or a replacement is confirmed.
- The original payload identity is the submitted slot ID. New requests still validate the selected offer and rely on the existing idempotency key uniqueness.
- The additive migration backfills the submitted ID where the original invite search offer is identifiable. New code checks the same scoped original offer for records written by an older server during deployment. Requests whose original selection cannot be recovered return the idempotency conflict when retried.
