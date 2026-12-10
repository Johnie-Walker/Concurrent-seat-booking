import asyncio
import uuid

from helpers import async_client, register_user


def _book(client, event_id, user, seat_ids, key):
    return client.post(
        f"/events/{event_id}/bookings",
        json={"seat_ids": seat_ids},
        headers={**user.headers, "Idempotency-Key": key},
    )


async def test_retry_with_same_key_returns_the_original_booking(make_event):
    event = make_event(rows=1, seats_per_row=2)
    key = str(uuid.uuid4())

    async with async_client() as client:
        user = await register_user(client)
        first = await _book(client, event["id"], user, [event["seat_ids"][0]], key)
        retry = await _book(client, event["id"], user, [event["seat_ids"][0]], key)

        assert first.status_code == 201
        assert retry.status_code == 201
        assert retry.json()["booking_id"] == first.json()["booking_id"]
        assert retry.headers.get("idempotent-replayed") == "true"
        assert len((await client.get("/me/bookings", headers=user.headers)).json()) == 1


async def test_concurrent_duplicates_create_exactly_one_booking(make_event):
    """A client that retries aggressively: 10 copies of the same request at
    once, landing on different replicas."""
    event = make_event(rows=1, seats_per_row=1)
    key = str(uuid.uuid4())

    async with async_client() as client:
        user = await register_user(client)
        responses = await asyncio.gather(
            *(_book(client, event["id"], user, event["seat_ids"], key) for _ in range(10))
        )

        assert all(r.status_code == 201 for r in responses), [r.status_code for r in responses]
        assert len({r.json()["booking_id"] for r in responses}) == 1
        assert sum(r.headers.get("idempotent-replayed") != "true" for r in responses) == 1
        assert len((await client.get("/me/bookings", headers=user.headers)).json()) == 1


async def test_same_key_with_different_body_is_rejected(make_event):
    event = make_event(rows=1, seats_per_row=2)
    key = str(uuid.uuid4())

    async with async_client() as client:
        user = await register_user(client)
        assert (await _book(client, event["id"], user, [event["seat_ids"][0]], key)).status_code == 201
        r = await _book(client, event["id"], user, [event["seat_ids"][1]], key)
        assert r.status_code == 422


async def test_failed_booking_is_replayed_not_retried(make_event):
    event = make_event(rows=1, seats_per_row=1)
    key = str(uuid.uuid4())

    async with async_client() as client:
        winner, loser = await register_user(client), await register_user(client)
        assert (await _book(client, event["id"], winner, event["seat_ids"], str(uuid.uuid4()))).status_code == 201

        first = await _book(client, event["id"], loser, event["seat_ids"], key)
        retry = await _book(client, event["id"], loser, event["seat_ids"], key)
        assert first.status_code == retry.status_code == 409
        assert retry.headers.get("idempotent-replayed") == "true"


async def test_keys_are_scoped_per_user(make_event):
    event = make_event(rows=1, seats_per_row=2)
    key = "shared-key-0001"

    async with async_client() as client:
        alice, bob = await register_user(client), await register_user(client)
        a = await _book(client, event["id"], alice, [event["seat_ids"][0]], key)
        b = await _book(client, event["id"], bob, [event["seat_ids"][1]], key)
        assert a.status_code == b.status_code == 201
        assert a.json()["booking_id"] != b.json()["booking_id"]


async def test_booking_requires_an_idempotency_key(make_event):
    event = make_event()
    async with async_client() as client:
        user = await register_user(client)
        r = await client.post(
            f"/events/{event['id']}/bookings", json={"seat_ids": event["seat_ids"]}, headers=user.headers
        )
        assert r.status_code == 422
