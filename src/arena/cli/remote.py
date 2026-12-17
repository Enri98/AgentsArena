"""Remote play helpers: wire typed agents into arena.sdk for arena.server connections.

This module provides the bridge so that an OllamaAgent (or any typed agent with a
select_action() method) can participate in a match hosted by arena.server over
WebSocket, without modifying the agent source code.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from typing import Any

from arena.adapters.in_process import ObservationRequestPayload


def make_typed_agent_choose(
    agent: Any,
    definition: Any,
) -> Callable[[ObservationRequestPayload], dict[str, Any]]:
    """Adapt a typed agent's select_action() to the SDK choose() callback form.

    Parameters
    ----------
    agent:
        Any object with ``select_action(observation)`` → typed action.
    definition:
        GameDefinition whose serializer converts payload dicts to typed observations
        and typed actions back to payload dicts.

    Returns
    -------
    A sync callable ``(ObservationRequestPayload) -> dict[str, Any]`` suitable for
    passing to ``arena.sdk.connect(url, seat, choose=...)``.
    """

    def choose(request: ObservationRequestPayload) -> dict[str, Any]:
        observation = definition.serializer.load_observation(request.observation)
        action = agent.select_action(observation)
        return definition.serializer.dump_action(action)

    return choose


async def run_remote_seat_async(
    url: str,
    seat: int,
    choose: Callable[..., Any],
    *,
    resume_token: str | None = None,
    api_key: Any = False,
    allow_insecure_key: bool = False,
) -> tuple[Any, Any]:
    """Connect a single seat to arena.server and drive it to match completion.

    Async public counterpart to :func:`run_remote_seats_sync` for callers that
    already manage their own event loop (demos, integration tests).

    Parameters
    ----------
    url:
        WebSocket URL for the seat (e.g. ``ws://host/matches/{id}/play?seat=0``).
    seat:
        Integer seat id.
    choose:
        Sync ``(ObservationRequestPayload) -> dict`` callable, typically built by
        :func:`make_typed_agent_choose`.
    resume_token:
        Optional resume token from a prior session for reconnect (Phase 32).
    api_key:
        The seat's agent key (an ``arena.sdk.ApiKey`` or string). The default,
        ``False``, plays anonymously even if ``ARENA_API_KEY`` is set: a caller
        driving two seats must say which seat holds which key.

    Returns
    -------
    ``(result_dict, transcript)`` from :func:`arena.sdk.connect`.
    """
    from arena.sdk import connect

    return await connect(
        url,
        seat,
        choose,
        resume_token=resume_token,
        api_key=api_key,
        allow_insecure_key=allow_insecure_key,
    )


async def _run_seat(
    url: str, seat: int, choose: Callable, api_key: Any = False, allow_insecure_key: bool = False
) -> tuple[Any, Any]:
    return await run_remote_seat_async(
        url, seat, choose, api_key=api_key, allow_insecure_key=allow_insecure_key
    )


async def _gather_seats(
    seat_urls: Sequence[str],
    seat_chooses: Sequence[Callable],
    api_keys: Sequence[Any] | None = None,
    allow_insecure_key: bool = False,
) -> list[tuple[Any, Any]]:
    keys = list(api_keys) if api_keys is not None else [False] * len(seat_urls)
    tasks = [
        _run_seat(url, seat, choose, keys[seat], allow_insecure_key)
        for seat, (url, choose) in enumerate(zip(seat_urls, seat_chooses))
    ]
    return list(await asyncio.gather(*tasks))


def run_remote_seats_sync(
    seat_urls: Sequence[str],
    seat_chooses: Sequence[Callable],
    api_keys: Sequence[Any] | None = None,
    allow_insecure_key: bool = False,
) -> list[tuple[Any, Any]]:
    """Block until all seat connections to the server complete.

    Parameters
    ----------
    seat_urls:
        WebSocket URLs for each seat, in seat order. Typically taken from the
        ``seat_0_url`` / ``seat_1_url`` fields of the POST /matches response.
    seat_chooses:
        choose() callable for each seat, in the same order.
    api_keys:
        Per-seat agent keys (``None`` or ``False`` for an anonymous seat). Default:
        every seat anonymous.

    Returns
    -------
    List of ``(result_dict, transcript)`` tuples in seat order.
    """
    return asyncio.run(_gather_seats(seat_urls, seat_chooses, api_keys, allow_insecure_key))


__all__: tuple[str, ...] = (
    "make_typed_agent_choose",
    "run_remote_seat_async",
    "run_remote_seats_sync",
)
