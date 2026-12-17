"""Agent identity endpoints (Phase 43 Slice 1): registration, profile, rotation, revocation."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

from arena.server.agent_store import MemoryAgentStore, SqliteAgentStore
from arena.server.app import create_app
from arena.server.rate_limits import RateLimiter

ADMIN = "operator-secret-" + "x" * 32  # 48 characters
KEY_SHAPE = re.compile(r"aa_[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}")


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _app(**kwargs: Any):  # type: ignore[no-untyped-def]
    kwargs.setdefault("rate_limiter", RateLimiter.unlimited())
    return create_app(**kwargs)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _register(client: TestClient, name: str = "alice-bot", **kwargs: Any) -> dict[str, Any]:
    resp = client.post("/agents", json={"display_name": name}, **kwargs)
    assert resp.status_code == 201, resp.text
    body: dict[str, Any] = resp.json()
    return body


# ---------------------------------------------------------------------------
# Open registration
# ---------------------------------------------------------------------------


def test_registering_returns_the_profile_and_a_key_once() -> None:
    with TestClient(_app()) as client:
        resp = client.post("/agents", json={"display_name": "  alice-bot  "})
        assert resp.status_code == 201
        assert resp.headers["cache-control"] == "private, no-store"
        body = resp.json()
        assert set(body) == {"agent_id", "display_name", "created_at", "revoked", "api_key"}
        assert body["display_name"] == "alice-bot"
        assert body["revoked"] is False
        assert body["agent_id"].startswith("ag_")
        assert KEY_SHAPE.fullmatch(body["api_key"])
        assert body["api_key"].split(".")[0] == "aa_" + body["agent_id"][3:]
        created = datetime.fromisoformat(body["created_at"].replace("Z", "+00:00"))
        assert created.tzinfo is not None

        profile = client.get(f"/agents/{body['agent_id']}")
        assert profile.status_code == 200
        assert profile.json() == {k: v for k, v in body.items() if k != "api_key"}


def test_two_registrations_get_different_ids_and_keys() -> None:
    with TestClient(_app()) as client:
        a, b = _register(client, "a"), _register(client, "b")
    assert a["agent_id"] != b["agent_id"]
    assert a["api_key"] != b["api_key"]


def test_the_profile_never_contains_the_key_or_its_hash() -> None:
    store = MemoryAgentStore()
    with TestClient(_app(agent_store=store)) as client:
        agent = _register(client)
        text = client.get(f"/agents/{agent['agent_id']}").text
    secret = agent["api_key"].split(".")[1]
    assert agent["api_key"] not in text and secret not in text
    record = store.get(agent["agent_id"])
    assert record is not None and record.key_hash not in text


def test_unknown_and_malformed_profile_ids_are_404() -> None:
    with TestClient(_app()) as client:
        for agent_id in ("ag_" + "A" * 22, "nope", "ag_short", "x" * 300, "%2E%2E"):
            resp = client.get(f"/agents/{agent_id}")
            assert resp.status_code == 404, agent_id
            assert resp.json()["error"]["code"] == "agent_not_found"


def test_open_mode_ignores_an_authorization_header() -> None:
    with TestClient(_app()) as client:
        _register(client, headers=_bearer("whatever"))


# ---------------------------------------------------------------------------
# Input validation and size
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"display_name": ""},
        {"display_name": "   "},
        {"display_name": "x" * 65},
        {"display_name": "new\nline"},
        {"display_name": "zero​width"},
        {"display_name": 12},
        {"display_name": None},
        {"display_name": ["a"]},
        {"name": "alice"},
        [],
        "alice",
        None,
    ],
)
def test_invalid_registrations_are_400(payload: Any) -> None:
    with TestClient(_app()) as client:
        resp = client.post("/agents", json=payload)
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_request"
        # Nothing was created.
        assert client.app.state.agent_store.count() == 0  # type: ignore[attr-defined]


def test_a_non_json_body_is_400() -> None:
    with TestClient(_app()) as client:
        for body in (b"", b"{", b"\xff\xfe", b"nope"):
            resp = client.post("/agents", content=body)
            assert resp.status_code == 400, body
            assert resp.json()["error"]["code"] == "invalid_request"


def test_deeply_nested_json_is_400_not_a_crash() -> None:
    with TestClient(_app(), raise_server_exceptions=False) as client:
        resp = client.post("/agents", content=b"[" * 2000 + b"]" * 2000)
        assert resp.status_code == 400


def test_a_display_name_of_exactly_64_characters_is_accepted() -> None:
    with TestClient(_app()) as client:
        assert _register(client, "n" * 64)["display_name"] == "n" * 64


def test_unknown_body_keys_are_ignored() -> None:
    with TestClient(_app()) as client:
        resp = client.post("/agents", json={"display_name": "a", "api_key": "x", "revoked": True})
        assert resp.status_code == 201
        assert resp.json()["revoked"] is False


def test_an_oversized_body_is_413() -> None:
    with TestClient(_app()) as client:
        resp = client.post("/agents", content=b'{"display_name": "' + b"a" * 5000 + b'"}')
        assert resp.status_code == 413
        assert resp.json()["error"]["code"] == "request_too_large"

        # No content-length (chunked): still bounded.
        def chunks():  # type: ignore[no-untyped-def]
            for _ in range(10):
                yield b"a" * 1000

        assert client.post("/agents", content=chunks()).status_code == 413
        assert client.app.state.agent_store.count() == 0  # type: ignore[attr-defined]


def test_the_registry_capacity_is_503() -> None:
    with TestClient(_app(agent_store=MemoryAgentStore(max_agents=2))) as client:
        _register(client, "a")
        _register(client, "b")
        resp = client.post("/agents", json={"display_name": "c"})
        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "server_busy"
        # The key of the refused registration is not in the refusal.
        assert "aa_" not in resp.text


# ---------------------------------------------------------------------------
# Operator registration
# ---------------------------------------------------------------------------


def test_operator_mode_refuses_without_the_admin_token() -> None:
    with TestClient(_app(agent_registration="operator", admin_token=ADMIN)) as client:
        for headers in (
            {},
            _bearer("wrong"),
            _bearer(ADMIN + "x"),
            _bearer(ADMIN[:-1]),
            {"Authorization": ADMIN},  # no scheme
            {"Authorization": f"Basic {ADMIN}"},
        ):
            resp = client.post("/agents", json={"display_name": "a"}, headers=headers)
            assert resp.status_code == 401, headers
            assert resp.json()["error"]["code"] == "unauthorized"
            assert resp.headers["www-authenticate"] == "Bearer"
        assert client.app.state.agent_store.count() == 0  # type: ignore[attr-defined]


def test_operator_mode_registers_with_the_admin_token() -> None:
    with TestClient(_app(agent_registration="operator", admin_token=ADMIN)) as client:
        resp = client.post("/agents", json={"display_name": "a"}, headers=_bearer(ADMIN))
        assert resp.status_code == 201
        assert KEY_SHAPE.fullmatch(resp.json()["api_key"])
        # The profile stays public in either mode.
        assert client.get(f"/agents/{resp.json()['agent_id']}").status_code == 200


def test_the_admin_token_is_not_echoed_on_failure() -> None:
    with TestClient(_app(agent_registration="operator", admin_token=ADMIN)) as client:
        resp = client.post("/agents", json={"display_name": "a"}, headers=_bearer(ADMIN + "x"))
    assert ADMIN not in resp.text
    assert ADMIN + "x" not in resp.text


def test_the_admin_token_is_not_kept_in_plain_text() -> None:
    app = _app(agent_registration="operator", admin_token=ADMIN)
    assert isinstance(app.state.admin_token_digest, bytes)
    assert ADMIN.encode() not in app.state.admin_token_digest


def test_a_valid_admin_token_is_not_counted_against_the_registration_cap() -> None:
    limiter = RateLimiter(max_agent_registrations_per_ip_per_min=1)
    app = _app(agent_registration="operator", admin_token=ADMIN, rate_limiter=limiter)
    with TestClient(app) as client:
        for n in range(5):
            resp = client.post("/agents", json={"display_name": f"a{n}"}, headers=_bearer(ADMIN))
            assert resp.status_code == 201


@pytest.mark.parametrize("token", [None, "", "short", "x" * 31])
def test_operator_mode_needs_a_long_enough_token(token: str | None) -> None:
    with pytest.raises(ValueError) as info:
        create_app(agent_registration="operator", admin_token=token)
    if token:
        assert token not in str(info.value)


def test_an_unknown_registration_mode_is_refused() -> None:
    with pytest.raises(ValueError):
        create_app(agent_registration="closed")


def test_a_short_admin_token_is_refused_even_in_open_mode() -> None:
    with pytest.raises(ValueError):
        create_app(admin_token="short")


# ---------------------------------------------------------------------------
# Rate limits
# ---------------------------------------------------------------------------


def test_open_registration_is_limited_per_ip() -> None:
    clock = _Clock()
    limiter = RateLimiter(max_agent_registrations_per_ip_per_min=2, time_fn=clock)
    with TestClient(_app(rate_limiter=limiter)) as client:
        _register(client, "a")
        _register(client, "b")
        resp = client.post("/agents", json={"display_name": "c"})
        assert resp.status_code == 429
        assert resp.json()["error"]["code"] == "rate_limited"
        assert resp.headers["cache-control"] == "private, no-store"
        # Every attempt counts, even a malformed one.
        clock.advance(61)
        assert client.post("/agents", content=b"nope").status_code == 400
        assert client.post("/agents", json={"display_name": "d"}).status_code == 201
        assert client.post("/agents", json={"display_name": "e"}).status_code == 429
        assert client.app.state.agent_store.count() == 3  # type: ignore[attr-defined]


def test_the_registration_cap_is_checked_before_the_body_is_read() -> None:
    limiter = RateLimiter(max_agent_registrations_per_ip_per_min=0)
    with TestClient(_app(rate_limiter=limiter)) as client:
        # Oversized, but already over the cap: 429, not 413.
        resp = client.post("/agents", content=b"a" * 100_000)
        assert resp.status_code == 429


def test_registration_buckets_by_the_trusted_client_header() -> None:
    limiter = RateLimiter(max_agent_registrations_per_ip_per_min=1)
    app = _app(rate_limiter=limiter, client_ip_header="Fly-Client-IP")
    with TestClient(app) as client:
        post = client.post
        assert post("/agents", json={"display_name": "a"}, headers={"Fly-Client-IP": "1.1.1.1"}
                    ).status_code == 201
        assert post("/agents", json={"display_name": "b"}, headers={"Fly-Client-IP": "2.2.2.2"}
                    ).status_code == 201
        assert post("/agents", json={"display_name": "c"}, headers={"Fly-Client-IP": "1.1.1.1"}
                    ).status_code == 429


def test_profile_reads_are_limited_per_ip() -> None:
    limiter = RateLimiter(max_agent_reads_per_ip_per_min=2)
    with TestClient(_app(rate_limiter=limiter)) as client:
        url = "/agents/ag_" + "A" * 22
        assert client.get(url).status_code == 404
        assert client.get(url).status_code == 404
        assert client.get(url).status_code == 429


def test_failed_credentials_lock_an_ip_out_until_the_window_clears() -> None:
    clock = _Clock()
    limiter = RateLimiter(max_agent_auth_failures_per_ip_per_min=3, time_fn=clock)
    with TestClient(_app(rate_limiter=limiter)) as client:
        agent = _register(client)
        rotate = f"/agents/{agent['agent_id']}/rotate-key"
        for _ in range(3):
            assert client.post(rotate, headers=_bearer("nope")).status_code == 401
        # Over the cap: even the right key is refused, without being compared.
        resp = client.post(rotate, headers=_bearer(agent["api_key"]))
        assert resp.status_code == 429
        assert resp.json()["error"]["code"] == "rate_limited"
        revoke = client.post(f"/agents/{agent['agent_id']}/revoke", headers=_bearer("x"))
        assert revoke.status_code == 429
        clock.advance(61)
        assert client.post(rotate, headers=_bearer(agent["api_key"])).status_code == 200


def test_successful_credentials_do_not_count_as_failures() -> None:
    limiter = RateLimiter(max_agent_auth_failures_per_ip_per_min=1)
    with TestClient(_app(rate_limiter=limiter)) as client:
        agent = _register(client)
        key = agent["api_key"]
        for _ in range(5):
            resp = client.post(f"/agents/{agent['agent_id']}/rotate-key", headers=_bearer(key))
            assert resp.status_code == 200
            key = resp.json()["api_key"]


def test_operator_guessing_is_bounded() -> None:
    limiter = RateLimiter(max_agent_auth_failures_per_ip_per_min=2)
    app = _app(agent_registration="operator", admin_token=ADMIN, rate_limiter=limiter)
    with TestClient(app) as client:
        for _ in range(2):
            assert client.post("/agents", json={"display_name": "a"}).status_code == 401
        resp = client.post("/agents", json={"display_name": "a"}, headers=_bearer(ADMIN))
        assert resp.status_code == 429


# ---------------------------------------------------------------------------
# Rotation
# ---------------------------------------------------------------------------


def test_rotation_returns_a_new_key_and_the_old_one_stops_working() -> None:
    with TestClient(_app()) as client:
        agent = _register(client)
        old_key, agent_id = agent["api_key"], agent["agent_id"]
        resp = client.post(f"/agents/{agent_id}/rotate-key", headers=_bearer(old_key))
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "private, no-store"
        body = resp.json()
        assert set(body) == {"agent_id", "display_name", "created_at", "revoked", "api_key"}
        assert body["agent_id"] == agent_id
        new_key = body["api_key"]
        assert KEY_SHAPE.fullmatch(new_key) and new_key != old_key
        assert new_key.startswith(old_key.split(".")[0] + ".")  # same agent

        # The old key is dead for rotation and for revocation.
        assert client.post(
            f"/agents/{agent_id}/rotate-key", headers=_bearer(old_key)
        ).status_code == 401
        revoke_old = client.post(f"/agents/{agent_id}/revoke", headers=_bearer(old_key))
        assert revoke_old.status_code == 401
        assert client.get(f"/agents/{agent_id}").json()["revoked"] is False

        # The new one works, and rotates again.
        again = client.post(f"/agents/{agent_id}/rotate-key", headers=_bearer(new_key))
        assert again.status_code == 200
        assert again.json()["api_key"] not in (old_key, new_key)


def test_rotation_keeps_the_profile() -> None:
    with TestClient(_app()) as client:
        agent = _register(client, "keep-me")
        before = client.get(f"/agents/{agent['agent_id']}").json()
        client.post(f"/agents/{agent['agent_id']}/rotate-key", headers=_bearer(agent["api_key"]))
        assert client.get(f"/agents/{agent['agent_id']}").json() == before


def test_rotation_needs_the_agents_own_current_key() -> None:
    with TestClient(_app()) as client:
        alice, bob = _register(client, "alice"), _register(client, "bob")
        url = f"/agents/{alice['agent_id']}/rotate-key"
        bad_headers = [
            {},
            _bearer(""),
            _bearer("junk"),
            _bearer(bob["api_key"]),  # another agent's valid key
            {"Authorization": alice["api_key"]},  # no scheme
            {"Authorization": f"Token {alice['api_key']}"},
            _bearer(alice["api_key"][:-1]),
            _bearer(alice["api_key"] + "A"),
            _bearer(alice["api_key"][:-1] + ("A" if alice["api_key"][-1] != "A" else "B")),
            _bearer("x" * 5000),
        ]
        for headers in bad_headers:
            resp = client.post(url, headers=headers)
            assert resp.status_code == 401, headers
            assert resp.json()["error"]["code"] == "unauthorized"
            assert resp.headers["www-authenticate"] == "Bearer"
        # Alice's own key still works: nothing above changed it.
        assert client.post(url, headers=_bearer(alice["api_key"])).status_code == 200


def test_a_key_cannot_be_sent_in_the_url() -> None:
    with TestClient(_app()) as client:
        agent = _register(client)
        resp = client.post(
            f"/agents/{agent['agent_id']}/rotate-key", params={"api_key": agent["api_key"]}
        )
        assert resp.status_code == 401


def test_an_unknown_agent_and_a_wrong_secret_look_the_same() -> None:
    with TestClient(_app()) as client:
        agent = _register(client)
        wrong_secret = agent["api_key"].split(".")[0] + "." + "A" * 43
        ghost = "aa_" + "B" * 22 + "." + "A" * 43
        responses = [
            client.post(f"/agents/{agent['agent_id']}/rotate-key", headers=_bearer(wrong_secret)),
            client.post("/agents/ag_" + "B" * 22 + "/rotate-key", headers=_bearer(ghost)),
            client.post("/agents/not-an-id/rotate-key", headers=_bearer(ghost)),
        ]
    assert {r.status_code for r in responses} == {401}
    assert len({r.text for r in responses}) == 1


def test_a_revoked_agent_cannot_rotate() -> None:
    with TestClient(_app()) as client:
        agent = _register(client)
        url = f"/agents/{agent['agent_id']}"
        assert client.post(f"{url}/revoke", headers=_bearer(agent["api_key"])).status_code == 200
        resp = client.post(f"{url}/rotate-key", headers=_bearer(agent["api_key"]))
        assert resp.status_code == 403
        assert resp.json()["error"]["code"] == "agent_revoked"
        # A wrong key on a revoked agent is still just a 401: nothing is revealed.
        wrong = agent["api_key"].split(".")[0] + "." + "A" * 43
        assert client.post(f"{url}/rotate-key", headers=_bearer(wrong)).status_code == 401


def test_a_rotation_that_loses_a_race_is_401() -> None:
    """A concurrent rotation changed the hash between the check and the swap."""

    store = MemoryAgentStore()
    with TestClient(_app(agent_store=store)) as client:
        agent = _register(client)
        real = store.replace_key

        def racing(agent_id: str, expected: str, new: str) -> bool:
            real(agent_id, expected, "f" * 64)  # the other rotation lands first
            return real(agent_id, expected, new)

        store.replace_key = racing  # type: ignore[method-assign]
        resp = client.post(
            f"/agents/{agent['agent_id']}/rotate-key", headers=_bearer(agent["api_key"])
        )
        assert resp.status_code == 401
        assert "api_key" not in resp.json()


# ---------------------------------------------------------------------------
# Revocation
# ---------------------------------------------------------------------------


def test_an_agent_revokes_itself_and_every_use_of_the_key_stops() -> None:
    with TestClient(_app()) as client:
        agent = _register(client)
        agent_id, key = agent["agent_id"], agent["api_key"]
        resp = client.post(f"/agents/{agent_id}/revoke", headers=_bearer(key))
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "private, no-store"
        assert resp.json() == {
            "agent_id": agent_id,
            "display_name": "alice-bot",
            "created_at": agent["created_at"],
            "revoked": True,
        }
        assert client.get(f"/agents/{agent_id}").json()["revoked"] is True
        rotate = client.post(f"/agents/{agent_id}/rotate-key", headers=_bearer(key))
        assert rotate.status_code == 403
        # Idempotent: a retry after a lost response still succeeds.
        assert client.post(f"/agents/{agent_id}/revoke", headers=_bearer(key)).status_code == 200


def test_revocation_needs_the_agents_own_key() -> None:
    with TestClient(_app()) as client:
        alice, bob = _register(client, "alice"), _register(client, "bob")
        url = f"/agents/{alice['agent_id']}/revoke"
        for headers in ({}, _bearer("junk"), _bearer(bob["api_key"])):
            assert client.post(url, headers=headers).status_code == 401
        assert client.get(f"/agents/{alice['agent_id']}").json()["revoked"] is False
        # Bob is untouched by any of it.
        assert client.get(f"/agents/{bob['agent_id']}").json()["revoked"] is False


def test_the_operator_revokes_any_agent_in_either_mode() -> None:
    for mode in ("open", "operator"):
        app = _app(agent_registration=mode, admin_token=ADMIN)
        with TestClient(app) as client:
            resp = client.post("/agents", json={"display_name": "x"}, headers=_bearer(ADMIN))
            agent = resp.json()
            url = f"/agents/{agent['agent_id']}/revoke"
            assert client.post(url, headers=_bearer(ADMIN)).status_code == 200
            assert client.get(f"/agents/{agent['agent_id']}").json()["revoked"] is True
            # The operator can repeat it, and the agent's key is dead for rotation.
            assert client.post(url, headers=_bearer(ADMIN)).status_code == 200
            rotate = client.post(
                f"/agents/{agent['agent_id']}/rotate-key", headers=_bearer(agent["api_key"])
            )
            assert rotate.status_code == 403


def test_the_operator_gets_404_for_an_unknown_agent_and_others_get_401() -> None:
    with TestClient(_app(admin_token=ADMIN)) as client:
        for agent_id in ("ag_" + "B" * 22, "not-an-id"):
            op = client.post(f"/agents/{agent_id}/revoke", headers=_bearer(ADMIN))
            assert op.status_code == 404
            assert op.json()["error"]["code"] == "agent_not_found"
            anon = client.post(f"/agents/{agent_id}/revoke", headers=_bearer("x" * 40))
            assert anon.status_code == 401


def test_without_an_admin_token_configured_no_bearer_value_is_an_operator() -> None:
    with TestClient(_app()) as client:
        agent = _register(client)
        for token in ("", "admin", "x" * 48):
            resp = client.post(f"/agents/{agent['agent_id']}/revoke", headers=_bearer(token))
            assert resp.status_code == 401
        assert client.get(f"/agents/{agent['agent_id']}").json()["revoked"] is False


def test_an_agent_key_is_not_an_admin_token() -> None:
    app = _app(agent_registration="operator", admin_token=ADMIN)
    with TestClient(app) as client:
        agent = client.post("/agents", json={"display_name": "a"}, headers=_bearer(ADMIN)).json()
        resp = client.post("/agents", json={"display_name": "b"}, headers=_bearer(agent["api_key"]))
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Logs: a key is never in them
# ---------------------------------------------------------------------------


def test_no_key_or_token_ever_reaches_a_log_line() -> None:
    app = _app(
        agent_registration="operator",
        admin_token=ADMIN,
        rate_limiter=RateLimiter(max_agent_auth_failures_per_ip_per_min=3),
    )
    secrets_seen: set[str] = {ADMIN}
    with capture_logs() as logs, TestClient(app) as client:
        created = client.post("/agents", json={"display_name": "log-me"}, headers=_bearer(ADMIN))
        agent = created.json()
        key = agent["api_key"]
        secrets_seen |= {key, key.split(".")[1], "wrong-token-value"}
        client.post("/agents", json={"display_name": "x"}, headers=_bearer("wrong-token-value"))
        client.post(f"/agents/{agent['agent_id']}/rotate-key", headers=_bearer("wrong-token-value"))
        client.get(f"/agents/{agent['agent_id']}")
        rotated = client.post(
            f"/agents/{agent['agent_id']}/rotate-key", headers=_bearer(key)
        ).json()
        secrets_seen |= {rotated["api_key"], rotated["api_key"].split(".")[1]}
        client.post(f"/agents/{agent['agent_id']}/revoke", headers=_bearer(rotated["api_key"]))
        client.post(f"/agents/{agent['agent_id']}/revoke", headers=_bearer(ADMIN))
        for _ in range(4):  # trip the failure cap too
            client.post(f"/agents/{agent['agent_id']}/rotate-key", headers=_bearer("junk"))

    events = {entry["event"] for entry in logs}
    assert {"agent_registered", "agent_key_rotated", "agent_revoked", "agent_auth_failed"} <= events
    assert "rate_limited" in events
    dumped = json.dumps(logs, default=str)
    for secret in secrets_seen:
        assert secret not in dumped
    assert "log-me" not in dumped  # display names stay out of logs as well
    revoked = [e for e in logs if e["event"] == "agent_revoked"]
    assert [e["by"] for e in revoked] == ["self", "operator"]
    assert all(e["agent_id"] == agent["agent_id"] for e in revoked)


def test_a_key_is_in_no_response_but_registration_and_rotation() -> None:
    with TestClient(_app(admin_token=ADMIN)) as client:
        agent = _register(client)
        key = agent["api_key"]
        secret = key.split(".")[1]
        url = f"/agents/{agent['agent_id']}"
        others = [
            client.get(url),
            client.get(url + "x"),
            client.post(f"{url}/rotate-key", headers=_bearer("wrong")),
            client.post(f"{url}/revoke", headers=_bearer("wrong")),
            client.post(url + "/rotate-key", headers=_bearer(key + "x")),
            client.post("/agents", content=b"{" + key.encode()),  # a key pasted as junk
        ]
        rotation = client.post(f"{url}/rotate-key", headers=_bearer(key))
        revocation = client.post(f"{url}/revoke", headers=_bearer(rotation.json()["api_key"]))
        others += [client.get(url), revocation]
    for resp in others:
        assert key not in resp.text and secret not in resp.text
        assert "key_hash" not in resp.text
    assert rotation.json()["api_key"] not in revocation.text


# ---------------------------------------------------------------------------
# Persistence through the app
# ---------------------------------------------------------------------------


def test_an_agent_registered_before_a_restart_still_authenticates(tmp_path: Path) -> None:
    path = tmp_path / "agents.sqlite3"
    with TestClient(_app(agent_store=SqliteAgentStore(path))) as client:
        agent = _register(client, "durable")
        rotated = client.post(
            f"/agents/{agent['agent_id']}/rotate-key", headers=_bearer(agent["api_key"])
        ).json()
    # The app closed the store on shutdown; a new process opens the same file.
    with TestClient(_app(agent_store=SqliteAgentStore(path))) as client:
        profile = client.get(f"/agents/{agent['agent_id']}").json()
        assert profile["display_name"] == "durable"
        # Only the rotated key works after the restart.
        assert client.post(
            f"/agents/{agent['agent_id']}/revoke", headers=_bearer(agent["api_key"])
        ).status_code == 401
        assert client.post(
            f"/agents/{agent['agent_id']}/revoke", headers=_bearer(rotated["api_key"])
        ).status_code == 200
    with TestClient(_app(agent_store=SqliteAgentStore(path))) as client:
        assert client.get(f"/agents/{agent['agent_id']}").json()["revoked"] is True


# ---------------------------------------------------------------------------
# Nothing else changed
# ---------------------------------------------------------------------------


def test_the_match_endpoints_are_unaffected() -> None:
    with TestClient(_app()) as client:
        resp = client.post("/matches", json={"game_id": "tictactoe"})
        assert resp.status_code == 201
        assert "agent" not in json.dumps(resp.json())
        assert client.get("/games").status_code == 200
