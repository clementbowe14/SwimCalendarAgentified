# Issue 58 — One-time booking for the pilot

- Availability searches and booking requests offer one-time appointments. Requests that ask for a series receive HTTP 400 with `UNSUPPORTED_RECURRENCE`. Older clients can still specify `recurrence=single` and `recurrence_count=1`.
- Each newly issued offer and persisted request represents one appointment. A stored weekly offer cannot create a request or be selected as a replacement. Scoped retries of requests already saved return their stored state.
- Both provider confirmation entry points create one appointment and one calendar event. A pending legacy weekly request cannot create appointments. Existing confirmations continue to use their persisted IDs, times, and calendar dates.
- Client and provider screens offer one-time booking. Historical calendar views can display the saved dates of an existing series.
- Verify the canonical and deprecated endpoints, stored offers, confirmation replays, one-event exports, and a live client-to-provider booking.
