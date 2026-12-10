"""WebSocket endpoint for the live seat map: ws://host/ws/events/{event_id}

Messages sent to the browser:
  {"type": "snapshot",    "replica": "app2", "seats": [...]}   once, on connect
  {"type": "seat_update", "origin_replica": "app1", "seats": [...]}  on every change
"""

import json

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from .. import booking, db
from ..config import settings
from ..pubsub import broadcaster

router = APIRouter()


@router.websocket("/ws/events/{event_id}")
async def seat_feed(ws: WebSocket, event_id: int):
    await ws.accept()

    async with db.pool().acquire() as conn:
        if not await booking.event_exists(conn, event_id):
            await ws.close(code=4404, reason="Event not found")
            return

    # Register BEFORE taking the snapshot, so no update can slip through the
    # gap between the two. Versions sort out any overlap on the client.
    client = broadcaster.register(event_id, ws)
    try:
        async with db.pool().acquire() as conn:
            seats = await booking.seat_map(conn, event_id)
        for seat in seats:
            seat.pop("mine", None)
        await client.send(
            json.dumps({"type": "snapshot", "event_id": event_id, "replica": settings.replica_id, "seats": seats})
        )
        # We don't expect messages from the client; this loop just notices
        # when it disconnects.
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        broadcaster.unregister(event_id, client)
