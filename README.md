# Swim Calendar Agentified

Python prototype for travel-aware swim lesson scheduling.

## Local API

The repository exposes the scheduling prototype through a local FastAPI app.

### Setup

Create or use the existing virtual environment, then install dependencies:

```bash
./venv/bin/python -m pip install -r requirements.txt
```

Start the local Postgres database:

```bash
docker compose up -d postgres
```

This creates the local `swim_scheduler` database for the API and a `swim_scheduler_test` database for tests.

### Database Migrations

Run migrations before starting the API when creating or upgrading a local database:

```bash
./venv/bin/alembic upgrade head
```

The default database is:

```text
postgresql+psycopg://swim:swim@127.0.0.1:5432/swim_scheduler
```

Override it with:

```bash
SWIM_DATABASE_URL=postgresql+psycopg://user:password@host:5432/swim_scheduler ./venv/bin/alembic upgrade head
```

Issue #17 adds strict validation for persisted scheduler buffer policies. Use a
two-phase deployment: deploy the additive columns and strict write validation,
stop or drain old writers, then run the preflight before enabling the new
policy-aware readers:

```bash
./venv/bin/python scripts/check_scheduler_settings.py
```

The preflight reports only instructor IDs and stable reason codes. It never
rewrites custom settings. Remediate every reported row through the validated
coach settings API and rerun the command until it succeeds. Keep the application
read-only during remediation so an older process cannot recreate an invalid
policy. Downgrading migration `20260922_0008` removes the two buffer switches and
therefore loses their customized values.

Migration `20261109_0010` separates the private shift base, public service location, service default,
and weekday hours. Its downgrade refuses before mutation when current settings cannot fit the legacy
single-location/single-hours model. See
[`docs/provider-settings-runbook.md`](docs/provider-settings-runbook.md) for rollout verification and
rollback prerequisites.

Migration `20261109_0011` adds optimistic revisions for the authoritative provider scheduling policy.
Its migration-first cutover requires old writers to be drained before the canonical policy endpoint is
enabled. See [`docs/scheduling-policy-runbook.md`](docs/scheduling-policy-runbook.md) for preflight,
deployment, verification, and rollback steps.

### Start The API

```bash
SWIM_ENV=local ./venv/bin/uvicorn app.api:app --host 127.0.0.1 --port 8000
```

`SWIM_ENV` is required and must be one of `local`, `development`, `test`, `staging`, or
`production`. A normal startup does not create demo records or a known login. To run the
deliberate local demo used by the live suites:

```bash
SWIM_ENV=local \
SWIM_ENABLE_DEMO_DATA=true \
SWIM_ENABLE_DEMO_AUTH=true \
./venv/bin/uvicorn app.api:app --host 127.0.0.1 --port 8000
```

Demo data/auth are permitted only in local, development, and test modes. Enabling either in staging
or production fails startup.

The API runs at:

```text
http://127.0.0.1:8000
```

### Health Check

```bash
curl http://127.0.0.1:8000/health
```

Expected response:

```json
{"status":"ok"}
```

### API Docs

Interactive FastAPI docs are available at:

```text
http://127.0.0.1:8000/docs
```

### Coach Authentication

Coach command-center routes under `/api/coach/*` require a database-backed provider account and a
revocable `swim_session` cookie. Passwords are Argon2id hashes; the opaque session credential is set
only as an `HttpOnly` cookie and is never returned in JSON or stored by frontend JavaScript.

Provision pilot accounts interactively after applying migrations:

```bash
SWIM_ENV=local ./venv/bin/python -m scripts.manage_provider_auth provision \
  --instructor-id inst_001 --email coach@example.com
```

The command prompts twice without echoing the password. See
[`docs/pilot-auth-runbook.md`](docs/pilot-auth-runbook.md) for production rollout, reset,
revocation, disablement, and rollback procedures.

When the explicit local demo flags are enabled, the seeded test-only credential is:

```text
email: coach@example.com
password: swim-dev-pass
```

Sign in with the CSRF header and save the cookie jar:

```bash
curl -X POST http://127.0.0.1:8000/api/auth/coach/sign-in \
  -H 'X-CSRF-Protection: 1' \
  -H 'content-type: application/json' \
  -c /tmp/swim-session.cookies \
  -d '{"email":"coach@example.com","password":"swim-dev-pass"}'
```

The response contains only `authenticated`, `expires_at`, and the provider display object. Use the
cookie on protected requests:

```bash
curl http://127.0.0.1:8000/api/coach/me \
  -b /tmp/swim-session.cookies
```

Unsafe auth and coach operations also require the CSRF header. Sign-out revokes the current server
session before clearing the cookie:

```bash
curl -X POST http://127.0.0.1:8000/api/auth/coach/sign-out \
  -H 'X-CSRF-Protection: 1' \
  -b /tmp/swim-session.cookies \
  -c /tmp/swim-session.cookies
```

`POST /login` and `POST /logout` remain deprecated compatibility aliases. Bearer headers,
`SWIM_COACH_CREDENTIALS`, and `SWIM_COACH_AUTH_SECRET` are no longer accepted. Staging and production
cookies are always `Secure`; local HTTP is supported only in explicit local/development/test modes.
The instructor UI and API must be deployed same-site. Public routes, `/health`, and `/openapi.json`
remain unauthenticated.

### Local Frontend CORS

By default, the API allows local frontend development origins on common ports:

- `http://127.0.0.1:3000`
- `http://127.0.0.1:3001`
- `http://127.0.0.1:3002`
- `http://127.0.0.1:4173`
- `http://127.0.0.1:5173`
- `http://127.0.0.1:5174`
- matching `localhost` origins

Override the list with a comma-separated environment variable:

```bash
SWIM_ENV=local SWIM_API_CORS_ORIGINS=http://127.0.0.1:3001,http://127.0.0.1:3002 \
  ./venv/bin/uvicorn app.api:app --host 127.0.0.1 --port 8000
```

Set `SWIM_DATABASE_URL` to point the API at a non-default Postgres database. Deployed origins must be
an exact allowlist; wildcard credentialed CORS is rejected. Cookie-authenticated instructor traffic
supports same-origin or same-site topology, not unrelated sites.

### Routing Provider

Local development uses the deterministic Haversine routing provider by default:

```text
SWIM_ROUTING_PROVIDER=haversine
```

Staging and production fail startup unless Mapbox is selected with a non-empty
access token. Synthetic `haversine`, `mock`, and `local` providers are restricted
to local, development, and test environments:

```bash
SWIM_ENV=production SWIM_ROUTING_PROVIDER=mapbox SWIM_MAPBOX_ACCESS_TOKEN=... \
  SWIM_API_CORS_ORIGINS=https://scheduler.example.com,https://schedule.example.com \
  SWIM_CLIENT_INVITE_ORIGIN=https://schedule.example.com \
  ./venv/bin/uvicorn app.api:app --host 127.0.0.1 --port 8000 --no-access-log
```

To use Mapbox for geocoding and route estimates, set:

```bash
SWIM_ENV=local SWIM_ROUTING_PROVIDER=mapbox SWIM_MAPBOX_ACCESS_TOKEN=... \
  ./venv/bin/uvicorn app.api:app --host 127.0.0.1 --port 8000
```

Optional routing settings:

- `SWIM_ROUTING_TRAFFIC_MODE=none|typical|live`
- `SWIM_ROUTING_TIMEOUT_SECONDS=3`
- `SWIM_ROUTE_CACHE_ENABLED=true`
- `SWIM_ROUTE_CACHE_TTL_HOURS=24`
- `SWIM_ROUTE_DEPARTURE_BUCKET_MINUTES=15`

Routing configuration values are validated at startup/request time. Unsupported
providers or traffic modes, missing Mapbox credentials, and non-positive
timeouts/cache windows return a stable `ROUTING_CONFIGURATION_ERROR` from API
availability endpoints.

`GET /ready` reports the validated routing provider and whether it is synthetic
or external without exposing credentials. It is a configuration-readiness
check, not an outbound Mapbox availability probe. `GET /health` remains the
backward-compatible process health endpoint.

When route caching is enabled, route estimates are cached by provider, rounded
origin/destination coordinates, UTC departure bucket, and traffic mode.
Geocoding results are not cached. `live` and `typical` traffic estimates without
a departure time bypass the cache so a sentinel bucket cannot serve stale
traffic-dependent travel times.

Availability endpoints return stable, sanitized routing errors:

- `GEOCODING_FAILED` for empty or unmatched client addresses.
- `ROUTING_TIMEOUT` for provider timeouts.
- `ROUTING_PROVIDER_UNAVAILABLE` for provider outages, rate limits, network
  errors, malformed geocode responses, or malformed provider JSON.
- `ROUTING_ESTIMATE_FAILED` when a directions response cannot produce a usable
  route estimate.

### MVP Public Invite Token

With `SWIM_ENABLE_DEMO_DATA=true` in local/development/test, the public API includes seeded invite
tokens:

```text
demo-invite-token
invite_sofia_0826
```

Example public invite request:

```bash
curl http://127.0.0.1:8000/api/public/client-invites/demo-invite-token
```

Without the explicit demo-data flag, these tokens are not created or served. Requesting a known demo
token never triggers request-time seeding and returns the ordinary non-enumerating not-found response.
Demo provenance persists if a local database is reused; staging and production refuse to start while
demo accounts or invite tokens remain in the database.

The `frontend-client-invite` app uses HTTP by default and requires its API URL:

```bash
VITE_CLIENT_INVITE_API_URL=http://127.0.0.1:8000/api/public
```

For deliberate local fixture work, start it with `VITE_USE_MOCK_API=true` and no API URL. Missing
configuration fails instead of silently selecting fixtures, and production builds reject mock mode.
Only explicit mock mode defaults to the seeded `invite_sofia_0826` token. The backend exposes the canonical client workflow
under `/api/public/client-invites/{token}` and `/api/public/lesson-requests/{request_token}`.
Public routes are scoped by invite/request tokens and do not require clients to submit raw instructor
or client IDs.

### Representative Routes

- `GET /health`
- `GET /api/coach/me`
- `GET /api/coach/schedule?date=2026-08-20`
- `POST /api/coach/availability`
- `POST /api/coach/bookings`
- `POST /api/coach/lesson-requests/{request_token}/confirm` (canonical confirmation; accepts an optional `slot_id`)
- `POST /api/coach/lesson-requests/{request_token}/approve` (deprecated, bodyless compatibility alias only)
- `GET /api/public/client-invites/{token}`
- `POST /api/public/client-invites/{token}/intake`
- `POST /api/public/client-invites/{token}/availability/search`
- `POST /api/public/client-invites/{token}/lesson-requests`
- `GET /api/public/lesson-requests/{request_token}`
- `POST /api/public/lesson-requests/{request_token}/select-alternative`
- `GET /api/public/lesson-requests/{request_token}/calendar-links`
- `GET /api/public/calendar/{request_token}.ics`

OpenAPI lists the deprecated `/api/public/invites`, `/api/public/requests`, and single-day
`/api/public/client-invites/{token}/slots` compatibility routes.

Errors use a stable JSON shape:

```json
{
  "error": {
    "code": "INVITE_NOT_FOUND",
    "message": "The invite could not be found."
  }
}
```

## Notifications and Calendar Handoff

Invitations, lesson confirmations and changes, and batches of alternative times
record one email event each. Sendable events enter the queue. Missing or invalid
email addresses produce `skipped` events. Existing SMS rows remain in the
delivery ledger for history.
`accepted` records that the email provider accepted a send request. A separate
worker sends email through Resend from the existing queue. The API completes a
booking or invite request independently of the worker. The worker claims email
events only.

Configure `SWIM_RESEND_API_KEY` and `SWIM_EMAIL_FROM` in the worker's environment.
Use a sender address on a domain verified in Resend. Set `SWIM_DATABASE_URL` and
`SWIM_CLIENT_INVITE_ORIGIN` to the values used by the deployed API. Use these
commands to check and start the worker.

```bash
python -m scripts.email_worker --check
python -m scripts.email_worker
```

`--check` validates the worker configuration without sending. `--once` processes
at most one queued email. The worker passes the event identifier as a [Resend
idempotency key](https://resend.com/docs/dashboard/emails/idempotency-keys).
Retries require a fingerprint matching the original email payload. The
worker flags changed or unverifiable payloads for review. It preserves
ambiguity about earlier attempts and retries explicit temporary failures.

During cutover, old corrected contacts can have the same stored state as
an old resend. If delivery records independently verify that a held legacy
email was never submitted, queue that specific delivery for its first send.

```bash
python -m scripts.email_worker --restore-verified-unsent DELIVERY_ID
```

The command queues the original event for the worker after checking that its
appointment or invitation and email address are still current.

Authenticated coaches can explicitly queue invite notifications with
`POST /api/coach/invites/{invite_token}/notifications` and an `Idempotency-Key`
header. Reusing the key for the same invite returns the existing delivery and its
current status. Using it for a different invite under the same instructor returns
a conflict.

Publishing alternative times queues the email in the same transaction as the
offer. The email links to the request status page, which shows the current
choices. Retrying the same selection and message reuses the original batch.
To offer a superseded selection again, run a fresh availability search. For
the same-day endpoint, pass its `search_revision` along with the selected
`slot_ids`. The worker skips obsolete batches before sending. The options
still publish if the request has no linked client or the trusted client origin
is unavailable. The ledger records the email as skipped in either case.

In **Clients**, providers can use **Email invite** on an active link for a saved
client. The API uses the saved client's email before intake and the invite's
intake email when intake exists. Use **Copy link** to share a new-client invite.
Missing and invalid saved-client addresses can be corrected under **Requests**
in **Email delivery**. If the profile has since changed, use its current
contact details to create a fresh invitation.

Set `SWIM_CLIENT_INVITE_ORIGIN` to the trusted HTTPS origin of the client app
(for example `https://lessons.example.com`). Invitation records snapshot a link
on that origin so adapters can render an actionable message without querying
application storage. Providers can create seven-day share links through
`POST /api/coach/invites`. Development defaults to `http://127.0.0.1:3001`.
Staging and production require an HTTPS origin to create or copy a link or queue
a new invite notification. Notification replays keep their original recipient
and invitation URL.

Invitation and request tokens grant access to the corresponding client page.
In deployment access logs and tracing, drop the client page query string and
log API route templates without token values. Disable raw access logging
where route redaction is unavailable, such as with Uvicorn's `--no-access-log`.
Exclude invite response bodies from observability captures.

Both public request-status endpoints return only channel, kind, status and UTC
update time. They do not expose recipient details, provider IDs or failure
payloads. Legacy requests have no fabricated delivery history. Client screens
can refresh delivery state after confirmation.

Confirmed, active lessons have Google Calendar links per occurrence and an ICS
download containing all active occurrences. Calendar exports preserve stored
UTC instants, escape text and use stable opaque event identifiers. Downloads are
snapshots: previously imported events do not automatically update when cancelled.
Opening Google Calendar or downloading a file does not prove it was imported.

Apply Alembic migrations before deploying. The notification migration adds the
event ledger and backfills calendar identifiers without sending historical
messages. Downgrading it destroys notification history and calendar identifiers.
Real providers, webhooks, background dispatch and calendar subscriptions are
intentionally outside this implementation.

## Running Tests

Run the full test suite with:

```bash
SWIM_ENV=test ./venv/bin/python -m pytest -q
```

Database-backed tests require Postgres. By default they use:

```text
postgresql+psycopg://swim:swim@127.0.0.1:5432/swim_scheduler_test
```

Override the test database with `SWIM_TEST_DATABASE_URL`.

Useful backend test slices:

```bash
SWIM_ENV=test ./venv/bin/python -m pytest -q -m integration
SWIM_ENV=test ./venv/bin/python -m pytest -q -m "not e2e"
```

The e2e smoke tests are opt-in and run against an already-started API:

```bash
SWIM_ENV=test SWIM_ENABLE_DEMO_DATA=true SWIM_ENABLE_DEMO_AUTH=true \
SWIM_E2E_BASE_URL=http://127.0.0.1:8000 ./venv/bin/python -m pytest -q -m e2e
```

Frontend prototype tests:

```bash
cd frontend-instructor-command && npm test
cd frontend-instructor-command && npm run test:e2e
cd frontend-client-invite && npm run test:unit
cd frontend-client-invite && npm run test:e2e
```

The standard frontend e2e commands explicitly run mock mode. For live suites, set
`VITE_INSTRUCTOR_API_URL=http://127.0.0.1:8000/api` or
`VITE_CLIENT_INVITE_API_URL=http://127.0.0.1:8000/api/public` and run the app's
`test:e2e:live` command. Live commands fail when their URL is absent rather than passing with skipped tests.
