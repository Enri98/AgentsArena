"""Join deadline for reserved seats (Phase 43).

A match created with a seat reserved for an agent cannot start until that agent
connects. If it never does, the match would sit in the registry until the
unstarted-match eviction (an hour). The deadline ends it sooner, with a clear
abort reason, and tells whoever is waiting.

The timer is an event-loop ``call_later`` armed by ``POST /matches``: no
background task, no sweep. It does nothing for a match that started, finished,
was evicted, or whose reserved seats are all held.
"""

from __future__ import annotations

import asyncio
from typing import Any

import structlog

from arena.adapters.websocket import WIRE_SCHEMA_VERSION
from arena.adapters.websocket.envelope import MatchAbortedEnvelope
from arena.adapters.websocket.messages import MatchAbortedBody
from arena.runtime.models import AbortReason
from arena.server.errors import MatchNotFound
from arena.server.registry import Match

logger = structlog.get_logger(__name__)

_TIMERS_ATTR = "_reservation_timers"


def _timers(app_state: Any) -> dict[str, asyncio.TimerHandle]:
    if not hasattr(app_state, _TIMERS_ATTR):
        setattr(app_state, _TIMERS_ATTR, {})
    timers: dict[str, asyncio.TimerHandle] = getattr(app_state, _TIMERS_ATTR)
    return timers


def schedule_reservation_deadline(app_state: Any, match: Match) -> None:
    """Arm the join deadline for ``match`` (a no-op without a reserved seat)."""

    if (
        not match.reserved_agents
        or match.match_id in _timers(app_state)
        or match.session.lifecycle.value != "created"
    ):
        return
    loop = asyncio.get_running_loop()
    delay_s = app_state.reservation_join_deadline_ms / 1000.0

    def fire() -> None:
        _timers(app_state).pop(match.match_id, None)
        task = loop.create_task(expire_reservation(app_state, match.match_id))
        task.add_done_callback(lambda t: t.cancelled() or t.exception())

    _timers(app_state)[match.match_id] = loop.call_later(delay_s, fire)


def cancel_reservation_deadline(app_state: Any, match_id: str) -> None:
    handle = _timers(app_state).pop(match_id, None)
    if handle is not None:
        handle.cancel()


def reserved_seats_claimed(match: Match) -> bool:
    """Whether every reserved seat is held by its agent right now."""

    return not _unclaimed(match)


def _unclaimed(match: Match) -> list[int]:
    return [
        seat
        for seat, agent_id in match.reserved_agents.items()
        if (held := match.seat_agents.get(seat)) is None or held.agent_id != agent_id
    ]


async def expire_reservation(app_state: Any, match_id: str) -> bool:
    """Abort ``match_id`` if a reserved seat is still unclaimed. Returns whether it did."""

    # Imported here: runtime_bridge imports this package's siblings at load time.
    from arena.server.runtime_bridge import (
        _build_transcript_payload,
        _send,
        _stop_writer,
        _wire_abort,
    )

    try:
        match = app_state.match_registry.get(match_id)
    except MatchNotFound:
        return False
    if match.driver_active or match.session.lifecycle.value != "created":
        return False
    missing = _unclaimed(match)
    if not missing:
        return False

    session = match.arena.abort_session(
        match.session,
        reason=AbortReason.RESERVATION_EXPIRED,
        message=(
            "A seat reserved for an agent was not taken before the join deadline "
            f"({app_state.reservation_join_deadline_ms} ms)."
        ),
    )
    match.session = session
    assert session.abort is not None
    logger.info(
        "match_aborted",
        match_id=match_id,
        seat=None,
        schema_version=1,
        reason="reservation_expired",
        unclaimed_seats=missing,
    )

    # Whoever waits in the lobby is told, then released; parked spectators are
    # woken by the done event and close themselves.
    slots = getattr(app_state, "_ws_seat_slots", {}).get(match_id) or {}
    waiting = [conn for conn in slots.values() if conn is not None]
    abort = _wire_abort(session.abort, session)
    for conn in waiting:
        try:
            await _send(
                conn,
                MatchAbortedEnvelope(
                    schema_version=WIRE_SCHEMA_VERSION,
                    match_id=session.match_id,
                    payload=MatchAbortedBody(
                        abort=abort, transcript=_build_transcript_payload(session, conn.seat)
                    ),
                ),
            )
            await _stop_writer(conn)
            await conn.websocket.close(code=1000, reason="match_aborted")
        except Exception:  # a client already gone must not stop the rest
            logger.debug("reservation_abort_notify_failed", match_id=match_id)
    done = getattr(app_state, "_ws_done_events", None)
    if done is None:
        done = {}
        app_state._ws_done_events = done
    event = done.setdefault(match_id, asyncio.Event())
    event.set()
    return True


__all__ = [
    "cancel_reservation_deadline",
    "reserved_seats_claimed",
    "expire_reservation",
    "schedule_reservation_deadline",
]
