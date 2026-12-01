# Convert completed invite intake

[Issue #6](https://github.com/clementbowe14/SwimCalendarAgentified/issues/6)

- The public form collects the client's own name, phone or email, essential notes, appointment location, session duration, and weekly availability.
- The client completes intake before searching for an appointment. The completion endpoint validates the canonical client fields and replies with the invite's own intake and saved preferences.
- Complete an invite once. A normalized retry returns the saved result without geocoding again or rewriting a provider's later profile changes. The invite keeps the contact details the client submitted, while private delivery corrections can update the recipient. An altered submission can reload the saved intake and continue searching with different criteria.
- In a single transaction, check and lock the invite, update its active linked client or create one owned by the same provider, replace the client availability, then persist the intake and link. Recheck expiry after writes can block. New requests inherit the valid client association.
- A client-supplied appointment address is geocoded server-side. Provider location follows the current public service address. Geocoding and database waits are bounded. Public errors use fixed messages, and responses keep client record IDs, private coordinates, and scheduling evidence server-side.
- Keep the draft endpoint and its older contact aliases compatible with previously loaded client pages. The current form and the completion request use phone and email.
- Verify both invite types, location modes, retry, rollback, and provider list visibility before booking. Confirm appointment and calendar behavior through existing regression tests.
