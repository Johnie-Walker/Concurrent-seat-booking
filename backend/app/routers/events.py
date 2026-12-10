"""Events, seat maps, holds and bookings."""

from fastapi import APIRouter, Depends, Header, HTTPException, status
from fastapi.responses import JSONResponse

from .. import booking, db, idempotency
from ..booking import SeatsUnavailable, seat_to_dict
from ..pubsub import broadcaster
from ..schemas import AutoHoldRequest, EventCreate, HoldRequest, SeatSelection
from ..security import CurrentUser, admin_user, current_user, optional_user

router = APIRouter(tags=["events"])


def _conflict(exc: SeatsUnavailable) -> HTTPException:
    return HTTPException(
        status.HTTP_409_CONFLICT,
        {"message": "One or more seats are not available", "unavailable_seat_ids": exc.unavailable_ids},
    )


async def _require_event(conn, event_id: int) -> None:
    if not await booking.event_exists(conn, event_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Event not found")


# --------------------------------------------------------------------------
# Events
# --------------------------------------------------------------------------


@router.post("/events", status_code=status.HTTP_201_CREATED)
async def create_event(body: EventCreate, _: CurrentUser = Depends(admin_user)):
    total = body.rows * body.seats_per_row
    async with db.pool().acquire() as conn:
        async with conn.transaction():
            event = await conn.fetchrow(
                """
                INSERT INTO events (name, starts_at, total_seats) VALUES ($1, $2, $3)
                RETURNING id, name, starts_at, total_seats, seats_sold, created_at
                """,
                body.name,
                body.starts_at,
                total,
            )
            # Rows A, B, C... x seats 1..N, generated inside Postgres.
            await conn.execute(
                """
                INSERT INTO seats (event_id, row_label, seat_number)
                SELECT $1, chr(64 + r), n
                  FROM generate_series(1, $2::int) AS r, generate_series(1, $3::int) AS n
                """,
                event["id"],
                body.rows,
                body.seats_per_row,
            )
    return dict(event)


@router.get("/events")
async def list_events():
    async with db.pool().acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT e.id, e.name, e.starts_at, e.total_seats, e.seats_sold,
                   count(s.id) FILTER (
                       WHERE s.status = 'available'
                          OR (s.status = 'held' AND s.hold_expires_at <= now())
                   ) AS available
              FROM events e
              LEFT JOIN seats s ON s.event_id = e.id
             GROUP BY e.id
             ORDER BY e.id DESC
             LIMIT 100
            """
        )
    return [dict(r) for r in rows]


@router.get("/events/{event_id}")
async def get_event(event_id: int):
    async with db.pool().acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, name, starts_at, total_seats, seats_sold, created_at FROM events WHERE id = $1",
            event_id,
        )
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Event not found")
    return dict(row)


@router.get("/events/{event_id}/seats")
async def get_seats(event_id: int, user: CurrentUser | None = Depends(optional_user)):
    """Seat map. If you're logged in, `mine` marks seats you hold or booked."""
    async with db.pool().acquire() as conn:
        await _require_event(conn, event_id)
        seats = await booking.seat_map(conn, event_id, user.id if user else None)
    return {"event_id": event_id, "seats": seats}


# --------------------------------------------------------------------------
# Holds
# --------------------------------------------------------------------------


@router.post("/events/{event_id}/holds")
async def hold_specific_seats(event_id: int, body: HoldRequest, user: CurrentUser = Depends(current_user)):
    async with db.pool().acquire() as conn:
        await _require_event(conn, event_id)
        try:
            async with conn.transaction():
                rows = await booking.hold_seats(
                    conn, event_id, user.id, body.seat_ids, booking.hold_duration(body.hold_seconds)
                )
        except SeatsUnavailable as exc:
            raise _conflict(exc)
    seats = [seat_to_dict(r) for r in rows]
    await broadcaster.publish(event_id, seats)  # only after COMMIT
    return {"seats": seats, "hold_expires_at": rows[0]["hold_expires_at"]}


@router.post("/events/{event_id}/holds/auto")
async def hold_best_available(event_id: int, body: AutoHoldRequest, user: CurrentUser = Depends(current_user)):
    async with db.pool().acquire() as conn:
        await _require_event(conn, event_id)
        try:
            async with conn.transaction():
                rows = await booking.hold_best_available(
                    conn, event_id, user.id, body.quantity, booking.hold_duration(body.hold_seconds)
                )
        except SeatsUnavailable as exc:
            raise _conflict(exc)
    seats = [seat_to_dict(r) for r in rows]
    await broadcaster.publish(event_id, seats)
    return {"seats": seats, "hold_expires_at": rows[0]["hold_expires_at"]}


@router.post("/events/{event_id}/holds/release")
async def release_seats(event_id: int, body: SeatSelection, user: CurrentUser = Depends(current_user)):
    async with db.pool().acquire() as conn:
        await _require_event(conn, event_id)
        async with conn.transaction():
            rows = await booking.release_holds(conn, event_id, user.id, body.seat_ids)
    seats = [seat_to_dict(r) for r in rows]
    await broadcaster.publish(event_id, seats)
    return {"released": seats}


# --------------------------------------------------------------------------
# Bookings
# --------------------------------------------------------------------------


@router.post("/events/{event_id}/bookings", status_code=status.HTTP_201_CREATED)
async def create_booking(
    event_id: int,
    body: SeatSelection,
    user: CurrentUser = Depends(current_user),
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=8, max_length=200),
):
    """Book seats. Requires an Idempotency-Key header (any unique string, e.g. a UUID)."""
    fingerprint = idempotency.request_fingerprint(
        f"/events/{event_id}/bookings", {"seat_ids": sorted(set(body.seat_ids))}
    )
    changed_seats: list[dict] = []

    async with db.pool().acquire() as conn:
        await _require_event(conn, event_id)
        async with conn.transaction():
            if not await idempotency.claim(conn, user.id, idempotency_key, fingerprint):
                # Already processed (or a concurrent duplicate just finished).
                stored = await idempotency.load(conn, user.id, idempotency_key)
                if stored.request_hash != fingerprint:
                    raise HTTPException(
                        status.HTTP_422_UNPROCESSABLE_ENTITY,
                        "Idempotency-Key was already used with a different request",
                    )
                return JSONResponse(
                    stored.body,
                    status_code=stored.status_code,
                    headers={"Idempotent-Replayed": "true"},
                )

            try:
                # Nested transaction = SAVEPOINT. If the seats are taken we
                # undo only the booking attempt, but keep the idempotency
                # row so a retry gets the same 409 instead of trying again.
                async with conn.transaction():
                    result = await booking.book_seats(conn, event_id, user.id, body.seat_ids)
                status_code, response_body = 201, result
                changed_seats = result["seats"]
            except SeatsUnavailable as exc:
                status_code = 409
                response_body = {
                    "detail": {
                        "message": "One or more seats are not available",
                        "unavailable_seat_ids": exc.unavailable_ids,
                    }
                }

            await idempotency.complete(conn, user.id, idempotency_key, status_code, response_body)

    await broadcaster.publish(event_id, changed_seats)
    return JSONResponse(response_body, status_code=status_code)


@router.get("/me/bookings")
async def my_bookings(user: CurrentUser = Depends(current_user)):
    async with db.pool().acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT b.id AS booking_id, b.event_id, e.name AS event_name, b.created_at,
                   array_agg(s.row_label || s.seat_number ORDER BY s.row_label, s.seat_number) AS seats
              FROM bookings b
              JOIN events e ON e.id = b.event_id
              JOIN booking_seats bs ON bs.booking_id = b.id
              JOIN seats s ON s.id = bs.seat_id
             WHERE b.user_id = $1
             GROUP BY b.id, e.name
             ORDER BY b.created_at DESC
            """,
            user.id,
        )
    return [dict(r) for r in rows]
