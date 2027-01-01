# kinsync-api

FastAPI backend for **KinSync** — a passive daily-pattern monitor for elderly people living
alone. It stores pairings, derived heartbeats and one last active time per elder, and acts as the dead-man's switch that alerts
caregivers when an elder's phone goes quiet. Raw activity data never reaches this service.

Live at **`https://kinsync.ddns.net`** (Hetzner VM, Caddy → Uvicorn → PostgreSQL).

## Project docs

Requirements, design, roadmap and runbooks live in
**[nithinvin/kinsync-docs](https://github.com/nithinvin/kinsync-docs)**:
[specs](https://github.com/nithinvin/kinsync-docs/tree/main/specs) ·
[design](https://github.com/nithinvin/kinsync-docs/tree/main/design) ·
[API contract](https://github.com/nithinvin/kinsync-docs/blob/main/design/api-contract.md) ·
[roadmap & status](https://github.com/nithinvin/kinsync-docs/blob/main/plan/roadmap.md) ·
[runbooks](https://github.com/nithinvin/kinsync-docs/tree/main/runbooks).
The Android client is [nithinvin/kinsync-android](https://github.com/nithinvin/kinsync-android).

This repo's own docs:
- [`docs/development.md`](docs/development.md) — local setup, running, tests, QA gates
- [`docs/design.md`](docs/design.md) — module layout and backend-internal design notes
- [`deploy/`](deploy/) — version-controlled systemd unit, Caddyfile, backup script
- [`CONSTITUTION.md`](CONSTITUTION.md) — coding/quality/security standards for this repo

## Current status: Phase-3 in progress

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Liveness → `{"status": "ok"}` |
| GET | `/health/db` | PostgreSQL connectivity → `{"status": "ok"}` or `503` |
| POST | `/devices/register` | Create a profile for a phone and issue its token |
| PUT | `/devices/me/push-token` | Store the phone's Firebase token |
| DELETE | `/devices/me` | Withdraw: delete the profile and everything linked to it |
| POST | `/pair` | Elder gets a pairing code |
| POST | `/pair/redeem` | Caregiver uses the code |
| GET | `/pairings` | Linked caregivers or elders, with the last active time for caregivers |
| POST | `/heartbeat` | Elder reports activity and the next check-in deadline |
| PUT, DELETE | `/last-active` | Elder's phone reports when it was last used, or stops sharing it |
| POST | `/last-active/{elder_id}/check` | Caregiver asks the elder's phone for the current time |
| GET | `/alerts`, `/alerts/{id}` | Caregiver sees alerts of linked elders |
| POST | `/alerts/{id}/acknowledge` | Caregiver resolves an alert |

Inside the same process a scheduler looks for missed deadlines every minute, opens alerts and pushes
them to the caregivers.

Next: the last active time in the Android app — see the
[roadmap](https://github.com/nithinvin/kinsync-docs/blob/main/plan/roadmap.md).

## Quick start

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env            # set DATABASE_URL
alembic upgrade head            # create the tables
uvicorn main:app --reload       # http://127.0.0.1:8000/docs
qa_tools/check_sanity.sh        # lint, types, complexity, tests + coverage
```

## Tech stack

Python 3.11+, FastAPI, Uvicorn, SQLAlchemy 2 (async) + asyncpg, Alembic, pydantic-settings, PostgreSQL,
google-auth + requests (Firebase Cloud Messaging).

## License

Apache-2.0 — see [LICENSE](LICENSE).
