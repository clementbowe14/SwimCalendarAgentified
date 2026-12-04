# Issue 49 — Transaction ownership when publishing alternative times

- Give alternative publication a caller-supplied session factory. Complete the calendar preflight before opening the write transaction and check its connection revision again before publishing.
- Use the write session for request and invite checks, provider settings, schedule reads, and route-cache lookups. The routing cache is read-only during publication.
- Retire the prior batch, insert the replacement choices, and update the request in one transaction. An error after flushing these changes rolls back the entire batch.
- Verify the session boundary with PostgreSQL, including a connected calendar snapshot, legacy offers, and the existing conflict and replay behavior.
