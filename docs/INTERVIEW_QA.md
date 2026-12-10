# Interview Q&A

Questions an interviewer is likely to ask about this project, with answers you should be able to give **in your own words**. Don't memorise them. Make sure you could explain each one on a whiteboard. The ★ questions are the ones you're almost certain to get.

---

## 1. Overselling and concurrency

### ★ What is the race condition, exactly?
"Check-then-act". The naive code reads the seat (`SELECT status` → available), does some work, then writes (`UPDATE ... SET status='booked'`). Between the read and the write, other requests read the same "available" value. With 40 concurrent buyers, all 40 read "available" before any of them writes, so all 40 are told they got the seat. My demo script reproduces this: one seat, 40 confirmations.

### ★ How did you fix it?
I made the check and the write a single atomic statement:
```sql
UPDATE seats SET status = 'booked', booked_by = $user
 WHERE id = $seat AND status = 'available'
RETURNING id;
```
If it returns a row, you won. If it returns nothing, someone beat you, and the API returns 409 Conflict.

### ★ Why is that single UPDATE safe when 40 run at the same time?
Postgres takes a **row-level lock** on the row being updated. The first transaction gets it and the other 39 wait in line. Under READ COMMITTED (Postgres's default isolation level), when a waiting transaction finally gets the lock, Postgres **re-evaluates the WHERE clause against the newest committed version of the row**. The row now says `booked`, so `status = 'available'` is false and that UPDATE affects 0 rows. Exactly one winner, with no explicit locking code in the application.

### What's the difference between `FOR UPDATE`, `FOR UPDATE NOWAIT` and `FOR UPDATE SKIP LOCKED`?
All three lock the selected rows until the transaction ends. They differ in what happens when a row is **already** locked by someone else:
- `FOR UPDATE`: **wait** until it's released.
- `NOWAIT`: **fail immediately** with an error.
- `SKIP LOCKED`: **pretend the row isn't there** and move on to the next one.

### ★ Where did you use SKIP LOCKED and why?
1. **"Hold best available N seats".** If 40 people each want "any seat", plain `FOR UPDATE` would make them all queue on the same first free seat. With SKIP LOCKED, each transaction grabs a different free seat in parallel. My test: 40 buyers, 10 seats → exactly 10 succeed, all 10 seats distinct, 30 get 409.
2. **The hold-expiry sweeper.** All three replicas run it. SKIP LOCKED means they split the expired rows instead of blocking each other or processing a row twice. It's the standard "Postgres as a job queue" pattern.

**Trade-off:** SKIP LOCKED gives you "some" rows, not "the" rows. It's right when any row will do, and wrong when the user picked a specific seat. For a specific seat I use the conditional UPDATE.

### ★ If the UPDATE already prevents overselling, why do you need CHECK constraints?
Defence in depth. The UPDATE is correct *today*, but code changes. Someone might add a new endpoint, an admin script or a bug fix that forgets the `WHERE status = 'available'`. The constraints (`seats_sold <= total_seats`, `UNIQUE(seat_id)` on booking_seats, and status/owner consistency) are enforced by the database on **every** write, from any code path. My demo shows it: the same broken naive code, writing to the constrained tables, produces exactly 1 winner because 39 transactions fail on `seats_sold_within_capacity`.

The cost is that the constraint only fires at write time, after the slow work. In a real system that might be after a payment was attempted. That's why it's the backstop, not the main mechanism.

### Why not just use SERIALIZABLE isolation?
It would also prevent the anomaly. But Postgres implements it optimistically: conflicting transactions are aborted with serialization errors, and the application must **retry** them. On a "hot" row like a popular seat, most of 40 transactions would abort and retry, which wastes work and needs retry logic everywhere. The conditional UPDATE does the same job in READ COMMITTED with no retries.

### Optimistic vs pessimistic locking: which is this?
The conditional UPDATE is close to **optimistic concurrency** ("write only if the state is still what I expect"). It's similar to `WHERE version = $expected`, which my `version` column would also support. `SELECT ... FOR UPDATE` is **pessimistic** (lock first, then decide). I use the pessimistic form for multi-seat requests, to lock rows in a fixed order.

### ★ Could you get a deadlock? How did you prevent it?
Yes, with multi-seat bookings. If buyer X wants seats [5, 6] and buyer Y wants [6, 5], X might lock 5 while Y locks 6. Then each waits for the other forever. Postgres detects that and kills one of them with an error. To prevent it, every multi-seat request first locks its rows in **ascending id order** (`SELECT ... ORDER BY id FOR UPDATE`). If everyone acquires locks in the same order, a cycle can't form. A test fires 30 overlapping 3-seat bookings in random order and asserts no 500s.

### Why not a Redis lock (e.g. Redlock)?
The database is the source of truth, and it already has correct, transactional row locks. A distributed lock adds failure modes. For example, the lock can expire while a slow process still thinks it holds it (a GC pause or a network partition), and then two processes write. That leaves you needing a database-level guard anyway. One correct mechanism in the place where the data lives is simpler.

### What happens with 10,000 buyers on one seat instead of 40?
It's still correct, but they all queue on one row lock, and each holds a DB connection while waiting. The bottleneck becomes connections, not correctness. Real ticketing sites add a **virtual waiting room / queue** in front, rate limiting, and a fast pre-check (e.g. a Redis counter of remaining seats) to reject most requests before they reach Postgres.

### How do holds expire?
Two ways:
1. **Lazily.** Every claim query treats `status = 'held' AND hold_expires_at <= now()` as available, so an expired hold never blocks a buyer, even if the sweeper hasn't run yet.
2. **Actively.** The sweeper resets expired holds to `available` and broadcasts the change, so the live seat maps update.

---

## 2. Idempotency

### ★ What problem do idempotency keys solve?
A client sends "book seat A1". The server books it, but the response is lost (timeout, mobile network drop). The client can't tell whether it worked, so it retries. Without protection, a seat purchase could happen twice. With an `Idempotency-Key`, which the client generates once per click and reuses on retries, the server recognises the retry and returns the **original** response instead of acting again.

### ★ How does it work when two copies of the same request arrive at the same time on different replicas?
Both run `INSERT INTO idempotency_keys (user_id, key, ...) ON CONFLICT DO NOTHING`. The primary key means only one INSERT can succeed. In Postgres, the second INSERT **blocks** until the first transaction commits, then sees the conflict, inserts nothing, and reads the stored response. A test sends 10 identical requests at once: 1 booking, 10 identical 201 responses, 9 marked `Idempotent-Replayed: true`.

### Why is the key stored in the same transaction as the booking?
So they succeed or fail together. If the server crashes halfway through a booking, the whole transaction rolls back, including the key, so the client's retry runs fresh. If the key were stored separately, a crash could leave a key saying "done" with no booking, or a booking with no key.

### What if the same key is sent with a different request body?
I store a SHA-256 hash of the request. If a key is reused with a different body, that's a client bug, so I return 422 instead of silently returning the old response.

### Do you store failed responses too?
Business failures, yes. If the seat was taken (409), a retry returns the same 409. I use a **savepoint**, `async with conn.transaction()` nested inside the outer transaction. That rolls back just the booking attempt while keeping the key row. Unexpected errors (500s) roll back everything, so the client can retry.

### Why are keys scoped per user?
So user A can't collide with, or read, user B's responses by guessing a key. The primary key is `(user_id, idempotency_key)`.

---

## 3. Authentication (JWT)

### ★ Why both access and refresh tokens?
An **access token** is sent on every request. If it leaks, it's dangerous, so it lives only 15 minutes. It's a signed JWT, so any replica can verify it without a database lookup, which keeps the apps stateless. A **refresh token** is long-lived (7 days) but only ever sent to `/auth/refresh`. Its id is stored in the database, so it *can* be revoked.

### ★ What is refresh token rotation and reuse detection?
Every time you use a refresh token you get a **new** one, and the old one becomes invalid (single use). If an old, already-used token is presented again, either an attacker stole a copy or the client is buggy. We can't tell which party is the real user, so we **revoke the whole token family** (every token from that login), and both have to log in again. The "mark as used" step is the same atomic `UPDATE ... WHERE used_at IS NULL` pattern as booking, so two concurrent refreshes can't both succeed (tested).

### Can you revoke an access token?
Not in this design. That's the trade-off of stateless JWTs. Logout revokes the refresh family, so the session dies within at most 15 minutes. If instant revocation were required, I'd keep a small denylist of `jti`s in Redis until each token expires.

### Security details you might be asked about
- **Algorithm pinning:** `jwt.decode(..., algorithms=["HS256"])`. Never trust the token's own `alg` header (the classic `alg: none` attack).
- **Token type claim:** stops a refresh token being used as an access token, and vice versa.
- **bcrypt** in a thread, because it's slow on purpose and would block the async event loop.
- **Same error for "no such email" and "wrong password"**, plus a dummy hash check, so attackers can't enumerate accounts by message or timing.
- **HS256 vs RS256:** with HS256, every service that verifies tokens holds the signing secret. With RS256, only the auth service holds the private key. For multiple independent services, RS256 is better.
- **Storage:** the demo UI keeps tokens in localStorage, which any XSS can read. In production I'd put the refresh token in an `httpOnly`, `Secure`, `SameSite` cookie.

---

## 4. Live seat maps (WebSockets + Redis)

### ★ Why do you need Redis for WebSockets?
Each WebSocket is a long-lived connection to **one** replica. If my browser is connected to app1 and someone books through app3, app1 doesn't know. After committing, every replica **publishes** the change to a Redis channel (`seats:<event_id>`). Every replica **subscribes** and forwards messages to its own connected browsers. A test opens 3 sockets (one per replica), books on one replica, and asserts all 3 receive the update.

### Why publish after commit, not before?
If I published inside the transaction and it then rolled back, browsers would show a seat as booked when it isn't. Publishing after commit guarantees browsers only see real changes.

### Redis pub/sub is fire-and-forget. What if a message is lost?
It can be lost, for example if a replica's subscriber is briefly disconnected. Two mitigations in the project:
- On every (re)connect, the browser gets a **fresh snapshot** from the database.
- Each seat has a **version** number, so out-of-order messages can't overwrite newer state.

Stronger options: Redis Streams (persistent, with replay), or the **transactional outbox** pattern. Write the event to an `outbox` table in the same transaction as the booking, and have a separate publisher read and publish it. That closes the gap where the process crashes after commit but before publishing.

### Why the version number?
Ordering. A browser connects, and its snapshot query starts. Meanwhile a booking commits and its update is delivered *before* the (older) snapshot. Without versions, the stale snapshot would overwrite the newer update. With versions, the browser keeps whichever is newer.

---

## 5. Nginx, replicas and scaling

### ★ Why are the replicas "stateless", and why does it matter?
No replica keeps anything important in memory. Seats, users and tokens are in Postgres, and cross-replica messaging goes through Redis. Any request can therefore go to any replica, you don't need sticky sessions, and you scale by adding containers.

### What did Nginx need for WebSockets?
WebSockets start as an HTTP request with `Upgrade: websocket`. Nginx must forward that header and `Connection: upgrade` (via `map $http_upgrade`), use HTTP/1.1, and allow long read timeouts, otherwise idle sockets are cut after 60 seconds.

### ★ Tell me about a bug you found
When I first checked load balancing, **every** request went to app1. Nginx runs several worker processes, and by default each keeps its **own** round-robin counter. Each new connection went to a different worker, and each worker started at app1. Adding `zone booking_api 64k;` puts the counter in shared memory, and requests then cycle app1 → app2 → app3. It's a good example of why you verify assumptions: the config looked right, and only measurement showed it wasn't.

### Does Nginx retry a failed POST on another replica?
Not by default (since 1.9.13). Nginx only retries non-idempotent requests if you configure it to. That's correct, because retrying a POST could double-book. Retries are the client's job, made safe by idempotency keys.

### Database connections with 3 replicas?
Each replica has an asyncpg pool of up to 20 connections, so 60 in total, under Postgres's default limit of 100. With many more replicas, I'd put **PgBouncer** in front of Postgres.

---

## 6. Testing

### ★ How do you know your tests actually test concurrency?
1. They're **black-box**. They call the real stack through Nginx, so 40 requests really run in parallel on three separate processes. The test asserts all three replicas served requests.
2. There's a **control test**: the same race against the deliberately broken naive endpoint *must* oversell. If it didn't, the test setup wouldn't be creating real concurrency, and the "exactly one winner" result would prove nothing.

### What's in the suite?
27 tests: 40 buyers × 1 seat; 40 buyers × 10 seats with SKIP LOCKED; overlapping multi-seat bookings (deadlock check); all-or-nothing holds; hold expiry; idempotency (retry, 10 concurrent duplicates, mismatched body, replayed 409, per-user scope); auth (rotation, reuse detection, concurrent refresh, token-type confusion, tampering, logout, admin-only); WebSocket fan-out across replicas; sweeper broadcast.

### Is a race test flaky?
A *passing* concurrency test can pass by luck, because there happened to be no overlap. That's why the naive control test matters, and why I ran the suite repeatedly. The naive endpoint has a 50 ms artificial "work" window to make the race reliably reproducible. Real code has that window too (payment calls, network), just less predictably.

---

## 7. "What would you improve?"
Good answers show you know the limits of your own project:
- **Payments:** hold → payment intent → book on payment success, with webhooks and the outbox pattern.
- **Transactional outbox** for seat updates (see section 4).
- **Migrations** with Alembic instead of a single `init.sql`.
- **Rate limiting** per user/IP (e.g. in Nginx or a Redis token bucket), plus a waiting room for big on-sales.
- **Observability:** metrics (409 rate, lock wait time, p99 latency), tracing, and structured logs.
- **Auth hardening:** httpOnly cookies, RS256, a short grace period for concurrent refreshes from the same legitimate client.
- **Cancellations and refunds**, which would need `one_booking_per_seat` to become a partial unique index over active bookings only.
