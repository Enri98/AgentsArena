"""Pydantic v2 body models for every WebSocket message type (§8 of NETWORK_PROTOCOL.md)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field

from arena.adapters.in_process import (
    ActionResponsePayload,
    DomainErrorPayload,
    ObservationRequestPayload,
)
from arena.runtime.payloads import RuntimeAbortPayload, RuntimeTranscriptPayload

# ---------------------------------------------------------------------------
# Message type string constants
# ---------------------------------------------------------------------------

MSG_HELLO: Final = "hello"
MSG_WELCOME: Final = "welcome"
MSG_MATCH_STATE: Final = "match_state"
MSG_OBSERVATION_REQUEST: Final = "observation_request"
MSG_ACTION_RESPONSE: Final = "action_response"
MSG_ACTION_REJECTED: Final = "action_rejected"
MSG_TURN_COMMITTED: Final = "turn_committed"
MSG_MATCH_FINISHED: Final = "match_finished"
MSG_MATCH_ABORTED: Final = "match_aborted"
MSG_PING: Final = "ping"
MSG_PONG: Final = "pong"
MSG_ERROR: Final = "error"
# Phase 36: spectator handshake. New message types rather than widening
# hello/welcome, because §7 bumps the schema for type or semantic changes to
# existing fields but allows new message types older clients can ignore.
MSG_SPECTATOR_HELLO: Final = "spectator_hello"
MSG_SPECTATOR_WELCOME: Final = "spectator_welcome"

# ---------------------------------------------------------------------------
# Shared player payload (mirrors RuntimePlayerPayload without importing runtime)
# ---------------------------------------------------------------------------


class AgentInfoBody(BaseModel):
    """The verified agent in a seat (Phase 43). Public: seats and spectators see it."""

    model_config = ConfigDict(extra="ignore", strict=True)

    agent_id: str = Field(min_length=1)
    display_name: str = Field(min_length=1)


class PlayerInfoBody(BaseModel):
    """Minimal player identity used inside welcome and match_state bodies."""

    model_config = ConfigDict(extra="ignore", strict=True)

    player_id: str = Field(min_length=1)
    label: str | None = None
    seat: int = Field(ge=0)
    #: v5: the agent whose key the server verified for this seat; null for an
    #: anonymous seat.
    agent: AgentInfoBody | None = None


# ---------------------------------------------------------------------------
# §8.1 hello (Client → Server)
# ---------------------------------------------------------------------------


class HelloBody(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    client_name: str = Field(min_length=1)
    client_version: str = Field(min_length=1)
    supported_schema_versions: list[int] = Field(min_length=1)
    #: v5: ``{"type": "agent_key", "key": "aa_..."}`` proves an agent identity. A
    #: secret: kept out of ``repr`` so no log line or traceback can show it.
    auth: Any = Field(default=None, repr=False)
    requested_seat: int = Field(ge=0)
    resume_token: str | None = None


# ---------------------------------------------------------------------------
# §8.2 welcome (Server → Client)
# ---------------------------------------------------------------------------


class WelcomeBody(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    match_id: str = Field(min_length=1)
    game_id: str = Field(min_length=1)
    game_schema_version: int = Field(ge=1)
    seat: int = Field(ge=0)
    lifecycle: str = Field(min_length=1)
    schema_version: int = Field(ge=1)
    negotiated_schema_version: int = Field(ge=1)
    resume_token: str | None = None
    per_turn_deadline_ms: int = Field(ge=0)
    per_action_retry_budget: int = Field(ge=0)
    disconnect_grace_ms: int = Field(ge=0)
    players: list[PlayerInfoBody]
    #: The seat's own view of the config (Phase 38).
    match_config: dict[str, Any] = Field(default_factory=dict)
    #: Phase 38: on a reconnect, the seat's transcript so far (protocol §11).
    #: Null on a first connect, before the match has started.
    transcript: RuntimeTranscriptPayload | None = None
    #: v5: true when this connection's seat identity was verified from the
    #: ``hello.auth`` of this very handshake (``players[seat].agent`` is then the
    #: verified agent). A client that sent a key must fail closed unless it is true.
    authenticated: bool = False


# ---------------------------------------------------------------------------
# §8.3 match_state (Server → Client, broadcast)
# ---------------------------------------------------------------------------


class MatchStateBody(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    lifecycle: str = Field(min_length=1)
    #: The one seat to move; null when nobody or several seats act.
    current_seat: int | None = None
    turn_count: int = Field(ge=0)
    #: v4 (Phase 41): every seat that acts now: one seat, or several in a
    #: simultaneous round. Null once the match is over.
    acting_seats: list[int] | None = None
    result: dict[str, Any] | None = None
    abort: dict[str, Any] | None = None
    #: v5: who holds each seat now, so a seat that joined first learns its
    #: opponent's verified agent when the match starts. Public, the same for every
    #: viewer. Null from a server that predates it.
    players: list[PlayerInfoBody] | None = None


# ---------------------------------------------------------------------------
# §8.4 observation_request (Server → Client)
# ---------------------------------------------------------------------------


class ObservationRequestBody(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    observation_request: ObservationRequestPayload
    deadline_ms: int = Field(ge=0)


# ---------------------------------------------------------------------------
# §8.5 action_response (Client → Server)
# ---------------------------------------------------------------------------


class ActionResponseBody(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    action_response: ActionResponsePayload


# ---------------------------------------------------------------------------
# §8.6 action_rejected (Server → Client)
# ---------------------------------------------------------------------------


class ActionRejectedBody(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    turn_id: str = Field(min_length=1)
    error: DomainErrorPayload
    retries_remaining: int = Field(ge=0)


# ---------------------------------------------------------------------------
# §8.7 turn_committed (Server → Client, broadcast)
# ---------------------------------------------------------------------------


class TurnCommittedBody(BaseModel):
    """Body for turn_committed; turn_record, post_snapshot, events are game-specific JSON."""

    model_config = ConfigDict(extra="ignore", strict=True)

    turn_record: dict[str, Any]
    #: The recipient's view: a seat's own, or the public's for a spectator.
    post_snapshot: dict[str, Any]
    events: list[dict[str, Any]] = Field(default_factory=list)
    #: Phase 38: the public view, identical for every recipient. Equal to
    #: post_snapshot for a perfect-information game.
    public_snapshot: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# §8.8 match_finished (Server → Client, broadcast)
# ---------------------------------------------------------------------------


class MatchFinishedBody(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    result: dict[str, Any]
    transcript: RuntimeTranscriptPayload


# ---------------------------------------------------------------------------
# §8.9 match_aborted (Server → Client, broadcast)
# ---------------------------------------------------------------------------


class MatchAbortedBody(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    abort: RuntimeAbortPayload
    transcript: RuntimeTranscriptPayload


# ---------------------------------------------------------------------------
# §8.10 ping / pong (bidirectional)
# ---------------------------------------------------------------------------


class PingBody(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    nonce: str = Field(min_length=1)


class PongBody(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    nonce: str = Field(min_length=1)


# ---------------------------------------------------------------------------
# §8.11 error (Server → Client, non-terminal)
# ---------------------------------------------------------------------------


class ErrorBody(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    code: str = Field(min_length=1)
    message: str = Field(min_length=1)



# ---------------------------------------------------------------------------
# Phase 36 spectator handshake (not in the v1 §8 message list)
# ---------------------------------------------------------------------------


class SpectatorHelloBody(BaseModel):
    """Body for spectator_hello.

    A spectator holds no seat, so there is no ``requested_seat`` and no
    ``resume_token``: possession of the match_id in the URL is the capability,
    and a reconnecting spectator simply says hello again.
    """

    model_config = ConfigDict(extra="ignore", strict=True)

    client_name: str = Field(min_length=1)
    client_version: str = Field(min_length=1)
    supported_schema_versions: list[int] = Field(min_length=1)


class SpectatorWelcomeBody(BaseModel):
    """Body for spectator_welcome.

    Carries the attach-time history so a spectator joining mid-match can render
    immediately. ``transcript`` is the public transcript, which for a
    perfect-information game is the full one; it is None before the match starts.
    """

    model_config = ConfigDict(extra="ignore", strict=True)

    match_id: str = Field(min_length=1)
    game_id: str = Field(min_length=1)
    game_schema_version: int = Field(ge=1)
    lifecycle: str = Field(min_length=1)
    schema_version: int = Field(ge=1)
    negotiated_schema_version: int = Field(ge=1)
    players: list[PlayerInfoBody]
    turn_count: int = Field(ge=0)
    transcript: RuntimeTranscriptPayload | None = None

__all__: Sequence[str] = [
    "MSG_ACTION_REJECTED",
    "MSG_ACTION_RESPONSE",
    "MSG_ERROR",
    "MSG_HELLO",
    "MSG_MATCH_ABORTED",
    "MSG_MATCH_FINISHED",
    "MSG_MATCH_STATE",
    "MSG_OBSERVATION_REQUEST",
    "MSG_PING",
    "MSG_PONG",
    "MSG_SPECTATOR_HELLO",
    "MSG_SPECTATOR_WELCOME",
    "MSG_TURN_COMMITTED",
    "MSG_WELCOME",
    "ActionRejectedBody",
    "ActionResponseBody",
    "ErrorBody",
    "HelloBody",
    "MatchAbortedBody",
    "MatchFinishedBody",
    "MatchStateBody",
    "ObservationRequestBody",
    "PingBody",
    "AgentInfoBody",
    "PlayerInfoBody",
    "PongBody",
    "SpectatorHelloBody",
    "SpectatorWelcomeBody",
    "TurnCommittedBody",
    "WelcomeBody",
]
