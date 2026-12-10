"""The headline tests: many buyers racing for the same seats."""

import asyncio
import random
from collections import Counter

from helpers import async_client, new_key, register_user, register_users

BUYERS = 40


async def test_40_buyers_race_for_one_seat_exactly_one_wins(make_event):
    event = make_event(rows=1, seats_per_row=1)
    seat_id = event["seat_ids"][0]

    async with async_client() as client:
        buyers = await register_users(client, BUYERS)

        # All 40 fire at once.
        responses = await asyncio.gather(
            *(
                client.post(
                    f"/events/{event['id']}/bookings",
                    json={"seat_ids": [seat_id]},
                    headers={**b.headers, **new_key()},
                )
                for b in buyers
            )
        )

        codes = Counter(r.status_code for r in responses)
        assert codes == {201: 1, 409: BUYERS - 1}, codes

        # The race genuinely happened across all three processes.
        assert {r.headers["x-served-by"] for r in responses} == {"app1", "app2", "app3"}

        # Database state agrees: one booked seat, seats_sold = 1.
        seat = (await client.get(f"/events/{event['id']}/seats")).json()["seats"][0]
        assert seat["status"] == "booked"
        assert (await client.get(f"/events/{event['id']}")).json()["seats_sold"] == 1

        winner = buyers[[r.status_code for r in responses].index(201)]
        loser = next(b for b, r in zip(buyers, responses) if r.status_code == 409)
        assert len((await client.get("/me/bookings", headers=winner.headers)).json()) == 1
        assert (await client.get("/me/bookings", headers=loser.headers)).json() == []


async def test_skip_locked_gives_40_buyers_distinct_seats(make_event):
    """'Hold best available' for 40 buyers over 10 seats: exactly 10 succeed,
    no seat handed out twice, and nobody blocks waiting for anybody else."""
    event = make_event(rows=2, seats_per_row=5)

    async with async_client() as client:
        buyers = await register_users(client, BUYERS)
        responses = await asyncio.gather(
            *(
                client.post(f"/events/{event['id']}/holds/auto", json={"quantity": 1}, headers=b.headers)
                for b in buyers
            )
        )

        codes = Counter(r.status_code for r in responses)
        assert codes == {200: 10, 409: 30}, codes

        held = [r.json()["seats"][0]["id"] for r in responses if r.status_code == 200]
        assert sorted(held) == sorted(event["seat_ids"])  # every seat once, none twice

        seats = (await client.get(f"/events/{event['id']}/seats")).json()["seats"]
        assert all(s["status"] == "held" for s in seats)


async def test_overlapping_multi_seat_bookings_never_double_book_or_deadlock(make_event):
    """30 buyers each try to book 3 random seats out of 6, listing them in
    random order. Without consistent lock ordering this can deadlock (500s)."""
    event = make_event(rows=1, seats_per_row=6)
    rng = random.Random(42)

    async with async_client() as client:
        buyers = await register_users(client, 30)
        requests = []
        for b in buyers:
            seats = rng.sample(event["seat_ids"], 3)
            requests.append(
                client.post(
                    f"/events/{event['id']}/bookings",
                    json={"seat_ids": seats},
                    headers={**b.headers, **new_key()},
                )
            )
        responses = await asyncio.gather(*requests)

        assert {r.status_code for r in responses} <= {201, 409}, [r.text for r in responses if r.status_code >= 500]

        booked_lists = [[s["id"] for s in r.json()["seats"]] for r in responses if r.status_code == 201]
        booked = [sid for lst in booked_lists for sid in lst]
        assert booked, "at least one buyer should have succeeded"
        assert len(booked) == len(set(booked)), "a seat was sold twice!"

        seats = (await client.get(f"/events/{event['id']}/seats")).json()["seats"]
        assert {s["id"] for s in seats if s["status"] == "booked"} == set(booked)
        assert (await client.get(f"/events/{event['id']}")).json()["seats_sold"] == len(booked)


async def test_held_seat_cannot_be_booked_by_someone_else(make_event):
    event = make_event(rows=1, seats_per_row=2)
    seat_id = event["seat_ids"][0]

    async with async_client() as client:
        alice, bob = await register_users(client, 2)
        r = await client.post(f"/events/{event['id']}/holds", json={"seat_ids": [seat_id]}, headers=alice.headers)
        assert r.status_code == 200

        r = await client.post(
            f"/events/{event['id']}/bookings", json={"seat_ids": [seat_id]}, headers={**bob.headers, **new_key()}
        )
        assert r.status_code == 409
        assert r.json()["detail"]["unavailable_seat_ids"] == [seat_id]

        r = await client.post(
            f"/events/{event['id']}/bookings", json={"seat_ids": [seat_id]}, headers={**alice.headers, **new_key()}
        )
        assert r.status_code == 201


async def test_multi_seat_hold_is_all_or_nothing(make_event):
    event = make_event(rows=1, seats_per_row=3)
    a, b, c = event["seat_ids"]

    async with async_client() as client:
        alice, bob = await register_users(client, 2)
        assert (await client.post(f"/events/{event['id']}/holds", json={"seat_ids": [b]}, headers=alice.headers)).status_code == 200

        # Bob asks for a, b, c - b is taken, so he must get NONE of them.
        r = await client.post(f"/events/{event['id']}/holds", json={"seat_ids": [a, b, c]}, headers=bob.headers)
        assert r.status_code == 409
        seats = {s["id"]: s["status"] for s in (await client.get(f"/events/{event['id']}/seats")).json()["seats"]}
        assert seats == {a: "available", b: "held", c: "available"}


async def test_expired_hold_is_released(make_event):
    event = make_event(rows=1, seats_per_row=1)
    seat_id = event["seat_ids"][0]

    async with async_client() as client:
        alice = await register_user(client)
        bob = await register_user(client)
        r = await client.post(
            f"/events/{event['id']}/holds", json={"seat_ids": [seat_id], "hold_seconds": 1}, headers=alice.headers
        )
        assert r.status_code == 200
        r = await client.post(
            f"/events/{event['id']}/bookings", json={"seat_ids": [seat_id]}, headers={**bob.headers, **new_key()}
        )
        assert r.status_code == 409

        await asyncio.sleep(1.5)
        r = await client.post(
            f"/events/{event['id']}/bookings", json={"seat_ids": [seat_id]}, headers={**bob.headers, **new_key()}
        )
        assert r.status_code == 201
