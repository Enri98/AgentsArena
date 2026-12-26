"""The Python SDK's agent identity features against a real server (Phase 43 slice 3)."""

from __future__ import annotations

import asyncio
import json
import pickle
from typing import Any

import httpx
import pytest
from websockets.asyncio.server import serve as ws_serve

from arena.sdk import (
    API_KEY_ENV,
    AgentApiError,
    ApiKey,
    AuthenticationError,
    SeatReservedError,
    Session,
    UnauthorizedError,
    connect,
    get_agent,
    register_agent,
    resolve_api_key,
    revoke_agent,
    rotate_agent_key,
)
from arena.server.app import create_app
from arena.server.rate_limits import RateLimiter
from tests.integration.conftest import serve

pytestmark = pytest.mark.timeout(90)


def _app(**kwargs: Any) -> Any:
    kwargs.setdefault("rate_limiter", RateLimiter.unlimited())
    return create_app(**kwargs)


def _create(base: str, **extra: Any) -> dict[str, Any]:
    resp = httpx.post(f"{base}/matches", json={"game_id": "tictactoe", **extra})
    assert resp.status_code == 201, resp.text
    return resp.json()  # type: ignore[no-any-return]


def _choose(obs: Any) -> dict[str, Any]:
    legal = obs.observation["legal_actions"]
    return {"row": legal[0]["row"], "column": legal[0]["column"]}


# ---------------------------------------------------------------------------
# The key object
# ---------------------------------------------------------------------------

KEY = "aa_" + "A" * 22 + "." + "B" * 43


def test_an_api_key_never_shows_itself() -> None:
    key = ApiKey(KEY)
    assert key.agent_id == "ag_" + "A" * 22
    for shown in (repr(key), str(key), f"{key}", f"{key!r}", repr([key]), repr({"k": key})):
        assert "B" * 43 not in shown
    assert key.reveal() == KEY
    with pytest.raises(TypeError):
        pickle.dumps(key)


@pytest.mark.parametrize("bad", ["", "junk", "aa_short.key", KEY + "x", KEY.replace(".", ":")])
def test_a_malformed_key_is_refused_without_being_echoed(bad: str) -> None:
    with pytest.raises(AuthenticationError) as info:
        ApiKey(bad)
    assert bad not in str(info.value) or bad == ""


def test_the_key_comes_from_the_argument_then_the_environment() -> None:
    other = "aa_" + "C" * 22 + "." + "D" * 43
    assert resolve_api_key(None, env={}) is None
    assert resolve_api_key(None, env={API_KEY_ENV: ""}) is None
    assert resolve_api_key(None, env={API_KEY_ENV: KEY}) == ApiKey(KEY)
    assert resolve_api_key(other, env={API_KEY_ENV: KEY}) == ApiKey(other)
    assert resolve_api_key(False, env={API_KEY_ENV: KEY}) is None  # explicit anonymous


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def test_register_profile_rotate_and_revoke_helpers() -> None:
    with serve(_app()) as server:
        url = server.http_base_url
        agent = asyncio.run(asyncio.to_thread(register_agent, url, "sdk-bot"))
        assert "aa_" not in repr(agent) and agent.profile.display_name == "sdk-bot"
        profile = get_agent(url, agent.profile.agent_id)
        assert profile == agent.profile and profile.revoked is False
        assert agent.api_key.agent_id == agent.profile.agent_id

        rotated = rotate_agent_key(url, agent.api_key)
        assert rotated.api_key != agent.api_key
        with pytest.raises(AgentApiError) as old:
            rotate_agent_key(url, agent.api_key)  # the old key is dead
        assert old.value.status == 401
        assert agent.api_key.reveal() not in str(old.value)

        revoked = revoke_agent(url, api_key=rotated.api_key)
        assert revoked.revoked is True
        assert get_agent(url, agent.profile.agent_id).revoked is True
        with pytest.raises(AgentApiError) as missing:
            get_agent(url, "ag_" + "Z" * 22)
        assert missing.value.status == 404


def test_the_operator_can_register_and_revoke_with_the_admin_token() -> None:
    admin = "operator-token-" + "q7Zx9Lm2" * 4
    with serve(_app(agent_registration="operator", admin_token=admin)) as server:
        url = server.http_base_url
        with pytest.raises(AgentApiError) as anon:
            register_agent(url, "nope")
        assert anon.value.status == 401
        agent = register_agent(url, "managed", admin_token=admin)
        revoked = revoke_agent(url, agent_id=agent.profile.agent_id, admin_token=admin)
        assert revoked.revoked is True
    with pytest.raises(Exception):  # noqa: B017 - either argument form, not both
        revoke_agent("http://x", api_key=KEY, admin_token="y")


# ---------------------------------------------------------------------------
# Playing with a key
# ---------------------------------------------------------------------------


def test_two_keyed_seats_play_and_show_up_in_the_public_transcript() -> None:
    with serve(_app(require_agent_auth=True)) as server:
        base = server.http_base_url
        alice = register_agent(base, "alice-bot")
        bob = register_agent(base, "bob-bot")
        match = _create(base, players=[{"agent_id": alice.profile.agent_id}, {}])

        async def play() -> Any:
            return await asyncio.gather(
                connect(match["seat_0_url"], 0, _choose, api_key=alice.api_key),
                connect(match["seat_1_url"], 1, _choose, api_key=bob.api_key.reveal()),
            )

        (result, transcript), _ = asyncio.run(asyncio.wait_for(play(), 60))
        public = httpx.get(f"{base}/matches/{match['match_id']}/public-transcript").json()
    assert result["result_type"]
    assert [p.agent.agent_id for p in transcript.players if p.agent] == [
        alice.profile.agent_id,
        bob.profile.agent_id,
    ]
    assert [p["agent"]["display_name"] for p in public["players"]] == ["alice-bot", "bob-bot"]


def test_the_environment_key_is_used_when_no_argument_is_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with serve(_app()) as server:
        base = server.http_base_url
        agent = register_agent(base, "env-bot")
        match = _create(base)

        async def go() -> Session:
            monkeypatch.setenv(API_KEY_ENV, agent.api_key.reveal())
            session = await Session.connect(match["seat_0_url"], 0)
            welcome = session.welcome
            await session.close()
            return welcome  # type: ignore[return-value]

        welcome = asyncio.run(asyncio.wait_for(go(), 30))
        monkeypatch.delenv(API_KEY_ENV)
    assert welcome.authenticated is True
    assert welcome.players[0].agent.agent_id == agent.profile.agent_id  # type: ignore[union-attr]


def test_a_wrong_or_other_agents_key_is_a_clean_error() -> None:
    with serve(_app()) as server:
        base = server.http_base_url
        alice, bob = register_agent(base, "a"), register_agent(base, "b")
        match = _create(base, players=[{"agent_id": alice.profile.agent_id}, {}])
        real = alice.api_key.reveal()
        forged = ApiKey(real[:-1] + ("A" if real[-1] != "A" else "B"))

        async def attempt(key: ApiKey, url: str, seat: int) -> BaseException:
            try:
                await Session.connect(url, seat, api_key=key)
            except BaseException as exc:  # noqa: BLE001
                return exc
            raise AssertionError("connected")

        wrong = asyncio.run(attempt(forged, match["seat_1_url"], 1))
        reserved = asyncio.run(attempt(bob.api_key, match["seat_0_url"], 0))
    assert isinstance(wrong, UnauthorizedError) and wrong.reason == "invalid_agent_key"
    assert isinstance(reserved, SeatReservedError) and reserved.code == 4403
    for exc in (wrong, reserved):
        assert alice.api_key.reveal() not in repr(exc) + str(exc)
        assert bob.api_key.reveal() not in repr(exc) + str(exc)


# ---------------------------------------------------------------------------
# Fail closed against a server that ignores the key
# ---------------------------------------------------------------------------


def _welcome_frame(*, authenticated: bool, agent_id: str | None, seat: int = 0) -> str:
    agent = None if agent_id is None else {"agent_id": agent_id, "display_name": "x"}
    return json.dumps({
        "type": "welcome", "schema_version": 5, "match_id": "m1", "seat": seat, "turn_id": None,
        "payload": {
            "match_id": "m1", "game_id": "tictactoe", "game_schema_version": 1, "seat": seat,
            "lifecycle": "created", "schema_version": 5, "negotiated_schema_version": 5,
            "resume_token": "t" * 32, "per_turn_deadline_ms": 1000,
            "per_action_retry_budget": 1, "disconnect_grace_ms": 1000,
            "players": [{"player_id": "p0", "label": None, "seat": 0, "agent": agent}],
            "authenticated": authenticated,
        },
    })


async def _stub_server(welcome: str, hellos: list[dict[str, Any]]) -> tuple[Any, str]:
    async def handler(ws: Any) -> None:
        hellos.append(json.loads(await ws.recv()))
        await ws.send(welcome)
        await asyncio.sleep(0.2)

    server = await ws_serve(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, f"ws://127.0.0.1:{port}/matches/m1/play?seat=0"


@pytest.mark.parametrize(
    "welcome_kwargs",
    [
        # an older server: ignored auth, no marker at all
        {"authenticated": False, "agent_id": None},
        # marker true but the seat is another agent
        {"authenticated": True, "agent_id": "ag_" + "Z" * 22},
        # marker true but no identity on the seat
        {"authenticated": True, "agent_id": None},
    ],
)
def test_a_key_against_a_server_that_does_not_authenticate_fails_closed(
    welcome_kwargs: dict[str, Any],
) -> None:
    hellos: list[dict[str, Any]] = []

    async def go() -> BaseException | None:
        server, url = await _stub_server(_welcome_frame(**welcome_kwargs), hellos)
        try:
            await Session.connect(url, 0, api_key=KEY)
        except AuthenticationError as exc:
            return exc
        finally:
            server.close()
        return None

    err = asyncio.run(asyncio.wait_for(go(), 15))
    assert isinstance(err, AuthenticationError)
    assert "B" * 43 not in repr(err) + str(err)
    # the key went only in hello.auth
    assert hellos[0]["payload"]["auth"] == {"type": "agent_key", "key": KEY}


def test_a_matching_welcome_is_accepted_and_anonymous_play_needs_no_marker() -> None:
    hellos: list[dict[str, Any]] = []

    async def go() -> tuple[bool, bool]:
        server, url = await _stub_server(
            _welcome_frame(authenticated=True, agent_id="ag_" + "A" * 22), hellos
        )
        keyed = await Session.connect(url, 0, api_key=KEY)
        await keyed.close()
        server.close()
        server2, url2 = await _stub_server(
            _welcome_frame(authenticated=False, agent_id=None), hellos
        )
        anon = await Session.connect(url2, 0, api_key=False)
        await anon.close()
        server2.close()
        return keyed.welcome.authenticated, anon.welcome.authenticated

    assert asyncio.run(asyncio.wait_for(go(), 15)) == (True, False)
    assert hellos[1]["payload"]["auth"] is None


# ---------------------------------------------------------------------------
# arena-play: keys from the environment, never from an argument
# ---------------------------------------------------------------------------


def _play(argv: list[str]) -> int:
    from arena.cli.play import __main__ as play_main

    return play_main.main(argv)


def test_arena_play_authenticates_seats_from_environment_variables(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    with serve(_app(require_agent_auth=True)) as server:
        base = server.http_base_url
        alice, bob = register_agent(base, "alice"), register_agent(base, "bob")
        monkeypatch.setenv("CLI_KEY_A", alice.api_key.reveal())
        monkeypatch.setenv("ARENA_API_KEY", bob.api_key.reveal())
        code = _play(
            [
                "--game", "tictactoe", "--seat-0", "scripted:1,2,3", "--seat-1", "scripted:4,5",
                "--server-url", server.ws_base_url, "--out-dir", str(tmp_path),
                "--seat-0-api-key-env", "CLI_KEY_A",  # a named variable
                "--seat-1-api-key-env",  # the default one, ARENA_API_KEY
            ]
        )
        out, err = capsys.readouterr()
        assert code == 0, err
        transcript = json.loads((tmp_path / "transcript.json").read_text())
    assert [p["agent"]["agent_id"] for p in transcript["players"]] == [
        alice.profile.agent_id,
        bob.profile.agent_id,
    ]
    for secret in (alice.api_key.reveal(), bob.api_key.reveal()):
        assert secret not in out + err + json.dumps(transcript)


def test_arena_play_without_a_key_flag_plays_anonymously_even_if_the_variable_is_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    with serve(_app(require_agent_auth=True)) as server:
        monkeypatch.setenv("ARENA_API_KEY", KEY)  # must be ignored: no flag asked for it
        code = _play(
            [
                "--game", "tictactoe", "--seat-0", "scripted:1,2,3", "--seat-1", "scripted:4,5",
                "--server-url", server.ws_base_url, "--out-dir", str(tmp_path),
            ]
        )
    assert code == 1  # the server requires agents, so the anonymous seats are refused


def test_arena_play_checks_keys_before_creating_a_match(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    with serve(_app()) as server:
        monkeypatch.delenv("NOPE_KEY", raising=False)
        monkeypatch.setenv("BAD_KEY", "aa_" + "S" * 22 + ".sneaky-typo")
        for name in ("NOPE_KEY", "BAD_KEY"):
            code = _play(
                [
                    "--game", "tictactoe", "--seat-0", "scripted:1", "--seat-1", "scripted:2",
                    "--server-url", server.ws_base_url, "--out-dir", str(tmp_path),
                    "--seat-0-api-key-env", name,
                ]
            )
            err = capsys.readouterr().err
            assert code == 2 and "sneaky-typo" not in err
        # nothing was created while the keys were being checked
        assert "Remote match created" not in capsys.readouterr().out


def test_arena_play_has_no_flag_that_takes_a_key_itself() -> None:
    from arena.cli.play import __main__ as play_main

    with pytest.raises(SystemExit):
        play_main.main(["--game", "tictactoe", "--seat-0", "x", "--seat-1", "y", "--api-key", KEY])
