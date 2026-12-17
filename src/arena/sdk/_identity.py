"""Agent API keys on the client side (Phase 43).

A key is ``aa_<id22>.<secret43>``; the part before the dot names the agent, so a
client can tell locally which agent a server must report for its seat.

Nothing here logs a key, and :class:`ApiKey` keeps it out of ``repr`` and ``str``
(a key in a traceback or a log line is a leak). The secret is revealed in exactly
one place: the ``hello.auth`` the session sends.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from typing import Final, Literal

from arena.sdk.errors import AuthenticationError

#: The environment variable the SDK, CLI and MCP server read a key from.
API_KEY_ENV: Final = "ARENA_API_KEY"

_API_KEY = re.compile(r"aa_([A-Za-z0-9_-]{22})\.([A-Za-z0-9_-]{43})")


class ApiKey:
    """An agent API key that never shows itself in ``repr``, ``str`` or a traceback."""

    __slots__ = ("_agent_id", "_key")

    def __init__(self, key: str) -> None:
        match = _API_KEY.fullmatch(key.strip()) if isinstance(key, str) else None
        if match is None:
            # Never echo what was given: it may be a key with a typo.
            raise AuthenticationError("The API key is not in the form aa_<id>.<secret>.")
        self._key = key.strip()
        self._agent_id = "ag_" + match.group(1)

    @property
    def agent_id(self) -> str:
        """The agent this key belongs to (public; safe to log)."""
        return self._agent_id

    def reveal(self) -> str:
        """The key itself. Only the handshake and the HTTP helpers call this."""
        return self._key

    def __repr__(self) -> str:
        return f"ApiKey(agent_id={self._agent_id!r}, key=<redacted>)"

    __str__ = __repr__

    def __eq__(self, other: object) -> bool:
        return isinstance(other, ApiKey) and other._key == self._key

    def __hash__(self) -> int:
        return hash(self._key)

    def __reduce__(self) -> tuple[type, tuple[str]]:
        raise TypeError("an ApiKey is not picklable (it would copy a secret)")


#: ``False`` means "play anonymously even if ARENA_API_KEY is set".
ApiKeyArg = str | ApiKey | None | Literal[False]


def resolve_api_key(
    api_key: ApiKeyArg = None, *, env: Mapping[str, str] | None = None
) -> ApiKey | None:
    """The key to present: the argument, else ``ARENA_API_KEY``, else none.

    ``False`` opts out of the environment fallback (anonymous). An empty
    environment value counts as unset.
    """

    if api_key is False:
        return None
    if isinstance(api_key, ApiKey):
        return api_key
    if api_key is not None:
        return ApiKey(api_key)
    value = (env if env is not None else os.environ).get(API_KEY_ENV, "").strip()
    return ApiKey(value) if value else None


def read_key_from_env(name: str, *, env: Mapping[str, str] | None = None) -> ApiKey:
    """The key stored in environment variable ``name`` (a CLI ``--...-api-key-env``)."""

    value = (env if env is not None else os.environ).get(name, "").strip()
    if not value:
        raise AuthenticationError(f"The environment variable {name} is not set.")
    return ApiKey(value)


def check_seat_is_authenticated(welcome: object, seat: int, key: ApiKey) -> None:
    """Fail closed unless ``welcome`` proves the server verified ``key`` for ``seat``.

    A server that predates agent identity ignores ``hello.auth`` and sends a
    welcome without ``authenticated``; a client that asked for identity must not
    play on as if it had it. Raises :class:`AuthenticationError`.
    """

    if getattr(welcome, "authenticated", False) is not True:
        raise AuthenticationError(
            "The server did not authenticate this seat: it ignored the API key "
            "(an older server, or one without agent identity). Not playing."
        )
    players = getattr(welcome, "players", None) or []
    mine = next((p for p in players if getattr(p, "seat", None) == seat), None)
    agent = getattr(mine, "agent", None)
    if agent is None or getattr(agent, "agent_id", None) != key.agent_id:
        raise AuthenticationError(
            f"The server authenticated this seat as a different agent than the key's "
            f"({key.agent_id}). Not playing."
        )


def server_origin(url: str) -> tuple[str, int] | None:
    """``(host, port)`` of a server URL, treating ws/http and wss/https alike.

    ``None`` when the URL has no host. Used to decide whether a key may be sent to
    a server: a key must go only where it was issued.
    """

    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").lower()
        secure = parts.scheme in ("wss", "https")
        port = parts.port or (443 if secure else 80)
    except ValueError:
        return None
    return (host, port) if host else None


__all__: Sequence[str] = [
    "API_KEY_ENV",
    "ApiKey",
    "ApiKeyArg",
    "check_seat_is_authenticated",
    "read_key_from_env",
    "resolve_api_key",
    "server_origin",
]
