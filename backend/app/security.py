"""Password hashing, JWT creation/validation and the `current_user` dependency.

Two kinds of JWT:
  * access token  - short-lived (15 min), sent on every request, never stored.
  * refresh token - long-lived (7 days), used only at /auth/refresh. Its `jti`
                    is stored in the refresh_tokens table so each one can be
                    used exactly once (rotation) and revoked.
"""

import asyncio
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .config import settings

# --------------------------------------------------------------------------
# Passwords
# --------------------------------------------------------------------------
# bcrypt is deliberately slow (~50-250 ms). Running it directly inside an
# async endpoint would freeze the whole event loop, so it runs in a thread.


async def hash_password(password: str) -> str:
    def _hash() -> str:
        salt = bcrypt.gensalt(rounds=settings.bcrypt_rounds)
        return bcrypt.hashpw(password.encode(), salt).decode()

    return await asyncio.to_thread(_hash)


async def verify_password(password: str, password_hash: str) -> bool:
    return await asyncio.to_thread(bcrypt.checkpw, password.encode(), password_hash.encode())


# Used when the email does not exist, so a failed login takes the same time
# either way (otherwise response timing reveals which emails are registered).
_DUMMY_HASH = bcrypt.hashpw(b"timing-equaliser", bcrypt.gensalt(rounds=4)).decode()


async def verify_password_or_dummy(password: str, password_hash: str | None) -> bool:
    if password_hash is None:
        await verify_password(password, _DUMMY_HASH)
        return False
    return await verify_password(password, password_hash)


# --------------------------------------------------------------------------
# JWTs
# --------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def create_access_token(user_id: int, role: str) -> str:
    now = _now()
    claims = {
        "sub": str(user_id),
        "role": role,
        "type": "access",
        "iat": now,
        "exp": now + timedelta(seconds=settings.access_token_ttl_seconds),
        "jti": str(uuid.uuid4()),
    }
    return jwt.encode(claims, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def create_refresh_token(user_id: int, family_id: uuid.UUID) -> tuple[str, uuid.UUID, datetime]:
    now = _now()
    jti = uuid.uuid4()
    expires_at = now + timedelta(seconds=settings.refresh_token_ttl_seconds)
    claims = {
        "sub": str(user_id),
        "type": "refresh",
        "fam": str(family_id),
        "iat": now,
        "exp": expires_at,
        "jti": str(jti),
    }
    token = jwt.encode(claims, settings.jwt_secret, algorithm=settings.jwt_algorithm)
    return token, jti, expires_at


def decode_token(token: str, expected_type: str) -> dict:
    """Validate signature, expiry and token type. Raises 401 on any problem."""
    try:
        claims = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],  # never let the token pick its algorithm
            options={"require": ["exp", "iat", "sub", "jti", "type"]},
        )
    except jwt.ExpiredSignatureError:
        raise _unauthorized("Token expired")
    except jwt.InvalidTokenError:
        raise _unauthorized("Invalid token")
    if claims.get("type") != expected_type:
        # Stops a refresh token being used as an access token and vice versa.
        raise _unauthorized("Wrong token type")
    return claims


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


# --------------------------------------------------------------------------
# FastAPI dependencies
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class CurrentUser:
    id: int
    role: str

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


_bearer = HTTPBearer(auto_error=False)


async def current_user(
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> CurrentUser:
    if creds is None:
        raise _unauthorized("Not authenticated")
    claims = decode_token(creds.credentials, "access")
    return CurrentUser(id=int(claims["sub"]), role=claims.get("role", "user"))


async def optional_user(
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> CurrentUser | None:
    if creds is None:
        return None
    try:
        claims = decode_token(creds.credentials, "access")
    except HTTPException:
        return None
    return CurrentUser(id=int(claims["sub"]), role=claims.get("role", "user"))


async def admin_user(user: CurrentUser = Depends(current_user)) -> CurrentUser:
    if not user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin only")
    return user
