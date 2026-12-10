import httpx
import pytest

from helpers import BASE_URL, admin_login, create_event


def pytest_sessionstart(session):
    try:
        httpx.get(f"{BASE_URL}/health", timeout=3).raise_for_status()
    except Exception as exc:
        pytest.exit(
            f"The stack isn't reachable at {BASE_URL} ({exc}).\n"
            "Start it first:  docker compose up -d --build",
            returncode=2,
        )


@pytest.fixture(scope="session")
def sync_client():
    with httpx.Client(base_url=BASE_URL, timeout=30) as client:
        yield client


@pytest.fixture(scope="session")
def admin_headers(sync_client):
    return admin_login(sync_client)


@pytest.fixture
def make_event(sync_client, admin_headers, request):
    """make_event(rows, seats_per_row) -> new event with its seats."""

    def _make(rows: int = 1, seats_per_row: int = 1) -> dict:
        return create_event(sync_client, admin_headers, rows, seats_per_row, name=f"test: {request.node.name}")

    return _make
