"""Real WebSocket session connecting to arena.server."""
from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from websockets.asyncio.client import ClientConnection
from websockets.asyncio.client import connect as _ws_connect
from websockets.exceptions import ConnectionClosed

from arena import __version__
from arena.adapters.websocket.codec import dumps, loads
from arena.adapters.websocket.envelope import (
    ActionResponseEnvelope,
    HelloEnvelope,
    PongEnvelope,
)
from arena.adapters.websocket.errors import UnknownMessageType
from arena.adapters.websocket.messages import (
    ActionResponseBody,
    HelloBody,
    PongBody,
    WelcomeBody,
)
from arena.sdk._events import (
    ActionRejectedEvent,
    ErrorEvent,
    MatchAbortedEvent,
    MatchFinishedEvent,
    MatchStateEvent,
    ObservationEvent,
    SdkEvent,
    TurnCommittedEvent,
    WelcomeEvent,
)
from arena.sdk._identity import (
    ApiKeyArg,
    check_key_destination,
    check_seat_is_authenticated,
    resolve_api_key,
)
from arena.sdk.errors import HandshakeError, close_code_to_error

CLIENT_NAME = "arena-sdk-python"
CLIENT_VERSION = __version__
# Phase 37 bumped the wire to 2 (transcripts carry chance turns), Phase 38 to 3
# (per-seat views), Phase 41 to 4 (joint turns). The SDK reads them all.
SUPPORTED_SCHEMA_VERSIONS = [1, 2, 3, 4, 5]

#: Largest frame the SDK accepts (protocol section 3). The websockets default of
#: 1 MiB is below what the server sends for a long match: the transcript in
#: match_finished is about 2 MB at the server's 5000-turn cap, and the SDK then
#: failed with 1006 instead of delivering the result.
MAX_FRAME_BYTES = 64 * 1024 * 1024


class Session:
    """Low-level WebSocket session. Exposes recv() / send_action() loop form."""

    def __init__(self, ws: ClientConnection, welcome: WelcomeBody) -> None:
        self._ws = ws
        self._welcome = welcome

    @classmethod
    async def connect(
        cls,
        url: str,
        seat: int,
        *,
        resume_token: str | None = None,
        api_key: ApiKeyArg = None,
        api_key_server: str | None = None,
        allow_insecure_key: bool = False,
    ) -> "Session":
        """Open WS, perform hello/welcome handshake, return connected Session.

        ``api_key`` is the agent key to authenticate the seat with
        (``aa_<id>.<secret>``). ``None`` falls back to the ``ARENA_API_KEY``
        environment variable, and ``False`` plays anonymously even if that is set.
        When a key is presented the client **fails closed**: unless the ``welcome``
        says the server verified this seat as the key's own agent, the socket is
        closed and :class:`AuthenticationError` is raised before any move. The key
        is sent only in ``hello.auth`` and never appears in an error or ``repr``.

        **Where the key may go.** ``ARENA_API_KEY`` is picked up implicitly, so a key
        never travels to a server you did not mean: if ``api_key_server`` (or, when
        omitted, ``ARENA_API_KEY_SERVER``) is set, any other server is refused, and
        plaintext ``ws://`` to a non-loopback host is refused unless
        ``allow_insecure_key=True`` (the key would cross the network in the clear).
        Use ``wss://`` and pin the server.

        Raises:
            HandshakeError: if welcome is not received or seat mismatch.
            AuthenticationError: a key was set but the seat is not verifiably it.
            ProtocolError subclass: if the server closes with a 4xxx code.
        """
        key = resolve_api_key(api_key)
        if key is not None:
            check_key_destination(
                url, api_key_server=api_key_server, allow_insecure_key=allow_insecure_key
            )
        try:
            ws = await _ws_connect(url, ping_interval=None, max_size=MAX_FRAME_BYTES)
        except ConnectionClosed as exc:
            code = exc.rcvd.code if exc.rcvd else 1006
            reason = exc.rcvd.reason if exc.rcvd else "connection failed"
            raise close_code_to_error(code, reason) from exc

        # Send hello. Nothing is negotiated yet, so its envelope carries the
        # lowest version listed: every server this client can talk to decodes
        # it (a v3 server refuses an envelope stamped 4 before reading the list).
        hello = HelloEnvelope(
            schema_version=min(SUPPORTED_SCHEMA_VERSIONS),
            seat=seat,
            payload=HelloBody(
                client_name=CLIENT_NAME,
                client_version=CLIENT_VERSION,
                supported_schema_versions=SUPPORTED_SCHEMA_VERSIONS,
                auth=None if key is None else {"type": "agent_key", "key": key.reveal()},
                requested_seat=seat,
                resume_token=resume_token,
            ),
        )
        try:
            await ws.send(dumps(hello))
            raw = await ws.recv()
        except ConnectionClosed as exc:
            code = exc.rcvd.code if exc.rcvd else 1006
            reason = exc.rcvd.reason if exc.rcvd else "connection closed"
            raise close_code_to_error(code, reason) from exc

        env = loads(raw)
        if env.type != "welcome":
            await ws.close()
            raise HandshakeError(f"Expected welcome, got {env.type!r}")

        welcome: WelcomeBody = env.payload
        if welcome.seat != seat:
            await ws.close()
            raise HandshakeError(
                f"Server assigned seat {welcome.seat}, requested {seat}"
            )

        if key is not None:
            try:
                check_seat_is_authenticated(welcome, seat, key)
            except Exception:
                await ws.close()
                raise

        return cls(ws, welcome)

    async def recv(self) -> SdkEvent:
        """Receive the next meaningful event from the server.

        Ping messages are auto-replied and skipped (transparent heartbeat).
        Returns an SdkEvent subclass.
        Raises ProtocolError subclass on abnormal close.
        """
        while True:
            try:
                raw = await self._ws.recv()
            except ConnectionClosed as exc:
                code = exc.rcvd.code if exc.rcvd else 1006
                reason = exc.rcvd.reason if exc.rcvd else "connection closed"
                raise close_code_to_error(code, reason) from exc

            try:
                env = loads(raw)
            except UnknownMessageType:
                continue  # section 7: a client ignores message types it does not know

            if env.type == "ping":
                pong = PongEnvelope(
                    schema_version=self._welcome.negotiated_schema_version,
                    match_id=env.match_id,
                    payload=PongBody(nonce=env.payload.nonce),
                )
                await self._ws.send(dumps(pong))
                continue

            event = _env_to_event(env)
            if event is not None:
                return event

    async def send_action(
        self,
        action: dict[str, Any],
        *,
        turn_id: str | None = None,
    ) -> None:
        """Send an action_response envelope.

        Generates a fresh UUID4 turn_id if not provided.
        """
        tid = turn_id or str(uuid.uuid4())
        body = ActionResponseBody.model_validate({
            "action_response": {
                "game_id": self._welcome.game_id,
                "schema_version": 1,
                "seat": self._welcome.seat,
                "action": action,
            }
        })
        env = ActionResponseEnvelope(
            schema_version=self._welcome.negotiated_schema_version,
            match_id=self._welcome.match_id,
            seat=self._welcome.seat,
            turn_id=tid,
            payload=body,
        )
        try:
            await self._ws.send(dumps(env))
        except ConnectionClosed as exc:
            code = exc.rcvd.code if exc.rcvd else 1006
            reason = exc.rcvd.reason if exc.rcvd else "connection closed"
            raise close_code_to_error(code, reason) from exc

    @classmethod
    async def reconnect(
        cls,
        url: str,
        seat: int,
        resume_token: str,
        *,
        api_key: ApiKeyArg = None,
        api_key_server: str | None = None,
        allow_insecure_key: bool = False,
    ) -> "Session":
        """Reconnect to a match using a resume_token from a prior session.

        Sends a hello envelope that includes the resume_token, triggering the
        server's reconnect path (§8 of NETWORK_PROTOCOL.md).  On success the
        server rotates the token and delivers a fresh welcome with a new
        resume_token that the caller should store for future reconnects.

        Raises:
            HandshakeError: if welcome is not received or seat mismatch.
            ProtocolError subclass: on WS close with a 4xxx code.
        """
        return await cls.connect(
            url,
            seat,
            resume_token=resume_token,
            api_key=api_key,
            api_key_server=api_key_server,
            allow_insecure_key=allow_insecure_key,
        )

    async def close(self) -> None:
        await self._ws.close()

    async def __aenter__(self) -> "Session":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    # ------------------------------------------------------------------ #
    # Properties echoed from welcome
    # ------------------------------------------------------------------ #

    @property
    def match_id(self) -> str:
        return self._welcome.match_id

    @property
    def seat(self) -> int:
        return self._welcome.seat

    @property
    def game_id(self) -> str:
        return self._welcome.game_id

    @property
    def welcome(self) -> WelcomeBody:
        return self._welcome

    @property
    def replayed_transcript(self) -> object | None:
        """After :meth:`reconnect`, this seat's transcript so far (wire v3, §11).

        The seat's own view: it recovers what was missed while disconnected and
        nothing the seat was not already entitled to. None on a first connect.
        """

        return self._welcome.transcript


def _env_to_event(env: object) -> SdkEvent | None:
    """Convert a WireEnvelope to an SdkEvent; ``None`` for a type a seat ignores.

    Section 7: clients ignore message types they do not handle (a newer server
    may send more), rather than failing the session.
    """
    t = getattr(env, "type", None)
    payload: Any = getattr(env, "payload", None)

    if t == "welcome":
        return WelcomeEvent(body=payload)
    if t == "observation_request":
        return ObservationEvent(body=payload)
    if t == "turn_committed":
        return TurnCommittedEvent(body=payload)
    if t == "match_state":
        return MatchStateEvent(body=payload)
    if t == "match_finished":
        return MatchFinishedEvent(body=payload)
    if t == "match_aborted":
        return MatchAbortedEvent(body=payload)
    if t == "error":
        return ErrorEvent(body=payload)
    if t == "action_rejected":
        return ActionRejectedEvent(body=payload)
    return None


__all__: Sequence[str] = [
    "CLIENT_NAME",
    "CLIENT_VERSION",
    "SUPPORTED_SCHEMA_VERSIONS",
    "Session",
    "_env_to_event",
]
