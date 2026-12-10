# Walkthrough: read the code in this order

Each step says which file to read, what to look for, and something to **try yourself** so you can see it working, not just read about it. Plan for about 3–4 hours in total. Steps 2 and 3 matter most.

Have the stack running first: `docker compose up -d --build`.

---

## Step 1: The big picture (15 min)

**Read:** [README.md](../README.md), then [docker-compose.yml](../docker-compose.yml) and [nginx/nginx.conf](../nginx/nginx.conf).

**Look for:**
- Five kinds of container: `db`, `redis`, three identical `app` containers, and `nginx`.
- Only Nginx exposes a port (8080). The apps, Postgres and Redis can only be reached from inside Docker's network.
- `upstream booking_api` lists the three apps. Nginx sends requests to them in turn (round robin).
- The `zone booking_api 64k;` line. Nginx runs several worker processes, and without a shared zone each keeps its own round-robin counter, so nearly every new connection went to app1. That was a real bug found while building this project (see the Q&A).

**Try it:**
```powershell
1..6 | % { (Invoke-WebRequest http://localhost:8080/health).Content }
```
You should see app1, app2, app3, app1, app2, app3.

---

## Step 2: The schema and its invariants (30 min)

**Read:** [db/init.sql](../db/init.sql)

**Look for:**
- `seats.status` is one of `available` / `held` / `booked`.
- `seat_state_consistent`: a CHECK that ties the owner columns to the status, so a seat can't be "booked" with nobody owning it.
- `seats_sold_within_capacity`: `seats_sold` can never exceed `total_seats`.
- `one_booking_per_seat`: a UNIQUE constraint, so a seat can't appear in two bookings.
- `version` on seats: incremented on every change and used by the live seat map.

**Try it.** Open a SQL shell with `docker compose exec db psql -U booking` and run:
```sql
SELECT id, name, total_seats, seats_sold FROM events ORDER BY id DESC LIMIT 3;
-- pick an event id, then try to break the invariant:
UPDATE events SET seats_sold = total_seats + 1 WHERE id = <id>;
-- ERROR: new row for relation "events" violates check constraint "seats_sold_within_capacity"
```
No application code is involved. The database itself refuses the write.

---

## Step 3: How overselling is prevented (60 min, the most important step)

**Read:** [backend/app/booking.py](../backend/app/booking.py) from top to bottom, then the broken version in [backend/app/routers/demo.py](../backend/app/routers/demo.py).

**The key idea.** Compare the two approaches:

```
NAIVE (broken)                          FIXED
--------------                          -----
SELECT status FROM seats WHERE id=1     UPDATE seats SET status='booked', ...
  -> 'available'                         WHERE id=1 AND status='available'
(do some work)                           RETURNING id
UPDATE seats SET status='booked'        -> 1 row  = you won
  WHERE id=1                            -> 0 rows = someone beat you (409)
```

In the naive version, all 40 buyers run the SELECT before any of them runs the UPDATE, so all 40 see "available". In the fixed version, the check and the write are **one statement**. Postgres puts a row lock on seat 1. The other 39 queue up. As each one gets the lock, Postgres **re-checks the WHERE clause against the latest row** (now `booked`), finds no match, and updates 0 rows.

**Try it yourself: watch a row lock happen.** Open **two** terminals, both running `docker compose exec db psql -U booking`. Pick an available seat id:
```sql
SELECT id FROM seats WHERE status = 'available' ORDER BY id DESC LIMIT 1;
```

| Terminal A | Terminal B |
|---|---|
| `BEGIN;` | |
| `UPDATE seats SET status='booked', booked_by=1 WHERE id=<seat> AND status='available';` → `UPDATE 1` | |
| | `UPDATE seats SET status='booked', booked_by=1 WHERE id=<seat> AND status='available';` → **hangs** (waiting for A's lock) |
| `COMMIT;` | → `UPDATE 0` (the re-check saw 'booked') |

That's the entire overselling fix, done by hand.

**Try it: SKIP LOCKED.** Use an event that still has free seats:

| Terminal A | Terminal B |
|---|---|
| `BEGIN;` | `BEGIN;` |
| `SELECT id FROM seats WHERE event_id=<e> AND status='available' ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED;` → seat **X** | |
| | same query → seat **X+1** (it skipped A's locked row, no waiting) |
| | same query **without** `SKIP LOCKED` → hangs on X |
| `ROLLBACK;` | `ROLLBACK;` |

Also try `FOR UPDATE NOWAIT` in B. It fails straight away with an error instead of waiting or skipping.

**Also notice in booking.py:**
- `_lock_in_id_order`: why multi-seat requests lock seats in ascending id order (deadlock prevention).
- `hold_best_available` uses SKIP LOCKED so 40 buyers asking for "any seat" don't all queue on seat A1.
- `sweep_expired_holds` uses SKIP LOCKED so three replicas sweeping at once split the work.

**Run:** `.\.venv\Scripts\python.exe scripts\race_demo.py`, then read [tests/test_race.py](../tests/test_race.py) and [tests/test_naive_race.py](../tests/test_naive_race.py).

---

## Step 4: The booking endpoint and idempotency (30 min)

**Read:** [backend/app/idempotency.py](../backend/app/idempotency.py), then `create_booking` in [backend/app/routers/events.py](../backend/app/routers/events.py).

**Look for:**
- The client sends `Idempotency-Key: <uuid>`, one per click of "Buy".
- `INSERT ... ON CONFLICT DO NOTHING` claims the key. Two concurrent copies: the second **waits** for the first to commit, then sees the conflict and replays the stored response.
- Claiming the key, booking and storing the response all happen in **one transaction**. If the server crashes halfway, everything rolls back, including the key, so a retry starts clean.
- The nested `async with conn.transaction()` is a **SAVEPOINT**. A 409 undoes the booking attempt but keeps the key, so retrying gives the same 409.
- The request body is hashed. Reusing a key for a *different* request returns 422.

**Try it:** read [tests/test_idempotency.py](../tests/test_idempotency.py) and run `pytest tests/test_idempotency.py -v`.

---

## Step 5: Auth with refresh rotation (30 min)

**Read:** [backend/app/security.py](../backend/app/security.py), then [backend/app/routers/auth.py](../backend/app/routers/auth.py).

**Look for:**
- bcrypt runs in a thread (`asyncio.to_thread`) because it's deliberately slow and would otherwise freeze the event loop for every user.
- `decode_token` pins the algorithm and checks the `type` claim, so a refresh token can't be used as an access token.
- In `/auth/refresh`, the rotation is the **same atomic-UPDATE pattern** as booking: `UPDATE ... SET used_at = now() WHERE jti = $1 AND used_at IS NULL`. Only one concurrent refresh can win.
- Reuse detection: if an already-used token comes back, someone copied it, so the whole token family is revoked.

**Try it:** at http://localhost:8080/docs, log in, call `/auth/refresh` with the refresh token, then call it again with the *same* token. You'll get `401 ... reuse detected`.

---

## Step 6: Live seat maps across replicas (30 min)

**Read:** [backend/app/pubsub.py](../backend/app/pubsub.py), [backend/app/routers/ws.py](../backend/app/routers/ws.py), then the WebSocket part of [backend/static/index.html](../backend/static/index.html) (`connectWs`, `applySeatUpdate`).

**Look for:**
- The problem: your browser's WebSocket is on app1, but the booking happened on app3.
- After commit, the replica that made the change publishes to Redis channel `seats:<event_id>`. All replicas subscribe to `seats:*` and forward the message to their own sockets.
- Publishing happens **after** commit, so browsers never see a change that later rolls back.
- On connect, the socket is registered **before** the snapshot is taken, and the browser ignores updates with an older `version`.

**Try it:** two browser windows on http://localhost:8080 with the same event selected. The header shows "live via appN". Get them on different replicas by refreshing one until they differ, then book in one and watch the other.

---

## Step 7: Startup and background work (15 min)

**Read:** [backend/app/main.py](../backend/app/main.py)

**Look for:**
- `lifespan`: DB pool, Redis subscriber, admin seeding (`ON CONFLICT DO NOTHING`, because all three replicas run it at the same time), sweeper task.
- The `X-Served-By` middleware.
- `/health`, which Docker uses to decide when a replica is ready before Nginx starts.

---

## Step 8: Change something and break it on purpose (the best way to learn)

Each experiment below should make a test fail. If you understand *why* it fails, you understand the project. Rebuild with `docker compose up -d --build`, then run `pytest`. Undo each change afterwards.

1. In `booking.py` → `book_seats`, delete `AND {_CLAIMABLE}` from the UPDATE. Which tests fail? Which constraint catches it?
2. In `hold_best_available`, remove `SKIP LOCKED`. The test still passes. Why? Is it slower? (It is correct but serialised. Think about what happens with 10,000 buyers.)
3. In `_lock_in_id_order`, change `ORDER BY id` to `ORDER BY random()` and run `test_overlapping_multi_seat_bookings...` a few times. Check `docker compose logs app1 | Select-String deadlock`.
4. In `nginx.conf`, remove the `zone` line and run `docker compose restart nginx`. Then rerun the `/health` loop from Step 1. Where do the requests go now?
5. In `routers/events.py`, move `await broadcaster.publish(...)` inside the transaction. What could a browser see that it shouldn't?
