"""The MCP server and agent keys (Phase 43 slice 3).

The key comes from the server's environment, goes only to the server it was issued
for, and is never a tool argument or part of a tool result.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from arena.mcp.server import _join_match, build_server
from arena.mcp.session_registry import SessionRegistry, registry_from_environment
from arena.sdk import ApiKey, register_agent
from arena.sdk.errors import AuthenticationError
from arena.server.app import create_app
from arena.server.rate_limits import RateLimiter
from tests.integration.conftest import serve

pytestmark = pytest.mark.timeout(60)


def _app(**kwargs: Any) -> Any:
    kwargs.setdefault("rate_limiter", RateLimiter.unlimited())
    return create_app(**kwargs)


def _create(base: str, **extra: Any) -> dict[str, Any]:
    extra.setdefault("players", [{"label": "a"}, {"label": "b"}])
    resp = httpx.post(f"{base}/matches", json={"game_id": "tictactoe", **extra})
    assert resp.status_code == 201, resp.text
    return resp.json()  # type: ignore[no-any-return]


def _body(result: Any) -> dict[str, Any]:
    return json.loads(result.content[0].text)  # type: ignore[no-any-return]


async def _join(registry: SessionRegistry, url: str, seat: int) -> Any:
    return await _join_match(registry, {"server_url": url, "seat": seat})


def test_the_key_is_sent_to_its_own_server_and_shows_as_authenticated() -> None:
    with serve(_app()) as server:
        agent = register_agent(server.http_base_url, "mcp-bot")
        match = _create(server.http_base_url)

        async def go() -> dict[str, Any]:
            registry = SessionRegistry(api_key=agent.api_key, api_key_server=server.ws_base_url)
            try:
                return _body(await _join(registry, match["seat_0_url"], 0))
            finally:
                await registry.close_all()

        joined = asyncio.run(asyncio.wait_for(go(), 30))
    assert joined["agent_key"] == "sent"
    assert joined["agent_id"] == agent.profile.agent_id
    assert joined["welcome"]["authenticated"] is True
    assert agent.api_key.reveal() not in json.dumps(joined)


def test_the_key_is_never_sent_to_a_server_it_was_not_issued_for() -> None:
    """The server URL is chosen by the model; one injected instruction must not leak the key."""

    with serve(_app()) as server:
        agent = register_agent(server.http_base_url, "mcp-bot")
        match = _create(server.http_base_url)

        async def go() -> list[dict[str, Any]]:
            out = []
            for configured in ("ws://127.0.0.1:9", None):
                registry = SessionRegistry(api_key=agent.api_key, api_key_server=configured)
                try:
                    out.append(_body(await _join(registry, match["seat_0_url"], 0)))
                finally:
                    await registry.close_all()
                match.update(_create(server.http_base_url))
            return out

        mismatch, unconfigured = asyncio.run(asyncio.wait_for(go(), 30))
    for joined in (mismatch, unconfigured):
        assert joined["agent_key"] == "server_mismatch"
        assert joined["agent_id"] is None
        assert joined["welcome"]["authenticated"] is False  # played anonymously
        assert joined["welcome"]["players"][0]["agent"] is None


def test_without_a_key_nothing_changes() -> None:
    with serve(_app()) as server:
        match = _create(server.http_base_url)

        async def go() -> dict[str, Any]:
            registry = SessionRegistry()
            try:
                return _body(await _join(registry, match["seat_0_url"], 0))
            finally:
                await registry.close_all()

        joined = asyncio.run(asyncio.wait_for(go(), 30))
    assert joined["agent_key"] == "not_configured" and joined["agent_id"] is None


def test_a_refused_key_is_reported_without_the_key() -> None:
    with serve(_app()) as server:
        agent = register_agent(server.http_base_url, "mcp-bot")
        real = agent.api_key.reveal()
        forged = ApiKey(real[:-1] + ("A" if real[-1] != "A" else "B"))
        match = _create(server.http_base_url)

        async def go() -> Any:
            registry = SessionRegistry(api_key=forged, api_key_server=server.ws_base_url)
            try:
                return await _join(registry, match["seat_0_url"], 0)
            finally:
                await registry.close_all()

        result = asyncio.run(asyncio.wait_for(go(), 30))
    assert result.isError
    shown = json.dumps(_body(result))
    assert "invalid_agent_key" in shown
    for secret in (real, forged.reveal(), real.split(".")[1], forged.reveal().split(".")[1]):
        assert secret not in shown


def test_no_tool_takes_a_key_or_credential_argument() -> None:
    from mcp import types

    server = build_server()

    async def listed() -> list[Any]:
        handler = server.request_handlers[types.ListToolsRequest]
        result = await handler(types.ListToolsRequest(method="tools/list"))
        return list(result.root.tools)

    tools = asyncio.run(listed())
    assert tools
    for tool in tools:
        for name in tool.inputSchema.get("properties", {}):
            assert not any(
                word in name.lower() for word in ("key", "token", "auth", "secret", "password")
            ) or name == "resume_token", (tool.name, name)


def test_the_key_is_read_from_the_environment_only() -> None:
    key = "aa_" + "E" * 22 + "." + "F" * 43
    registry = registry_from_environment(
        {"ARENA_API_KEY": key, "ARENA_API_KEY_SERVER": "wss://arena.example.com"}
    )
    assert registry.agent_id == "ag_" + "E" * 22
    assert registry.key_status("wss://arena.example.com/matches/x/play?seat=0") == "sent"
    assert registry.key_status("https://arena.example.com") == "sent"  # ws/http alike
    assert registry.key_status("wss://evil.example.com/") == "server_mismatch"
    assert registry.key_status("wss://arena.example.com:8443/") == "server_mismatch"
    assert registry_from_environment({}).key_status("wss://arena.example.com") == "not_configured"
    with pytest.raises(AuthenticationError) as info:
        registry_from_environment({"ARENA_API_KEY": "aa_" + "E" * 22 + ".typo"})
    assert "typo" not in str(info.value)
    assert key.split(".")[1] not in repr(registry.__dict__)
