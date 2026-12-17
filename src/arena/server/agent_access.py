"""Calling the agent store from request handlers (Phase 43).

Store calls run in a worker thread, and a runtime storage failure (a locked or
full SQLite file, a closed store) becomes one exception the HTTP layer answers
with ``503 server_busy`` and the WebSocket layer with a ``1013`` close. The
failure is logged without detail: a database error can name a path or echo a
statement's values.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
from typing import Any

import structlog

from arena.server.agent_store import AgentStoreClosed

logger = structlog.get_logger(__name__)


class AgentStoreUnavailable(RuntimeError):
    """The agent store failed at runtime."""


async def store_call(fn: Callable[..., Any], *args: Any) -> Any:
    try:
        return await asyncio.to_thread(fn, *args)
    except (sqlite3.Error, AgentStoreClosed, OSError):
        logger.error("agent_store_failed", schema_version=1)
        raise AgentStoreUnavailable from None
