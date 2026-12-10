"""All settings come from environment variables (see docker-compose.yml)."""

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "postgresql://booking:booking@localhost:5432/booking"
    redis_url: str = "redis://localhost:6379/0"

    # Which container this is (app1 / app2 / app3). Sent back in X-Served-By.
    replica_id: str = "local"

    jwt_secret: str = "dev-only-insecure-secret-change-me-in-production"
    jwt_algorithm: str = "HS256"
    access_token_ttl_seconds: int = 15 * 60
    refresh_token_ttl_seconds: int = 7 * 24 * 3600

    bcrypt_rounds: int = 12

    # Seeded on startup so someone can create events.
    admin_email: str = "admin@example.com"
    admin_password: str = "admin-password"

    hold_ttl_seconds: int = 120
    max_seats_per_request: int = 10
    sweeper_interval_seconds: float = 5.0
    idempotency_ttl_hours: int = 24

    db_pool_min: int = 2
    db_pool_max: int = 20

    # Enables /demo/* endpoints containing the deliberately broken booking code.
    demo_endpoints: bool = False
    demo_race_window_ms: int = 50


settings = Settings()
