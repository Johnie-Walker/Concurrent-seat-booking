-- =============================================================================
-- Concurrent Seat Booking System - schema
--
-- Runs automatically the FIRST time the Postgres container starts with an
-- empty volume. To re-run it: `docker compose down -v` then `docker compose up`.
--
-- The application code prevents overselling (atomic UPDATEs, row locks).
-- The constraints below are the LAST line of defence: even buggy code cannot
-- commit a state that breaks these invariants - Postgres rejects the write.
-- =============================================================================

CREATE TABLE users (
    id            BIGSERIAL PRIMARY KEY,
    email         TEXT        NOT NULL UNIQUE,
    password_hash TEXT        NOT NULL,
    role          TEXT        NOT NULL DEFAULT 'user',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT user_role_valid CHECK (role IN ('user', 'admin'))
);

CREATE TABLE events (
    id          BIGSERIAL PRIMARY KEY,
    name        TEXT        NOT NULL,
    starts_at   TIMESTAMPTZ,
    total_seats INT         NOT NULL,
    seats_sold  INT         NOT NULL DEFAULT 0,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT event_capacity_positive CHECK (total_seats > 0),
    -- INVARIANT: you can never sell more seats than exist.
    CONSTRAINT seats_sold_within_capacity CHECK (seats_sold BETWEEN 0 AND total_seats)
);

CREATE TABLE seats (
    id              BIGSERIAL PRIMARY KEY,
    event_id        BIGINT      NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    row_label       TEXT        NOT NULL,
    seat_number     INT         NOT NULL,
    status          TEXT        NOT NULL DEFAULT 'available',
    held_by         BIGINT      REFERENCES users(id),
    hold_expires_at TIMESTAMPTZ,
    booked_by       BIGINT      REFERENCES users(id),
    -- Bumped on every change. Clients use it to ignore out-of-order updates.
    version         INT         NOT NULL DEFAULT 0,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT seat_unique_position UNIQUE (event_id, row_label, seat_number),
    CONSTRAINT seat_number_positive CHECK (seat_number > 0),
    CONSTRAINT seat_status_valid CHECK (status IN ('available', 'held', 'booked')),
    -- INVARIANT: the owner columns must match the status. A seat cannot be
    -- "booked" without an owner, or "available" while still held by someone.
    CONSTRAINT seat_state_consistent CHECK (
           (status = 'available' AND held_by IS NULL     AND hold_expires_at IS NULL     AND booked_by IS NULL)
        OR (status = 'held'      AND held_by IS NOT NULL AND hold_expires_at IS NOT NULL AND booked_by IS NULL)
        OR (status = 'booked'    AND held_by IS NULL     AND hold_expires_at IS NULL     AND booked_by IS NOT NULL)
    )
);

CREATE INDEX seats_event_status_idx ON seats (event_id, status, id);
-- Partial index: the hold sweeper only ever looks at held seats.
CREATE INDEX seats_expired_holds_idx ON seats (hold_expires_at) WHERE status = 'held';

CREATE TABLE bookings (
    id         BIGSERIAL PRIMARY KEY,
    user_id    BIGINT      NOT NULL REFERENCES users(id),
    event_id   BIGINT      NOT NULL REFERENCES events(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX bookings_user_idx ON bookings (user_id, created_at DESC);

CREATE TABLE booking_seats (
    booking_id BIGINT NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
    seat_id    BIGINT NOT NULL REFERENCES seats(id),
    PRIMARY KEY (booking_id, seat_id),
    -- INVARIANT: a seat belongs to at most one booking.
    CONSTRAINT one_booking_per_seat UNIQUE (seat_id)
);

-- Refresh tokens are JWTs; this table tracks each one by its `jti` claim so it
-- can be used exactly once (rotation) and revoked (logout / theft detection).
CREATE TABLE refresh_tokens (
    jti         UUID        PRIMARY KEY,
    user_id     BIGINT      NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    -- All tokens produced by one login share a family. Reusing an old token
    -- revokes the whole family.
    family_id   UUID        NOT NULL,
    issued_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at  TIMESTAMPTZ NOT NULL,
    used_at     TIMESTAMPTZ,
    revoked_at  TIMESTAMPTZ,
    replaced_by UUID
);
CREATE INDEX refresh_tokens_family_idx ON refresh_tokens (family_id);
CREATE INDEX refresh_tokens_expiry_idx ON refresh_tokens (expires_at);

-- One row per (user, Idempotency-Key). The PRIMARY KEY is what makes two
-- concurrent retries of the same request collapse into one booking.
CREATE TABLE idempotency_keys (
    user_id         BIGINT      NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    idempotency_key TEXT        NOT NULL,
    request_hash    TEXT        NOT NULL,
    response_code   INT,
    response_body   JSONB,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, idempotency_key)
);
CREATE INDEX idempotency_keys_created_idx ON idempotency_keys (created_at);

-- DEMO ONLY. Deliberately has NO constraints so the naive endpoint can show
-- what overselling looks like when nothing stops it.
CREATE TABLE naive_bookings (
    id         BIGSERIAL PRIMARY KEY,
    user_id    BIGINT,
    event_id   BIGINT,
    seat_id    BIGINT,
    replica    TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
