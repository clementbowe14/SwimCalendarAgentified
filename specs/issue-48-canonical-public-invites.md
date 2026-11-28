# Canonical public invite workflow

[Issue #48](https://github.com/clementbowe14/SwimCalendarAgentified/issues/48)

The client web app uses `/client-invites/{token}` for intake, availability, and request creation. It uses `/lesson-requests/{request_token}` for request status, alternatives, and calendar links. The availability endpoint is `/client-invites/{token}/availability/search`.

The repository's legacy callers are the documented `/invites` example and API tests covering `/invites`, `/requests`, and the single-day `/client-invites/{token}/slots` endpoint. Previously loaded client bundles also use `/slots`. Keep their public response shapes and mark the compatibility routes as deprecated in OpenAPI.

- Use one request-token check and status mapping for both routes. The compatibility status response renders `requested` as `pending`.
- Reuse the public availability service across the search routes. Normalize scheduling inputs and return the applicable public response shape.
- Reuse selection validation and request creation across offer IDs and the older timestamp payload. Preserve existing request tokens and idempotent replays.
- Verify invite scope, revocation, calendar availability, routing errors, and response fields. Run the canonical client browser flow against the API.
