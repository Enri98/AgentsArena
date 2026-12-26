/**
 * Agent identity against a running server; prints a JSON summary. Run by the
 * repository's pytest suite (tests/integration/test_typescript_sdk.py):
 *
 *   node test/live/identity.ts http://127.0.0.1:8080
 */

import {
  ArenaHttpError,
  ConnectionClosedError,
  type JsonObject,
  type ObservationRequest,
  SeatSession,
  createMatch,
  fetchPublicTranscript,
  getAgent,
  playMatch,
  registerAgent,
  revokeAgent,
  rotateAgentKey,
} from "../../src/index.ts";

const [httpBase = "http://127.0.0.1:8080"] = process.argv.slice(2);
const wsBase = httpBase.replace(/^http/, "ws");
const summary: Record<string, unknown> = {};
const secrets: string[] = [];

const firstLegal = (request: ObservationRequest): JsonObject =>
  (request.observation.legal_actions as JsonObject[])[0];

const alice = await registerAgent(httpBase, "alice-ts");
const bob = await registerAgent(httpBase, "bob-ts");
secrets.push(alice.apiKey.reveal(), bob.apiKey.reveal());
summary.profile = (await getAgent(httpBase, alice.profile.agent_id)).display_name;

// 1. Two keyed seats, one reserved, play to the end; identities reach the transcript.
const match = await createMatch(httpBase, "tictactoe", {
  players: [{ agent_id: alice.profile.agent_id }, {}],
});
const [seat0, seat1] = await Promise.all([
  playMatch(match.seat_0_url, 0, firstLegal, { apiKey: alice.apiKey }),
  playMatch(match.seat_1_url, 1, firstLegal, { apiKey: bob.apiKey.reveal() }),
]);
const stored = await fetchPublicTranscript(httpBase, match.match_id);
summary.played = [seat0.transcript.lifecycle, seat1.transcript.lifecycle];
summary.seat_agents = seat0.transcript.players.map((player) => player.agent?.agent_id === alice.profile.agent_id
  ? "alice"
  : player.agent?.agent_id === bob.profile.agent_id
    ? "bob"
    : null);
summary.public_names = stored?.players.map((player) => player.agent?.display_name);

// 2. Refusals carry the protocol's close code.
const describe = (error: unknown): string =>
  error instanceof ConnectionClosedError ? `closed:${error.code}:${error.reason}` : `other:${String(error)}`;
const reserved = await createMatch(httpBase, "tictactoe", { players: [{ agent_id: alice.profile.agent_id }, {}] });
summary.other_agent_on_reserved_seat = await SeatSession.connect(reserved.seat_0_url, 0, { apiKey: bob.apiKey }).then(
  () => "connected",
  describe,
);
const forged = `${alice.apiKey.reveal().slice(0, -1)}${alice.apiKey.reveal().endsWith("A") ? "B" : "A"}`;
secrets.push(forged);
summary.forged_key = await SeatSession.connect(reserved.seat_1_url, 1, { apiKey: forged }).then(
  () => "connected",
  describe,
);

// 3. Rotation and revocation.
const rotated = await rotateAgentKey(httpBase, alice.apiKey);
secrets.push(rotated.apiKey.reveal());
summary.old_key_after_rotation = await rotateAgentKey(httpBase, alice.apiKey).then(
  () => "worked",
  (error) => (error instanceof ArenaHttpError ? `http:${error.status}` : String(error)),
);
summary.revoked = (await revokeAgent(httpBase, { apiKey: rotated.apiKey })).revoked;
summary.revoked_agent_joining = await SeatSession.connect((await createMatch(httpBase, "tictactoe")).seat_0_url, 0, {
  apiKey: rotated.apiKey,
}).then(() => "connected", describe);

// 4. No secret in anything printed or stringified.
const printed = JSON.stringify(summary) + String(alice.apiKey) + JSON.stringify({ a: alice, r: rotated });
summary.secret_in_output = secrets.some((secret) => printed.includes(secret.split(".")[1] ?? secret));

console.log(JSON.stringify(summary));
