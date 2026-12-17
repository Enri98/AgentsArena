"""SessionRegistry — tracks active arena.sdk Sessions for MCP tool handlers."""
from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from arena.sdk import ApiKey, Session
from arena.sdk._events import (
    MatchAbortedEvent,
    MatchFinishedEvent,
    MatchStateEvent,
    SdkEvent,
    TurnCommittedEvent,
)
from arena.sdk._identity import server_origin
from arena.sdk.errors import MatchAbortedError, ProtocolError


@dataclass
class SessionHandle:
    """Holds a live Session together with its event buffers."""

    session: Session
    queue: asyncio.Queue[SdkEvent]
    history: list[SdkEvent]
    last_state: MatchStateEvent | None
    recv_task: asyncio.Task[None]
    lifecycle: str  # "running" | "finished" | "aborted"

    def to_status_dict(self) -> dict[str, Any]:
        state_body: dict[str, Any] = {}
        if self.last_state is not None:
            raw = self.last_state.body
            if hasattr(raw, "model_dump"):
                state_body = raw.model_dump(mode="json")
            else:
                state_body = dict(raw.__dict__) if hasattr(raw, "__dict__") else {}
        return {"lifecycle": self.lifecycle, **state_body}


API_KEY_SERVER_ENV = "ARENA_API_KEY_SERVER"


def registry_from_environment(env: Mapping[str, str] | None = None) -> "SessionRegistry":
    """A registry carrying the agent key from ``ARENA_API_KEY``, if one is set.

    The key goes only to the server named by ``ARENA_API_KEY_SERVER`` (a URL such
    as ``wss://arena.example.com``); without it the key is held but never sent.
    Stdio only: an HTTP/SSE MCP server has no authentication of its own, so a key
    held by it would let any caller play as the agent.
    """

    from arena.sdk._identity import resolve_api_key

    source = env if env is not None else os.environ
    key = resolve_api_key(None, env=source)
    return SessionRegistry(api_key=key, api_key_server=source.get(API_KEY_SERVER_ENV) or None)


class SessionRegistry:
    """Registry mapping (match_id, seat) -> SessionHandle.

    Manages background recv loops and auto-purges entries on terminal events.
    """

    def __init__(
        self, *, api_key: ApiKey | None = None, api_key_server: str | None = None
    ) -> None:
        self._handles: dict[tuple[str, int], SessionHandle] = {}
        # The agent key comes from the operator's environment (never a tool
        # argument, so it never enters a model's context) and goes only to the
        # server it was issued for. ``server_url`` is chosen by the model: sending
        # the key wherever it points would let one injected instruction leak it.
        self._api_key = api_key
        self._api_key_origin = server_origin(api_key_server) if api_key_server else None

    def key_status(self, server_url: str) -> str:
        """Whether this connection will carry the agent key (never the key itself).

        ``not_configured``: no key. ``sent``: the key goes with the hello.
        ``server_mismatch``: a key exists but this is not the server it is for.
        """

        if self._api_key is None:
            return "not_configured"
        if self._api_key_origin is not None and server_origin(server_url) == self._api_key_origin:
            return "sent"
        return "server_mismatch"

    @property
    def agent_id(self) -> str | None:
        """The configured agent's public id, if a key is configured."""

        return self._api_key.agent_id if self._api_key is not None else None

    async def register(
        self,
        server_url: str,
        seat: int,
        resume_token: str | None = None,
    ) -> str:
        """Connect a Session, start its recv loop, return the match_id."""
        # False, not None: never fall back to ARENA_API_KEY for an unmatched server.
        send = self._api_key is not None and self.key_status(server_url) == "sent"
        session = await Session.connect(
            server_url,
            seat,
            resume_token=resume_token,
            api_key=self._api_key if send else False,
        )
        match_id = session.match_id
        queue: asyncio.Queue[SdkEvent] = asyncio.Queue()

        # Build handle with a sentinel task; replace before storing in registry
        async def _noop() -> None:
            pass

        handle = SessionHandle(
            session=session,
            queue=queue,
            history=[],
            last_state=None,
            recv_task=asyncio.get_event_loop().create_task(_noop()),
            lifecycle="running",
        )
        # Create the real recv task now that the handle dataclass exists
        task = asyncio.get_event_loop().create_task(
            self._recv_loop(match_id, seat, handle)
        )
        handle.recv_task = task
        self._handles[(match_id, seat)] = handle
        return match_id

    def get(self, match_id: str, seat: int) -> SessionHandle:
        """Return the handle for (match_id, seat); raise KeyError if absent."""
        return self._handles[(match_id, seat)]

    async def close(self, match_id: str, seat: int) -> None:
        """Cancel the recv task, close the session, remove the registry entry."""
        handle = self._handles.pop((match_id, seat), None)
        if handle is None:
            return
        handle.recv_task.cancel()
        try:
            await asyncio.wait_for(handle.recv_task, timeout=2.0)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
        try:
            await handle.session.close()
        except Exception:
            pass

    async def close_all(self) -> None:
        """Close every session this registry holds (its client went away)."""
        for match_id, seat in list(self._handles):
            await self.close(match_id, seat)

    async def _recv_loop(
        self,
        match_id: str,
        seat: int,
        handle: SessionHandle,
    ) -> None:
        """Background loop that drains events from the session into the handle buffers."""

        def _log_warning(msg: str) -> None:
            logging.getLogger(__name__).warning(msg)

        try:
            while True:
                try:
                    event = await handle.session.recv()
                except MatchAbortedError as exc:
                    handle.lifecycle = "aborted"
                    _log_warning(
                        f"[arena.mcp] match {match_id} seat {seat} aborted: {exc}"
                    )
                    self._handles.pop((match_id, seat), None)
                    return
                except ProtocolError as exc:
                    handle.lifecycle = "aborted"
                    _log_warning(
                        f"[arena.mcp] match {match_id} seat {seat} protocol error: {exc}"
                    )
                    self._handles.pop((match_id, seat), None)
                    return
                except Exception as exc:
                    _log_warning(
                        f"[arena.mcp] match {match_id} seat {seat} recv error: {exc}"
                    )
                    return

                # Buffer in queue for awaiting tools
                await handle.queue.put(event)

                # Update state snapshot
                if isinstance(event, MatchStateEvent):
                    handle.last_state = event

                # Accumulate history
                if isinstance(event, (TurnCommittedEvent, MatchFinishedEvent, MatchAbortedEvent)):
                    handle.history.append(event)

                # Terminal events: update lifecycle and remove from registry
                if isinstance(event, MatchFinishedEvent):
                    handle.lifecycle = "finished"
                    self._handles.pop((match_id, seat), None)
                    return
                if isinstance(event, MatchAbortedEvent):
                    handle.lifecycle = "aborted"
                    self._handles.pop((match_id, seat), None)
                    return

        except asyncio.CancelledError:
            return
