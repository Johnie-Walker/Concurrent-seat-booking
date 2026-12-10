"""Race-condition demo: 40 buyers, 1 seat, three versions of the booking code.

    python scripts/race_demo.py            (stack must be running)
    python scripts/race_demo.py --buyers 100

1. NAIVE        SELECT status; ...work...; UPDATE.  No protection.
2. CONSTRAINED  Same broken code, but the database CHECK/UNIQUE constraints
                reject the extra bookings.
3. FIXED        The real endpoint: one atomic conditional UPDATE.
"""

import argparse
import asyncio
import sys
import time
from collections import Counter
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
from helpers import BASE_URL, admin_login, async_client, create_event, new_key, register_users  # noqa: E402

BOLD, RED, GREEN, YELLOW, DIM, RESET = "\033[1m", "\033[31m", "\033[32m", "\033[33m", "\033[2m", "\033[0m"


def banner(title: str) -> None:
    print(f"\n{BOLD}{'=' * 70}\n {title}\n{'=' * 70}{RESET}")


def report(responses: list[httpx.Response], elapsed: float) -> int:
    winners = sum(r.status_code in (200, 201) for r in responses)
    codes = Counter(r.status_code for r in responses)
    replicas = Counter(r.headers.get("x-served-by", "?") for r in responses)
    print(f"  responses : {dict(sorted(codes.items()))}")
    print(f"  replicas  : {dict(sorted(replicas.items()))}")
    print(f"  time      : {elapsed * 1000:.0f} ms")
    return winners


async def race(client, buyers, make_request) -> tuple[list[httpx.Response], float]:
    start = time.perf_counter()
    responses = await asyncio.gather(*(make_request(b) for b in buyers))
    return responses, time.perf_counter() - start


async def main(n_buyers: int) -> int:
    with httpx.Client(base_url=BASE_URL, timeout=30) as sync:
        try:
            sync.get("/health").raise_for_status()
        except Exception:
            print(f"{RED}Stack not reachable at {BASE_URL}. Run: docker compose up -d --build{RESET}")
            return 2
        admin = admin_login(sync)
        events = [create_event(sync, admin, 1, 1, name=f"race demo: {label}") for label in ("naive", "constrained", "fixed")]

    async with async_client() as client:
        print(f"Registering {n_buyers} buyers...")
        buyers = await register_users(client, n_buyers, prefix="demo")

        # ---------------------------------------------------------------- 1
        ev = events[0]
        seat = ev["seat_ids"][0]
        banner(f"1. NAIVE check-then-act   ({n_buyers} buyers -> 1 seat)")
        print(f"{DIM}  status = SELECT status ...; if available: sleep; UPDATE ...{RESET}")
        responses, t = await race(
            client, buyers, lambda b: client.post(f"/demo/events/{ev['id']}/seats/{seat}/book-naive", headers=b.headers)
        )
        winners = report(responses, t)
        recorded = (await client.get(f"/demo/events/{ev['id']}/seats/{seat}/naive-bookings")).json()["naive_bookings"]
        print(f"  {RED}{BOLD}{winners} buyers were told they got the ONE seat "
              f"({recorded} bookings recorded). OVERSOLD.{RESET}")

        # ---------------------------------------------------------------- 2
        ev = events[1]
        seat = ev["seat_ids"][0]
        banner("2. SAME naive code + database CHECK / UNIQUE constraints")
        print(f"{DIM}  CHECK (seats_sold BETWEEN 0 AND total_seats), UNIQUE (booking_seats.seat_id){RESET}")
        responses, t = await race(
            client,
            buyers,
            lambda b: client.post(f"/demo/events/{ev['id']}/seats/{seat}/book-naive-constrained", headers=b.headers),
        )
        winners = report(responses, t)
        blocked = Counter(
            r.json()["detail"].get("constraint", "status check")
            for r in responses
            if r.status_code == 409 and isinstance(r.json().get("detail"), dict)
        )
        sold = (await client.get(f"/events/{ev['id']}")).json()["seats_sold"]
        print(f"  blocked by: {dict(blocked)}")
        colour = GREEN if winners == 1 else RED
        print(f"  {colour}{BOLD}{winners} winner, seats_sold = {sold}. The database refused to oversell.{RESET}")
        print(f"  {YELLOW}...but losers only fail AFTER the slow work (a real system may have charged them).{RESET}")

        # ---------------------------------------------------------------- 3
        ev = events[2]
        seat = ev["seat_ids"][0]
        banner("3. FIXED: atomic conditional UPDATE")
        print(f"{DIM}  UPDATE seats SET status='booked' ... WHERE id=$1 AND status='available' RETURNING id{RESET}")
        responses, t = await race(
            client,
            buyers,
            lambda b: client.post(
                f"/events/{ev['id']}/bookings", json={"seat_ids": [seat]}, headers={**b.headers, **new_key()}
            ),
        )
        winners = report(responses, t)
        sold = (await client.get(f"/events/{ev['id']}")).json()["seats_sold"]
        colour = GREEN if winners == 1 else RED
        print(f"  {colour}{BOLD}{winners} winner, {n_buyers - winners} clean 409s, seats_sold = {sold}.{RESET}")

    print()
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--buyers", type=int, default=40)
    args = parser.parse_args()
    if sys.platform == "win32":
        import os

        os.system("")  # enable ANSI colours in the Windows console
    sys.exit(asyncio.run(main(args.buyers)))
