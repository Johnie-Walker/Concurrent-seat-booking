"""Live seat maps: an update made on ANY replica must reach browsers on ALL replicas."""

import asyncio
import json

from websockets.asyncio.client import connect

from helpers import WS_URL, async_client, new_key, register_user


async def _next_update(ws, timeout: float = 5.0) -> dict:
    while True:
        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout))
        if msg["type"] == "seat_update":
            return msg


async def test_update_reaches_clients_on_every_replica(make_event):
    event = make_event(rows=1, seats_per_row=3)
    seat_id = event["seat_ids"][1]
    url = f"{WS_URL}/ws/events/{event['id']}"

    sockets = [await connect(url) for _ in range(3)]
    try:
        snapshots = [json.loads(await asyncio.wait_for(ws.recv(), 5)) for ws in sockets]
        assert all(s["type"] == "snapshot" and len(s["seats"]) == 3 for s in snapshots)
        # nginx round-robin put the three sockets on three different replicas.
        assert {s["replica"] for s in snapshots} == {"app1", "app2", "app3"}

        async with async_client() as client:
            user = await register_user(client)
            r = await client.post(
                f"/events/{event['id']}/bookings", json={"seat_ids": [seat_id]}, headers={**user.headers, **new_key()}
            )
            assert r.status_code == 201
            booked_on = r.headers["x-served-by"]

        updates = await asyncio.gather(*(_next_update(ws) for ws in sockets))
        for u in updates:
            assert u["origin_replica"] == booked_on
            assert u["seats"][0]["id"] == seat_id
            assert u["seats"][0]["status"] == "booked"
    finally:
        for ws in sockets:
            await ws.close()


async def test_expired_hold_is_broadcast_by_the_sweeper(make_event):
    event = make_event(rows=1, seats_per_row=1)
    seat_id = event["seat_ids"][0]

    async with connect(f"{WS_URL}/ws/events/{event['id']}") as ws:
        await asyncio.wait_for(ws.recv(), 5)  # snapshot
        async with async_client() as client:
            user = await register_user(client)
            r = await client.post(
                f"/events/{event['id']}/holds", json={"seat_ids": [seat_id], "hold_seconds": 1}, headers=user.headers
            )
            assert r.status_code == 200

        held = await _next_update(ws)
        assert held["seats"][0]["status"] == "held"

        released = await _next_update(ws, timeout=6)
        assert released["seats"][0]["status"] == "available"
        assert released["seats"][0]["version"] > held["seats"][0]["version"]


async def test_unknown_event_is_rejected():
    async with connect(f"{WS_URL}/ws/events/999999999") as ws:
        try:
            await asyncio.wait_for(ws.recv(), 5)
        except Exception:
            pass
        assert ws.close_code == 4404
