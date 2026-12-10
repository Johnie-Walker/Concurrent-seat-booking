"""Register, login, refresh (with rotation + reuse detection), logout."""

import uuid

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Response, status

from .. import db
from ..config import settings
from ..schemas import Credentials, RefreshRequest
from ..security import (
    CurrentUser,
    create_access_token,
    create_refresh_token,
    current_user,
    decode_token,
    hash_password,
    verify_password_or_dummy,
)

router = APIRouter(prefix="/auth", tags=["auth"])


async def _issue_token_pair(conn: asyncpg.Connection, user_id: int, role: str, family_id: uuid.UUID) -> tuple[dict, uuid.UUID]:
    refresh, jti, expires_at = create_refresh_token(user_id, family_id)
    await conn.execute(
        "INSERT INTO refresh_tokens (jti, user_id, family_id, expires_at) VALUES ($1, $2, $3, $4)",
        jti,
        user_id,
        family_id,
        expires_at,
    )
    tokens = {
        "access_token": create_access_token(user_id, role),
        "refresh_token": refresh,
        "token_type": "bearer",
        "expires_in": settings.access_token_ttl_seconds,
    }
    return tokens, jti


@router.post("/register", status_code=status.HTTP_201_CREATED)
async def register(body: Credentials):
    password_hash = await hash_password(body.password)
    async with db.pool().acquire() as conn:
        try:
            row = await conn.fetchrow(
                "INSERT INTO users (email, password_hash) VALUES ($1, $2) RETURNING id, email, role",
                body.email,
                password_hash,
            )
        except asyncpg.UniqueViolationError:
            raise HTTPException(status.HTTP_409_CONFLICT, "Email already registered")
    return dict(row)


@router.post("/login")
async def login(body: Credentials):
    async with db.pool().acquire() as conn:
        user = await conn.fetchrow("SELECT id, role, password_hash FROM users WHERE email = $1", body.email)
        ok = await verify_password_or_dummy(body.password, user["password_hash"] if user else None)
        if not ok:
            # Same message for "no such user" and "wrong password".
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid email or password")
        async with conn.transaction():
            # A new login starts a new token family.
            tokens, _ = await _issue_token_pair(conn, user["id"], user["role"], uuid.uuid4())
    return tokens


@router.post("/refresh")
async def refresh(body: RefreshRequest):
    """Swap a refresh token for a new access + refresh token pair.

    Rotation: each refresh token works ONCE. The atomic UPDATE below marks it
    used only if it is still unused, so two concurrent refreshes with the
    same token can't both succeed (same pattern as seat booking).

    Reuse detection: if a token that was ALREADY used shows up again,
    someone has a copy of it (it may have been stolen). We can't tell the
    thief from the real user, so we revoke the whole family and both have to
    log in again.
    """
    claims = decode_token(body.refresh_token, "refresh")
    jti = uuid.UUID(claims["jti"])

    async with db.pool().acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                UPDATE refresh_tokens
                   SET used_at = now()
                 WHERE jti = $1 AND used_at IS NULL AND revoked_at IS NULL AND expires_at > now()
                RETURNING user_id, family_id
                """,
                jti,
            )
            if row is not None:
                user = await conn.fetchrow("SELECT id, role FROM users WHERE id = $1", row["user_id"])
                if user is None:
                    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "User no longer exists")
                tokens, new_jti = await _issue_token_pair(conn, user["id"], user["role"], row["family_id"])
                await conn.execute("UPDATE refresh_tokens SET replaced_by = $2 WHERE jti = $1", jti, new_jti)
                return tokens

            existing = await conn.fetchrow("SELECT family_id, used_at FROM refresh_tokens WHERE jti = $1", jti)
            reused = existing is not None and existing["used_at"] is not None
            if reused:
                await conn.execute(
                    "UPDATE refresh_tokens SET revoked_at = now() WHERE family_id = $1 AND revoked_at IS NULL",
                    existing["family_id"],
                )
        # The transaction commits here (the revocation must be saved), THEN we reject.
    detail = "Refresh token reuse detected; session revoked" if reused else "Refresh token invalid or revoked"
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail, headers={"WWW-Authenticate": "Bearer"})


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(body: RefreshRequest):
    """Revoke the whole token family, so every refresh token from this login dies."""
    claims = decode_token(body.refresh_token, "refresh")
    async with db.pool().acquire() as conn:
        await conn.execute(
            """
            UPDATE refresh_tokens SET revoked_at = now()
             WHERE family_id = (SELECT family_id FROM refresh_tokens WHERE jti = $1)
               AND revoked_at IS NULL
            """,
            uuid.UUID(claims["jti"]),
        )
    # Access tokens can't be revoked; they simply expire within 15 minutes.
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/me")
async def me(user: CurrentUser = Depends(current_user)):
    async with db.pool().acquire() as conn:
        row = await conn.fetchrow("SELECT id, email, role, created_at FROM users WHERE id = $1", user.id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    return dict(row)
