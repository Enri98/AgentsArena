"""Agent identity over real HTTP (Phase 43 Slice 1): the app behind uvicorn, not a TestClient."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any

import pytest

from arena.server.app import create_app
from arena.server.rate_limits import RateLimiter
from tests.integration.conftest import RunningServer, serve

ADMIN = "integration-admin-token-" + "q" * 24


def _lower(headers: Any) -> dict[str, str]:
    return {k.lower(): v for k, v in headers.items()}


def _call(
    base: str, method: str, path: str, *, body: Any = None, token: str | None = None
) -> tuple[int, dict[str, Any], dict[str, str]]:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(base + path, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    if token is not None:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=10) as resp:
            return resp.status, json.loads(resp.read()), _lower(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read()), _lower(exc.headers)


@pytest.fixture(scope="module")
def open_server() -> Iterator[RunningServer]:
    with serve(create_app(rate_limiter=RateLimiter.unlimited())) as running:
        yield running


@pytest.fixture(scope="module")
def operator_server() -> Iterator[RunningServer]:
    app = create_app(
        rate_limiter=RateLimiter.unlimited(), agent_registration="operator", admin_token=ADMIN
    )
    with serve(app) as running:
        yield running


def test_the_whole_lifecycle_over_tcp(open_server: RunningServer) -> None:
    base = open_server.http_base_url
    status, agent, headers = _call(base, "POST", "/agents", body={"display_name": "tcp-bot"})
    assert status == 201 and headers["cache-control"] == "private, no-store"
    agent_id, key = agent["agent_id"], agent["api_key"]

    status, profile, _ = _call(base, "GET", f"/agents/{agent_id}")
    assert status == 200 and "api_key" not in profile and profile["display_name"] == "tcp-bot"

    status, rotated, _ = _call(base, "POST", f"/agents/{agent_id}/rotate-key", token=key)
    assert status == 200 and rotated["api_key"] != key
    status, _, _ = _call(base, "POST", f"/agents/{agent_id}/rotate-key", token=key)
    assert status == 401

    status, revoked, _ = _call(base, "POST", f"/agents/{agent_id}/revoke", token=rotated["api_key"])
    assert status == 200 and revoked["revoked"] is True
    status, _, _ = _call(base, "POST", f"/agents/{agent_id}/rotate-key", token=rotated["api_key"])
    assert status == 403


def test_operator_mode_over_tcp(operator_server: RunningServer) -> None:
    base = operator_server.http_base_url
    status, body, headers = _call(base, "POST", "/agents", body={"display_name": "x"})
    assert status == 401 and headers["www-authenticate"] == "Bearer"
    assert body["error"]["code"] == "unauthorized"
    status, agent, _ = _call(base, "POST", "/agents", body={"display_name": "x"}, token=ADMIN)
    assert status == 201
    status, revoked, _ = _call(base, "POST", f"/agents/{agent['agent_id']}/revoke", token=ADMIN)
    assert status == 200 and revoked["revoked"] is True


def test_matches_still_work_alongside_identity(open_server: RunningServer) -> None:
    status, body, _ = _call(
        open_server.http_base_url, "POST", "/matches", body={"game_id": "tictactoe"}
    )
    assert status == 201 and body["lifecycle"] == "created"


def test_the_failure_cap_holds_under_a_concurrent_burst() -> None:
    """Checking the cap, awaiting, then recording let 11 of 40 through a cap of 10."""

    import threading

    limiter = RateLimiter(max_agent_key_failures_per_agent_per_ip_per_min=10)
    with serve(create_app(rate_limiter=limiter)) as running:
        base = running.http_base_url
        _, agent, _ = _call(base, "POST", "/agents", body={"display_name": "burst"})
        bad_key = agent["api_key"][:-1] + ("A" if agent["api_key"][-1] != "A" else "B")
        statuses: list[int] = []
        barrier = threading.Barrier(40)

        def attempt() -> None:
            barrier.wait()
            status, _, _ = _call(
                base, "POST", f"/agents/{agent['agent_id']}/rotate-key", token=bad_key
            )
            statuses.append(status)

        threads = [threading.Thread(target=attempt) for _ in range(40)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert statuses.count(401) == 10
    assert statuses.count(429) == 30
