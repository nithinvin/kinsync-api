# kinsync-api — Backend Design Notes

System-level architecture, data model and API contract are in
[kinsync-docs/design](https://github.com/nithinvin/kinsync-docs/tree/main/design). This file only
covers how *this* codebase is organised.

## Module layout

```
main.py                  App factory (create_app) + lifespan: settings, logging, DB engine, sessions
internal/
├── config.py            Settings (pydantic-settings) — env/.env, validated at startup
├── logging_config.py    Root logger setup from LOG_LEVEL
├── database.py          Async engine and session factories, SessionDependency, check_connection()
├── models.py            All tables (SQLAlchemy), Role, UtcDateTime
├── schemas.py           StrictRequest (unknown fields → 422), LinkedProfile, error bodies for OpenAPI
├── auth.py              Device tokens, CurrentProfile / CurrentElder / CurrentCaregiver
├── rate_limit.py        In-memory limits for registration and failed code attempts
├── health.py            Router: GET /health, GET /health/db
├── profiles.py          lock_profile(): one change at a time per profile; forget_push_token()
├── devices.py           Router: POST /devices/register, PUT /devices/me/push-token, DELETE /devices/me
├── check_ins.py         Router: POST /heartbeat
├── last_active.py       Router: PUT and DELETE /last-active, POST /last-active/{elder_id}/check
├── alerts.py            Router: GET /alerts, GET /alerts/{id}, POST /alerts/{id}/acknowledge
├── scheduler.py         Background task: one escalation check per minute
├── escalation.py        Missed deadlines → alerts → pushes with retries
├── push.py              Firebase Cloud Messaging client
└── pairing.py           Router: POST /pair, POST /pair/redeem, GET /pairings
migrations/              Alembic environment and versions; the URL comes from DATABASE_URL
tests/                   pytest; SQLite via aiosqlite or PostgreSQL (TEST_DATABASE_URL)
qa_tools/                check_sanity.sh + static-analysis configs
deploy/                  systemd unit, Caddyfile, backup script (copies of what runs on the VM)
```

Module dependencies are enforced by `tach` (`tach.toml`): `main` and
`migrations` → `internal`; `internal` depends on nothing local; `tests` → `main`, `internal`.

## Key design decisions

- **App factory + lifespan.** `create_app()` builds the app; the DB engine is created in the
  lifespan handler and stored on `app.state.db_engine`, disposed on shutdown. Tests build their
  own app with a different `DATABASE_URL`.
- **Fail fast on config.** `DATABASE_URL` has no default; a misconfigured deploy fails at startup,
  not at request time.
- **Loopback Postgres without client TLS.** For `postgresql` URLs the engine sets `ssl=disable`.
  Postgres is only reached over loopback, and asyncpg's default `prefer` mode probes
  `~/.postgresql/postgresql.crt`, which raises `PermissionError` under systemd's
  `ProtectHome=true` (fix `e5f0ca1`).
- **`/health/db` hides causes from clients.** Returns `503 {"detail": "Database unreachable"}`;
  the underlying error is logged server-side only.

- **Transactions.** Each request gets one session. A handler commits explicitly; anything not
  committed is rolled back, so an error response never leaves half a change behind.
- **Pairing locks the elder's profile row** before it counts caregivers or uses a code. Simultaneous
  requests therefore cannot link a fourth caregiver or use a code twice. SQLite has no row locks, so
  the test for this runs only on PostgreSQL.
- **A heartbeat locks the elder's profile row** and replaces the deadline only if its sequence is
  higher, so heartbeats that arrive late or at the same time cannot bring back an older deadline.
- **The scheduler runs in the API process**, started and stopped by the lifespan handler. Alerts wait
  until 15 minutes after a service start, so phones can first deliver heartbeats that failed while the
  service was down. The loop catches every exception on purpose, against the usual rule: if it stopped,
  no family would be alerted any more and nobody would notice.
- **Opening an alert takes the same lock as a heartbeat** and looks at the deadline again, so a
  heartbeat that arrives in time always wins. The unique key on elder and deadline is the second guard.
- **A push attempt is stored before it is made.** A crash in between costs one attempt instead of
  causing endless ones. If the push had arrived anyway, the repeated one replaces it on the phone,
  because both have the alert id as their tag. No transaction is open while waiting for Google.
- **Only `UNREGISTERED` deletes a push token**, and only if the app has not sent a new one meanwhile.
  Every other answer counts as a failed attempt.
- **`google-auth` and `requests` instead of the Firebase Admin SDK**, because one HTTP call is all that
  is needed. Both block, so the call runs in a thread.
- **Resolving is one conditional `UPDATE`**, so the first of several simultaneous calls wins.
- **The last active time is separate from the heartbeat** and never touches `check_ins` or `alerts`, because
  the phone also reports it without any new activity
  ([ADR-0008](https://github.com/nithinvin/kinsync-docs/blob/main/design/decisions/0008-share-last-active-time.md)).
  Switching off deletes the row; there is no separate "off" flag.
- **A check is stored before the push is sent**, like an alert push, so no lock is held while waiting for
  Google. The limit of one check in five minutes uses `pairings.last_checked_at` and therefore survives a
  restart, unlike the limits in memory.
- **Withdrawal deletes one row.** Foreign keys with `ON DELETE CASCADE` remove pairings, code,
  deadline, alerts and the device token. A new table with personal data must do the same.
- **Failed code attempts are counted before the database is asked** and taken back on success.
  Otherwise many parallel guesses could pass the check before the first failure is counted.
- **Rate limits live in memory**, so the service must run with a single worker, and a restart clears
  them. The client address comes from Caddy's `X-Forwarded-For`, which Uvicorn accepts only from
  loopback. IPv6 addresses are counted per /64 network.
- **Errors do not show statement values** (`hide_parameters`), because names and tokens must not
  reach the log.

## Coming next in Phase-3

The last active time in the Android app; the backend part is done. See the
[roadmap](https://github.com/nithinvin/kinsync-docs/blob/main/plan/roadmap.md). Add new routers
under `internal/` and update this layout and `tach.toml` together.
