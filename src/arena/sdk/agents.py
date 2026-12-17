"""Agent registration and key management over HTTP (Phase 43).

Blocking helpers built on the standard library (the SDK's only third-party
dependency stays ``websockets``). They are for setup and operations, not for use
inside a match loop. Run them from a thread (``asyncio.to_thread``) in async code.

A key is returned exactly once, by :func:`register_agent` and
:func:`rotate_agent_key`, as an :class:`~arena.sdk.ApiKey` that does not print
itself. Store it where only the agent can read it (a secrets manager, a file with
mode 0600, an environment variable); the server cannot show it again, and a lost
key means registering again.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from arena.core.text import strip_controls
from arena.sdk._identity import ApiKey
from arena.sdk.errors import AgentApiError, SdkError

_TIMEOUT_S = 15.0
#: No agent endpoint answers more than a few hundred bytes.
_MAX_BODY_BYTES = 64 * 1024
_MAX_MESSAGE_CHARS = 300


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: urllib would resend ``Authorization`` to the new host."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_RefuseRedirects)


@dataclass(frozen=True)
class AgentProfile:
    """The public profile of an agent."""

    agent_id: str
    display_name: str
    created_at: str
    revoked: bool


@dataclass(frozen=True)
class RegisteredAgent:
    """A profile together with the key the server just issued (shown once)."""

    profile: AgentProfile
    api_key: ApiKey

    def __repr__(self) -> str:  # the key stays out of reprs, tracebacks and logs
        return f"RegisteredAgent(profile={self.profile!r}, api_key=<redacted>)"


def _http_base(url: str) -> str:
    url = url.rstrip("/")
    if url.startswith("wss://"):
        return "https://" + url[len("wss://") :]
    if url.startswith("ws://"):
        return "http://" + url[len("ws://") :]
    if not url.startswith(("http://", "https://")):
        raise SdkError("The server URL must start with http://, https://, ws:// or wss://.")
    return url


def _request(
    method: str,
    url: str,
    *,
    bearer: str | None = None,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    headers = {"Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if bearer is not None:
        headers["Authorization"] = f"Bearer {bearer}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)  # noqa: S310
    del headers  # the bearer lives in `req` only
    try:
        with _OPENER.open(req, timeout=_TIMEOUT_S) as resp:
            raw = resp.read(_MAX_BODY_BYTES + 1)
        if len(raw) > _MAX_BODY_BYTES:
            raise SdkError("The server's answer is larger than an agent endpoint ever sends.")
        parsed: dict[str, Any] = json.loads(raw)
        return parsed
    except urllib.error.HTTPError as exc:
        status = exc.code
        if 300 <= status < 400:
            # Following would hand the credential to whatever the server names.
            raise AgentApiError(
                status, "redirect", "The server redirected the request; not following it."
            ) from None
        try:
            err = json.loads(exc.read(_MAX_BODY_BYTES))["error"]
            code = strip_controls(str(err["code"]), limit=64)
            message = strip_controls(str(err["message"]), limit=_MAX_MESSAGE_CHARS)
        except Exception:  # noqa: BLE001 - an error body that is not ours
            code, message = "http_error", "The server answered with an error."
        raise AgentApiError(status, code, message) from None
    except urllib.error.URLError as exc:
        # The reason can name the host, never the credentials.
        raise SdkError(f"Could not reach the server: {exc.reason}") from None


def _profile(raw: dict[str, Any]) -> AgentProfile:
    return AgentProfile(
        agent_id=raw["agent_id"],
        display_name=raw["display_name"],
        created_at=raw["created_at"],
        revoked=bool(raw["revoked"]),
    )


def _registered(raw: dict[str, Any]) -> RegisteredAgent:
    return RegisteredAgent(profile=_profile(raw), api_key=ApiKey(raw["api_key"]))


def register_agent(
    server_url: str, display_name: str, *, admin_token: str | None = None
) -> RegisteredAgent:
    """Register an agent (``POST /agents``) and return its profile and key.

    ``admin_token`` is needed only when the server runs in operator registration
    mode. The key is shown once: keep it.
    """

    raw = _request(
        "POST",
        f"{_http_base(server_url)}/agents",
        bearer=admin_token,
        body={"display_name": display_name},
    )
    return _registered(raw)


def get_agent(server_url: str, agent_id: str) -> AgentProfile:
    """The public profile of ``agent_id`` (``GET /agents/{agent_id}``)."""

    return _profile(_request("GET", f"{_http_base(server_url)}/agents/{agent_id}"))


def rotate_agent_key(server_url: str, api_key: str | ApiKey) -> RegisteredAgent:
    """Replace the agent's key with a new one; the old key stops working at once."""

    key = api_key if isinstance(api_key, ApiKey) else ApiKey(api_key)
    raw = _request(
        "POST",
        f"{_http_base(server_url)}/agents/{key.agent_id}/rotate-key",
        bearer=key.reveal(),
    )
    return _registered(raw)


def revoke_agent(
    server_url: str,
    *,
    api_key: str | ApiKey | None = None,
    agent_id: str | None = None,
    admin_token: str | None = None,
) -> AgentProfile:
    """Revoke an agent permanently: with its own key, or as the operator.

    Give ``api_key`` (the agent's id is read from it), or ``agent_id`` plus
    ``admin_token``.
    """

    if (api_key is None) == (admin_token is None):
        raise SdkError("Give either api_key or admin_token (with agent_id), not both.")
    if api_key is not None:
        key = api_key if isinstance(api_key, ApiKey) else ApiKey(api_key)
        target, bearer = key.agent_id, key.reveal()
    else:
        if agent_id is None:
            raise SdkError("agent_id is required with admin_token.")
        target, bearer = agent_id, str(admin_token)
    raw = _request(
        "POST", f"{_http_base(server_url)}/agents/{target}/revoke", bearer=bearer
    )
    return _profile(raw)


__all__: Sequence[str] = [
    "AgentProfile",
    "RegisteredAgent",
    "get_agent",
    "register_agent",
    "revoke_agent",
    "rotate_agent_key",
]
