# Multi-option lesson request alternatives

[Issue #4](https://github.com/clementbowe14/SwimCalendarAgentified/issues/4)

- A provider publishes one to five distinct server-issued choices. A new batch retires the previous choices without holding calendar time. A published choice expires with the request or invite, whichever ends first.
- Only current, unexpired choices appear on the client status screen. Selecting one moves the request back to pending confirmation. The selected offer ID is the durable replay identity. A different choice from the same request conflicts after the first selection wins.
- Batches published before exact membership was recorded need to be offered again. Legacy choices already selected or confirmed keep their identity.
- The saved client choice remains replayable when the provider offers a new batch. If the provider books an option before the client chooses, the existing finalized-request response still applies.
- Find alternatives using the request's duration and location and the client's saved availability. Use the existing bounded scheduler, including days, travel, breaks, and connected calendar availability. Bind results to their originating request.
- Give the provider a picker and the client a way to refresh expired or replaced choices. Verify sharing, selection, and confirmation against the live test API.
- Issue #63 owns delivery. Issue #61 owns opening a status link directly.
