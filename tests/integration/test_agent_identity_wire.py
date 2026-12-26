"""Agent identity over the wire (Phase 43 Slice 2), against a real uvicorn server.

Seat authentication through ``hello.auth``, seat reservation, identity in
``welcome`` / ``GET /matches`` / spectator and public transcripts, the
require-auth setting, resume bound to the agent, and no key in any frame or log.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import httpx
import pytest
import websockets
from structlog.testing import capture_logs

from arena.adapters.in_process import ActionResponsePayload
from arena.adapters.websocket import dumps
from arena.adapters.websocket.envelope import ActionResponseEnvelope, HelloEnvelope
from arena.adapters.websocket.messages import ActionResponseBody, HelloBody
from arena.server.app import create_app
from arena.server.rate_limits import RateLimiter
from tests.integration._ws_client import connect, play_scripted
from tests.integration.conftest import RunningServer, serve


def _auth(key: str) -> dict[str, str]:
    return {"type": "agent_key", "key": key}


def _hello(seat: int, *, key: str | None = None, token: str | None = None) -> HelloEnvelope:
    return HelloEnvelope(
        schema_version=1,
        seat=seat,
        payload=HelloBody(
            client_name="t",
            client_version="0",
            supported_schema_versions=[5],
            auth=None if key is None else _auth(key),
            requested_seat=seat,
            resume_token=token,
        ),
    )


def _move(seat: int, action: dict[str, Any]) -> ActionResponseEnvelope:
    return ActionResponseEnvelope(
        schema_version=5,
        seat=seat,
        turn_id=str(uuid.uuid4()),
        payload=ActionResponseBody(
            action_response=ActionResponsePayload(
                game_id="tictactoe", schema_version=1, seat=seat, action=action
            )
        ),
    )


def _first_legal(frame: dict[str, Any]) -> dict[str, Any]:
    legal = frame["payload"]["observation_request"]["observation"]["legal_actions"]
    return {"row": legal[0]["row"], "column": legal[0]["column"]}


def _choose(obs: Any) -> dict[str, Any]:
    legal = obs.observation["legal_actions"]
    return {"row": legal[0]["row"], "column": legal[0]["column"]}


async def _until(ws: Any, wanted: str) -> dict[str, Any]:
    while True:
        frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        if frame["type"] == wanted:
            return frame  # type: ignore[no-any-return]


async def _play_out(ws: Any, seat: int) -> dict[str, Any]:
    while True:
        frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        if frame["type"] == "observation_request":
            await ws.send(dumps(_move(seat, _first_legal(frame))))
        if frame["type"] in ("match_finished", "match_aborted"):
            return frame  # type: ignore[no-any-return]


async def _closed_with(url: str, hello: HelloEnvelope) -> tuple[int | None, str]:
    """Say ``hello`` on ``url`` and report how the server closed the socket."""

    ws = await connect(url)
    try:
        await ws.send(dumps(hello))
        await asyncio.wait_for(ws.recv(), timeout=5)
        return None, "answered"
    except websockets.exceptions.ConnectionClosed as exc:
        return (exc.rcvd.code, exc.rcvd.reason) if exc.rcvd else (None, "")
    finally:
        await ws.close()


def _register(base: str, name: str) -> dict[str, Any]:
    resp = httpx.post(f"{base}/agents", json={"display_name": name})
    assert resp.status_code == 201, resp.text
    return resp.json()  # type: ignore[no-any-return]


def _create(base: str, **extra: Any) -> dict[str, Any]:
    resp = httpx.post(
        f"{base}/matches",
        json={"game_id": "tictactoe", "disconnect_grace_ms": 10_000, **extra},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()  # type: ignore[no-any-return]


def _app(**kwargs: Any) -> Any:
    kwargs.setdefault("rate_limiter", RateLimiter.unlimited())
    return create_app(**kwargs)


async def _play_full(
    match: dict[str, Any], keys: tuple[str | None, str | None], frames: list[list[str]]
) -> tuple[Any, Any]:
    async def seat(n: int) -> Any:
        ws = await connect(match[f"seat_{n}_url"])
        try:
            return await play_scripted(
                ws, n, _choose, auth=None if keys[n] is None else _auth(keys[n]), frames=frames[n]
            )
        finally:
            await ws.close()

    return await asyncio.gather(seat(0), seat(1))


# ---------------------------------------------------------------------------
# Identity everywhere it is public, and nowhere else
# ---------------------------------------------------------------------------


def test_an_authenticated_match_shows_identity_in_every_public_payload() -> None:
    with serve(_app()) as server:
        base = server.http_base_url
        alice, bob = _register(base, "alice-bot"), _register(base, "bob-bot")
        match = _create(base, players=[{"label": "A"}, {"label": "B"}])
        frames: list[list[str]] = [[], []]
        (res0, ts0), (_, ts1) = asyncio.run(
            asyncio.wait_for(_play_full(match, (alice["api_key"], bob["api_key"]), frames), 60)
        )
        status = httpx.get(f"{base}/matches/{match['match_id']}").json()
        public = httpx.get(f"{base}/matches/{match['match_id']}/public-transcript")

    expected = [
        {"agent_id": alice["agent_id"], "display_name": "alice-bot"},
        {"agent_id": bob["agent_id"], "display_name": "bob-bot"},
    ]
    # Each seat learns its own verification from its welcome, and both identities
    # from the match_state that starts the match (the first seat's welcome came
    # before the second seat joined).
    for n in (0, 1):
        welcome = json.loads(frames[n][0])["payload"]
        assert welcome["authenticated"] is True
        assert welcome["players"][n]["agent"] == expected[n]
        started = [
            json.loads(f)["payload"] for f in frames[n] if json.loads(f)["type"] == "match_state"
        ]
        assert [p["agent"] for p in started[0]["players"]] == expected
    assert [p["agent"] for p in status["players"]] == expected
    for transcript in (ts0, ts1):
        assert [p.agent.model_dump() for p in transcript.players if p.agent] == expected
    assert transcript.schema_version == 5
    # the public transcript is the spectators' one, and carries them too
    assert public.status_code == 200
    assert [p["agent"] for p in public.json()["players"]] == expected
    assert public.json()["schema_version"] == 5
    # no key, secret, or key hash is in any frame or HTTP body
    everything = "".join(frames[0] + frames[1]) + json.dumps(status) + public.text
    for agent in (alice, bob):
        assert agent["api_key"] not in everything
        assert agent["api_key"].split(".")[1] not in everything
    assert res0["result_type"]


def test_anonymous_play_is_unchanged_and_shows_no_agent() -> None:
    with serve(_app()) as server:
        base = server.http_base_url
        match = _create(base, players=[{"label": "A"}, {"label": "B"}])
        frames: list[list[str]] = [[], []]
        _, (_, ts1) = asyncio.run(
            asyncio.wait_for(_play_full(match, (None, None), frames), 60)
        )
        status = httpx.get(f"{base}/matches/{match['match_id']}").json()
    welcome = json.loads(frames[0][0])["payload"]
    assert welcome["authenticated"] is False
    assert [p["agent"] for p in welcome["players"]] == [None, None]
    assert [p["agent"] for p in status["players"]] == [None, None]
    assert all(p.agent is None for p in ts1.players)


def test_one_authenticated_and_one_anonymous_seat() -> None:
    with serve(_app()) as server:
        base = server.http_base_url
        alice = _register(base, "alice-bot")
        match = _create(base)
        frames: list[list[str]] = [[], []]
        asyncio.run(asyncio.wait_for(_play_full(match, (alice["api_key"], None), frames), 60))
    w0 = json.loads(frames[0][0])["payload"]
    w1 = json.loads(frames[1][0])["payload"]
    assert (w0["authenticated"], w1["authenticated"]) == (True, False)
    # Seat 1 stayed anonymous, and everyone is told who seat 0 is when the match starts.
    started = [
        json.loads(f)["payload"] for f in frames[1] if json.loads(f)["type"] == "match_state"
    ]
    assert [p["agent"] for p in started[0]["players"] if p["agent"]] == [
        {"agent_id": alice["agent_id"], "display_name": "alice-bot"}
    ]
    assert [p["agent"] for p in w0["players"] if p["agent"]][0]["agent_id"] == alice["agent_id"]


def test_a_spectator_sees_the_identities_once_both_seats_are_in() -> None:
    from arena.adapters.websocket.envelope import SpectatorHelloEnvelope
    from arena.adapters.websocket.messages import SpectatorHelloBody

    async def run(server: RunningServer, keys: tuple[str, str]) -> dict[str, Any]:
        match = _create(server.http_base_url)
        ws0 = await connect(match["seat_0_url"])
        ws1 = await connect(match["seat_1_url"])
        await ws0.send(dumps(_hello(0, key=keys[0])))
        await _until(ws0, "welcome")
        await ws1.send(dumps(_hello(1, key=keys[1])))
        await _until(ws1, "welcome")
        spec = await connect(f"{server.ws_base_url}/matches/{match['match_id']}/spectate")
        await spec.send(
            dumps(
                SpectatorHelloEnvelope(
                    schema_version=1,
                    payload=SpectatorHelloBody(
                        client_name="t", client_version="0", supported_schema_versions=[5]
                    ),
                )
            )
        )
        welcome = await _until(spec, "spectator_welcome")
        for ws in (spec, ws0, ws1):
            await ws.close()
        return welcome

    with serve(_app()) as server:
        base = server.http_base_url
        alice, bob = _register(base, "alice-bot"), _register(base, "bob-bot")
        welcome = asyncio.run(
            asyncio.wait_for(run(server, (alice["api_key"], bob["api_key"])), 30)
        )
    assert [p["agent"]["display_name"] for p in welcome["payload"]["players"]] == [
        "alice-bot",
        "bob-bot",
    ]
    assert alice["api_key"] not in json.dumps(welcome)


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


def test_every_failure_to_authenticate_is_the_same_close() -> None:
    async def run(server: RunningServer) -> list[tuple[int | None, str]]:
        base = server.http_base_url
        good = _register(base, "good")
        revoked = _register(base, "revoked")
        httpx.post(
            f"{base}/agents/{revoked['agent_id']}/revoke",
            headers={"Authorization": f"Bearer {revoked['api_key']}"},
        )
        wrong_secret = good["api_key"].split(".")[0] + "." + "A" * 43
        ghost = "aa_" + "B" * 22 + "." + "A" * 43
        out = []
        for hello in (
            _hello(0, key=wrong_secret),
            _hello(0, key=ghost),
            _hello(0, key="not-a-key"),
            _hello(0, key=revoked["api_key"]),
        ):
            match = _create(base)
            out.append(await _closed_with(match["seat_0_url"], hello))
        # An auth that is not an agent_key object at all.
        bad = HelloEnvelope(
            schema_version=1,
            seat=0,
            payload=HelloBody(
                client_name="t",
                client_version="0",
                supported_schema_versions=[5],
                auth="aa_just_a_string",
                requested_seat=0,
            ),
        )
        out.append(await _closed_with(_create(base)["seat_0_url"], bad))
        return out

    with serve(_app()) as server:
        results = asyncio.run(asyncio.wait_for(run(server), 60))
    assert results == [
        (4401, "invalid_agent_key"),
        (4401, "invalid_agent_key"),
        (4401, "invalid_agent_key"),
        (4401, "agent_revoked"),  # only after the key itself verified
        (4401, "invalid_agent_key"),
    ]


def test_require_agent_auth_refuses_anonymous_seats_only() -> None:
    async def run(server: RunningServer) -> tuple[tuple[int | None, str], Any]:
        base = server.http_base_url
        alice, bob = _register(base, "a"), _register(base, "b")
        refused = await _closed_with(_create(base)["seat_0_url"], _hello(0))
        frames: list[list[str]] = [[], []]
        results = await _play_full(_create(base), (alice["api_key"], bob["api_key"]), frames)
        return refused, results

    with serve(_app(require_agent_auth=True)) as server:
        refused, results = asyncio.run(asyncio.wait_for(run(server), 60))
        # Creating a match and spectating stay anonymous.
        created = httpx.post(f"{server.http_base_url}/matches", json={"game_id": "tictactoe"})
        assert created.status_code == 201
    assert refused == (4401, "agent_auth_required")
    assert results[0][0]["result_type"]


def test_a_reserved_seat_refuses_other_agents_and_anonymous_clients_alike() -> None:
    async def run(server: RunningServer) -> dict[str, Any]:
        base = server.http_base_url
        alice, bob = _register(base, "alice"), _register(base, "bob")
        match = _create(base, players=[{"agent_id": alice["agent_id"]}, {}])
        refusals = [
            await _closed_with(match["seat_0_url"], _hello(0)),  # no key
            await _closed_with(match["seat_0_url"], _hello(0, key=bob["api_key"])),  # wrong agent
        ]
        # The refusals claimed nothing: the right agent still takes the seat, and
        # seat 1 (not reserved) stays open to anyone.
        frames: list[list[str]] = [[], []]
        results = await _play_full(match, (alice["api_key"], None), frames)
        return {"refusals": refusals, "results": results, "frames": frames, "alice": alice}

    with serve(_app()) as server:
        out = asyncio.run(asyncio.wait_for(run(server), 60))
    assert out["refusals"] == [(4403, "seat_reserved")] * 2
    welcome = json.loads(out["frames"][0][0])["payload"]
    assert welcome["players"][0]["agent"]["agent_id"] == out["alice"]["agent_id"]


def test_reserving_a_seat_needs_a_real_active_agent() -> None:
    with serve(_app()) as server:
        base = server.http_base_url
        revoked = _register(base, "gone")
        httpx.post(
            f"{base}/agents/{revoked['agent_id']}/revoke",
            headers={"Authorization": f"Bearer {revoked['api_key']}"},
        )
        for agent_id in (revoked["agent_id"], "ag_" + "Z" * 22, "nonsense", "x" * 65):
            resp = httpx.post(
                f"{base}/matches",
                json={"game_id": "tictactoe", "players": [{"agent_id": agent_id}]},
            )
            assert resp.status_code == 400, agent_id
            assert resp.json()["error"]["code"] == "invalid_request"
        # A reservation is not shown before it is taken.
        ok = _register(base, "ok")
        match = httpx.post(
            f"{base}/matches",
            json={"game_id": "tictactoe", "players": [{"agent_id": ok["agent_id"]}]},
        ).json()
        status = httpx.get(f"{base}/matches/{match['match_id']}").json()
        assert ok["agent_id"] not in json.dumps(status)


def test_a_store_outage_over_the_wire_is_not_counted_as_a_failed_key() -> None:
    import sqlite3

    limiter = RateLimiter(
        max_agent_key_failures_per_agent_per_ip_per_min=2,
        max_agent_registrations_per_ip_per_min=100,
        max_ws_opens_per_ip_per_min=1000,
        max_ws_connections_per_ip=1000,
        max_match_creations_per_ip_per_min=1000,
    )
    app = _app(rate_limiter=limiter)

    async def run(server: RunningServer) -> list[tuple[int | None, str]]:
        base = server.http_base_url
        agent = _register(base, "target")
        store = app.state.agent_store
        real_get = store.get

        def broken(_agent_id: str) -> Any:
            raise sqlite3.OperationalError("locked")

        store.get = broken
        out = [
            await _closed_with(_create(base)["seat_0_url"], _hello(0, key=agent["api_key"]))
            for _ in range(5)
        ]
        store.get = real_get
        # the outage left the caps untouched: the real key still gets in
        match = _create(base)
        ws = await connect(match["seat_0_url"])
        await ws.send(dumps(_hello(0, key=agent["api_key"])))
        out.append((None, (await _until(ws, "welcome"))["type"]))
        await ws.close()
        return out

    with serve(app) as server:
        results = asyncio.run(asyncio.wait_for(run(server), 60))
    assert results[:5] == [(1013, "agent_store_unavailable")] * 5
    assert results[5] == (None, "welcome")


def test_a_match_evicted_during_the_key_check_is_not_resurrected() -> None:
    import threading

    app = _app()
    entered, release = threading.Event(), threading.Event()

    async def run(server: RunningServer) -> tuple[int | None, str]:
        base = server.http_base_url
        agent = _register(base, "slow")
        match = _create(base)
        store = app.state.agent_store
        real_get = store.get

        def slow(agent_id: str) -> Any:
            entered.set()
            release.wait(10)
            return real_get(agent_id)

        store.get = slow
        task = asyncio.create_task(
            _closed_with(match["seat_0_url"], _hello(0, key=agent["api_key"]))
        )
        assert await asyncio.to_thread(entered.wait, 10)
        assert app.state.match_registry.delete(match["match_id"])  # evicted mid-await
        release.set()
        result = await asyncio.wait_for(task, 10)
        assert match["match_id"] not in app.state.match_registry.list_match_ids()
        return result

    with serve(app) as server:
        result = asyncio.run(asyncio.wait_for(run(server), 60))
    assert result[1] == "match_expired", result


def test_guessing_keys_over_the_wire_is_capped() -> None:
    limiter = RateLimiter(
        max_agent_key_failures_per_agent_per_ip_per_min=2,
        max_agent_registrations_per_ip_per_min=100,
        max_ws_opens_per_ip_per_min=1000,
        max_ws_connections_per_ip=1000,
        max_match_creations_per_ip_per_min=1000,
    )

    async def run(server: RunningServer) -> list[tuple[int | None, str]]:
        base = server.http_base_url
        agent = _register(base, "target")
        wrong = agent["api_key"].split(".")[0] + "." + "A" * 43
        out = []
        for _ in range(3):
            out.append(await _closed_with(_create(base)["seat_0_url"], _hello(0, key=wrong)))
        # Over the cap: the right key is not even compared.
        out.append(await _closed_with(_create(base)["seat_0_url"], _hello(0, key=agent["api_key"])))
        return out

    with serve(_app(rate_limiter=limiter)) as server:
        results = asyncio.run(asyncio.wait_for(run(server), 60))
    assert results[:2] == [(4401, "invalid_agent_key")] * 2
    assert results[2:] == [(4429, "agent_key_failures")] * 2


def test_a_seat_given_up_before_the_match_starts_does_not_leak_its_identity() -> None:
    async def run(server: RunningServer) -> tuple[Any, Any]:
        base = server.http_base_url
        alice = _register(base, "alice")
        match = _create(base)
        ws = await connect(match["seat_0_url"])
        await ws.send(dumps(_hello(0, key=alice["api_key"])))
        await _until(ws, "welcome")
        during = httpx.get(f"{base}/matches/{match['match_id']}").json()["players"]
        await ws.close()
        for _ in range(50):  # the server notices the close
            after = httpx.get(f"{base}/matches/{match['match_id']}").json()["players"]
            if not any(p["agent"] for p in after):
                break
            await asyncio.sleep(0.1)
        # The next claimant of the seat is anonymous and gets none of it.
        ws = await connect(match["seat_0_url"])
        await ws.send(dumps(_hello(0)))
        welcome = await _until(ws, "welcome")
        await ws.close()
        return during, welcome

    with serve(_app()) as server:
        during, welcome = asyncio.run(asyncio.wait_for(run(server), 30))
    assert during[0]["agent"] is not None
    assert welcome["payload"]["authenticated"] is False
    assert all(p["agent"] is None for p in welcome["payload"]["players"])


# ---------------------------------------------------------------------------
# Resume stays bound to the agent
# ---------------------------------------------------------------------------


async def _start(server: RunningServer) -> dict[str, Any]:
    """Two authenticated seats, mid-match, seat 0 to move; nothing dropped."""

    base = server.http_base_url
    alice, bob = _register(base, "alice"), _register(base, "bob")
    match = _create(base)
    ws0 = await connect(match["seat_0_url"])
    ws1 = await connect(match["seat_1_url"])
    await ws0.send(dumps(_hello(0, key=alice["api_key"])))
    token = (await _until(ws0, "welcome"))["payload"]["resume_token"]
    await ws1.send(dumps(_hello(1, key=bob["api_key"])))
    token1 = (await _until(ws1, "welcome"))["payload"]["resume_token"]
    first = await _until(ws0, "observation_request")
    return {
        "first": first,
        "match": match, "alice": alice, "bob": bob, "ws0": ws0, "ws1": ws1,
        "token": token, "token1": token1,
    }


def _bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def test_resume_needs_the_resume_token_and_the_same_agents_current_key() -> None:
    async def run(server: RunningServer) -> dict[str, Any]:
        base = server.http_base_url
        s = await _start(server)
        url, token = s["match"]["seat_0_url"], s["token"]
        out: dict[str, Any] = {}
        out["token_only"] = await _closed_with(url, _hello(0, token=token))
        out["other_agent"] = await _closed_with(
            url, _hello(0, key=s["bob"]["api_key"], token=token)
        )
        out["key_only"] = await _closed_with(url, _hello(0, key=s["alice"]["api_key"]))
        # Rotate alice's key mid-match: the live connection is untouched...
        rotated = httpx.post(
            f"{base}/agents/{s['alice']['agent_id']}/rotate-key",
            headers=_bearer(s["alice"]["api_key"]),
        ).json()
        # ...but resuming needs the new key.
        out["old_key"] = await _closed_with(
            url, _hello(0, key=s["alice"]["api_key"], token=token)
        )
        # Revoke bob: his seat keeps playing, and he cannot resume.
        httpx.post(
            f"{base}/agents/{s['bob']['agent_id']}/revoke", headers=_bearer(s["bob"]["api_key"])
        )
        out["revoked"] = await _closed_with(
            s["match"]["seat_1_url"],
            _hello(1, key=s["bob"]["api_key"], token=s["token1"]),
        )
        # The refusals did not spend the resume token, and the live seats finish.
        new0 = await connect(url)
        await new0.send(dumps(_hello(0, key=rotated["api_key"], token=token)))
        welcome = await _until(new0, "welcome")
        out["resumed_authenticated"] = welcome["payload"]["authenticated"]
        out["resumed_agent"] = welcome["payload"]["players"][0]["agent"]["agent_id"]
        finals = await asyncio.gather(_play_out(new0, 0), _play_out(s["ws1"], 1))
        out["finals"] = [f["type"] for f in finals]
        for ws in (new0, s["ws1"], s["ws0"]):
            await ws.close()
        return out

    with serve(_app()) as server:
        out = asyncio.run(asyncio.wait_for(run(server), 60))
    assert out["token_only"] == (4401, "agent_auth_required")
    assert out["other_agent"] == (4401, "invalid_agent_key")
    # A key without the token is a fresh join of a running match: the existing refusal.
    assert out["key_only"] == (4409, "seat_taken")
    assert out["old_key"] == (4401, "invalid_agent_key")
    assert out["revoked"] == (4401, "agent_revoked")
    assert out["resumed_authenticated"] is True
    assert out["finals"] == ["match_finished", "match_finished"]


def test_a_revoked_agent_cannot_resume_but_its_live_connection_finishes() -> None:
    async def run(server: RunningServer) -> dict[str, Any]:
        base = server.http_base_url
        s = await _start(server)
        httpx.post(
            f"{base}/agents/{s['alice']['agent_id']}/revoke",
            headers=_bearer(s["alice"]["api_key"]),
        )
        refused = await _closed_with(
            s["match"]["seat_0_url"],
            _hello(0, key=s["alice"]["api_key"], token=s["token"]),
        )
        # The turn already asked of seat 0 is answered on its live connection.
        await s["ws0"].send(dumps(_move(0, _first_legal(s["first"]))))
        finals = await asyncio.gather(_play_out(s["ws0"], 0), _play_out(s["ws1"], 1))
        for ws in (s["ws0"], s["ws1"]):
            await ws.close()
        return {"refused": refused, "finals": [f["type"] for f in finals]}

    with serve(_app()) as server:
        out = asyncio.run(asyncio.wait_for(run(server), 60))
    assert out["refused"] == (4401, "agent_revoked")
    assert out["finals"] == ["match_finished", "match_finished"]


def test_a_new_join_by_a_revoked_agent_is_refused() -> None:
    async def run(server: RunningServer) -> tuple[int | None, str]:
        base = server.http_base_url
        agent = _register(base, "soon-gone")
        match = _create(base, players=[{"agent_id": agent["agent_id"]}])
        httpx.post(
            f"{base}/agents/{agent['agent_id']}/revoke", headers=_bearer(agent["api_key"])
        )
        return await _closed_with(match["seat_0_url"], _hello(0, key=agent["api_key"]))

    with serve(_app()) as server:
        assert asyncio.run(asyncio.wait_for(run(server), 30)) == (4401, "agent_revoked")


def test_an_anonymous_seat_resumes_with_its_token_alone() -> None:
    async def run(server: RunningServer) -> str:
        base = server.http_base_url
        match = _create(base)
        ws0 = await connect(match["seat_0_url"])
        ws1 = await connect(match["seat_1_url"])
        await ws0.send(dumps(_hello(0)))
        token = (await _until(ws0, "welcome"))["payload"]["resume_token"]
        await ws1.send(dumps(_hello(1)))
        await _until(ws1, "welcome")
        await _until(ws0, "observation_request")
        new0 = await connect(match["seat_0_url"])
        await new0.send(dumps(_hello(0, token=token)))
        welcome = await _until(new0, "welcome")
        final = await asyncio.gather(_play_out(new0, 0), _play_out(ws1, 1))
        for ws in (new0, ws0, ws1):
            await ws.close()
        assert welcome["payload"]["authenticated"] is False
        return str(final[0]["type"])

    with serve(_app()) as server:
        assert asyncio.run(asyncio.wait_for(run(server), 60)) == "match_finished"


# ---------------------------------------------------------------------------
# Logs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("require", [False, True])
def test_no_key_reaches_a_log_line_on_any_path(require: bool) -> None:
    secrets_seen: list[str] = []

    async def run(server: RunningServer) -> None:
        base = server.http_base_url
        alice, bob = _register(base, "alice"), _register(base, "bob")
        wrong = alice["api_key"].split(".")[0] + "." + "Q" * 43
        secrets_seen.extend(
            [alice["api_key"], alice["api_key"].split(".")[1], bob["api_key"], wrong, "Q" * 43]
        )
        # malformed, wrong, other-agent, anonymous, bad frames: every refusal path
        match = _create(base, players=[{"agent_id": alice["agent_id"]}, {}])
        for hello in (
            _hello(0, key=wrong),
            _hello(0, key=bob["api_key"]),
            _hello(0, key="junk-" + "Z" * 30),
            _hello(0),
        ):
            await _closed_with(match["seat_0_url"], hello)
        ws = await connect(match["seat_0_url"])  # an auth the server cannot parse
        await ws.send(json.dumps({
            "type": "hello", "schema_version": 1, "match_id": None, "seat": 0, "turn_id": None,
            "payload": {
                "client_name": "t", "client_version": "0", "supported_schema_versions": [5],
                "requested_seat": 0, "auth": {"type": "agent_key", "key": ["Q" * 43]},
            },
        }))
        await ws.close()
        frames: list[list[str]] = [[], []]
        await _play_full(match, (alice["api_key"], bob["api_key"]), frames)

    with capture_logs() as logs, serve(_app(require_agent_auth=require)) as server:
        asyncio.run(asyncio.wait_for(run(server), 60))
    dumped = json.dumps(logs, default=str)
    for secret in secrets_seen:
        assert secret not in dumped
    events = {e["event"] for e in logs}
    assert {"agent_auth_failed", "seat_authenticated", "match_finished"} <= events


def test_a_hello_does_not_show_its_key_in_its_repr() -> None:
    body = HelloBody(
        client_name="t",
        client_version="0",
        supported_schema_versions=[5],
        auth=_auth("aa_" + "A" * 22 + "." + "B" * 43),
        requested_seat=0,
    )
    assert "B" * 43 not in repr(body) and "B" * 43 not in str(body)
    envelope = _hello(0, key="aa_" + "A" * 22 + "." + "B" * 43)
    assert "B" * 43 not in repr(envelope)


def test_a_malformed_frame_carrying_a_key_mid_turn_leaks_it_nowhere() -> None:
    """A frame that fails validation must not echo its input (pydantic does by default)."""

    tail = "LEAKTAIL" + "x" * 35
    seen: list[str] = []

    async def run(server: RunningServer) -> None:
        base = server.http_base_url
        alice, bob = _register(base, "alice"), _register(base, "bob")
        match = _create(base, players=[{}, {}], per_action_retry_budget=3)
        # pydantic truncates the input it echoes, so the tail of a key is what leaks
        secret = alice["api_key"].split(".")[1]
        seen.extend([alice["api_key"], secret, secret[-12:], tail, tail[-12:]])
        bad_frames = [
            # hello missing client_name, the auth key last
            {
                "type": "hello", "schema_version": 1, "match_id": None, "seat": 0,
                "turn_id": None,
                "payload": {
                    "supported_schema_versions": [5], "requested_seat": 0,
                    "auth": {"type": "agent_key", "key": alice["api_key"]},
                },
            },
            {
                "type": "hello", "schema_version": 1, "match_id": None, "seat": 0,
                "turn_id": None,
                "payload": {"client_name": 7, "client_version": "0",
                            "supported_schema_versions": [5],
                            "auth": {"type": "agent_key", "key": "aa_" + tail}},
            },
            # an action_response with a key in the wrong place
            {
                "type": "action_response", "schema_version": 5, "match_id": None, "seat": 0,
                "turn_id": "t", "payload": {"action_response": {"game_id": "tictactoe",
                    "schema_version": 1, "seat": 0, "action": {"row": tail, "column": tail}}},
            },
        ]
        ws0 = await connect(match["seat_0_url"])
        ws1 = await connect(match["seat_1_url"])
        got: list[str] = []
        await ws0.send(dumps(_hello(0, key=alice["api_key"])))
        await _until(ws0, "welcome")
        await ws1.send(dumps(_hello(1, key=bob["api_key"])))
        await _until(ws1, "welcome")
        frame = await _until(ws0, "observation_request")
        for bad in bad_frames:
            await ws0.send(json.dumps(bad))
        await ws0.send(dumps(_move(0, _first_legal(frame))))
        try:
            while True:
                raw = await asyncio.wait_for(ws0.recv(), timeout=3)
                got.append(raw)
                if json.loads(raw)["type"] in ("match_finished", "match_aborted"):
                    break
        except (TimeoutError, websockets.exceptions.ConnectionClosed):
            pass
        await ws0.close()
        await ws1.close()
        seen.append("".join(got))
        assert any(json.loads(r)["type"] in ("error", "action_rejected") for r in got)

    with capture_logs() as logs, serve(_app()) as server:
        asyncio.run(asyncio.wait_for(run(server), 60))
    dumped = json.dumps(logs, default=str)
    frames_text = seen.pop()
    for secret in seen:
        assert secret not in dumped
        assert secret not in frames_text


# ---------------------------------------------------------------------------
# Join deadline for reserved seats
# ---------------------------------------------------------------------------


def test_a_reserved_seat_that_is_never_taken_aborts_the_match() -> None:
    app = _app(reservation_join_deadline_ms=400)

    async def run(server: RunningServer) -> dict[str, Any]:
        base = server.http_base_url
        alice = _register(base, "alice")
        match = _create(base, players=[{"agent_id": alice["agent_id"]}, {}])
        unreserved = _create(base)  # no reservation: no deadline
        # an anonymous opponent waits in seat 1, a spectator is parked
        waiting = await connect(match["seat_1_url"])
        await waiting.send(dumps(_hello(1)))
        await _until(waiting, "welcome")
        spectator = await connect(match["seat_0_url"].replace("/play?seat=0", "/spectate"))
        await spectator.send(
            json.dumps({
                "type": "spectator_hello", "schema_version": 1, "match_id": None, "seat": None,
                "turn_id": None,
                "payload": {"client_name": "t", "client_version": "0",
                            "supported_schema_versions": [5]},
            })
        )
        lobby = await connect(unreserved["seat_1_url"])
        await lobby.send(dumps(_hello(1)))
        await _until(lobby, "welcome")
        aborted = await _until(waiting, "match_aborted")
        close = None
        try:
            await asyncio.wait_for(waiting.recv(), 5)
        except websockets.exceptions.ConnectionClosed as exc:
            close = (exc.rcvd.code, exc.rcvd.reason) if exc.rcvd else None
        spectator_closed = False
        try:
            while True:
                await asyncio.wait_for(spectator.recv(), 5)
        except websockets.exceptions.ConnectionClosed:
            spectator_closed = True
        status = httpx.get(f"{base}/matches/{match['match_id']}").json()
        late = await _closed_with(match["seat_0_url"], _hello(0, key=alice["api_key"]))
        # the match with no reservation is still waiting for its opponent
        still_open = lobby.close_code is None
        await lobby.close()
        return {
            "aborted": aborted, "close": close, "status": status, "late": late,
            "spectator_closed": spectator_closed, "still_open": still_open,
        }

    with serve(app) as server:
        out = asyncio.run(asyncio.wait_for(run(server), 60))
    assert out["aborted"]["payload"]["abort"]["reason"] == "reservation_expired"
    assert "join deadline" in out["aborted"]["payload"]["abort"]["message"]
    assert out["close"] == (1000, "match_aborted")
    assert out["spectator_closed"]
    assert out["status"]["lifecycle"] == "aborted"
    assert out["late"] == (4410, "match_over")  # a late claimant is refused, not seated
    assert out["still_open"]


def test_a_claimed_reservation_is_not_aborted_by_the_deadline() -> None:
    app = _app(reservation_join_deadline_ms=300)

    async def run(server: RunningServer) -> str:
        base = server.http_base_url
        alice, bob = _register(base, "alice"), _register(base, "bob")
        match = _create(
            base, players=[{"agent_id": alice["agent_id"]}, {"agent_id": bob["agent_id"]}]
        )
        # Alice is in before the deadline; Bob is slow, and only seat 1 is unclaimed.
        ws = await connect(match["seat_0_url"])
        await ws.send(dumps(_hello(0, key=alice["api_key"])))
        await _until(ws, "welcome")
        await asyncio.sleep(0.1)
        ws1 = await connect(match["seat_1_url"])
        await ws1.send(dumps(_hello(1, key=bob["api_key"])))
        await _until(ws1, "welcome")
        await asyncio.sleep(0.5)  # past the deadline: the match is running
        done = await asyncio.gather(_play_out(ws, 0), _play_out(ws1, 1))
        await ws.close()
        await ws1.close()
        return str(done[0]["type"])

    with serve(app) as server:
        assert asyncio.run(asyncio.wait_for(run(server), 60)) == "match_finished"


def test_the_join_deadline_is_validated() -> None:
    for bad in (0, -5, 3_600_001):
        with pytest.raises(ValueError):
            create_app(reservation_join_deadline_ms=bad)
    assert create_app().state.reservation_join_deadline_ms == 600_000


def test_the_join_deadline_timer_follows_the_reservation_not_the_match() -> None:
    app = _app(reservation_join_deadline_ms=600_000)

    def armed(match_id: str) -> bool:
        return match_id in getattr(app.state, "_reservation_timers", {})

    async def run(server: RunningServer) -> list[bool]:
        base = server.http_base_url
        alice, bob = _register(base, "alice"), _register(base, "bob")
        match = _create(base, players=[{"agent_id": alice["agent_id"]}, {}])
        mid = match["match_id"]
        states = [armed(mid)]  # armed at creation
        ws = await connect(match["seat_0_url"])
        await ws.send(dumps(_hello(0, key=alice["api_key"])))
        await _until(ws, "welcome")
        states.append(armed(mid))  # the reserved seat is held: nothing to wait for
        await ws.close()
        await asyncio.sleep(0.3)
        states.append(armed(mid))  # given up before the start: awaited again
        ws0 = await connect(match["seat_0_url"])
        await ws0.send(dumps(_hello(0, key=alice["api_key"])))
        await _until(ws0, "welcome")
        ws1 = await connect(match["seat_1_url"])
        await ws1.send(dumps(_hello(1, key=bob["api_key"])))
        await _until(ws1, "welcome")
        await asyncio.sleep(0.2)
        states.append(armed(mid))  # started: no timer pins the match
        await ws0.close()
        await ws1.close()
        return states

    with serve(app) as server:
        assert asyncio.run(asyncio.wait_for(run(server), 60)) == [True, False, True, False]
