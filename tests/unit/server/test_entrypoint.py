"""The production entry point must run the WebSocket implementation the handlers
need (found by a real-server check during Phase 38: every match aborted
peer_disconnected under the default implementation, while every test passed on
sansio)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest


def test_python_m_arena_server_runs_sansio(monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn

    from arena.server.__main__ import main
    from arena.server.config import UVICORN_WS_IMPL

    captured: dict = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: captured.update(kwargs))
    monkeypatch.setattr(sys, "argv", ["arena.server", "--port", "9999", "--log-level", "WARNING"])
    main()

    assert UVICORN_WS_IMPL == "websockets-sansio"
    assert captured["ws"] == UVICORN_WS_IMPL
    # A dead reader (a spectator that stopped reading) is found and dropped.
    assert captured["ws_ping_interval"] > 0 and captured["ws_ping_timeout"] > 0
    assert captured["ws_max_size"] <= 1 << 20
    # Node's WebSocket client (the TypeScript SDK) broke on compressed frames.
    assert captured["ws_per_message_deflate"] is False
    assert captured["port"] == 9999


# ── Phase 40 Slice 3: persistence and proxy configuration ──────────────────


def _run_main(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> dict:
    import uvicorn

    from arena.server.__main__ import main

    captured: dict = {}

    def fake_run(app, **kwargs):  # type: ignore[no-untyped-def]
        captured["app"] = app
        captured.update(kwargs)

    monkeypatch.setattr(uvicorn, "run", fake_run)
    main(["--log-level", "WARNING", *argv])
    return captured


def test_the_default_store_is_bounded_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    from arena.server.transcript_store import DEFAULT_MEMORY_MAX_BYTES, MemoryTranscriptStore

    for name in ("ARENA_TRANSCRIPT_STORE", "ARENA_CLIENT_IP_HEADER"):
        monkeypatch.delenv(name, raising=False)
    app = _run_main(monkeypatch, [])["app"]
    store = app.state.transcript_store
    assert isinstance(store, MemoryTranscriptStore)
    assert store.policy.max_bytes == DEFAULT_MEMORY_MAX_BYTES
    assert app.state.client_ip_header is None


def test_flags_configure_a_durable_store(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from arena.server.transcript_store import DEFAULT_MAX_BYTES, SqliteTranscriptStore

    path = tmp_path / "arena.sqlite3"
    app = _run_main(
        monkeypatch,
        [
            "--transcript-store",
            f"sqlite:{path}",
            "--transcript-ttl-s",
            "3600",
            "--transcript-max-entries",
            "50",
            "--client-ip-header",
            "Fly-Client-IP",
        ],
    )["app"]
    store = app.state.transcript_store
    try:
        assert isinstance(store, SqliteTranscriptStore)
        assert (store.policy.ttl_s, store.policy.max_entries) == (3600.0, 50)
        assert store.policy.max_bytes == DEFAULT_MAX_BYTES
        assert app.state.client_ip_header == "Fly-Client-IP"
    finally:
        store.close()


def test_environment_variables_configure_the_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from arena.server.transcript_store import FileTranscriptStore

    monkeypatch.setenv("ARENA_TRANSCRIPT_STORE", f"file:{tmp_path / 't'}")
    monkeypatch.setenv("ARENA_TRANSCRIPT_TTL_S", "120")
    monkeypatch.setenv("ARENA_TRANSCRIPT_MAX_BYTES", "4096")
    store = _run_main(monkeypatch, [])["app"].state.transcript_store
    assert isinstance(store, FileTranscriptStore)
    assert (store.policy.ttl_s, store.policy.max_bytes) == (120.0, 4096)


@pytest.mark.parametrize(
    ("argv", "env"),
    [
        (["--transcript-store", "postgres:x"], {}),
        (["--transcript-ttl-s", "0"], {}),
        ([], {"ARENA_TRANSCRIPT_MAX_ENTRIES": "zero"}),
    ],
)
def test_bad_settings_exit_with_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], env: dict
) -> None:
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(SystemExit) as info:
        _run_main(monkeypatch, argv)
    assert info.value.code == 2


def test_a_trusted_client_ip_header_buckets_rate_limits() -> None:
    from fastapi.testclient import TestClient

    from arena.server.app import create_app
    from arena.server.rate_limits import RateLimiter

    app = create_app(
        rate_limiter=RateLimiter(max_transcript_reads_per_ip_per_min=1),
        client_ip_header="Fly-Client-IP",
    )
    url = "/matches/unknown/public-transcript"
    with TestClient(app) as client:
        assert client.get(url, headers={"Fly-Client-IP": "1.1.1.1"}).status_code == 404
        # Same peer, different client behind the proxy: its own bucket.
        assert client.get(url, headers={"Fly-Client-IP": "2.2.2.2"}).status_code == 404
        assert client.get(url, headers={"Fly-Client-IP": "1.1.1.1"}).status_code == 429


def test_without_the_setting_the_header_is_ignored() -> None:
    from fastapi.testclient import TestClient

    from arena.server.app import create_app
    from arena.server.rate_limits import RateLimiter

    app = create_app(rate_limiter=RateLimiter(max_transcript_reads_per_ip_per_min=1))
    url = "/matches/unknown/public-transcript"
    with TestClient(app) as client:
        assert client.get(url, headers={"Fly-Client-IP": "1.1.1.1"}).status_code == 404
        assert client.get(url, headers={"Fly-Client-IP": "2.2.2.2"}).status_code == 429


def test_an_unopenable_store_is_a_usage_error(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    blocker = tmp_path / "a-file"
    blocker.write_text("not a directory")
    with pytest.raises(SystemExit) as info:
        _run_main(monkeypatch, ["--transcript-store", f"sqlite:{blocker / 'db.sqlite3'}"])
    assert info.value.code == 2


# ── Phase 43 Slice 1: agent identity configuration ─────────────────────────

TOKEN = "kQ3vXw9Lr2Zt8NbYh5Pd7UcAe1GjSm4F"  # not a secret: a test value

_AGENT_ENV = (
    "ARENA_AGENT_REGISTRATION",
    "ARENA_AGENT_STORE",
    "ARENA_MAX_AGENTS",
    "ARENA_ADMIN_TOKEN",
)


def _clean_agent_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _AGENT_ENV:
        monkeypatch.delenv(name, raising=False)


def test_agent_defaults_are_open_registration_in_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    from arena.server.agent_store import DEFAULT_MAX_AGENTS, MemoryAgentStore

    _clean_agent_env(monkeypatch)
    app = _run_main(monkeypatch, [])["app"]
    assert app.state.agent_registration == "open"
    assert app.state.admin_token_digest is None
    assert isinstance(app.state.agent_store, MemoryAgentStore)
    assert app.state.agent_store.max_agents == DEFAULT_MAX_AGENTS


def test_flags_and_environment_configure_agents(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from arena.server.agent_store import SqliteAgentStore

    _clean_agent_env(monkeypatch)
    token = TOKEN
    monkeypatch.setenv("ARENA_ADMIN_TOKEN", token)
    monkeypatch.setenv("ARENA_MAX_AGENTS", "7")
    path = tmp_path / "agents.sqlite3"
    app = _run_main(
        monkeypatch,
        ["--agent-registration", "operator", "--agent-store", f"sqlite:{path}"],
    )["app"]
    store = app.state.agent_store
    try:
        assert app.state.agent_registration == "operator"
        assert isinstance(store, SqliteAgentStore) and store.max_agents == 7
        assert app.state.admin_token_digest is not None
    finally:
        store.close()


def test_registration_mode_can_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    _clean_agent_env(monkeypatch)
    monkeypatch.setenv("ARENA_AGENT_REGISTRATION", "operator")
    monkeypatch.setenv("ARENA_ADMIN_TOKEN", TOKEN)
    assert _run_main(monkeypatch, [])["app"].state.agent_registration == "operator"


def test_there_is_no_flag_for_the_admin_token() -> None:
    from arena.server.__main__ import build_parser

    options = {opt for action in build_parser()._actions for opt in action.option_strings}
    assert not {o for o in options if "token" in o and "transcript" not in o}
    assert not {o for o in options if "admin" in o or "secret" in o or "key" in o}


@pytest.mark.parametrize(
    ("argv", "env"),
    [
        (["--agent-registration", "operator"], {}),  # no token
        (["--agent-registration", "operator"], {"ARENA_ADMIN_TOKEN": "short"}),
        ([], {"ARENA_ADMIN_TOKEN": "short"}),  # even when registration is open
        ([], {"ARENA_AGENT_REGISTRATION": "closed"}),
        (["--agent-registration", "closed"], {}),
        (["--agent-store", "postgres:x"], {}),
        (["--max-agents", "0"], {}),
        ([], {"ARENA_MAX_AGENTS": "many"}),
    ],
)
def test_bad_agent_settings_exit_with_a_usage_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    env: dict,
) -> None:
    _clean_agent_env(monkeypatch)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(SystemExit) as info:
        _run_main(monkeypatch, argv)
    assert info.value.code == 2
    # The token's value never reaches the error output.
    assert env.get("ARENA_ADMIN_TOKEN", "\0") not in capsys.readouterr().err


def test_the_admin_token_is_not_logged_at_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    import structlog

    class _Recorder:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict]] = []

        def info(self, event: str, **fields) -> None:  # type: ignore[no-untyped-def]
            self.calls.append((event, fields))

        warning = info

    recorder = _Recorder()
    monkeypatch.setattr(structlog, "get_logger", lambda *a, **k: recorder)
    _clean_agent_env(monkeypatch)
    token = "secret-operator-token-" + "z9Qx" * 6
    monkeypatch.setenv("ARENA_ADMIN_TOKEN", token)
    _run_main(monkeypatch, [])
    config = [fields for event, fields in recorder.calls if event == "server_config"]
    assert len(config) == 1
    assert config[0]["admin_token_configured"] is True
    assert config[0]["agent_registration"] == "open"
    assert token not in str(recorder.calls)


def test_the_agent_store_follows_the_transcript_stores_data_location(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from arena.server.agent_store import MemoryAgentStore, SqliteAgentStore

    _clean_agent_env(monkeypatch)
    monkeypatch.delenv("ARENA_TRANSCRIPT_STORE", raising=False)
    data = tmp_path / "data"
    cases = [
        (["--transcript-store", f"sqlite:{data}/t.sqlite3"], data / "agents.sqlite3"),
        (["--transcript-store", f"file:{data}/tr"], data / "tr" / "agents.sqlite3"),
    ]
    for argv, expected in cases:
        store = _run_main(monkeypatch, argv)["app"].state.agent_store
        try:
            assert isinstance(store, SqliteAgentStore)
            assert store.path == expected
        finally:
            store.close()
    # No data location: memory. An explicit choice always wins.
    assert isinstance(_run_main(monkeypatch, [])["app"].state.agent_store, MemoryAgentStore)
    explicit = _run_main(
        monkeypatch,
        ["--transcript-store", f"sqlite:{data}/t.sqlite3", "--agent-store", "memory"],
    )["app"].state.agent_store
    assert isinstance(explicit, MemoryAgentStore)


def test_require_agent_auth_is_off_by_default_and_a_flag_or_variable_turns_it_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_agent_env(monkeypatch)
    monkeypatch.delenv("ARENA_REQUIRE_AGENT_AUTH", raising=False)
    assert _run_main(monkeypatch, [])["app"].state.require_agent_auth is False
    durable = ["--agent-store", f"sqlite:{tmp_path}/a.sqlite3"]
    app = _run_main(monkeypatch, ["--require-agent-auth", *durable])["app"]
    assert app.state.require_agent_auth is True
    app.state.agent_store.close()
    for value, expected in (("1", True), ("true", True), ("0", False), ("", False)):
        monkeypatch.setenv("ARENA_REQUIRE_AGENT_AUTH", value)
        app = _run_main(monkeypatch, durable)["app"]
        assert app.state.require_agent_auth is expected
        app.state.agent_store.close()


def test_require_agent_auth_refuses_a_memory_store_unless_told_otherwise(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clean_agent_env(monkeypatch)
    monkeypatch.delenv("ARENA_ALLOW_EPHEMERAL_AGENTS", raising=False)
    with pytest.raises(SystemExit):
        _run_main(monkeypatch, ["--require-agent-auth"])
    assert "loses every key on restart" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        _run_main(monkeypatch, ["--require-agent-auth", "--agent-store", "memory"])
    # the override, as a flag and as a variable
    app = _run_main(monkeypatch, ["--require-agent-auth", "--allow-ephemeral-agents"])["app"]
    assert app.state.require_agent_auth is True
    monkeypatch.setenv("ARENA_ALLOW_EPHEMERAL_AGENTS", "1")
    assert _run_main(monkeypatch, ["--require-agent-auth"])["app"].state.require_agent_auth


def test_a_memory_agent_store_logs_a_loud_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    import structlog

    calls: list[str] = []

    class _Recorder:
        def info(self, event: str, **fields) -> None:  # type: ignore[no-untyped-def]
            calls.append("info:" + event)

        def warning(self, event: str, **fields) -> None:  # type: ignore[no-untyped-def]
            calls.append("warning:" + event)

    monkeypatch.setattr(structlog, "get_logger", lambda *a, **k: _Recorder())
    _clean_agent_env(monkeypatch)
    _run_main(monkeypatch, [])
    assert "warning:agent_store_ephemeral" in calls


def test_reservation_join_deadline_flag_variable_and_bounds(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clean_agent_env(monkeypatch)
    monkeypatch.delenv("ARENA_RESERVATION_JOIN_DEADLINE_MS", raising=False)
    assert _run_main(monkeypatch, [])["app"].state.reservation_join_deadline_ms == 600_000
    app = _run_main(monkeypatch, ["--reservation-join-deadline-ms", "1500"])["app"]
    assert app.state.reservation_join_deadline_ms == 1500
    monkeypatch.setenv("ARENA_RESERVATION_JOIN_DEADLINE_MS", "2500")
    assert _run_main(monkeypatch, [])["app"].state.reservation_join_deadline_ms == 2500
    for bad in ("0", "3600001", "soon"):
        with pytest.raises(SystemExit):
            _run_main(monkeypatch, ["--reservation-join-deadline-ms", bad])
    capsys.readouterr()
