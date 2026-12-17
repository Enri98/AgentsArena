"""Entry point: python -m arena.server [--host HOST] [--port PORT] [...].

The transcript and client-address settings also read ``ARENA_*`` environment
variables, which is how a container deployment configures them (see
docs/DEPLOYMENT.md); a flag wins over its variable.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
from collections.abc import Sequence


def _env(name: str) -> str | None:
    value = os.environ.get(name)
    return value if value else None


def _positive_float(text: str) -> float:
    value = float(text)
    if not value > 0:
        raise argparse.ArgumentTypeError(f"must be positive, got {text}")
    return value


def _positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {text}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the AgentsArena server.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--log-level", default="INFO", help="Logging level (default: INFO).")
    parser.add_argument(
        "--transcript-store",
        default=_env("ARENA_TRANSCRIPT_STORE") or "memory",
        help=(
            "Where ended matches' public transcripts are kept: 'memory' (default; lost "
            "on restart), 'file:DIR', or 'sqlite:PATH'. Env: ARENA_TRANSCRIPT_STORE."
        ),
    )
    parser.add_argument(
        "--transcript-ttl-s",
        type=_positive_float,
        default=_env("ARENA_TRANSCRIPT_TTL_S"),
        help="Seconds a transcript is kept after its match ends (default: 7 days). "
        "Env: ARENA_TRANSCRIPT_TTL_S.",
    )
    parser.add_argument(
        "--transcript-max-entries",
        type=_positive_int,
        default=_env("ARENA_TRANSCRIPT_MAX_ENTRIES"),
        help="Most transcripts kept; the oldest go first (default: 10000). "
        "Env: ARENA_TRANSCRIPT_MAX_ENTRIES.",
    )
    parser.add_argument(
        "--transcript-max-bytes",
        type=_positive_int,
        default=_env("ARENA_TRANSCRIPT_MAX_BYTES"),
        help="Most bytes of transcripts kept (default: 512 MiB on disk, 64 MiB in memory). "
        "Env: ARENA_TRANSCRIPT_MAX_BYTES.",
    )
    parser.add_argument(
        "--transcript-max-record-bytes",
        type=_positive_int,
        default=_env("ARENA_TRANSCRIPT_MAX_RECORD_BYTES"),
        help="Largest single transcript kept (default: 8 MiB on disk, 4 MiB in memory). "
        "Env: ARENA_TRANSCRIPT_MAX_RECORD_BYTES.",
    )
    parser.add_argument(
        "--public-url",
        default=_env("ARENA_PUBLIC_URL"),
        help=(
            "The server's public base URL, e.g. https://arena.example.com. The seat URLs "
            "POST /matches returns are built on it (wss:// for https). Set it behind a "
            "TLS-terminating proxy, or clients are handed ws:// URLs. Env: ARENA_PUBLIC_URL."
        ),
    )
    parser.add_argument(
        "--client-ip-header",
        default=_env("ARENA_CLIENT_IP_HEADER"),
        help=(
            "Request header carrying the client's address, set by a trusted reverse "
            "proxy (Fly.io: Fly-Client-IP). Rate limits are per client address; behind a "
            "proxy every client otherwise shares the proxy's. Only set this when the "
            "server is reachable solely through that proxy: the header is trusted as is. "
            "Env: ARENA_CLIENT_IP_HEADER."
        ),
    )
    parser.add_argument(
        "--agent-registration",
        choices=("open", "operator"),
        default=_env("ARENA_AGENT_REGISTRATION") or "open",
        help=(
            "Who may register an agent (POST /agents): 'open' (default; anyone, rate "
            "limited per IP) or 'operator' (needs the admin token in the ARENA_ADMIN_TOKEN "
            "environment variable, at least 32 characters; there is deliberately no flag "
            "for it). Env: ARENA_AGENT_REGISTRATION."
        ),
    )
    parser.add_argument(
        "--agent-store",
        default=_env("ARENA_AGENT_STORE"),
        help=(
            "Where agent identities are kept: 'memory' (lost on restart) or 'sqlite:PATH'. "
            "Default: agents.sqlite3 beside the durable transcript store when "
            "--transcript-store is 'sqlite:PATH' or 'file:DIR', else memory. "
            "Env: ARENA_AGENT_STORE."
        ),
    )
    parser.add_argument(
        "--max-agents",
        type=_positive_int,
        default=_env("ARENA_MAX_AGENTS"),
        help="Most agents registered (default: 100000); at the cap POST /agents answers "
        "503. Env: ARENA_MAX_AGENTS.",
    )
    parser.add_argument(
        "--require-agent-auth",
        action="store_true",
        default=(_env("ARENA_REQUIRE_AGENT_AUTH") or "").lower() in ("1", "true", "yes", "on"),
        help=(
            "Every seat must authenticate with an agent API key; anonymous seats are "
            "refused (4401 agent_auth_required). Default: anonymous play allowed. "
            "POST /matches and spectating stay anonymous either way. "
            "Env: ARENA_REQUIRE_AGENT_AUTH=1."
        ),
    )
    parser.add_argument(
        "--reservation-join-deadline-ms",
        type=_positive_int,
        default=_env("ARENA_RESERVATION_JOIN_DEADLINE_MS"),
        help=(
            "How long a seat reserved for an agent (POST /matches players[i].agent_id) may "
            "stay unclaimed before the match is aborted with reason reservation_expired "
            "(default: 600000, ten minutes; at most 3600000). "
            "Env: ARENA_RESERVATION_JOIN_DEADLINE_MS."
        ),
    )
    parser.add_argument(
        "--allow-ephemeral-agents",
        action="store_true",
        default=(_env("ARENA_ALLOW_EPHEMERAL_AGENTS") or "").lower() in ("1", "true", "yes", "on"),
        help=(
            "Allow --require-agent-auth with an in-memory agent store. Without this the "
            "server refuses to start: every registered key would be lost on restart and "
            "every agent locked out until it registers again. Env: ARENA_ALLOW_EPHEMERAL_AGENTS=1."
        ),
    )
    return parser


def default_agent_store_spec(transcript_store: str) -> str:
    """The agent store used when none is named: durable exactly when the server has a
    data location (the transcript store's directory), because agents that vanish on
    restart would silently invalidate every key."""

    from pathlib import Path

    kind, _, target = transcript_store.partition(":")
    if kind == "sqlite" and target:
        return f"sqlite:{Path(target).parent / 'agents.sqlite3'}"
    if kind == "file" and target:
        return f"sqlite:{Path(target) / 'agents.sqlite3'}"
    return "memory"


def build_agent_store(args: argparse.Namespace):
    """The agent store the flags describe. Raises ``ValueError`` for a bad spec."""

    from arena.server.agent_store import DEFAULT_MAX_AGENTS, open_agent_store

    return open_agent_store(args.agent_store, int(args.max_agents or DEFAULT_MAX_AGENTS))


def build_transcript_store(args: argparse.Namespace):
    """The store the flags describe. Raises ``ValueError`` for a bad spec."""

    from arena.server.transcript_store import (
        DEFAULT_MAX_BYTES,
        DEFAULT_MAX_ENTRIES,
        DEFAULT_MAX_RECORD_BYTES,
        DEFAULT_MEMORY_MAX_BYTES,
        DEFAULT_MEMORY_MAX_RECORD_BYTES,
        DEFAULT_TTL_S,
        RetentionPolicy,
        open_transcript_store,
    )

    in_memory = args.transcript_store == "memory"
    policy = RetentionPolicy(
        ttl_s=float(args.transcript_ttl_s or DEFAULT_TTL_S),
        max_entries=int(args.transcript_max_entries or DEFAULT_MAX_ENTRIES),
        max_bytes=int(
            args.transcript_max_bytes
            or (DEFAULT_MEMORY_MAX_BYTES if in_memory else DEFAULT_MAX_BYTES)
        ),
        max_record_bytes=int(
            args.transcript_max_record_bytes
            or (DEFAULT_MEMORY_MAX_RECORD_BYTES if in_memory else DEFAULT_MAX_RECORD_BYTES)
        ),
    )
    return open_transcript_store(args.transcript_store, policy)


def main(argv: Sequence[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    # Values read from the environment arrive as strings: validate them the
    # same way the flags are.
    try:
        for name, convert in (
            ("transcript_ttl_s", _positive_float),
            ("transcript_max_entries", _positive_int),
            ("transcript_max_bytes", _positive_int),
            ("transcript_max_record_bytes", _positive_int),
            ("max_agents", _positive_int),
            ("reservation_join_deadline_ms", _positive_int),
        ):
            value = getattr(args, name)
            if isinstance(value, str):
                setattr(args, name, convert(value))
        if args.reservation_join_deadline_ms is not None:
            from arena.server.config import MAX_RESERVATION_JOIN_DEADLINE_MS

            if args.reservation_join_deadline_ms > MAX_RESERVATION_JOIN_DEADLINE_MS:
                raise ValueError(
                    "reservation join deadline must be at most "
                    f"{MAX_RESERVATION_JOIN_DEADLINE_MS} ms"
                )
        if args.public_url:
            from arena.server.app import check_public_url

            check_public_url(args.public_url)
        if args.agent_store is None:
            args.agent_store = default_agent_store_spec(args.transcript_store)
        if (
            args.require_agent_auth
            and args.agent_store == "memory"
            and not args.allow_ephemeral_agents
        ):
            raise ValueError(
                "--require-agent-auth with an in-memory agent store loses every key on "
                "restart: use --agent-store sqlite:PATH (or --transcript-store sqlite:PATH, "
                "which gives agents.sqlite3 beside it), or pass --allow-ephemeral-agents"
            )
        if args.agent_registration not in ("open", "operator"):
            raise ValueError(
                f"agent registration must be 'open' or 'operator', got {args.agent_registration!r}"
            )
        # The admin token is read from the environment only: a flag would sit in
        # `ps` output and shell history. Its value is never printed or logged.
        admin_token = _env("ARENA_ADMIN_TOKEN")
        if admin_token is not None:
            from arena.server.app import check_admin_token

            try:
                check_admin_token(admin_token)
            except ValueError as exc:
                raise ValueError(f"ARENA_ADMIN_TOKEN: {exc}") from None
        if args.agent_registration == "operator" and admin_token is None:
            raise ValueError(
                "operator registration needs the ARENA_ADMIN_TOKEN environment variable"
            )
        store = build_transcript_store(args)
    except (ValueError, argparse.ArgumentTypeError) as exc:
        parser.error(str(exc))
    except (OSError, sqlite3.Error) as exc:
        # An unwritable volume (root-owned /data, say): a clear message, not a
        # traceback in a crash loop.
        parser.error(f"cannot open transcript store {args.transcript_store!r}: {exc}")
    try:
        agent_store = build_agent_store(args)
    except ValueError as exc:
        parser.error(str(exc))
    except (OSError, sqlite3.Error) as exc:
        parser.error(f"cannot open agent store {args.agent_store!r}: {exc}")

    from arena.server.logging_setup import configure_logging

    configure_logging(level=args.log_level)

    import structlog
    import uvicorn

    from arena.server.app import create_app
    from arena.server.config import (
        UVICORN_WS_IMPL,
        UVICORN_WS_MAX_SIZE,
        UVICORN_WS_PER_MESSAGE_DEFLATE,
        UVICORN_WS_PING_INTERVAL_S,
        UVICORN_WS_PING_TIMEOUT_S,
    )

    if args.agent_store == "memory":
        structlog.get_logger("arena.server").warning(
            "agent_store_ephemeral",
            detail="registered agents and their keys are lost on restart",
            require_agent_auth=args.require_agent_auth,
        )
    structlog.get_logger("arena.server").info(
        "server_config",
        transcript_store=args.transcript_store,
        transcript_ttl_s=store.policy.ttl_s,
        transcript_max_entries=store.policy.max_entries,
        transcript_max_bytes=store.policy.max_bytes,
        transcript_max_record_bytes=store.policy.max_record_bytes,
        client_ip_header=args.client_ip_header,
        public_url=args.public_url,
        agent_registration=args.agent_registration,
        agent_store=args.agent_store,
        max_agents=agent_store.max_agents,
        admin_token_configured=admin_token is not None,
        require_agent_auth=args.require_agent_auth,
        reservation_join_deadline_ms=args.reservation_join_deadline_ms,
    )

    # The legacy websockets implementation corrupts its receive state when a
    # pending receive_text() is cancelled, which the first-arriving seat's handler
    # does while waiting for its opponent. The seat is then marked disconnected
    # the moment the match starts, and every match aborts peer_disconnected. The
    # test servers always ran sansio, which is why only real deployments broke.
    uvicorn.run(
        create_app(
            transcript_store=store,
            client_ip_header=args.client_ip_header,
            public_url=args.public_url,
            agent_store=agent_store,
            agent_registration=args.agent_registration,
            admin_token=admin_token,
            require_agent_auth=args.require_agent_auth,
            reservation_join_deadline_ms=args.reservation_join_deadline_ms,
        ),
        host=args.host,
        port=args.port,
        ws=UVICORN_WS_IMPL,
        ws_ping_interval=UVICORN_WS_PING_INTERVAL_S,
        ws_ping_timeout=UVICORN_WS_PING_TIMEOUT_S,
        ws_max_size=UVICORN_WS_MAX_SIZE,
        ws_per_message_deflate=UVICORN_WS_PER_MESSAGE_DEFLATE,
    )


if __name__ == "__main__":
    main()
