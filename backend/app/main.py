"""FastAPI application: wiring, startup/shutdown, background sweeper."""

import asyncio
import logging
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import booking, db
from .booking import seat_to_dict
from .config import settings
from .pubsub import broadcaster
from .routers import auth, demo, events, ws
from .security import hash_password

logging.basicConfig(level=logging.INFO, format=f"%(asctime)s [{settings.replica_id}] %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


async def seed_admin() -> None:
    """Create the admin account. All 3 replicas run this at startup at the
    same time; ON CONFLICT DO NOTHING makes that safe."""
    password_hash = await hash_password(settings.admin_password)
    async with db.pool().acquire() as conn:
        await conn.execute(
            """
            INSERT INTO users (email, password_hash, role) VALUES ($1, $2, 'admin')
            ON CONFLICT (email) DO NOTHING
            """,
            settings.admin_email.lower(),
            password_hash,
        )


async def sweeper_loop() -> None:
    """Every few seconds: release expired holds and tell browsers about it,
    then delete old idempotency keys and expired refresh tokens."""
    while True:
        try:
            async with db.pool().acquire() as conn:
                async with conn.transaction():
                    released = await booking.sweep_expired_holds(conn)
                await conn.execute(
                    "DELETE FROM idempotency_keys WHERE created_at < now() - make_interval(hours => $1)",
                    settings.idempotency_ttl_hours,
                )
                await conn.execute("DELETE FROM refresh_tokens WHERE expires_at < now() - interval '1 day'")

            by_event: dict[int, list[dict]] = defaultdict(list)
            for row in released:
                by_event[row["event_id"]].append(seat_to_dict(row))
            for event_id, seats in by_event.items():
                await broadcaster.publish(event_id, seats)
            if released:
                log.info("Released %d expired holds", len(released))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Sweeper iteration failed")
        await asyncio.sleep(settings.sweeper_interval_seconds)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.init_pool()
    await broadcaster.start()
    await seed_admin()
    sweeper = asyncio.create_task(sweeper_loop())
    log.info("Replica %s ready", settings.replica_id)
    yield
    sweeper.cancel()
    try:
        await sweeper
    except asyncio.CancelledError:
        pass
    await broadcaster.stop()
    await db.close_pool()


app = FastAPI(title="Concurrent Seat Booking System", version="1.0.0", lifespan=lifespan)


@app.middleware("http")
async def add_replica_header(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Served-By"] = settings.replica_id
    return response


app.include_router(auth.router)
app.include_router(events.router)
app.include_router(ws.router)
if settings.demo_endpoints:
    app.include_router(demo.router)


@app.get("/health", tags=["ops"])
async def health():
    try:
        async with db.pool().acquire() as conn:
            await conn.fetchval("SELECT 1")
        await broadcaster.redis.ping()
    except Exception as exc:
        return JSONResponse({"status": "unhealthy", "replica": settings.replica_id, "error": str(exc)}, status_code=503)
    return {"status": "ok", "replica": settings.replica_id, "websockets": broadcaster.connection_count()}


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(STATIC_DIR / "index.html")
