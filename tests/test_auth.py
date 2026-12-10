import asyncio
from collections import Counter

from helpers import PASSWORD, async_client, register_user, unique_email


async def test_register_login_and_me():
    async with async_client() as client:
        user = await register_user(client)
        r = await client.get("/auth/me", headers=user.headers)
        assert r.status_code == 200
        assert r.json()["email"] == user.email
        assert r.json()["role"] == "user"


async def test_duplicate_email_is_rejected():
    async with async_client() as client:
        email = unique_email()
        assert (await client.post("/auth/register", json={"email": email, "password": PASSWORD})).status_code == 201
        assert (await client.post("/auth/register", json={"email": email, "password": PASSWORD})).status_code == 409


async def test_wrong_password_and_unknown_email_look_the_same():
    async with async_client() as client:
        user = await register_user(client)
        wrong = await client.post("/auth/login", json={"email": user.email, "password": "not-the-password"})
        unknown = await client.post("/auth/login", json={"email": unique_email(), "password": PASSWORD})
        assert wrong.status_code == unknown.status_code == 401
        assert wrong.json() == unknown.json()


async def test_requests_without_valid_token_are_rejected():
    async with async_client() as client:
        assert (await client.get("/auth/me")).status_code == 401
        assert (await client.get("/auth/me", headers={"Authorization": "Bearer not.a.jwt"})).status_code == 401
        user = await register_user(client)
        tampered = user.access[:-4] + ("AAAA" if not user.access.endswith("AAAA") else "BBBB")
        assert (await client.get("/auth/me", headers={"Authorization": f"Bearer {tampered}"})).status_code == 401


async def test_token_types_cannot_be_swapped():
    async with async_client() as client:
        user = await register_user(client)
        # Refresh token used as an access token.
        r = await client.get("/auth/me", headers={"Authorization": f"Bearer {user.refresh}"})
        assert r.status_code == 401
        # Access token used as a refresh token.
        r = await client.post("/auth/refresh", json={"refresh_token": user.access})
        assert r.status_code == 401


async def test_refresh_rotates_and_old_token_is_single_use():
    async with async_client() as client:
        user = await register_user(client)

        r = await client.post("/auth/refresh", json={"refresh_token": user.refresh})
        assert r.status_code == 200
        new = r.json()
        assert new["refresh_token"] != user.refresh
        assert (await client.get("/auth/me", headers={"Authorization": f"Bearer {new['access_token']}"})).status_code == 200

        # The new refresh token works...
        r2 = await client.post("/auth/refresh", json={"refresh_token": new["refresh_token"]})
        assert r2.status_code == 200


async def test_reusing_an_old_refresh_token_revokes_the_whole_session():
    async with async_client() as client:
        user = await register_user(client)
        rotated = (await client.post("/auth/refresh", json={"refresh_token": user.refresh})).json()

        # An attacker replays the old (already used) token.
        r = await client.post("/auth/refresh", json={"refresh_token": user.refresh})
        assert r.status_code == 401
        assert "reuse" in r.json()["detail"].lower()

        # The legitimate user's newer token is now dead too.
        r = await client.post("/auth/refresh", json={"refresh_token": rotated["refresh_token"]})
        assert r.status_code == 401


async def test_concurrent_refresh_with_same_token_only_one_wins():
    async with async_client() as client:
        user = await register_user(client)
        responses = await asyncio.gather(
            *(client.post("/auth/refresh", json={"refresh_token": user.refresh}) for _ in range(10))
        )
        assert Counter(r.status_code for r in responses)[200] == 1


async def test_logout_revokes_refresh_token():
    async with async_client() as client:
        user = await register_user(client)
        assert (await client.post("/auth/logout", json={"refresh_token": user.refresh})).status_code == 204
        assert (await client.post("/auth/refresh", json={"refresh_token": user.refresh})).status_code == 401


async def test_only_admin_can_create_events():
    async with async_client() as client:
        user = await register_user(client)
        r = await client.post("/events", json={"name": "x", "rows": 1, "seats_per_row": 1}, headers=user.headers)
        assert r.status_code == 403
