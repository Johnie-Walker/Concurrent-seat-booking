"""Seat holds and bookings. THIS FILE IS THE HEART OF THE PROJECT.

How overselling is prevented (three layers):

1. Conditional atomic UPDATE (main mechanism)
       UPDATE seats SET status = 'booked' ... WHERE id = $1 AND status = 'available'
   The check ("is it available?") and the write happen in ONE statement.
   If 40 transactions run it at once on the same row, Postgres makes them
   queue on the row lock. The first one wins. When each of the others gets the
   lock, Postgres re-checks the WHERE clause against the *new* row
   (status is now 'booked'), so it matches 0 rows -> we return 409.
   Contrast with the naive "SELECT status, then UPDATE" (see demo.py), where
   everyone reads 'available' before anyone writes.

2. SELECT ... FOR UPDATE SKIP LOCKED (auto-assign "best available")
   When a buyer asks for "any N seats", we don't want 40 buyers all fighting
   over seat A1. SKIP LOCKED makes each transaction skip rows another
   transaction has locked, so concurrent buyers each grab *different* seats
   without waiting on each other.

3. CHECK / UNIQUE constraints (db/init.sql)
   seats_sold <= total_seats, one booking per seat, status/owner consistency.
   If application code is ever wrong, Postgres refuses to commit.

All functions here expect to be called inside a transaction
(`async with conn.transaction():`) so either everything happens or nothing.
"""

import asyncpg

from .config import settings

# A held seat whose hold has expired counts as available, even before the
# background sweeper gets round to resetting it.
_CLAIMABLE = """(
    status = 'available'
    OR (status = 'held' AND (held_by = $3 OR hold_expires_at <= now()))
)"""

_SEAT_COLUMNS = "id, row_label, seat_number, status, version"


class SeatsUnavailable(Exception):
    def __init__(self, unavailable_ids: list[int]):
        self.unavailable_ids = unavailable_ids
        super().__init__(f"Seats unavailable: {unavailable_ids}")


def seat_to_dict(row: asyncpg.Record, include_mine: bool = False) -> dict:
    data = {
        "id": row["id"],
        "row": row["row_label"],
        "number": row["seat_number"],
        "label": f"{row['row_label']}{row['seat_number']}",
        "status": row["status"],
        "version": row["version"],
    }
    if include_mine:
        data["mine"] = bool(row["mine"])
    return data


async def _lock_in_id_order(conn: asyncpg.Connection, event_id: int, seat_ids: list[int]) -> None:
    """Lock several rows in a fixed (id) order to prevent deadlocks.

    Buyer X wants seats [5, 6] and buyer Y wants [6, 5]. If X locks 5 and Y
    locks 6, each then waits for the other forever (deadlock). If everyone
    locks in ascending id order, that can't happen. Only needed when a
    request touches more than one seat.
    """
    if len(seat_ids) > 1:
        await conn.execute(
            "SELECT id FROM seats WHERE event_id = $1 AND id = ANY($2::bigint[]) ORDER BY id FOR UPDATE",
            event_id,
            seat_ids,
        )


# --------------------------------------------------------------------------
# Holds (temporary reservation while the buyer "pays")
# --------------------------------------------------------------------------


async def hold_seats(
    conn: asyncpg.Connection, event_id: int, user_id: int, seat_ids: list[int], hold_seconds: int
) -> list[asyncpg.Record]:
    """Hold specific seats, all or nothing."""
    seat_ids = sorted(set(seat_ids))
    await _lock_in_id_order(conn, event_id, seat_ids)
    rows = await conn.fetch(
        f"""
        UPDATE seats
           SET status = 'held',
               held_by = $3,
               hold_expires_at = now() + make_interval(secs => $4),
               version = version + 1,
               updated_at = now()
         WHERE event_id = $1
           AND id = ANY($2::bigint[])
           AND {_CLAIMABLE}
        RETURNING {_SEAT_COLUMNS}, hold_expires_at
        """,
        event_id,
        seat_ids,
        user_id,
        float(hold_seconds),
    )
    if len(rows) != len(seat_ids):
        got = {r["id"] for r in rows}
        # Raising inside `async with conn.transaction()` rolls back the seats
        # we did manage to hold, so it really is all or nothing.
        raise SeatsUnavailable([s for s in seat_ids if s not in got])
    return rows


async def hold_best_available(
    conn: asyncpg.Connection, event_id: int, user_id: int, quantity: int, hold_seconds: int
) -> list[asyncpg.Record]:
    """Hold any `quantity` free seats using FOR UPDATE SKIP LOCKED.

    The inner SELECT picks free seats and locks them. SKIP LOCKED means "if
    another transaction is busy with this row, don't wait for it, take the
    next one". 40 concurrent buyers therefore get 40 different seats, no
    queueing. (Trade-off: a seat locked by a transaction that later rolls back
    is skipped, so a buyer can occasionally get a 409 while a seat is
    momentarily locked. For "any seat" that's acceptable.)
    """
    rows = await conn.fetch(
        f"""
        WITH picked AS (
            SELECT id
              FROM seats
             WHERE event_id = $1
               AND (status = 'available' OR (status = 'held' AND hold_expires_at <= now()))
             ORDER BY row_label, seat_number
             LIMIT $2
               FOR UPDATE SKIP LOCKED
        )
        UPDATE seats s
           SET status = 'held',
               held_by = $3,
               hold_expires_at = now() + make_interval(secs => $4),
               version = s.version + 1,
               updated_at = now()
          FROM picked
         WHERE s.id = picked.id
        RETURNING s.id, s.row_label, s.seat_number, s.status, s.version, s.hold_expires_at
        """,
        event_id,
        quantity,
        user_id,
        float(hold_seconds),
    )
    if len(rows) < quantity:
        raise SeatsUnavailable([])
    return rows


async def release_holds(
    conn: asyncpg.Connection, event_id: int, user_id: int, seat_ids: list[int]
) -> list[asyncpg.Record]:
    """Give back seats this user is holding. Seats held by others are untouched."""
    seat_ids = sorted(set(seat_ids))
    await _lock_in_id_order(conn, event_id, seat_ids)
    return await conn.fetch(
        f"""
        UPDATE seats
           SET status = 'available', held_by = NULL, hold_expires_at = NULL,
               version = version + 1, updated_at = now()
         WHERE event_id = $1 AND id = ANY($2::bigint[])
           AND status = 'held' AND held_by = $3
        RETURNING {_SEAT_COLUMNS}
        """,
        event_id,
        seat_ids,
        user_id,
    )


# --------------------------------------------------------------------------
# Booking (final purchase)
# --------------------------------------------------------------------------


async def book_seats(conn: asyncpg.Connection, event_id: int, user_id: int, seat_ids: list[int]) -> dict:
    """Book seats that are free or held by this user. All or nothing."""
    seat_ids = sorted(set(seat_ids))
    await _lock_in_id_order(conn, event_id, seat_ids)

    # Layer 1: the conditional atomic UPDATE. For a single seat this
    # statement alone is what guarantees exactly one winner.
    rows = await conn.fetch(
        f"""
        UPDATE seats
           SET status = 'booked',
               booked_by = $3,
               held_by = NULL,
               hold_expires_at = NULL,
               version = version + 1,
               updated_at = now()
         WHERE event_id = $1
           AND id = ANY($2::bigint[])
           AND {_CLAIMABLE}
        RETURNING {_SEAT_COLUMNS}
        """,
        event_id,
        seat_ids,
        user_id,
    )
    if len(rows) != len(seat_ids):
        got = {r["id"] for r in rows}
        raise SeatsUnavailable([s for s in seat_ids if s not in got])

    # Layer 3 backstop: CHECK (seats_sold <= total_seats) rejects this if
    # somehow more seats were sold than exist.
    await conn.execute(
        "UPDATE events SET seats_sold = seats_sold + $2 WHERE id = $1",
        event_id,
        len(rows),
    )
    booking = await conn.fetchrow(
        "INSERT INTO bookings (user_id, event_id) VALUES ($1, $2) RETURNING id, created_at",
        user_id,
        event_id,
    )
    # Layer 3 backstop: UNIQUE (seat_id) - a seat can be in only one booking.
    await conn.executemany(
        "INSERT INTO booking_seats (booking_id, seat_id) VALUES ($1, $2)",
        [(booking["id"], r["id"]) for r in rows],
    )
    return {
        "booking_id": booking["id"],
        "event_id": event_id,
        "created_at": booking["created_at"].isoformat(),
        "seats": [seat_to_dict(r) for r in rows],
    }


# --------------------------------------------------------------------------
# Reads
# --------------------------------------------------------------------------


async def event_exists(conn: asyncpg.Connection, event_id: int) -> bool:
    return bool(await conn.fetchval("SELECT EXISTS (SELECT 1 FROM events WHERE id = $1)", event_id))


async def seat_map(conn: asyncpg.Connection, event_id: int, user_id: int | None = None) -> list[dict]:
    rows = await conn.fetch(
        """
        SELECT id, row_label, seat_number, version,
               CASE WHEN status = 'held' AND hold_expires_at <= now() THEN 'available'
                    ELSE status END AS status,
               COALESCE(
                   (status = 'held' AND held_by = $2 AND hold_expires_at > now())
                   OR (status = 'booked' AND booked_by = $2),
                   false) AS mine
          FROM seats
         WHERE event_id = $1
         ORDER BY row_label, seat_number
        """,
        event_id,
        user_id,
    )
    return [seat_to_dict(r, include_mine=True) for r in rows]


# --------------------------------------------------------------------------
# Background maintenance
# --------------------------------------------------------------------------


async def sweep_expired_holds(conn: asyncpg.Connection, batch_size: int = 500) -> list[asyncpg.Record]:
    """Reset expired holds to 'available'.

    Every replica runs this loop. SKIP LOCKED means two replicas sweeping at
    the same moment split the work instead of blocking each other, and no
    row is processed twice.
    """
    return await conn.fetch(
        f"""
        WITH expired AS (
            SELECT id FROM seats
             WHERE status = 'held' AND hold_expires_at <= now()
             ORDER BY id
             LIMIT $1
               FOR UPDATE SKIP LOCKED
        )
        UPDATE seats s
           SET status = 'available', held_by = NULL, hold_expires_at = NULL,
               version = s.version + 1, updated_at = now()
          FROM expired
         WHERE s.id = expired.id
        RETURNING s.event_id, s.id, s.row_label, s.seat_number, s.status, s.version
        """,
        batch_size,
    )


def hold_duration(requested: int | None) -> int:
    return requested if requested is not None else settings.hold_ttl_seconds
