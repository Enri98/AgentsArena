/** The HTTP side of the protocol (section 4): creating matches, fetching transcripts. */

import { ApiKey, toApiKey } from "./identity.ts";
import { type JsonObject, type RuntimeTranscript, WIRE_SCHEMA_VERSION } from "./protocol.ts";

/** A non-success HTTP answer: the status, and the server's error code when it sent one. */
export class ArenaHttpError extends Error {
  readonly status: number;
  readonly code: string | null;

  constructor(what: string, status: number, code: string | null, message: string | null) {
    super(`${what}: HTTP ${status}${code ? ` ${code}` : ""}${message ? `: ${message}` : ""}`);
    this.name = "ArenaHttpError";
    this.status = status;
    this.code = code;
  }
}

/** The body as JSON, or `null` when it is not JSON (a proxy's HTML error page). */
async function jsonBody(response: Response): Promise<JsonObject | null> {
  try {
    const value: unknown = await response.json();
    return typeof value === "object" && value !== null && !Array.isArray(value)
      ? (value as JsonObject)
      : null;
  } catch {
    return null;
  }
}

async function httpError(what: string, response: Response): Promise<ArenaHttpError> {
  const error = (await jsonBody(response))?.error as { code?: unknown; message?: unknown } | undefined;
  return new ArenaHttpError(
    what,
    response.status,
    typeof error?.code === "string" ? error.code : null,
    typeof error?.message === "string" ? error.message : null,
  );
}

export interface CreateMatchOptions {
  gameConfig?: JsonObject;
  /** Entry `i` labels seat `i`; `agent_id` reserves it for that agent (only its key may take it). */
  players?: { label?: string; agent_id?: string }[];
  perTurnDeadlineMs?: number;
  perActionRetryBudget?: number;
  disconnectGraceMs?: number;
}

export interface CreatedMatch {
  match_id: string;
  game_id: string;
  schema_version: number;
  lifecycle: string;
  seat_0_url: string;
  seat_1_url: string;
  per_turn_deadline_ms: number;
  per_action_retry_budget: number;
  disconnect_grace_ms: number;
}

/** `POST /matches`. Throws `ArenaHttpError` (with the server's error code) on a non-201 answer. */
export async function createMatch(
  httpBase: string,
  gameId: string,
  options: CreateMatchOptions = {},
): Promise<CreatedMatch> {
  const body: JsonObject = {
    game_id: gameId,
    supported_schema_versions: [WIRE_SCHEMA_VERSION],
  };
  if (options.gameConfig) body.game_config = options.gameConfig;
  if (options.players) body.players = options.players as JsonObject[];
  if (options.perTurnDeadlineMs !== undefined) body.per_turn_deadline_ms = options.perTurnDeadlineMs;
  if (options.perActionRetryBudget !== undefined) {
    body.per_action_retry_budget = options.perActionRetryBudget;
  }
  if (options.disconnectGraceMs !== undefined) body.disconnect_grace_ms = options.disconnectGraceMs;
  const response = await fetch(`${httpBase.replace(/\/+$/, "")}/matches`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  if (response.status !== 201) throw await httpError("create match", response);
  const payload = await jsonBody(response);
  if (payload === null) throw new ArenaHttpError("create match: not JSON", response.status, null, null);
  return payload as unknown as CreatedMatch;
}

/**
 * `GET /matches/{id}/public-transcript` (Phase 40). Resolves `null` for 404
 * (unknown or expired) and 409 (not ended yet).
 */
export async function fetchPublicTranscript(
  httpBase: string,
  matchId: string,
): Promise<RuntimeTranscript | null> {
  const response = await fetch(
    `${httpBase.replace(/\/+$/, "")}/matches/${encodeURIComponent(matchId)}/public-transcript`,
  );
  if (response.status === 404 || response.status === 409) return null;
  if (!response.ok) throw await httpError("public transcript", response);
  return (await response.json()) as RuntimeTranscript;
}

// ---------------------------------------------------------------------------
// Agent identity (section 4.2)
// ---------------------------------------------------------------------------

/** The public profile of an agent. */
export interface AgentProfile {
  agent_id: string;
  display_name: string;
  created_at: string;
  revoked: boolean;
}

/** A profile together with the key the server just issued (shown once; keep it). */
export interface RegisteredAgent {
  profile: AgentProfile;
  apiKey: ApiKey;
}

function base(httpBase: string): string {
  return httpBase.replace(/\/+$/, "").replace(/^ws/, "http");
}

async function agentRequest(
  what: string,
  method: "GET" | "POST",
  url: string,
  options: { bearer?: string; body?: JsonObject; success: number },
): Promise<JsonObject> {
  const headers: Record<string, string> = { accept: "application/json" };
  if (options.body) headers["content-type"] = "application/json";
  if (options.bearer) headers.authorization = `Bearer ${options.bearer}`;
  const response = await fetch(url, {
    method,
    headers,
    body: options.body ? JSON.stringify(options.body) : undefined,
  });
  if (response.status !== options.success) throw await httpError(what, response);
  const payload = await jsonBody(response);
  if (payload === null) throw new ArenaHttpError(`${what}: not JSON`, response.status, null, null);
  return payload;
}

function profileOf(raw: JsonObject): AgentProfile {
  return {
    agent_id: String(raw.agent_id),
    display_name: String(raw.display_name),
    created_at: String(raw.created_at),
    revoked: raw.revoked === true,
  };
}

function registered(raw: JsonObject): RegisteredAgent {
  return { profile: profileOf(raw), apiKey: new ApiKey(String(raw.api_key)) };
}

/**
 * `POST /agents`. `adminToken` is needed only when the server runs in operator
 * registration mode. The key comes back once: keep it where only the agent can
 * read it. A lost key cannot be recovered; register again.
 */
export async function registerAgent(
  httpBase: string,
  displayName: string,
  options: { adminToken?: string } = {},
): Promise<RegisteredAgent> {
  return registered(
    await agentRequest("register agent", "POST", `${base(httpBase)}/agents`, {
      bearer: options.adminToken,
      body: { display_name: displayName },
      success: 201,
    }),
  );
}

/** `GET /agents/{agent_id}`: the public profile (a revoked agent is still served). */
export async function getAgent(httpBase: string, agentId: string): Promise<AgentProfile> {
  return profileOf(
    await agentRequest("agent profile", "GET", `${base(httpBase)}/agents/${encodeURIComponent(agentId)}`, {
      success: 200,
    }),
  );
}

/** `POST /agents/{id}/rotate-key`: a new key; the old one stops working at once. */
export async function rotateAgentKey(httpBase: string, apiKey: string | ApiKey): Promise<RegisteredAgent> {
  const key = toApiKey(apiKey);
  return registered(
    await agentRequest("rotate key", "POST", `${base(httpBase)}/agents/${key.agentId}/rotate-key`, {
      bearer: key.reveal(),
      success: 200,
    }),
  );
}

/** `POST /agents/{id}/revoke`, with the agent's own key or, as the operator, an admin token. Permanent. */
export async function revokeAgent(
  httpBase: string,
  who: { apiKey: string | ApiKey } | { agentId: string; adminToken: string },
): Promise<AgentProfile> {
  const [agentId, bearer] =
    "apiKey" in who
      ? ((key) => [key.agentId, key.reveal()] as const)(toApiKey(who.apiKey))
      : ([who.agentId, who.adminToken] as const);
  return profileOf(
    await agentRequest("revoke agent", "POST", `${base(httpBase)}/agents/${encodeURIComponent(agentId)}/revoke`, {
      bearer,
      success: 200,
    }),
  );
}
