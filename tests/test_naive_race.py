"""Proves the race condition is real by running the deliberately broken code.

If these tests ever fail because the naive endpoint does NOT oversell, the
demo has stopped demonstrating anything (e.g. the race window is too small).
"""

import asyncio
from collections import Counter

from helpers import async_client, register_users

BUYERS = 40


async def test_naive_check_then_act_oversells(make_event):
    event = make_event(rows=1, seats_per_row=1)
    seat_id = event["seat_ids"][0]

    async with async_client() as client:
        buyers = await register_users(client, BUYERS)
        responses = await asyncio.gather(
            *(
                client.post(f"/demo/events/{event['id']}/seats/{seat_id}/book-naive", headers=b.headers)
                for b in buyers
            )
        )
        winners = sum(r.status_code == 200 for r in responses)
        recorded = (await client.get(f"/demo/events/{event['id']}/seats/{seat_id}/naive-bookings")).json()

    # One seat, but many people were told "you got it".
    assert winners > 1, "expected the naive endpoint to oversell"
    assert recorded["naive_bookings"] == winners


async def test_database_constraints_stop_the_same_naive_code(make_event):
    event = make_event(rows=1, seats_per_row=1)
    seat_id = event["seat_ids"][0]

    async with async_client() as client:
        buyers = await register_users(client, BUYERS)
        responses = await asyncio.gather(
            *(
                client.post(f"/demo/events/{event['id']}/seats/{seat_id}/book-naive-constrained", headers=b.headers)
                for b in buyers
            )
        )
        event_after = (await client.get(f"/events/{event['id']}")).json()

    codes = Counter(r.status_code for r in responses)
    assert codes == {200: 1, 409: BUYERS - 1}, codes
    assert event_after["seats_sold"] == 1

    constraints = {
        r.json()["detail"].get("constraint")
        for r in responses
        if r.status_code == 409 and isinstance(r.json()["detail"], dict)
    }
    assert "seats_sold_within_capacity" in constraints
