"""arena.sdk — reference Python client for arena.server.

Public API::

    from arena.sdk import Session, LocalSession, connect
    from arena.sdk import (
        SdkError, ProtocolError, SchemaVersionError, MatchNotFoundError,
        SeatTakenError, MatchAbortedError, ActionRejectedError, HandshakeError,
    )
    from arena.sdk import (
        ObservationEvent, TurnCommittedEvent, MatchFinishedEvent,
        MatchAbortedEvent, MatchStateEvent, WelcomeEvent, ErrorEvent, SdkEvent,
    )

Agent identity (protocol §8.1.1)::

    from arena.sdk import register_agent, connect
    agent = register_agent("http://127.0.0.1:8080", "my-bot")   # key shown once
    await connect(url, seat, choose, api_key=agent.api_key)      # or ARENA_API_KEY
"""
from arena.sdk._connect import _run_session, connect
from arena.sdk._events import (
    ErrorEvent,
    MatchAbortedEvent,
    MatchFinishedEvent,
    MatchStateEvent,
    ObservationEvent,
    SdkEvent,
    TurnCommittedEvent,
    WelcomeEvent,
)
from arena.sdk._identity import API_KEY_ENV, ApiKey, resolve_api_key
from arena.sdk._session import Session
from arena.sdk.agents import (
    AgentProfile,
    RegisteredAgent,
    get_agent,
    register_agent,
    revoke_agent,
    rotate_agent_key,
)
from arena.sdk.errors import (
    ActionRejectedError,
    AgentApiError,
    AuthenticationError,
    HandshakeError,
    HeartbeatTimeoutError,
    MalformedEnvelopeError,
    MatchAbortedError,
    MatchNotFoundError,
    ProtocolError,
    RateLimitedError,
    SchemaVersionError,
    SdkError,
    SeatReservedError,
    SeatTakenError,
    ServerError,
    UnauthorizedError,
    close_code_to_error,
)
from arena.sdk.testing import LocalSession

__all__ = [
    "API_KEY_ENV",
    "AgentApiError",
    "AgentProfile",
    "ApiKey",
    "AuthenticationError",
    "RegisteredAgent",
    "SeatReservedError",
    "get_agent",
    "register_agent",
    "resolve_api_key",
    "revoke_agent",
    "rotate_agent_key",
    "Session",
    "LocalSession",
    "connect",
    "_run_session",
    "SdkError",
    "ProtocolError",
    "SchemaVersionError",
    "UnauthorizedError",
    "MatchNotFoundError",
    "SeatTakenError",
    "HeartbeatTimeoutError",
    "MalformedEnvelopeError",
    "RateLimitedError",
    "ServerError",
    "MatchAbortedError",
    "ActionRejectedError",
    "HandshakeError",
    "close_code_to_error",
    "ObservationEvent",
    "TurnCommittedEvent",
    "MatchFinishedEvent",
    "MatchAbortedEvent",
    "MatchStateEvent",
    "WelcomeEvent",
    "ErrorEvent",
    "SdkEvent",
]
