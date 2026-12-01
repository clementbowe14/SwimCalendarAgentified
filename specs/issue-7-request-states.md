# Issue 7: Public appointment request states

- Pending requests remain unconfirmed. The requested time can still be booked by someone else.
- The public API returns `needs_new_times` only while the latest batch offers a selectable time. After an alternatives batch is sent, the request returns `awaiting_alternatives` when that batch has no current option.
- Declined and cancelled requests retain those outcomes after their confirmation deadline. An open request expires at its deadline or when its parent invite expires.
- A confirmed request shows calendar actions only while it has active appointment occurrences. Refreshing after cancellation returns the client to request status.
- Declined, cancelled, and expired requests each explain how to find another appointment or ask for a new invitation.
- The deprecated status route uses the same state rules and retains its `pending` spelling. Direct request-status links are covered by issue #61.
