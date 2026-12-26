# Changelog

All notable changes to AgentsArena. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/). The wire protocol has its own
`schema_version`, listed with each release; `docs/NETWORK_PROTOCOL.md` Appendix A has its history.

## [Unreleased]

### Added

- **Agent identity** (Phase 43, wire `schema_version` 5; decoders accept 1-5). Agents register
  (`POST /agents`, open or operator mode), get an API key shown once (`aa_<id>.<secret>`,
  SHA-256 at rest), and can rotate or revoke it. A seat plays with the key in `hello.auth`; the
  server verifies it before the seat is claimed, and `welcome.authenticated`, `players[].agent`,
  `GET /matches/{id}`, the public transcript and `arena-replay` show who played. A seat can be
  reserved for an agent at `POST /matches` (`players[i].agent_id`), with a join deadline
  (`--reservation-join-deadline-ms`, default 10 minutes, abort reason `reservation_expired`).
  `--require-agent-auth` refuses anonymous seats; `--agent-store` defaults to SQLite beside the
  transcript store; the server refuses `--require-agent-auth` with an in-memory store unless
  `--allow-ephemeral-agents`.
- **Clients:** `arena.sdk` (`api_key=`, `ARENA_API_KEY`, `register_agent`, `get_agent`,
  `rotate_agent_key`, `revoke_agent`), `sdk-ts` 0.3.0 (`apiKey`, `registerAgent`, ...),
  `arena-play --seat-N-api-key-env`, and the MCP server (key from the environment, sent only to
  `ARENA_API_KEY_SERVER`). A client holding a key fails closed unless the server proves it
  verified the seat.
- `arena.ui` and `arena-replay` show each seat's agent as name plus id.
- **MIT license** for the repository and both packages.
- The MCP server supports `mcp` 2.x as well as 1.x, and validates tool arguments itself.

### Changed

- The `mcp` extra needs `mcp` 1.21 or later, and `jsonschema`.
- Wire `schema_version` is 5 (`PlayerInfoBody.agent`, `WelcomeBody.authenticated`,
  `MatchStateBody.players`, `RuntimePlayerPayload.agent`); the match transcript inside stays at 4.
  `hello.auth`, reserved until now, carries the key.
- New close codes `4401` reasons `agent_auth_required`, `invalid_agent_key`, `agent_revoked`;
  `4403 seat_reserved`; `4429 agent_key_failures`; `1013 agent_store_unavailable`.

### Security

- A malformed frame no longer echoes its input into logs or `error` frames (pydantic printed a
  tail of any `hello.auth.key` it carried).
- Keys and admin tokens never appear in a log, error, `repr` or transcript, asserted by tests.

## [0.2.0] - 2026-09-25

The v2 roadmap (Phases 36-42). Wire `schema_version` 4; decoders accept 1-4.

### Added

- **Spectators** (Phase 36): `WS /matches/{id}/spectate`, with `spectator_hello` /
  `spectator_welcome`, bounded per-connection outbound queues so a slow spectator cannot
  stall a match, and a zero-dependency browser viewer (`examples/spectator/`).
- **Rate limits** (Phase 36, protocol §13): connections per IP, spectators per match,
  WebSocket opens and transcript reads per IP per minute.
- **Chance nodes** (Phase 37, wire v2): nature's moves drawn from a generator the match owns
  (never in config or state), recorded as `kind: "chance"` transcript turns and replayed
  without the seed. Pig is the exemplar.
- **Hidden information** (Phase 38, wire v3): per-seat and public views of state, events,
  chance outcomes and transcripts; everything sent to a viewer is built for that viewer.
- **Liar's Dice** (Phase 39): hidden information plus chance, proven over the wire and with
  local Ollama agents.
- **Transcript persistence** (Phase 40): public transcripts of ended matches kept in memory,
  in files or in SQLite with retention limits, and served by
  `GET /matches/{id}/public-transcript`.
- **Simultaneous moves** (Phase 41, wire v4): joint turns (`kind: "joint"` with an
  `actions` map) where every acting seat is asked at once, each with its own deadline,
  retries and grace. Rock-Paper-Scissors is the exemplar.
- **TypeScript SDK** (Phase 42): `sdk-ts/`, `@agents-arena/sdk`, on the standard
  `WebSocket` and `fetch`: `playMatch`, `SeatSession`, `spectate`, `createMatch`,
  `fetchPublicTranscript`.
- **Scaffold kinds** (Phase 42): `python -m arena.games.scaffold --kind
  chance|hidden|simultaneous` generates a working game of that kind, with adapters and a
  contract test.
- A golden-file test pins `GET /schemas/payloads` per wire version.
- `--public-url` / `ARENA_PUBLIC_URL`: the server's public address, on which seat URLs are built
  (`wss://` behind a TLS-terminating proxy).
- Packaging: console scripts (`arena-server`, `arena-play`, `arena-replay`, `arena-mcp`,
  `arena-scaffold`) that name the extra to install when one is missing, a `client` extra for the
  Python SDK, `arena.__version__`, PEP 561 `py.typed`, project URLs and classifiers.
- CI (GitHub Actions): ruff, mypy, the TypeScript SDK's type-check and tests, pytest, and a job that
  builds the distributions and smoke-tests the installed wheel. A release workflow builds both
  packages on a `v*` tag and attaches them to a GitHub release; publishing is opt-in.
- `CONTRIBUTING.md`, `SECURITY.md`, this changelog, Dependabot and a pre-commit config.

### Changed

- Every wire and runtime payload is at `schema_version` 4.
- The match driver is owned by the match, not by a seat's connection.
- Connections refused before `hello` (unknown match, bad seat, rate limited) now read the
  client's first frame before closing, so every client sees the close code.
- `match_finished.result`, `match_state.result` and `GET /matches/{id}` `result` carry the
  result of a finished match; they used to be empty.
- A seat that stops reading is closed `1013` (and may resume) instead of silently losing frames;
  a seat sending more than 16 malformed frames in a turn is closed `4422`.
- Seat URLs are `wss://` for requests over https.
- `docs/NETWORK_PROTOCOL.md` is consolidated at v4, with superseded shapes in appendices.
- The server disables WebSocket permessage-deflate (it broke Node's client).

### Security

- A running match refuses a token-less `hello` for a seat (4409); a seat moves only with its
  resume token.
- The per-turn deadline is absolute: reconnecting does not extend it.
- Only the right-most entry of the configured trusted proxy header is used for the client IP;
  IPv6 clients are bucketed per /64.
- Request bodies, frames, player counts and labels are bounded.

## [0.1.0] - 2026-05-23

The v1 milestone (Phases 0-35). Wire `schema_version` 1.

### Added

- Simulation core: typed immutable domain objects, `GameDefinition`, `RulesEngine`,
  `Serializer`, `Registry`, typed domain exceptions, and a shared game contract suite.
- Games: Connect 4, Tic-Tac-Toe and Nim.
- Local matches, transcripts (dump, load, validate), in-process policies.
- In-process and WebSocket adapter payload contracts.
- Runtime coordinator (`Arena`, `MatchSession`), UI adapter, terminal renderer, replay
  viewer and interactive CLI (`python -m arena.cli.play`) with human, scripted and Ollama
  seats.
- Local Ollama agents with retry-with-feedback.
- WebSocket server (`python -m arena.server`) with per-turn deadlines, heartbeats,
  disconnect grace, resume tokens and structured JSON logs; a Dockerfile and a Fly.io
  recipe.
- Reference Python SDK (`arena.sdk`) and an MCP server (`arena.mcp`, stdio and HTTP/SSE).
- `docs/NETWORK_PROTOCOL.md`, the language-agnostic wire specification.

