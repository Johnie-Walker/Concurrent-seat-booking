# Concurrent Seat Booking System

A ticketing backend that **cannot oversell**, even when 40 people click "Buy" on the last seat at the same moment and their requests land on three different servers.

**Stack:** Python · FastAPI · PostgreSQL · Redis · Nginx · Docker

```
                       ┌──────────────┐
  browser / tests ───▶ │    Nginx     │  :8080   round-robin load balancer
                       └──────┬───────┘          (+ WebSocket upgrade)
              ┌───────────────┼───────────────┐
         ┌────▼────┐     ┌────▼────┐     ┌────▼────┐
         │  app1   │     │  app2   │     │  app3   │   3 identical FastAPI replicas
         └────┬─┬──┘     └────┬─┬──┘     └────┬─┬──┘   (stateless)
              │ │             │ │             │ │
              │ └─────────────┼─┼─────────────┼─┴──▶ Redis   pub/sub: seat changes
              │               │ └─────────────┼────▶         fan out to every replica
              └───────────────┴───────────────┴────▶ PostgreSQL  source of truth,
                                                     row locks + CHECK constraints
```

## What it does

| Feature | How |
|---|---|
| **No overselling** | A conditional atomic `UPDATE ... WHERE status = 'available'`, `SELECT ... FOR UPDATE SKIP LOCKED` for "best available" seats, and `CHECK`/`UNIQUE` constraints as the last line of defence |
| **3 replicas behind Nginx** | Docker Compose runs `app1`/`app2`/`app3`. Every response has an `X-Served-By` header showing which one answered |
| **JWT auth with refresh rotation** | 15-min access tokens, single-use refresh tokens, and reuse detection that revokes the whole session |
| **Idempotency keys** | `Idempotency-Key` header on bookings: a retried or duplicated request returns the original result instead of booking twice |
| **Live seat maps** | WebSockets on every replica, joined together with Redis pub/sub. Per-seat version numbers keep out-of-order messages from showing stale data |
| **Seat holds** | Temporary holds that expire (2 minutes by default). A background sweeper on each replica releases them using `SKIP LOCKED` |
| **Proof** | A pytest suite with 27 tests, including 40 buyers racing for 1 seat, and `scripts/race_demo.py`, which shows the bug and the fix side by side |

## Quick start

You need **Docker Desktop** running and **Python 3.11+** for the tests and demo.

```powershell
# 1. Build and start everything (db, redis, 3 app replicas, nginx)
docker compose up -d --build

# 2. Open the UI
start http://localhost:8080          # admin login: admin@example.com / admin-password
start http://localhost:8080/docs     # interactive API docs (Swagger)

# 3. Test tools (one-time)
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt

# 4. Run the tests
.\.venv\Scripts\python.exe -m pytest -v

# 5. Watch the race condition and its fix
.\.venv\Scripts\python.exe scripts\race_demo.py
```

macOS/Linux: use `.venv/bin/python` instead of `.\.venv\Scripts\python.exe`.

### What the demo prints

```
1. NAIVE check-then-act   (40 buyers -> 1 seat)
  responses : {200: 40}
  replicas  : {'app1': 13, 'app2': 13, 'app3': 14}
  40 buyers were told they got the ONE seat (40 bookings recorded). OVERSOLD.

2. SAME naive code + database CHECK / UNIQUE constraints
  responses : {200: 1, 409: 39}
  blocked by: {'seats_sold_within_capacity': 39}
  1 winner, seats_sold = 1. The database refused to oversell.

3. FIXED: atomic conditional UPDATE
  responses : {201: 1, 409: 39}
  1 winner, 39 clean 409s, seats_sold = 1.
```

### Try the live seat map

1. Open http://localhost:8080 in **two** browser windows (one normal, one private, so they're separate users).
2. Log in as admin in one window and create an event.
3. Register a normal user in the other window.
4. Hold or book seats in either window. The other updates instantly. The header shows which replica each WebSocket is connected to, and the activity log shows which replica made each change.

## API

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/auth/register` | – | Create account |
| POST | `/auth/login` | – | Returns access + refresh token |
| POST | `/auth/refresh` | refresh token | Rotate: old refresh token dies, new pair issued |
| POST | `/auth/logout` | refresh token | Revoke the whole session |
| GET | `/auth/me` | access | Current user |
| GET | `/events` | – | List events with availability |
| POST | `/events` | admin | Create event (`rows` × `seats_per_row`) |
| GET | `/events/{id}/seats` | optional | Seat map (`mine` flag if logged in) |
| POST | `/events/{id}/holds` | access | Hold specific seats (all or nothing) |
| POST | `/events/{id}/holds/auto` | access | Hold best N available (`SKIP LOCKED`) |
| POST | `/events/{id}/holds/release` | access | Release your holds |
| POST | `/events/{id}/bookings` | access + `Idempotency-Key` | Book seats |
| GET | `/me/bookings` | access | Your bookings |
| WS | `/ws/events/{id}` | – | Live seat updates |
| POST | `/demo/...` | access | **Intentionally broken** endpoints for the demo (only when `DEMO_ENDPOINTS=true`) |

## Project layout

```
docker-compose.yml          db, redis, app1-3, nginx
db/init.sql                 schema + CHECK/UNIQUE invariants
nginx/nginx.conf            load balancing + WebSocket proxying
backend/
  Dockerfile
  app/
    main.py                 startup, sweeper loop, health check
    booking.py              ★ all the concurrency-critical SQL
    idempotency.py          Idempotency-Key handling
    security.py             bcrypt, JWT, auth dependencies
    pubsub.py               Redis pub/sub <-> WebSocket fan-out
    routers/                auth, events/bookings, ws, demo
  static/index.html         seat-map UI (plain HTML/JS)
tests/                      pytest suite (black-box, through nginx)
scripts/race_demo.py        naive vs constrained vs fixed
docs/WALKTHROUGH.md         read the code in this order
docs/INTERVIEW_QA.md        questions you should be able to answer
```

## Common commands

```powershell
docker compose ps                         # what's running
docker compose logs -f app1 app2 app3     # follow app logs
docker compose exec db psql -U booking    # SQL shell into Postgres
docker compose up -d --build              # rebuild after code changes
docker compose down                       # stop (keeps data)
docker compose down -v                    # stop AND wipe the database (re-runs init.sql)
```

## Configuration

Environment variables, read by [backend/app/config.py](backend/app/config.py). Most are set in `docker-compose.yml`. `JWT_SECRET`, `ADMIN_EMAIL` and `ADMIN_PASSWORD` can also be overridden from your shell or a `.env` file.

| Variable | Default | Meaning |
|---|---|---|
| `JWT_SECRET` | dev value | **Change for anything non-local** |
| `ADMIN_EMAIL` / `ADMIN_PASSWORD` | admin@example.com / admin-password | Seeded admin account |
| `HOLD_TTL_SECONDS` | 120 | How long a hold lasts |
| `SWEEPER_INTERVAL_SECONDS` | 1 (compose) | How often expired holds are released |
| `DEMO_ENDPOINTS` | true (compose) | Mounts the deliberately broken `/demo` endpoints |
| `BCRYPT_ROUNDS` | 10 (compose) | Password hashing cost |
