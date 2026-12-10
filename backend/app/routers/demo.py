"""DELIBERATELY BROKEN booking code, used by scripts/race_demo.py and the tests.

Only mounted when DEMO_ENDPOINTS=true. Never use this pattern for real.

/book-naive              check-then-act with no protection at all. Under
                         concurrency, many buyers "win" the same seat.
/book-naive-constrained  same broken app code, but writes to the real
                         tables, so the database CHECK/UNIQUE constraints
                         stop it. Shows why constraints are the safety net.
"""

import asyncio

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, status

from .. import db
from ..config import settings
from ..security import CurrentUser, current_user

router = APIRouter(prefix="/demo", tags=["demo (intentionally broken)"])


async def _read_status(conn, event_id: int, seat_id: int) -> str:
    seat_status = await conn.fetchval("SELECT status FROM seats WHERE id = $1 AND event_id = $2", seat_id, event_id)
    if seat_status is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Seat not found")
    return seat_status


@router.post("/events/{event_id}/seats/{seat_id}/book-naive")
async def book_naive(event_id: int, seat_id: int, user: CurrentUser = Depends(current_user)):
    async with db.pool().acquire() as conn:
        # 1. CHECK: is the seat free?
        if await _read_status(conn, event_id, seat_id) != "available":
            raise HTTPException(status.HTTP_409_CONFLICT, "Seat already booked")

        # Any real work (payment API call, etc.) widens the gap between check
        # and act. All 40 buyers pass step 1 before any of them reach step 2.
        await asyncio.sleep(settings.demo_race_window_ms / 1000)

        # 2. ACT: book it. No WHERE status = 'available', so nothing stops a
        # second, third, ... fortieth buyer overwriting the first.
        await conn.execute(
            "UPDATE seats SET status = 'booked', booked_by = $1, version = version + 1 WHERE id = $2",
            user.id,
            seat_id,
        )
        await conn.execute(
            "INSERT INTO naive_bookings (user_id, event_id, seat_id, replica) VALUES ($1, $2, $3, $4)",
            user.id,
            event_id,
            seat_id,
            settings.replica_id,
        )
    return {"result": "booked", "seat_id": seat_id, "replica": settings.replica_id}


@router.post("/events/{event_id}/seats/{seat_id}/book-naive-constrained")
async def book_naive_constrained(event_id: int, seat_id: int, user: CurrentUser = Depends(current_user)):
    async with db.pool().acquire() as conn:
        try:
            async with conn.transaction():
                if await _read_status(conn, event_id, seat_id) != "available":
                    raise HTTPException(status.HTTP_409_CONFLICT, "Seat already booked")
                await asyncio.sleep(settings.demo_race_window_ms / 1000)

                # Same broken logic, but this write hits
                # CHECK (seats_sold BETWEEN 0 AND total_seats).
                await conn.execute("UPDATE events SET seats_sold = seats_sold + 1 WHERE id = $1", event_id)
                await conn.execute(
                    "UPDATE seats SET status = 'booked', booked_by = $1, version = version + 1 WHERE id = $2",
                    user.id,
                    seat_id,
                )
                booking_id = await conn.fetchval(
                    "INSERT INTO bookings (user_id, event_id) VALUES ($1, $2) RETURNING id", user.id, event_id
                )
                # ...and this one hits UNIQUE (seat_id).
                await conn.execute(
                    "INSERT INTO booking_seats (booking_id, seat_id) VALUES ($1, $2)", booking_id, seat_id
                )
        except (asyncpg.CheckViolationError, asyncpg.UniqueViolationError) as exc:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                {"message": "Blocked by database constraint", "constraint": exc.constraint_name},
            )
    return {"result": "booked", "seat_id": seat_id, "booking_id": booking_id, "replica": settings.replica_id}


@router.get("/events/{event_id}/seats/{seat_id}/naive-bookings")
async def naive_booking_count(event_id: int, seat_id: int):
    async with db.pool().acquire() as conn:
        count = await conn.fetchval(
            "SELECT count(*) FROM naive_bookings WHERE event_id = $1 AND seat_id = $2", event_id, seat_id
        )
    return {"event_id": event_id, "seat_id": seat_id, "naive_bookings": count}
