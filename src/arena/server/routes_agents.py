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

import json
import time
from datetime import UTC, datetime
from typing import Any

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from arena.server.agent_access import AgentStoreUnavailable, store_call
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


def _unauthorized(route: str, agent_id: str | None = None) -> JSONResponse:
    """The one response to every authentication failure.

    The attempt was already counted when it was reserved (see the rate limiter),
    so this only logs and answers.
    """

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


def _is_admin(request: Request, token: str | None) -> bool:
    digest: bytes | None = getattr(request.app.state, "admin_token_digest", None)
    return token is not None and digest is not None and token_matches(token, digest)


def _require_admin(request: Request, route: str) -> JSONResponse | None:
    """``None`` when the request carries the admin token, else the refusal.

    The token is compared first, with no failure cap in front of it: a valid
    token always works, so junk sent from a shared address cannot lock the
    operator out of an emergency revoke. A wrong one is counted against the
    address's own admin-failure cap.
    """

    if _is_admin(request, _bearer(request)):
        return None
    limiter = _limiter(request)
    if limiter is not None:
        try:
            limiter.reserve_agent_admin_failure(ip=_client_ip(request))
        except RateLimitExceeded as exc:
            return _rate_limited(exc)
    return _unauthorized(route)


async def agent_store_unavailable(_request: Request, _exc: Exception) -> JSONResponse:
    return _no_store(
        _error_response(503, "server_busy", "Agent storage is unavailable; retry later.")
    )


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
        refused = _require_admin(request, "register")
        if refused is not None:
            return refused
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
            await store_call(store.add, record)
        except AgentStoreFull:
            return _no_store(
                _error_response(
                    503,
                    "server_busy",
                    "The agent registry is full (revoked agents count until the operator "
                    "purges them).",
                )
            )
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
    record = await store_call(_store(request).get, agent_id)
    if record is None:
        return _agent_not_found()
    return JSONResponse(status_code=200, content=profile(record))


# ---------------------------------------------------------------------------
# Key-authenticated endpoints
# ---------------------------------------------------------------------------


async def _authenticate_key(
    request: Request, agent_id: str, route: str
) -> AgentRecord | JSONResponse:
    """The agent whose current key the request presents, or a ``429`` / ``401``.

    The attempt is reserved against the (IP, agent) and per-IP caps before the
    key is compared and refunded when it verifies, so the caps hold under
    concurrency. The key names its agent; it must be the one in the path. An
    unknown agent is compared against a dummy hash, so the failure looks the
    same either way.
    """

    limiter = _limiter(request)
    ticket = None
    if limiter is not None:
        try:
            ticket = limiter.reserve_agent_key_attempt(
                ip=_client_ip(request),
                agent_id=agent_id if is_valid_agent_id(agent_id) else "-",
            )
        except RateLimitExceeded as exc:
            return _rate_limited(exc)
    token = _bearer(request)
    parsed = parse_api_key(token) if token is not None else None
    if parsed is None or parsed.agent_id != agent_id:
        return _unauthorized(route, agent_id)
    try:
        record = await store_call(_store(request).get, agent_id)
    except AgentStoreUnavailable:
        # Our outage is not the caller's failed credential.
        if limiter is not None and ticket is not None:
            limiter.refund(ticket)
        raise
    if not verify_secret(parsed.secret, record.key_hash if record is not None else None):
        return _unauthorized(route, agent_id)
    assert record is not None  # verify_secret fails for None
    if limiter is not None and ticket is not None:
        limiter.refund(ticket)
    return record


@router.post("/agents/{agent_id}/rotate-key")
async def rotate_agent_key(agent_id: str, request: Request) -> JSONResponse:
    authenticated = await _authenticate_key(request, agent_id, "rotate_key")
    if isinstance(authenticated, JSONResponse):
        return authenticated
    record = authenticated
    if record.revoked:
        return _no_store(_error_response(403, "agent_revoked", "This agent has been revoked."))

    new_key, new_hash = new_key_for(record.agent_id)
    store = _store(request)
    swapped = await store_call(store.replace_key, record.agent_id, record.key_hash, new_hash)
    if not swapped:
        # Another rotation or a revocation got there first. The caller's key was
        # valid when checked, so this is a conflict, not a failed credential.
        current = await store_call(store.get, record.agent_id)
        if current is not None and current.revoked:
            return _no_store(
                _error_response(403, "agent_revoked", "This agent has been revoked.")
            )
        return _no_store(
            _error_response(
                409, "conflict", "The key changed while this request ran; retry with the new key."
            )
        )

    logger.info("agent_key_rotated", schema_version=1, agent_id=record.agent_id)
    return _no_store(
        JSONResponse(status_code=200, content={**profile(record), "api_key": new_key})
    )


@router.post("/agents/{agent_id}/revoke")
async def revoke_agent(agent_id: str, request: Request) -> JSONResponse:
    token = _bearer(request)
    by = "self"
    if _is_admin(request, token):
        by = "operator"
        if not is_valid_agent_id(agent_id):
            return _agent_not_found()
    elif token is not None and parse_api_key(token) is not None:
        authenticated = await _authenticate_key(request, agent_id, "revoke")
        if isinstance(authenticated, JSONResponse):
            return authenticated
    else:
        # Not an admin token and not shaped like a key: a bad admin attempt.
        refused = _require_admin(request, "revoke")
        assert refused is not None
        return refused

    revoked = await store_call(_store(request).revoke, agent_id, time.time())
    if revoked is None:
        return _agent_not_found()  # reachable only by the operator

    logger.info("agent_revoked", schema_version=1, agent_id=agent_id, by=by)
    return _no_store(JSONResponse(status_code=200, content=profile(revoked)))


@router.post("/agents/purge-revoked")
async def purge_revoked_agents(request: Request) -> JSONResponse:
    """Operator only: delete every revoked agent, freeing its place under the cap.

    Revoked agents count toward ``max_agents`` until purged, so open registration
    plus revocation could otherwise fill the registry for good. A purged agent's
    id is then unknown (``404``).
    """

    refused = _require_admin(request, "purge_revoked")
    if refused is not None:
        return refused
    purged = await store_call(_store(request).purge_revoked)
    logger.info("agents_purged", schema_version=1, purged=purged)
    return _no_store(JSONResponse(status_code=200, content={"purged": purged}))
