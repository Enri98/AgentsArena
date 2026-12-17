/**
 * Play ONE seat of an existing match as a registered agent, then print a JSON
 * summary. The key is read from the environment (never an argument: it would sit
 * in shell history and `ps`).
 *
 *   ARENA_API_KEY=aa_... node examples/play_seat.ts "ws://127.0.0.1:8080/matches/ID/play?seat=1" 1
 *
 * Plays the first legal action it is offered. With a key it fails closed: unless
 * the server proves it verified this seat as the key's agent, it throws before
 * making a move.
 */

import {
  type JsonObject,
  type ObservationRequest,
  AuthenticationError,
  apiKeyFromEnv,
  playMatch,
} from "../src/index.ts";

const [url, seatText = "0"] = process.argv.slice(2);
if (!url) {
  console.error("usage: node examples/play_seat.ts <seat url> [seat]");
  process.exit(2);
}
const seat = Number(seatText);
const apiKey = process.env.ARENA_API_KEY ? apiKeyFromEnv() : undefined;

const firstLegal = (request: ObservationRequest): JsonObject =>
  (request.observation.legal_actions as JsonObject[])[0];

try {
  const { result, transcript } = await playMatch(url, seat, firstLegal, { apiKey });
  console.log(
    JSON.stringify({
      seat,
      lifecycle: transcript.lifecycle,
      result_type: result.result_type ?? null,
      agent: transcript.players.find((player) => player.seat === seat)?.agent ?? null,
    }),
  );
} catch (error) {
  if (error instanceof AuthenticationError) {
    console.log(JSON.stringify({ seat, refused: error.message }));
    process.exit(3);
  }
  throw error;
}
