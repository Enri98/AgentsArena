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
#: The server a key is issued for. When set, the SDK sends the key nowhere else.
API_KEY_SERVER_ENV: Final = "ARENA_API_KEY_SERVER"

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


_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def is_env_name(name: str) -> bool:
    """Whether ``name`` can be an environment variable name and is not a pasted key."""

    return _ENV_NAME.fullmatch(name) is not None and _API_KEY.fullmatch(name) is None


def read_key_from_env(name: str, *, env: Mapping[str, str] | None = None) -> ApiKey:
    """The key stored in environment variable ``name`` (a CLI ``--...-api-key-env``).

    ``name`` is the *name* of a variable. One that is not a valid name (a key pasted
    by mistake, say) is refused without being echoed.
    """

    if not is_env_name(name):
        raise AuthenticationError(
            "That is not an environment variable name. Pass the name of the variable "
            "that holds the key (for example ARENA_API_KEY), never the key."
        )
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


def server_origin(url: str) -> tuple[bool, str, int] | None:
    """``(secure, host, port)`` of a server URL, treating ws/http and wss/https alike.

    ``secure`` is true for wss/https: ``ws://good:443`` is not ``wss://good``.
    ``None`` when the URL has no host, an unknown scheme or port 0. Used to decide
    whether a key may be sent to a server: a key must go only where it was issued.
    """

    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").lower()
        if parts.scheme not in ("ws", "wss", "http", "https") or not host:
            return None
        secure = parts.scheme in ("wss", "https")
        port = parts.port if parts.port is not None else (443 if secure else 80)
    except ValueError:
        return None
    return (secure, host, port) if port > 0 else None


_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def is_insecure_remote(url: str) -> bool:
    """Whether ``url`` is plaintext ``ws://`` (or ``http://``) to a non-loopback host."""

    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").lower()
    except ValueError:
        return True
    if parts.scheme in ("wss", "https"):
        return False
    return not (host in _LOOPBACK or host.startswith("127."))


def check_key_destination(
    url: str,
    *,
    api_key_server: str | None = None,
    allow_insecure_key: bool = False,
    env: Mapping[str, str] | None = None,
) -> None:
    """Refuse to send a key where it should not go. Raises :class:`AuthenticationError`.

    - The server must match ``api_key_server`` (else ``ARENA_API_KEY_SERVER`` when set).
    - Plaintext ``ws://`` to a non-loopback host is refused unless ``allow_insecure_key``:
      anyone on the path would read the key.
    """

    pin = api_key_server or (env if env is not None else os.environ).get(API_KEY_SERVER_ENV)
    if pin:
        pinned = server_origin(pin)
        if pinned is None or server_origin(url) != pinned:
            raise AuthenticationError(
                "This server is not the one the API key is pinned to "
                f"({API_KEY_SERVER_ENV} or api_key_server). Not sending the key."
            )
    if not allow_insecure_key and is_insecure_remote(url):
        raise AuthenticationError(
            "Refusing to send an API key over plaintext ws:// to a non-local host: "
            "use wss://, or pass allow_insecure_key=True if you accept the risk."
        )


__all__: Sequence[str] = [
    "API_KEY_ENV",
    "API_KEY_SERVER_ENV",
    "ApiKey",
    "ApiKeyArg",
    "check_key_destination",
    "check_seat_is_authenticated",
    "is_env_name",
    "is_insecure_remote",
    "read_key_from_env",
    "resolve_api_key",
    "server_origin",
]
