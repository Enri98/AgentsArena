"""MCP server with 5 arena.sdk tools: join_match, get_observation, make_move,
get_history, match_status."""
from __future__ import annotations

import asyncio
import functools
import json
import logging
from typing import Any, TypeGuard, cast

import jsonschema
import mcp.types as types
from mcp.server import Server

from arena.mcp.schemas import game_action_schema
from arena.mcp.session_registry import SessionRegistry, registry_from_environment
from arena.sdk._events import (
    ActionRejectedEvent,
    ErrorEvent,
    MatchAbortedEvent,
    MatchFinishedEvent,
    ObservationEvent,
    TurnCommittedEvent,
)
from arena.sdk.errors import SdkError

_DEFAULT_OBS_TIMEOUT = 30.0


def _is_int(value: Any) -> TypeGuard[int]:
    """An integer, and not a bool (``True`` is an ``int`` in Python)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _text(data: Any) -> list[types.TextContent]:
    """Wrap a dict/list/str as a single TextContent JSON block."""
    if isinstance(data, str):
        return [types.TextContent(type="text", text=data)]
    return [types.TextContent(type="text", text=json.dumps(data))]


def _error_result(code: str, message: str) -> types.CallToolResult:
    return types.CallToolResult(
        content=_text({"error": True, "code": code, "message": message}),
        isError=True,
    )


def _ok_result(data: Any) -> types.CallToolResult:
    return types.CallToolResult(content=_text(data))


def _event_to_dict(event: Any) -> dict[str, Any]:
    """Convert an SdkEvent to a plain dict for JSON serialisation."""
    body = getattr(event, "body", event)
    if hasattr(body, "model_dump"):
        return body.model_dump(mode="json")
    if hasattr(body, "__dict__"):
        return dict(body.__dict__)
    return {"repr": repr(body)}


def _tool_definitions() -> list[types.Tool]:
    """The five arena tools, identical under mcp 1.x and 2.x."""
    return [
        types.Tool(
            name="join_match",
            description=(
                "Join an arena match as a given seat. Returns match_id, seat, "
                "game_id and welcome info."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "server_url": {
                        "type": "string",
                        "description": "WebSocket URL (ws:// or wss://) for this seat.",
                    },
                    "seat": {"type": "integer", "description": "Seat index (0 or 1)."},
                    "resume_token": {
                        "type": "string",
                        "description": "Optional resume token for reconnect.",
                    },
                },
                "required": ["server_url", "seat"],
            },
        ),
        types.Tool(
            name="get_observation",
            description=(
                "Wait for the next ObservationEvent from the server. "
                "Returns the observation body dict."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "match_id": {"type": "string"},
                    "seat": {"type": "integer"},
                    "timeout": {
                        "type": "number",
                        "description": "Seconds to wait (default 30).",
                    },
                },
                "required": ["match_id", "seat"],
            },
        ),
        types.Tool(
            name="make_move",
            description=(
                "Send an action and wait for a TurnCommittedEvent or ErrorEvent. "
                "Returns the event body dict. In a simultaneous round (both seats "
                "act at once, e.g. rps) the turn commits only once the other seat "
                "has chosen too, so this waits for it as well."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "match_id": {"type": "string"},
                    "seat": {"type": "integer"},
                    "action": {
                        "type": "object",
                        "description": (
                            "Game-specific action dict; its JSON Schema is the "
                            "action_schema returned by join_match (e.g. "
                            "{\"column\": 3} for connect4)."
                        ),
                    },
                    "turn_id": {"type": "string", "description": "Optional turn UUID."},
                    "timeout": {
                        "type": "number",
                        "description": "Seconds to wait for the commit (default 30).",
                    },
                },
                "required": ["match_id", "seat", "action"],
            },
        ),
        types.Tool(
            name="get_history",
            description=(
                "Return the accumulated event history (all TurnCommitted + terminal event) "
                "as a list of dicts."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "match_id": {"type": "string"},
                    "seat": {"type": "integer"},
                },
                "required": ["match_id", "seat"],
            },
        ),
        types.Tool(
            name="match_status",
            description=(
                "Return the last seen MatchStateEvent body plus a lifecycle field."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "match_id": {"type": "string"},
                    "seat": {"type": "integer"},
                },
                "required": ["match_id", "seat"],
            },
        ),
    ]


@functools.cache
def _tool_schemas() -> dict[str, dict[str, Any]]:
    tools: list[Any] = list(_tool_definitions())
    # The attribute is inputSchema on mcp 1.x and input_schema on 2.x.
    return {
        t.name: dict(getattr(t, "input_schema", None) or t.inputSchema) for t in tools
    }


def build_server(registry: SessionRegistry | None = None) -> Server:
    """Construct and wire the MCP Server with 5 arena tools.

    Works with mcp 1.x (decorator registration) and mcp 2.x (handlers passed to
    the constructor, called with a request context and the typed params).
    """

    if registry is None:
        registry = SessionRegistry()

    async def dispatch(name: str, arguments: dict[str, Any] | None) -> types.CallToolResult:
        return await _dispatch_tool(registry, name, arguments or {})

    # `Any`: the two mcp majors expose different Server APIs, so no single static
    # signature type-checks against both.
    server_cls: Any = Server
    if hasattr(server_cls, "list_tools"):  # mcp 1.x
        v1_server: Any = server_cls("arena-mcp")

        @v1_server.list_tools()
        async def _list_tools() -> list[types.Tool]:
            return _tool_definitions()

        @v1_server.call_tool()
        async def _call_tool(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
            return await dispatch(name, arguments)

        return cast(Server, v1_server)

    # mcp 2.x
    async def _list_tools_v2(ctx: Any, params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=_tool_definitions())

    async def _call_tool_v2(ctx: Any, params: Any) -> types.CallToolResult:
        return await dispatch(params.name, params.arguments)

    return cast(
        Server,
        server_cls("arena-mcp", on_list_tools=_list_tools_v2, on_call_tool=_call_tool_v2),
    )


async def _dispatch_tool(
    registry: SessionRegistry, name: str, arguments: dict[str, Any]
) -> types.CallToolResult:
    # mcp 2.x does not validate tool arguments against the advertised input
    # schema (1.x does), so do it here for both.
    schema = _tool_schemas().get(name)
    if schema is not None:
        try:
            jsonschema.validate(arguments, schema)
        except jsonschema.ValidationError as exc:
            return _error_result("invalid_args", exc.message)
    try:
        if name == "join_match":
            return await _join_match(registry, arguments)
        elif name == "get_observation":
            return await _get_observation(registry, arguments)
        elif name == "make_move":
            return await _make_move(registry, arguments)
        elif name == "get_history":
            return await _get_history(registry, arguments)
        elif name == "match_status":
            return await _match_status(registry, arguments)
        else:
            return _error_result("unknown_tool", f"Unknown tool: {name!r}")
    except Exception as exc:
        logging.getLogger(__name__).warning("[arena.mcp] tool %s failed: %s", name, exc)
        return _error_result("internal_error", str(exc))


# ------------------------------------------------------------------ #
# Individual tool implementations (module-level private helpers)
# ------------------------------------------------------------------ #


async def _join_match(
    registry: SessionRegistry,
    args: dict[str, Any],
) -> types.CallToolResult:
    server_url = args.get("server_url")
    seat = args.get("seat")
    resume_token = args.get("resume_token")

    if not isinstance(server_url, str) or not server_url:
        return _error_result("invalid_args", "server_url must be a non-empty string")
    if not _is_int(seat):
        return _error_result("invalid_args", "seat must be an integer")

    try:
        match_id = await registry.register(server_url, seat, resume_token=resume_token)
    except SdkError as exc:
        return _error_result("sdk_error", str(exc))

    handle = registry.get(match_id, seat)
    welcome = handle.session.welcome
    welcome_dict: dict[str, Any]
    if hasattr(welcome, "model_dump"):
        welcome_dict = welcome.model_dump(mode="json")
    elif hasattr(welcome, "__dict__"):
        welcome_dict = dict(welcome.__dict__)
    else:
        welcome_dict = {}

    return _ok_result({
        "match_id": match_id,
        "seat": seat,
        "game_id": handle.session.game_id,
        # Whether this seat is a verified agent. Never the key, which is not
        # available to tools: it comes from the server's environment.
        "agent_key": registry.key_status(server_url),
        "agent_id": registry.agent_id if registry.key_status(server_url) == "sent" else None,
        # The shape make_move's `action` must take for this game.
        "action_schema": game_action_schema(handle.session.game_id),
        "welcome": welcome_dict,
    })


async def _get_observation(
    registry: SessionRegistry,
    args: dict[str, Any],
) -> types.CallToolResult:
    match_id = args.get("match_id")
    seat = args.get("seat")
    try:
        timeout: float = float(args.get("timeout", _DEFAULT_OBS_TIMEOUT))
    except (TypeError, ValueError):
        return _error_result("invalid_args", "timeout must be a number")

    if not isinstance(match_id, str):
        return _error_result("invalid_args", "match_id must be a string")
    if not _is_int(seat):
        return _error_result("invalid_args", "seat must be an integer")

    # Try to get the handle — it may have been purged if match already finished
    try:
        handle = registry.get(match_id, seat)
    except KeyError:
        return _error_result("no_session", f"No active session for match {match_id} seat {seat}")

    # If already finished/aborted, return terminal state
    if handle.lifecycle in ("finished", "aborted"):
        return _ok_result(handle.to_status_dict())

    # Drain the queue looking for an ObservationEvent; buffer others back
    deferred: list[Any] = []
    try:
        deadline = asyncio.get_event_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                # Re-enqueue deferred
                for e in deferred:
                    await handle.queue.put(e)
                return _error_result("timeout", "Timed out waiting for observation")
            try:
                event = await asyncio.wait_for(handle.queue.get(), timeout=remaining)
            except asyncio.TimeoutError:
                for e in deferred:
                    await handle.queue.put(e)
                return _error_result("timeout", "Timed out waiting for observation")

            if isinstance(event, ObservationEvent):
                for e in deferred:
                    await handle.queue.put(e)
                return _ok_result(_event_to_dict(event))
            elif isinstance(event, ActionRejectedEvent):
                # No new observation follows a rejection: the turn is still open.
                for e in deferred:
                    await handle.queue.put(e)
                return _rejected_result(event)
            elif isinstance(event, TurnCommittedEvent):
                # Already recorded in handle.history. Re-queueing it would make a
                # later make_move return this old turn as its own confirmation.
                continue
            elif isinstance(event, (MatchFinishedEvent, MatchAbortedEvent)):
                for e in deferred:
                    await handle.queue.put(e)
                lifecycle = "finished" if isinstance(event, MatchFinishedEvent) else "aborted"
                result = _event_to_dict(event)
                result["lifecycle"] = lifecycle
                return _ok_result(result)
            else:
                deferred.append(event)
    except Exception as exc:
        return _error_result("internal_error", str(exc))


def _rejected_result(event: ActionRejectedEvent) -> types.CallToolResult:
    """The move was refused; the turn stays open for another make_move."""

    body = event.body
    return _error_result(
        "action_rejected",
        f"{body.error.code}: {body.error.message} "
        f"({body.retries_remaining} retries remaining; call make_move again with a "
        f"legal action for the same observation).",
    )


def _is_own_action(event: TurnCommittedEvent, seat: int) -> bool:
    """Whether a committed turn is this seat's action rather than another turn.

    Since chance nodes (wire v2) one move can commit several turns, e.g. a Pig
    roll followed by the die result, so "the next turn_committed" is not
    necessarily the caller's.
    """

    record = event.body.turn_record
    kind = record.get("kind", "action")
    if kind == "joint":
        # A simultaneous round (wire v4): every acting seat's action, committed
        # together once the last seat has chosen.
        return str(seat) in (record.get("actions") or {})
    return kind == "action" and record.get("seat") == seat


async def _make_move(
    registry: SessionRegistry,
    args: dict[str, Any],
) -> types.CallToolResult:
    match_id = args.get("match_id")
    seat = args.get("seat")
    action = args.get("action")
    turn_id = args.get("turn_id")
    try:
        timeout = float(args.get("timeout", _DEFAULT_OBS_TIMEOUT))
    except (TypeError, ValueError):
        return _error_result("invalid_args", "timeout must be a number")

    if not isinstance(match_id, str):
        return _error_result("invalid_args", "match_id must be a string")
    if not _is_int(seat):
        return _error_result("invalid_args", "seat must be an integer")
    if not isinstance(action, dict):
        return _error_result("invalid_args", "action must be a dict")

    try:
        handle = registry.get(match_id, seat)
    except KeyError:
        return _error_result("no_session", f"No active session for match {match_id} seat {seat}")

    try:
        await handle.session.send_action(action, turn_id=turn_id)
    except SdkError as exc:
        return _error_result("sdk_error", str(exc))

    # Wait for TurnCommittedEvent, ErrorEvent, or terminal event
    deferred: list[Any] = []
    try:
        deadline = asyncio.get_event_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                for e in deferred:
                    await handle.queue.put(e)
                return _error_result("timeout", "Timed out waiting for turn confirmation")
            try:
                event = await asyncio.wait_for(handle.queue.get(), timeout=remaining)
            except asyncio.TimeoutError:
                for e in deferred:
                    await handle.queue.put(e)
                return _error_result("timeout", "Timed out waiting for turn confirmation")

            if isinstance(event, TurnCommittedEvent) and not _is_own_action(event, seat):
                # Someone else's turn, or a chance turn: in history already.
                continue
            if isinstance(event, ActionRejectedEvent):
                for e in deferred:
                    await handle.queue.put(e)
                return _rejected_result(event)
            if isinstance(event, ObservationEvent):
                # Asked to act again before our move was confirmed: the move was
                # not taken, most likely because it was sent out of turn (the
                # server discards those). Hand the request back rather than wait
                # out the timeout while this seat's own deadline runs.
                for e in (event, *deferred):
                    await handle.queue.put(e)
                return _error_result(
                    "not_committed",
                    "The move was not committed (was it your turn?). An observation "
                    "is waiting: call get_observation.",
                )
            if isinstance(event, (TurnCommittedEvent, ErrorEvent)):
                for e in deferred:
                    await handle.queue.put(e)
                return _ok_result(_event_to_dict(event))
            elif isinstance(event, (MatchFinishedEvent, MatchAbortedEvent)):
                for e in deferred:
                    await handle.queue.put(e)
                lifecycle = "finished" if isinstance(event, MatchFinishedEvent) else "aborted"
                result = _event_to_dict(event)
                result["lifecycle"] = lifecycle
                return _ok_result(result)
            else:
                deferred.append(event)
    except Exception as exc:
        return _error_result("internal_error", str(exc))


async def _get_history(
    registry: SessionRegistry,
    args: dict[str, Any],
) -> types.CallToolResult:
    match_id = args.get("match_id")
    seat = args.get("seat")

    if not isinstance(match_id, str):
        return _error_result("invalid_args", "match_id must be a string")
    if not _is_int(seat):
        return _error_result("invalid_args", "seat must be an integer")

    # Handle may be purged after finish — we can return from a cached copy,
    # but the registry purges on finish. Try registry first; fall through with empty.
    try:
        handle = registry.get(match_id, seat)
        history = [_event_to_dict(e) for e in handle.history]
    except KeyError:
        history = []

    return _ok_result(history)


async def _match_status(
    registry: SessionRegistry,
    args: dict[str, Any],
) -> types.CallToolResult:
    match_id = args.get("match_id")
    seat = args.get("seat")

    if not isinstance(match_id, str):
        return _error_result("invalid_args", "match_id must be a string")
    if not _is_int(seat):
        return _error_result("invalid_args", "seat must be an integer")

    try:
        handle = registry.get(match_id, seat)
        return _ok_result(handle.to_status_dict())
    except KeyError:
        return _ok_result({"lifecycle": "connecting"})


# ------------------------------------------------------------------ #
# Transport entrypoints
# ------------------------------------------------------------------ #


def run_stdio(registry: SessionRegistry | None = None) -> None:
    """Run the MCP server over stdio (for Claude Desktop)."""
    import anyio
    from mcp.server.stdio import stdio_server

    if registry is None:
        registry = registry_from_environment()
    server = build_server(registry)

    async def _run() -> None:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(
                read_stream,
                write_stream,
                server.create_initialization_options(),
            )

    anyio.run(_run)


def build_http_app() -> Any:
    """The HTTP/SSE application: one isolated tool server per SSE connection.

    Each connection gets its own :class:`SessionRegistry`. A shared one let any
    client read, consume, or move for any ``(match_id, seat)`` another client
    had joined: two competing agents on one MCP server could read each other's
    Liar's Dice hands. When the connection ends, its game sessions are closed.
    """

    from mcp.server.sse import SseServerTransport
    from starlette.applications import Starlette
    from starlette.responses import Response
    from starlette.routing import Mount, Route

    sse = SseServerTransport("/messages/")

    async def handle_sse(request: Any) -> Any:
        registry = SessionRegistry()
        server = build_server(registry)
        try:
            async with sse.connect_sse(
                request.scope, request.receive, request._send
            ) as (read_stream, write_stream):
                await server.run(
                    read_stream,
                    write_stream,
                    server.create_initialization_options(),
                )
        finally:
            await registry.close_all()
        # The SSE response has already been sent; Starlette still needs a
        # response object, and None made every disconnect log a TypeError.
        return Response()

    return Starlette(
        routes=[
            Route("/sse", endpoint=handle_sse),
            Mount("/messages/", app=sse.handle_post_message),
        ]
    )


def run_http(host: str = "127.0.0.1", port: int = 9000) -> None:
    """Run the MCP server over HTTP/SSE (for remote MCP clients)."""
    import uvicorn

    uvicorn.run(build_http_app(), host=host, port=port)
