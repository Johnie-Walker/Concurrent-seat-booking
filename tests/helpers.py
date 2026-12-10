"""Shared helpers for the tests and scripts/race_demo.py.

The tests are black-box: they talk HTTP/WebSocket to nginx on localhost:8080
exactly like a real client would, so concurrent requests are spread across
all three app replicas.
"""

import asyncio
import os
import uuid
from dataclasses import dataclass

import httpx

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8080")
WS_URL = BASE_URL.replace("http", "ws", 1)
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "admin@example.com")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin-password")
PASSWORD = "correct-horse-battery"


@dataclass
class User:
    email: str
    access: str
    refresh: str

    @property
    def headers(self) -> dict:
        return {"Authorization": f"Bearer {self.access}"}


def async_client() -> httpx.AsyncClient:
    # Plenty of connections so 40 requests really are in flight together.
    return httpx.AsyncClient(
        base_url=BASE_URL,
        timeout=30,
        limits=httpx.Limits(max_connections=200, max_keepalive_connections=0),
    )


def unique_email(prefix: str = "buyer") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}@example.com"


async def register_user(client: httpx.AsyncClient, prefix: str = "buyer") -> User:
    email = unique_email(prefix)
    r = await client.post("/auth/register", json={"email": email, "password": PASSWORD})
    r.raise_for_status()
    r = await client.post("/auth/login", json={"email": email, "password": PASSWORD})
    r.raise_for_status()
    tokens = r.json()
    return User(email=email, access=tokens["access_token"], refresh=tokens["refresh_token"])


async def register_users(client: httpx.AsyncClient, n: int, prefix: str = "buyer") -> list[User]:
    return await asyncio.gather(*(register_user(client, prefix) for _ in range(n)))


def admin_login(client: httpx.Client) -> dict:
    r = client.post("/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD})
    r.raise_for_status()
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def create_event(client: httpx.Client, admin_headers: dict, rows: int, seats_per_row: int, name: str) -> dict:
    r = client.post(
        "/events",
        json={"name": name, "rows": rows, "seats_per_row": seats_per_row},
        headers=admin_headers,
    )
    r.raise_for_status()
    event = r.json()
    seats = client.get(f"/events/{event['id']}/seats").json()["seats"]
    event["seats"] = seats
    event["seat_ids"] = [s["id"] for s in seats]
    return event


def new_key() -> dict:
    return {"Idempotency-Key": str(uuid.uuid4())}
