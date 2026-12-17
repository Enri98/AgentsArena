"""Agent identity in the runtime payloads and the match record (Phase 43 Slice 2)."""

from __future__ import annotations

import json

import pytest

from arena.adapters.websocket import WIRE_SCHEMA_VERSION
from arena.adapters.websocket.codec import SUPPORTED_WIRE_SCHEMA_VERSIONS
from arena.games import build_default_registry
from arena.runtime.models import AgentRef, InvalidPlayerRecord, PlayerRecord
from arena.runtime.payloads import (
    RUNTIME_STATUS_SCHEMA_VERSION,
    RUNTIME_TRANSCRIPT_SCHEMA_VERSION,
    RuntimeSessionStatusPayload,
    RuntimeTranscriptPayload,
    dump_runtime_transcript,
    dump_session_status,
    validate_session_status,
)
from arena.server.registry import MatchRegistry

ALICE = AgentRef("ag_" + "A" * 22, "alice-bot")
BOB = AgentRef("ag_" + "B" * 22, "bob-bot")


def _match(players: list[dict] | None = None):  # type: ignore[no-untyped-def]
    return MatchRegistry(build_default_registry()).create(
        game_id="tictactoe",
        game_config_payload=None,
        players_spec=players if players is not None else [{"label": "a"}, {"label": "b"}],
        per_turn_deadline_ms=1000,
        per_action_retry_budget=1,
        disconnect_grace_ms=1000,
    )


def test_the_wire_and_runtime_versions_are_five_and_decode_one_to_five() -> None:
    assert WIRE_SCHEMA_VERSION == RUNTIME_STATUS_SCHEMA_VERSION == 5
    assert RUNTIME_TRANSCRIPT_SCHEMA_VERSION == 5
    assert SUPPORTED_WIRE_SCHEMA_VERSIONS == (1, 2, 3, 4, 5)


def test_binding_an_agent_shows_it_in_the_session_and_every_payload() -> None:
    match = _match()
    match.bind_agent(0, ALICE)
    assert match.players[0].agent == ALICE and match.session.players[0].agent == ALICE
    assert match.seat_agents == {0: ALICE}

    status = dump_session_status(match.session)
    assert status["players"][0]["agent"] == {
        "agent_id": ALICE.agent_id,
        "display_name": "alice-bot",
    }
    assert status["players"][1]["agent"] is None
    assert status["schema_version"] == 5
    validate_session_status(status)

    transcript = dump_runtime_transcript(match.session)
    assert transcript["players"][0]["agent"]["agent_id"] == ALICE.agent_id
    assert transcript["schema_version"] == 5
    RuntimeTranscriptPayload.model_validate(transcript)


def test_identity_is_the_same_in_every_viewers_payload() -> None:
    """Public information: seat views and the public view show the same players."""

    from arena.runtime.payloads import dump_runtime_transcript as dump

    match = _match()
    match.bind_agent(0, ALICE)
    match.bind_agent(1, BOB)
    views = [dump(match.session), dump(match.session, viewer=0), dump(match.session, viewer=1)]
    assert len({json.dumps(v["players"], sort_keys=True) for v in views}) == 1


def test_a_seat_with_no_record_gets_one_when_an_agent_takes_it() -> None:
    match = _match(players=[])
    assert match.players == ()
    match.bind_agent(1, BOB)
    assert [(p.seat, p.player_id, p.label, p.agent) for p in match.players] == [
        (1, "p1", None, BOB)
    ]
    match.bind_agent(0, ALICE)
    assert [p.seat for p in match.players] == [0, 1]


def test_unbinding_removes_the_agent_and_keeps_the_label() -> None:
    match = _match()
    match.bind_agent(0, ALICE)
    match.bind_agent(0, None)
    assert match.players[0].agent is None and match.players[0].label == "a"
    assert match.seat_agents == {}
    match.bind_agent(0, None)  # unbinding twice is harmless
    empty = _match(players=[])
    empty.bind_agent(0, None)
    assert empty.players == ()


def test_the_creation_event_does_not_carry_identities() -> None:
    match = _match()
    match.bind_agent(0, ALICE)
    created = dump_runtime_transcript(match.session)["events"][0]
    assert created["event_type"] == "MatchCreated"
    assert "agent" not in json.dumps(created)


def test_an_old_payload_decodes_and_an_old_version_cannot_carry_an_agent() -> None:
    match = _match()
    match.bind_agent(0, ALICE)
    status = dump_session_status(match.session)
    old_without = {**status, "schema_version": 4}
    old_without["players"] = [
        {k: v for k, v in p.items() if k != "agent"} for p in status["players"]
    ]
    assert validate_session_status(old_without).schema_version == 4
    with pytest.raises(ValueError, match="agent"):
        RuntimeSessionStatusPayload.model_validate({**status, "schema_version": 4})
    transcript = dump_runtime_transcript(match.session)
    with pytest.raises(ValueError, match="agent"):
        RuntimeTranscriptPayload.model_validate({**transcript, "schema_version": 3})


def test_an_agent_ref_and_a_record_validate_their_fields() -> None:
    for bad in (("", "x"), ("ag_x", ""), (5, "x")):
        with pytest.raises(InvalidPlayerRecord):
            AgentRef(*bad)  # type: ignore[arg-type]
    with pytest.raises(InvalidPlayerRecord):
        PlayerRecord(player_id="p0", seat=0, agent="alice")  # type: ignore[arg-type]
