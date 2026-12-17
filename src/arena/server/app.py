"""FastAPI application factory for arena.server.

Structured JSON logging will be added in Phase 33.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

from fastapi import FastAPI

from arena import __version__
from arena.server.agent_access import AgentStoreUnavailable
from arena.server.agent_keys import MIN_ADMIN_TOKEN_DISTINCT_CHARS, digest_token
from arena.server.agent_store import AgentStore, MemoryAgentStore
from arena.server.config import (
    HEARTBEAT_INTERVAL_MS,
    HEARTBEAT_MAX_MISSES,
    MAX_RESERVATION_JOIN_DEADLINE_MS,
    MAX_TURNS_PER_MATCH,
    RESERVATION_JOIN_DEADLINE_MS,
)
from arena.server.rate_limits import RateLimiter
from arena.server.registry import MatchRegistry
from arena.server.reservations import cancel_reservation_deadline
from arena.server.routes_agents import agent_store_unavailable
from arena.server.routes_agents import router as agents_router
from arena.server.routes_http import MAX_CONCURRENT_TRANSCRIPT_READS
from arena.server.routes_http import router as http_router
from arena.server.routes_ws import router as ws_router
from arena.server.runtime_bridge import forget_match_transcripts
from arena.server.transcript_store import MemoryTranscriptStore, TranscriptStore


def _wake_waiters(app_state: object, match_id: str) -> None:
    """Close whoever still waits on an evicted match.

    Only a match that never started, or one already over, is evicted. A seat
    waiting for its opponent, or a spectator parked for a start that will now
    never come, would otherwise wait until the client gave up. Eviction runs
    inside POST /matches on the event loop, so the closes can be scheduled.
    """

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    done = getattr(app_state, "_ws_done_events", {}).get(match_id)
    if done is not None:
        done.set()  # parked spectators leave their read loop and close
    for conn in (getattr(app_state, "_ws_seat_slots", {}).get(match_id) or {}).values():
        if conn is not None:
            loop.create_task(_close_quietly(conn.websocket, 4410, "match_expired"))
    for spectator in getattr(app_state, "_ws_pending_spectators", {}).get(match_id, []):
        loop.create_task(_close_quietly(spectator.websocket, 4410, "match_expired"))


async def _close_quietly(ws: object, code: int, reason: str) -> None:
    try:
        await ws.close(code=code, reason=reason)  # type: ignore[attr-defined]
    except Exception:
        pass


#: How ``POST /agents`` is gated (Phase 43).
AGENT_REGISTRATION_MODES: tuple[str, ...] = ("open", "operator")
#: Shortest admin token accepted. It guards every agent; a guessable one is no guard.
MIN_ADMIN_TOKEN_CHARS: int = 32


def check_admin_token(token: str) -> None:
    """Raise ``ValueError`` unless ``token`` is long enough. Never echoes it."""

    if len(token) < MIN_ADMIN_TOKEN_CHARS:
        raise ValueError(f"the admin token must be at least {MIN_ADMIN_TOKEN_CHARS} characters")
    if len(set(token)) < MIN_ADMIN_TOKEN_DISTINCT_CHARS:
        raise ValueError(
            f"the admin token must have at least {MIN_ADMIN_TOKEN_DISTINCT_CHARS} different "
            "characters (generate one with: python -c "
            '"import secrets; print(secrets.token_urlsafe(32))")'
        )


def check_public_url(url: str) -> None:
    """Raise ``ValueError`` unless ``url`` is an http(s) URL with a host and no
    query or fragment (seat URLs are built by appending a path to it)."""

    from urllib.parse import urlsplit

    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"public URL {url!r} must be http:// or https:// with a host")
    if parts.query or parts.fragment:
        raise ValueError(f"public URL {url!r} must have no query or fragment")


def create_app(
    game_registry=None,
    *,
    heartbeat_interval_ms: int | None = None,
    heartbeat_max_misses: int | None = None,
    rate_limiter: RateLimiter | None = None,
    max_turns_per_match: int | None = None,
    transcript_store: TranscriptStore | None = None,
    client_ip_header: str | None = None,
    public_url: str | None = None,
    agent_store: AgentStore | None = None,
    agent_registration: str = "open",
    admin_token: str | None = None,
    require_agent_auth: bool = False,
    reservation_join_deadline_ms: int | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application.

    Parameters
    ----------
    game_registry:
        A ``GameRegistry`` instance. Defaults to ``build_default_registry()``
        so both connect4 and tictactoe are available out of the box.
    heartbeat_interval_ms:
        Override the default heartbeat ping interval (milliseconds).
        Defaults to ``HEARTBEAT_INTERVAL_MS`` from server config (20 000 ms).
    heartbeat_max_misses:
        Override the maximum consecutive missed pongs before the connection is
        closed with 4408.  Defaults to ``HEARTBEAT_MAX_MISSES`` from config (2).
    rate_limiter:
        Override the protocol §13 rate limiter.  Defaults to a ``RateLimiter``
        with the hardcoded v1 caps.  Tests inject one with small caps.
    transcript_store:
        Where ended matches' public transcripts are kept (Phase 40). Defaults to
        a bounded in-memory store; ``python -m arena.server`` can pass a file or
        SQLite store for durability. The app closes it on shutdown.
    client_ip_header:
        A request header carrying the client address, set by a trusted reverse
        proxy (``Fly-Client-IP``). Rate limits bucket by it instead of the TCP
        peer. Leave unset unless the proxy is the only way in.
    public_url:
        The server's public base URL (``https://arena.example.com``). The seat
        URLs ``POST /matches`` returns are built on it (``wss://`` for https).
        Without it they follow the request (``Host`` header, and ``wss://`` when
        the request came over https), which is wrong behind a TLS-terminating
        proxy that forwards plain http.
    agent_store:
        Where agent identities and key digests are kept (Phase 43). Defaults to
        an in-memory store, lost on restart; ``python -m arena.server`` can pass
        a SQLite store. The app closes it on shutdown.
    agent_registration:
        ``"open"`` (default): anyone may ``POST /agents``, rate limited per IP.
        ``"operator"``: registering needs ``admin_token`` as a bearer token.
    admin_token:
        The operator's secret (at least 32 characters). Required for
        ``"operator"`` registration; when set, it can also revoke any agent. Only
        its digest is kept. The CLI reads it from ``ARENA_ADMIN_TOKEN``, never an
        argument.
    require_agent_auth:
        When true, every seat must authenticate with an agent key in its
        ``hello`` (``4401 agent_auth_required`` otherwise). Off by default:
        anonymous play is unchanged. ``POST /matches`` and spectating stay
        anonymous either way.
    reservation_join_deadline_ms:
        How long a seat reserved for an agent may stay unclaimed before the match
        is aborted (``reservation_expired``). Defaults to ten minutes; at most
        the unstarted-match age (one hour).
    """

    if (
        reservation_join_deadline_ms is not None
        and not 1 <= reservation_join_deadline_ms <= MAX_RESERVATION_JOIN_DEADLINE_MS
    ):
        raise ValueError(
            "reservation_join_deadline_ms must be between 1 and "
            f"{MAX_RESERVATION_JOIN_DEADLINE_MS}"
        )
    if agent_registration not in AGENT_REGISTRATION_MODES:
        raise ValueError(
            f"agent_registration must be one of {AGENT_REGISTRATION_MODES}, "
            f"got {agent_registration!r}"
        )
    if admin_token is not None:
        check_admin_token(admin_token)
    if agent_registration == "operator" and admin_token is None:
        raise ValueError("operator registration needs an admin token")

    if public_url is not None:
        check_public_url(public_url)

    if game_registry is None:
        from arena.games import build_default_registry

        game_registry = build_default_registry()

    store: TranscriptStore = (
        transcript_store if transcript_store is not None else MemoryTranscriptStore()
    )

    agents: AgentStore = agent_store if agent_store is not None else MemoryAgentStore()

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # Created here, on the serving loop: a semaphore reused across event
        # loops (an app served twice) raises once contended.
        _app.state.transcript_read_slots = asyncio.Semaphore(MAX_CONCURRENT_TRANSCRIPT_READS)
        try:
            yield
        finally:
            store.close()
            agents.close()

    app = FastAPI(title="AgentsArena", version=__version__, lifespan=lifespan)
    app.state.transcript_store = store
    app.state.client_ip_header = client_ip_header or None
    app.state.agent_store = agents
    app.state.agent_registration = agent_registration
    app.state.require_agent_auth = require_agent_auth
    app.state.admin_token_digest = digest_token(admin_token) if admin_token is not None else None
    app.state.public_url = public_url.rstrip("/") if public_url else None

    limiter = rate_limiter if rate_limiter is not None else RateLimiter()

    #: Per-match bookkeeping is spread across lazily-created dicts on app.state
    #: (see arena.server.routes_ws) plus the rate limiter's per-match counters.
    #: Evicting a Match without clearing these leaks them for the process
    #: lifetime, which spectators would make materially worse.
    _PER_MATCH_STATE_ATTRS = (
        "_ws_seat_slots",
        "_ws_ready_events",
        "_ws_done_events",
        "_ws_reconnect_events",
        "_ws_reconnect_conns",
        "_ws_match_conns",
        "_ws_pending_spectators",
    )

    def _release_match_state(match_id: str) -> None:
        cancel_reservation_deadline(app.state, match_id)
        _wake_waiters(app.state, match_id)
        for attr in _PER_MATCH_STATE_ATTRS:
            container = getattr(app.state, attr, None)
            if isinstance(container, dict):
                container.pop(match_id, None)
        limiter.forget_match(match_id)
        forget_match_transcripts(match_id)

    app.state.match_registry = MatchRegistry(game_registry, on_evict=_release_match_state)
    app.state.heartbeat_interval_ms = (
        heartbeat_interval_ms if heartbeat_interval_ms is not None else HEARTBEAT_INTERVAL_MS
    )
    app.state.heartbeat_max_misses = (
        heartbeat_max_misses if heartbeat_max_misses is not None else HEARTBEAT_MAX_MISSES
    )
    app.state.rate_limiter = limiter
    app.state.reservation_join_deadline_ms = (
        reservation_join_deadline_ms
        if reservation_join_deadline_ms is not None
        else RESERVATION_JOIN_DEADLINE_MS
    )
    # Committed turns per match, chance turns included; see config.
    app.state.max_turns_per_match = (
        max_turns_per_match if max_turns_per_match is not None else MAX_TURNS_PER_MATCH
    )

    app.include_router(http_router)
    app.include_router(agents_router)
    app.add_exception_handler(AgentStoreUnavailable, agent_store_unavailable)
    app.include_router(ws_router)

    return app
