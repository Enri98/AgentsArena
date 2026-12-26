/**
 * Agent identity on the client side (docs/NETWORK_PROTOCOL.md section 8.1.1).
 *
 * A key is `aa_<id22>.<secret43>`. The part before the dot names the agent, so a
 * client can tell locally which agent the server must report for its seat.
 *
 * `ApiKey` keeps the secret out of `toString()`, `JSON.stringify` and
 * `console.log`: a key in a log line or a stack trace is a leak. The secret is
 * revealed in exactly two places: the `hello.auth` the session sends, and the
 * `Authorization` header of the HTTP helpers.
 */

import type { WelcomeBody } from "./protocol.ts";

/** The environment variable the Python SDK, CLI and MCP server read a key from. */
export const API_KEY_ENV = "ARENA_API_KEY";

const API_KEY = /^aa_([A-Za-z0-9_-]{22})\.([A-Za-z0-9_-]{43})$/;

/** A key was set but the seat is not verifiably that agent, or the key is malformed. Never contains the key. */
export class AuthenticationError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "AuthenticationError";
  }
}

/** An agent API key that never shows itself. */
export class ApiKey {
  readonly agentId: string;
  readonly #key: string;

  constructor(key: string) {
    const match = typeof key === "string" ? API_KEY.exec(key.trim()) : null;
    if (match === null) {
      // Never echo what was given: it may be a key with a typo.
      throw new AuthenticationError("The API key is not in the form aa_<id>.<secret>.");
    }
    this.#key = key.trim();
    this.agentId = `ag_${match[1]}`;
  }

  /** The key itself. Only the handshake and the HTTP helpers call this. */
  reveal(): string {
    return this.#key;
  }

  toString(): string {
    return `ApiKey(agentId=${this.agentId}, key=<redacted>)`;
  }

  toJSON(): string {
    return this.toString();
  }

  /** Node's `util.inspect` (and so `console.log`) calls this; a browser ignores it. */
  [Symbol.for("nodejs.util.inspect.custom")](): string {
    return this.toString();
  }
}

/**
 * Whether `url` is plaintext `ws://` (or `http://`) to a non-loopback host: a key sent there
 * crosses the network in the clear.
 */
export function isInsecureRemote(url: string): boolean {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return true;
  }
  if (parsed.protocol === "wss:" || parsed.protocol === "https:") return false;
  const host = parsed.hostname.replace(/^\[|\]$/g, "").toLowerCase();
  return !(host === "localhost" || host === "::1" || host.startsWith("127."));
}

/** Accept a string or an `ApiKey`. */
export function toApiKey(key: string | ApiKey): ApiKey {
  return key instanceof ApiKey ? key : new ApiKey(key);
}

/** `process.env` where there is one (Node), else empty. Typed here: `src` builds without Node's types. */
function processEnv(): Record<string, string | undefined> {
  const { process } = globalThis as { process?: { env?: Record<string, string | undefined> } };
  return process?.env ?? {};
}

/** The key in environment variable `name` (default `ARENA_API_KEY`); throws `AuthenticationError` if unset or malformed. */
export function apiKeyFromEnv(
  name: string = API_KEY_ENV,
  env: Record<string, string | undefined> = processEnv(),
): ApiKey {
  const value = env[name]?.trim();
  if (!value) throw new AuthenticationError(`The environment variable ${name} is not set.`);
  return new ApiKey(value);
}

/**
 * Fail closed unless `welcome` proves the server verified `key` for `seat`.
 *
 * A server that predates agent identity ignores `hello.auth` and sends a welcome
 * without `authenticated`; a client that asked for identity must not play on as
 * if it had it.
 */
export function checkSeatIsAuthenticated(welcome: WelcomeBody, seat: number, key: ApiKey): void {
  if (welcome.authenticated !== true) {
    throw new AuthenticationError(
      "The server did not authenticate this seat: it ignored the API key " +
        "(an older server, or one without agent identity). Not playing.",
    );
  }
  const mine = (welcome.players ?? []).find((player) => player.seat === seat);
  if (!mine?.agent || mine.agent.agent_id !== key.agentId) {
    throw new AuthenticationError(
      `The server authenticated this seat as a different agent than the key's (${key.agentId}). Not playing.`,
    );
  }
}
