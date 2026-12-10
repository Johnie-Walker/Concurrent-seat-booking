"""Live seat maps: WebSockets on each replica, Redis pub/sub between replicas.

Problem: a buyer's browser is connected by WebSocket to, say, app1. Another
buyer books a seat through app3. app1 has no idea that happened.

Solution: after a change commits, the replica that made it PUBLISHes a
message on Redis channel `seats:<event_id>`. Every replica SUBSCRIBEs to
`seats:*` and forwards each message to its own connected WebSockets. So every
browser hears about every change, whichever replica it is connected to.

Ordering: messages can arrive slightly out of order (e.g. a snapshot taken
just before an update is delivered just after it). Each seat carries a
`version` number that the database increments on every change, and the
browser ignores any update older than what it already has.
"""

import asyncio
import json
import logging
from collections import defaultdict

from fastapi import WebSocket
from redis.asyncio import Redis
from redis.exceptions import RedisError

from .config import settings

log = logging.getLogger(__name__)

CHANNEL_PATTERN = "seats:*"


class _Client:
    """One browser connection. The lock stops two tasks writing to the socket at once."""

    def __init__(self, ws: WebSocket):
        self.ws = ws
        self.lock = asyncio.Lock()

    async def send(self, text: str) -> None:
        async with self.lock:
            await asyncio.wait_for(self.ws.send_text(text), timeout=5)


class SeatBroadcaster:
    def __init__(self) -> None:
        self.redis: Redis | None = None
        self._clients: dict[int, set[_Client]] = defaultdict(set)
        self._listener: asyncio.Task | None = None

    # ---- lifecycle -------------------------------------------------------

    async def start(self) -> None:
        self.redis = Redis.from_url(settings.redis_url, decode_responses=True)
        self._listener = asyncio.create_task(self._listen_forever())

    async def stop(self) -> None:
        if self._listener:
            self._listener.cancel()
            try:
                await self._listener
            except asyncio.CancelledError:
                pass
        if self.redis:
            await self.redis.aclose()

    # ---- local connections ------------------------------------------------

    def register(self, event_id: int, ws: WebSocket) -> _Client:
        client = _Client(ws)
        self._clients[event_id].add(client)
        return client

    def unregister(self, event_id: int, client: _Client) -> None:
        clients = self._clients.get(event_id)
        if clients is not None:
            clients.discard(client)
            if not clients:
                del self._clients[event_id]

    def connection_count(self) -> int:
        return sum(len(c) for c in self._clients.values())

    # ---- publishing (called after a DB commit) ---------------------------

    async def publish(self, event_id: int, seats: list[dict]) -> None:
        if not seats or self.redis is None:
            return
        message = json.dumps(
            {
                "type": "seat_update",
                "event_id": event_id,
                "origin_replica": settings.replica_id,
                "seats": seats,
            }
        )
        try:
            await self.redis.publish(f"seats:{event_id}", message)
        except RedisError:
            # The booking already committed. Failing the request now would
            # make the client think it didn't, so just log; clients re-sync
            # with a fresh snapshot when they reconnect.
            log.exception("Failed to publish seat update for event %s", event_id)

    # ---- subscribing ----------------------------------------------------

    async def _listen_forever(self) -> None:
        backoff = 0.5
        while True:
            try:
                pubsub = self.redis.pubsub()
                await pubsub.psubscribe(CHANNEL_PATTERN)
                log.info("Subscribed to Redis %s", CHANNEL_PATTERN)
                backoff = 0.5
                async for message in pubsub.listen():
                    if message.get("type") != "pmessage":
                        continue
                    event_id = int(message["channel"].split(":", 1)[1])
                    await self._fan_out(event_id, message["data"])
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Redis subscriber crashed; reconnecting in %.1fs", backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 10)

    async def _fan_out(self, event_id: int, text: str) -> None:
        clients = list(self._clients.get(event_id, ()))
        if not clients:
            return
        results = await asyncio.gather(*(c.send(text) for c in clients), return_exceptions=True)
        for client, result in zip(clients, results):
            if isinstance(result, Exception):
                self.unregister(event_id, client)


broadcaster = SeatBroadcaster()
