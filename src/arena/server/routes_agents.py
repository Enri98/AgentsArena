"""Agent identity endpoints (Phase 43): register, profile, rotate a key, revoke.

``POST /agents``                      register (open, or operator-only)
``GET /agents/{agent_id}``            public profile
``POST /agents/{agent_id}/rotate-key``  new key, authenticated by the current one
``POST /agents/{agent_id}/revoke``      by the agent's own key, or the operator's token

A key travels only in an ``Authorization: Bearer`` header, and appears in exactly
two responses: the registration and the rotation. It is never logged, echoed in an
error, or put in a URL. Every authentication failure is the same ``401``.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from typing import Any

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from arena.server.agent_keys import (
    is_valid_agent_id,
    new_credentials,
    new_key_for,
    parse_api_key,
    token_matches,
    validate_display_name,
    verify_secret,
)
from arena.server.agent_store import (
    AgentExists,
    AgentRecord,
    AgentStore,
    AgentStoreFull,
)
from arena.server.rate_limits import RateLimiter, RateLimitExceeded
from arena.server.routes_http import (
    _client_ip,
    _error_response,
    _no_store,
    _read_capped_body,
)

router = APIRouter()
logger = structlog.get_logger(__name__)

#: Largest POST /agents body: a display name is at most 64 characters.
MAX_AGENT_BODY_BYTES: int = 4 * 1024
#: Longest Authorization token looked at; a real key is 69 characters.
_MAX_TOKEN_CHARS = 512


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def profile(record: AgentRecord) -> dict[str, Any]:
    """The public view of an agent: no key, no key hash."""

    return {
        "agent_id": record.agent_id,
        "display_name": record.display_name,
        "created_at": _iso(record.created_at),
        "revoked": record.revoked,
    }


def _bearer(request: Request) -> str | None:
    header = request.headers.get("authorization")
    if header is None:
        return None
    scheme, _, token = header.partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token or len(token) > _MAX_TOKEN_CHARS:
        return None
    return token


def _limiter(request: Request) -> RateLimiter | None:
    return getattr(request.app.state, "rate_limiter", None)


def _rate_limited(exc: RateLimitExceeded) -> JSONResponse:
    logger.warning("rate_limited", schema_version=1, scope=exc.scope, detail=exc.message)
    return _no_store(_error_response(429, "rate_limited", exc.message))


def _check_auth_allowed(request: Request) -> JSONResponse | None:
    limiter = _limiter(request)
    if limiter is None:
        return None
    try:
        limiter.check_agent_auth_allowed(ip=_client_ip(request))
    except RateLimitExceeded as exc:
        return _rate_limited(exc)
    return None


def _unauthorized(request: Request, route: str, agent_id: str | None = None) -> JSONResponse:
    """The one response to every authentication failure; counts against the caller's IP."""

    limiter = _limiter(request)
    if limiter is not None:
        limiter.record_agent_auth_failure(ip=_client_ip(request))
    logger.warning(
        "agent_auth_failed",
        schema_version=1,
        route=route,
        agent_id=agent_id if is_valid_agent_id(agent_id) else None,
    )
    response = _no_store(
        _error_response(401, "unauthorized", "Missing or invalid credentials.")
    )
    response.headers["WWW-Authenticate"] = "Bearer"
    return response


def _is_admin(request: Request, token: str) -> bool:
    digest: bytes | None = getattr(request.app.state, "admin_token_digest", None)
    return digest is not None and token_matches(token, digest)


def _store(request: Request) -> AgentStore:
    store: AgentStore = request.app.state.agent_store
    return store


def _agent_not_found() -> JSONResponse:
    return _no_store(_error_response(404, "agent_not_found", "No such agent."))


# ---------------------------------------------------------------------------
# POST /agents
# ---------------------------------------------------------------------------


@router.post("/agents", status_code=201)
async def register_agent(request: Request) -> JSONResponse:
    limiter = _limiter(request)
    mode: str = getattr(request.app.state, "agent_registration", "open")

    # Both checks run before the body is read.
    if mode == "operator":
        refused = _check_auth_allowed(request)
        if refused is not None:
            return refused
        token = _bearer(request)
        if token is None or not _is_admin(request, token):
            return _unauthorized(request, "register")
    elif limiter is not None:
        try:
            limiter.check_agent_registration(ip=_client_ip(request))
        except RateLimitExceeded as exc:
            return _rate_limited(exc)

    body_bytes = await _read_capped_body(request, MAX_AGENT_BODY_BYTES)
    if body_bytes is None:
        return _no_store(
            _error_response(
                413,
                "request_too_large",
                f"A registration request is at most {MAX_AGENT_BODY_BYTES} bytes.",
            )
        )
    try:
        raw = json.loads(body_bytes)
    except (ValueError, RecursionError):
        return _no_store(_error_response(400, "invalid_request", "Request body is not valid JSON."))
    if not isinstance(raw, dict) or "display_name" not in raw:
        return _no_store(
            _error_response(400, "invalid_request", "Missing required field 'display_name'.")
        )
    try:
        display_name = validate_display_name(raw["display_name"])
    except ValueError as exc:
        return _no_store(_error_response(400, "invalid_request", str(exc)))

    store = _store(request)
    created_at = time.time()
    for _ in range(3):  # an id collision is astronomically unlikely; never loop forever
        credentials = new_credentials()
        record = AgentRecord(
            credentials.agent_id, display_name, created_at, credentials.key_hash
        )
        try:
            await asyncio.to_thread(store.add, record)
        except AgentStoreFull as exc:
            return _no_store(_error_response(503, "server_busy", str(exc)))
        except AgentExists:
            continue
        break
    else:
        return _no_store(_error_response(500, "server_error", "Could not allocate an agent id."))

    logger.info("agent_registered", schema_version=1, agent_id=record.agent_id)
    return _no_store(
        JSONResponse(
            status_code=201,
            content={**profile(record), "api_key": credentials.api_key},
        )
    )


# ---------------------------------------------------------------------------
# GET /agents/{agent_id}
# ---------------------------------------------------------------------------


@router.get("/agents/{agent_id}")
async def get_agent(agent_id: str, request: Request) -> JSONResponse:
    limiter = _limiter(request)
    if limiter is not None:
        try:
            limiter.check_agent_read(ip=_client_ip(request))
        except RateLimitExceeded as exc:
            return _rate_limited(exc)
    if not is_valid_agent_id(agent_id):
        return _agent_not_found()
    record = await asyncio.to_thread(_store(request).get, agent_id)
    if record is None:
        return _agent_not_found()
    return JSONResponse(status_code=200, content=profile(record))


# ---------------------------------------------------------------------------
# Key-authenticated endpoints
# ---------------------------------------------------------------------------


async def _authenticate_key(
    request: Request, agent_id: str, route: str
) -> AgentRecord | JSONResponse:
    """The agent whose current key the request presents, or a ``401``.

    The key names its agent; it must be the one in the path. An unknown agent is
    compared against a dummy hash, so the failure looks the same either way.
    """

    token = _bearer(request)
    parsed = parse_api_key(token) if token is not None else None
    if parsed is None or parsed.agent_id != agent_id:
        return _unauthorized(request, route, agent_id)
    record = await asyncio.to_thread(_store(request).get, agent_id)
    if not verify_secret(parsed.secret, record.key_hash if record is not None else None):
        return _unauthorized(request, route, agent_id)
    assert record is not None  # verify_secret fails for None
    return record


@router.post("/agents/{agent_id}/rotate-key")
async def rotate_agent_key(agent_id: str, request: Request) -> JSONResponse:
    refused = _check_auth_allowed(request)
    if refused is not None:
        return refused
    authenticated = await _authenticate_key(request, agent_id, "rotate_key")
    if isinstance(authenticated, JSONResponse):
        return authenticated
    record = authenticated
    if record.revoked:
        return _no_store(_error_response(403, "agent_revoked", "This agent has been revoked."))

    new_key, new_hash = new_key_for(record.agent_id)
    swapped = await asyncio.to_thread(
        _store(request).replace_key, record.agent_id, record.key_hash, new_hash
    )
    if not swapped:
        # Another rotation or a revocation got there first: the key presented
        # is no longer the current one.
        return _unauthorized(request, "rotate_key", agent_id)

    logger.info("agent_key_rotated", schema_version=1, agent_id=record.agent_id)
    return _no_store(
        JSONResponse(status_code=200, content={**profile(record), "api_key": new_key})
    )


@router.post("/agents/{agent_id}/revoke")
async def revoke_agent(agent_id: str, request: Request) -> JSONResponse:
    refused = _check_auth_allowed(request)
    if refused is not None:
        return refused

    token = _bearer(request)
    by = "self"
    if token is not None and _is_admin(request, token):
        by = "operator"
        if not is_valid_agent_id(agent_id):
            return _agent_not_found()
    else:
        authenticated = await _authenticate_key(request, agent_id, "revoke")
        if isinstance(authenticated, JSONResponse):
            return authenticated

    revoked = await asyncio.to_thread(_store(request).revoke, agent_id, time.time())
    if revoked is None:
        return _agent_not_found()  # reachable only by the operator

    logger.info("agent_revoked", schema_version=1, agent_id=agent_id, by=by)
    return _no_store(JSONResponse(status_code=200, content=profile(revoked)))
