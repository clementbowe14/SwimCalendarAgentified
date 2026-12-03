# Issue 62 — Email-only notifications

- Queue one email event for a new invitation or confirmation, including a skipped event when its email address is unavailable. Keep confirmation and enqueue in the same transaction.
- Preserve idempotency on replay. A previous invitation with only a historical SMS row still owns its original key.
- Return email status on the coach and client surfaces. The client hides SMS received from an older API.
- Keep historical SMS rows in the database. Restrict notification claims to email and use the same source and recipient checks for every claim.
- Verify new notifications and historical replays with PostgreSQL, contract checks, and the client browser flow.
