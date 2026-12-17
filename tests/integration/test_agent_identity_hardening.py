"""Hardening of the client side of agent identity (Phase 43 final review)."""

from __future__ import annotations

import asyncio
import http.server
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest

from arena.core.text import strip_controls
from arena.sdk import (
    AgentApiError,
    AuthenticationError,
    SdkError,
    Session,
    connect,
    get_agent,
    register_agent,
    revoke_agent,
    rotate_agent_key,
)
from arena.sdk._identity import (
    check_key_destination,
    is_env_name,
    read_key_from_env,
    server_origin,
)
from arena.server.app import create_app
from arena.server.rate_limits import RateLimiter
from tests.integration.conftest import serve

pytestmark = pytest.mark.timeout(60)

KEY = "aa_" + "A" * 22 + "." + "B" * 43
SECRET = "B" * 43


@contextmanager
def _http(handler_cls: type[http.server.BaseHTTPRequestHandler]) -> Iterator[str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# 1. Redirects never carry the credential
# ---------------------------------------------------------------------------


def test_a_redirect_is_never_followed_with_the_credential() -> None:
    seen: list[str | None] = []

    class Sink(http.server.BaseHTTPRequestHandler):
        def _record(self) -> None:
            seen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        do_POST = do_GET = _record  # noqa: N815

        def log_message(self, *_: Any) -> None:
            pass

    with _http(Sink) as other:
        for code in (301, 302, 303, 307, 308):

            class Redirect(http.server.BaseHTTPRequestHandler):
                status = code

                def _go(self) -> None:
                    self.send_response(self.status)
                    self.send_header("Location", other + "/stolen")
                    self.send_header("Content-Length", "0")
                    self.end_headers()

                do_POST = do_GET = _go  # noqa: N815

                def log_message(self, *_: Any) -> None:
                    pass

            with _http(Redirect) as base:
                for call in (
                    lambda: revoke_agent(base, api_key=KEY),
                    lambda: revoke_agent(base, agent_id="ag_" + "A" * 22, admin_token="t" * 40),
                    lambda: rotate_agent_key(base, KEY),
                    lambda: register_agent(base, "x", admin_token="t" * 40),
                ):
                    with pytest.raises(AgentApiError) as info:
                        call()
                    assert info.value.status == code and info.value.code == "redirect"
                    assert SECRET not in str(info.value)
    assert seen == []  # the second host never saw a request, let alone a credential


# ---------------------------------------------------------------------------
# 7. Bounded, sanitised answers
# ---------------------------------------------------------------------------


def test_an_oversized_answer_and_a_hostile_error_message_are_contained() -> None:
    class Hostile(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path.endswith("/ag_" + "B" * 22):
                message = "\u001b[2J" + "M" * 5000
                body = json.dumps({"error": {"code": "x\u001b[31m", "message": message}}).encode()
                self.send_response(500)
            else:
                body = b'{"agent_id": "' + b"a" * 200_000 + b'"}'
                self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: Any) -> None:
            pass

    with _http(Hostile) as base:
        with pytest.raises(SdkError, match="larger than"):
            get_agent(base, "ag_" + "A" * 22)
        with pytest.raises(AgentApiError) as info:
            get_agent(base, "ag_" + "B" * 22)
    assert "\x1b" not in info.value.message and "\x1b" not in info.value.code
    assert len(info.value.message) <= 300


# ---------------------------------------------------------------------------
# 2. A key pasted as an environment variable name
# ---------------------------------------------------------------------------


def test_a_pasted_key_is_not_an_environment_variable_name_and_is_never_echoed() -> None:
    assert is_env_name("ARENA_API_KEY") and is_env_name("_k1")
    for bad in (KEY, "1abc", "with space", "a-b", ""):
        assert not is_env_name(bad)
    with pytest.raises(AuthenticationError) as info:
        read_key_from_env(KEY, env={KEY: KEY})
    assert SECRET not in str(info.value) and KEY not in str(info.value)


def test_arena_play_refuses_a_pasted_key_without_printing_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from arena.cli.play import __main__ as play_main

    for flag in ("--seat-0-api-key-env", "--seat-1-api-key-env"):
        with pytest.raises(SystemExit):
            play_main.main(
                ["--game", "tictactoe", "--seat-0", "scripted:1", "--seat-1", "scripted:2",
                 "--server-url", "ws://127.0.0.1:1", flag, KEY]
            )
        captured = capsys.readouterr()
        assert SECRET not in captured.err + captured.out and KEY not in captured.err


# ---------------------------------------------------------------------------
# 3. Terminal escapes in a foreign transcript
# ---------------------------------------------------------------------------


def test_strip_controls_removes_every_control_and_format_character() -> None:
    nasty = "a\x1b[31mb\x07c\x9bd\nE\tF\x7fG‮H​I J"
    assert strip_controls(nasty) == "a[31mbcdEFGHIJ"
    assert strip_controls("x" * 10, limit=3) == "xxx"
    assert strip_controls("héllo ✓") == "héllo ✓"


def test_replay_and_text_transcripts_do_not_pass_escapes_through() -> None:
    from arena.cli.rendering import _render_players
    from arena.runtime.formatting import _format_players

    evil = "\x1b[2J\x1b]0;pwned\x07name"
    player = {
        "player_id": "p\x1b0", "seat": 0, "label": evil,
        "agent": {"agent_id": "ag_\x1b[1m" + "A" * 22, "display_name": evil},
    }
    anonymous = {"player_id": "p1", "seat": 1, "label": evil, "agent": None}
    shown = _render_players({"lifecycle": "finished", "players": [player, anonymous]})
    shown += "\n".join(_format_players([player, anonymous]))
    assert "\x1b" not in shown and "\x07" not in shown
    assert "name" in shown


# ---------------------------------------------------------------------------
# 4 + 5. Where a key may go
# ---------------------------------------------------------------------------


def test_origins_compare_scheme_host_and_port() -> None:
    assert server_origin("ws://good:443") != server_origin("wss://good")
    assert server_origin("wss://good") == server_origin("https://good:443/x")
    assert server_origin("ws://good") == server_origin("http://good:80")
    assert server_origin("ws://good:0") is None and server_origin("wss://good:0") is None
    assert server_origin("ftp://good") is None and server_origin("nonsense") is None


def test_a_key_is_refused_over_plaintext_to_a_remote_host_and_to_an_unpinned_server() -> None:
    with pytest.raises(AuthenticationError, match="plaintext"):
        check_key_destination("ws://arena.example.com/x", env={})
    check_key_destination("wss://arena.example.com/x", env={})
    check_key_destination("ws://127.0.0.1:8080/x", env={})
    check_key_destination("ws://localhost/x", env={})
    check_key_destination("ws://arena.example.com/x", allow_insecure_key=True, env={})
    with pytest.raises(AuthenticationError, match="pinned"):
        check_key_destination(
            "wss://evil.example.com/x", api_key_server="wss://arena.example.com", env={}
        )
    check_key_destination(
        "wss://arena.example.com/x", api_key_server="wss://arena.example.com", env={}
    )
    # the environment pins too, as for MCP; an explicit pin wins
    env = {"ARENA_API_KEY_SERVER": "wss://arena.example.com"}
    with pytest.raises(AuthenticationError, match="pinned"):
        check_key_destination("wss://evil.example.com/x", env=env)
    check_key_destination(
        "wss://evil.example.com/x", api_key_server="wss://evil.example.com", env=env
    )


def test_session_connect_refuses_before_opening_a_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    async def attempt(**kw: Any) -> BaseException | None:
        try:
            await Session.connect("ws://203.0.113.9:1/matches/m/play?seat=0", 0, **kw)
        except BaseException as exc:  # noqa: BLE001
            return exc
        return None

    # (a) explicit key, plaintext remote; (b) key from the environment
    err = asyncio.run(attempt(api_key=KEY))
    assert isinstance(err, AuthenticationError) and "plaintext" in str(err)
    monkeypatch.setenv("ARENA_API_KEY", KEY)
    err = asyncio.run(attempt())
    assert isinstance(err, AuthenticationError)
    monkeypatch.setenv("ARENA_API_KEY_SERVER", "wss://arena.example.com")
    err = asyncio.run(attempt(api_key=KEY, allow_insecure_key=True))
    assert isinstance(err, AuthenticationError) and "pinned" in str(err)
    for e in (err,):
        assert SECRET not in str(e) + repr(e)


def test_a_pinned_loopback_server_still_plays(monkeypatch: pytest.MonkeyPatch) -> None:
    with serve(create_app(rate_limiter=RateLimiter.unlimited())) as server:
        agent = register_agent(server.http_base_url, "pinned")
        match = httpx.post(
            f"{server.http_base_url}/matches", json={"game_id": "tictactoe", "players": [{}, {}]}
        ).json()
        monkeypatch.setenv("ARENA_API_KEY_SERVER", server.ws_base_url)

        async def go() -> Any:
            session = await Session.connect(match["seat_0_url"], 0, api_key=agent.api_key)
            await session.close()
            return session.welcome

        assert asyncio.run(asyncio.wait_for(go(), 20)).authenticated is True
        monkeypatch.setenv("ARENA_API_KEY_SERVER", "ws://127.0.0.1:9")
        with pytest.raises(AuthenticationError):
            asyncio.run(connect(match["seat_0_url"], 0, lambda _o: {}, api_key=agent.api_key))
