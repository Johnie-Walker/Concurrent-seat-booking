"""Idempotency keys: a retried POST must not book twice.

The client generates a unique key per *logical* purchase (e.g. a UUID when
the user clicks "Buy") and sends it as the `Idempotency-Key` header. If the
network drops and the client retries with the same key, we return the stored
response instead of booking again.

Concurrency: two copies of the same request can arrive at the same time on
different replicas. Both run

    INSERT INTO idempotency_keys ... ON CONFLICT DO NOTHING

The PRIMARY KEY (user_id, idempotency_key) means only one INSERT can
succeed. The second one *waits* until the first transaction commits, then
sees the conflict and inserts nothing. It then reads the stored response.
Because the claim, the booking and the stored response all commit in one
transaction, there is never a moment where the key exists without a
response (and if the booking crashes, the key disappears with the rollback,
so the client can safely retry).
"""

import hashlib
import json
from dataclasses import dataclass

import asyncpg


def request_fingerprint(path: str, body: dict) -> str:
    canonical = json.dumps({"path": path, "body": body}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass
class StoredResponse:
    request_hash: str
    status_code: int
    body: dict


async def claim(conn: asyncpg.Connection, user_id: int, key: str, request_hash: str) -> bool:
    """True if this request owns the key; False if it was already used."""
    row = await conn.fetchrow(
        """
        INSERT INTO idempotency_keys (user_id, idempotency_key, request_hash)
        VALUES ($1, $2, $3)
        ON CONFLICT (user_id, idempotency_key) DO NOTHING
        RETURNING 1
        """,
        user_id,
        key,
        request_hash,
    )
    return row is not None


async def load(conn: asyncpg.Connection, user_id: int, key: str) -> StoredResponse:
    row = await conn.fetchrow(
        """
        SELECT request_hash, response_code, response_body
          FROM idempotency_keys
         WHERE user_id = $1 AND idempotency_key = $2
        """,
        user_id,
        key,
    )
    return StoredResponse(
        request_hash=row["request_hash"],
        status_code=row["response_code"],
        body=json.loads(row["response_body"]),
    )


async def complete(conn: asyncpg.Connection, user_id: int, key: str, status_code: int, body: dict) -> None:
    await conn.execute(
        """
        UPDATE idempotency_keys
           SET response_code = $3, response_body = $4::jsonb
         WHERE user_id = $1 AND idempotency_key = $2
        """,
        user_id,
        key,
        status_code,
        json.dumps(body),
    )
