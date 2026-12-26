"""Tool arguments are validated on whichever mcp major is installed.

mcp 2.x does not check arguments against the advertised input schema, so
arena.mcp does; the handlers also guard their own coercions.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from arena.mcp.server import _dispatch_tool
from arena.mcp.session_registry import SessionRegistry


def _call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    result = asyncio.run(_dispatch_tool(SessionRegistry(), name, args))
    assert getattr(result, "is_error", None) or getattr(result, "isError", False)
    return json.loads(result.content[0].text)  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("get_observation", {"match_id": "m", "seat": 0, "timeout": "abc"}),
        ("make_move", {"match_id": "m", "seat": True, "action": {}}),
        ("get_observation", {"match_id": "m", "seat": True}),
        ("get_history", {"match_id": "m", "seat": "0"}),
        ("join_match", {"server_url": "ws://x", "seat": False}),
        ("match_status", {"match_id": "m"}),
    ],
)
def test_bad_arguments_are_invalid_args(name: str, args: dict[str, Any]) -> None:
    assert _call(name, args)["code"] == "invalid_args"


def test_handlers_reject_bad_values_without_schema_help() -> None:
    from arena.mcp.server import _get_observation, _make_move

    reg = SessionRegistry()
    for coro in (
        _get_observation(reg, {"match_id": "m", "seat": 0, "timeout": "abc"}),
        _get_observation(reg, {"match_id": "m", "seat": True}),
        _make_move(reg, {"match_id": "m", "seat": True, "action": {}}),
    ):
        result = asyncio.run(coro)
        assert json.loads(result.content[0].text)["code"] == "invalid_args"  # type: ignore[union-attr]
