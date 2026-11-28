# Public slot contracts and provider availability evidence

[Issue #19](https://github.com/clementbowe14/SwimCalendarAgentified/issues/19)

- Use one public slot shape for the client-invite date search, single-day compatibility search, request status, and replacement choices. Keep the offer ID, time, duration, and address. The request's selected slot and available alternatives are separate fields.
- Scope public replacement choices to the request, invite, and provider. Verify the response JSON, API contract, and client browser views.
- Return the solver's actual travel, buffer, and scheduling boundaries through the authenticated range search and use those facts to explain each option in Find.
- Keep current route paths. Issue #48 owns legacy public route consolidation and issue #58 owns retiring weekly scheduling commands.
