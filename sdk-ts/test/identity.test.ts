import assert from "node:assert/strict";
import { inspect } from "node:util";
import { test } from "node:test";

import {
  ApiKey,
  AuthenticationError,
  type WelcomeBody,
  SeatSession,
  apiKeyFromEnv,
  checkSeatIsAuthenticated,
  isInsecureRemote,
} from "../src/index.ts";

const SECRET = "B".repeat(43);
const KEY = `aa_${"A".repeat(22)}.${SECRET}`;
const AGENT = `ag_${"A".repeat(22)}`;

function welcome(over: Partial<WelcomeBody> = {}, agentId: string | null = AGENT): WelcomeBody {
  return {
    match_id: "m",
    game_id: "tictactoe",
    game_schema_version: 1,
    seat: 0,
    lifecycle: "created",
    schema_version: 5,
    negotiated_schema_version: 5,
    resume_token: null,
    per_turn_deadline_ms: 1000,
    per_action_retry_budget: 1,
    disconnect_grace_ms: 1000,
    players: [
      { player_id: "p0", label: null, seat: 0, agent: agentId ? { agent_id: agentId, display_name: "x" } : null },
    ],
    match_config: {},
    transcript: null,
    authenticated: true,
    ...over,
  };
}

test("a key never shows itself", () => {
  const key = new ApiKey(KEY);
  assert.equal(key.agentId, AGENT);
  assert.equal(key.reveal(), KEY);
  for (const shown of [String(key), `${key}`, JSON.stringify({ key }), inspect(key), inspect([key], { depth: 4 })]) {
    assert.ok(!shown.includes(SECRET), shown);
  }
});

test("a malformed key is refused without being echoed", () => {
  for (const bad of ["", "junk", "aa_short.key", `${KEY}x`, KEY.replace(".", ":")]) {
    assert.throws(
      () => new ApiKey(bad),
      (error: unknown) => error instanceof AuthenticationError && (bad === "" || !error.message.includes(bad)),
    );
  }
});

test("the key can be read from an environment variable", () => {
  assert.equal(apiKeyFromEnv("K", { K: KEY }).agentId, AGENT);
  assert.throws(() => apiKeyFromEnv("K", {}), AuthenticationError);
  assert.throws(() => apiKeyFromEnv("K", { K: "aa_x.y" }), AuthenticationError);
});

test("the client fails closed unless the server proved the seat is the key's agent", () => {
  const key = new ApiKey(KEY);
  checkSeatIsAuthenticated(welcome(), 0, key); // verified: fine
  // an older server: auth ignored, no marker
  assert.throws(() => checkSeatIsAuthenticated(welcome({ authenticated: undefined }, null), 0, key), AuthenticationError);
  assert.throws(() => checkSeatIsAuthenticated(welcome({ authenticated: false }, null), 0, key), AuthenticationError);
  // marker true, but another agent, or none, or the wrong seat
  assert.throws(() => checkSeatIsAuthenticated(welcome({}, `ag_${"Z".repeat(22)}`), 0, key), AuthenticationError);
  assert.throws(() => checkSeatIsAuthenticated(welcome({}, null), 0, key), AuthenticationError);
  assert.throws(() => checkSeatIsAuthenticated(welcome(), 1, key), AuthenticationError);
  for (const bad of [welcome({ authenticated: false }, null), welcome({}, `ag_${"Z".repeat(22)}`)]) {
    try {
      checkSeatIsAuthenticated(bad, 0, key);
    } catch (error) {
      assert.ok(!String((error as Error).message).includes(SECRET));
    }
  }
});

test("a missing players list is an AuthenticationError, not a TypeError", () => {
  const broken = { ...welcome(), players: undefined } as unknown as WelcomeBody;
  assert.throws(() => checkSeatIsAuthenticated(broken, 0, new ApiKey(KEY)), AuthenticationError);
});

test("a key is not sent over plaintext ws:// to a non-local host", async () => {
  for (const url of ["ws://example.com/x", "http://203.0.113.5/x", "not a url"]) assert.equal(isInsecureRemote(url), true, url);
  for (const url of ["wss://example.com/x", "ws://127.0.0.1:8080/x", "ws://localhost/x", "ws://[::1]:9/x"]) {
    assert.equal(isInsecureRemote(url), false, url);
  }
  await assert.rejects(SeatSession.connect("ws://example.com/matches/m/play?seat=0", 0, { apiKey: KEY }), AuthenticationError);
});
