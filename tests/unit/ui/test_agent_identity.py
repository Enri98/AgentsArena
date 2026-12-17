"""Agent identity on screens and in the replay viewer (Phase 43 slice 3)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from arena.cli.app import render_all_frames, render_session_from_files
from arena.runtime import Arena, MatchId, PlayerRecord, dump_runtime_transcript, dump_session_status
from arena.runtime.models import AgentRef
from arena.ui import build_match_screen, build_match_status
from tests.unit.ui.test_payloads import (
    Connect4Config,
    Connect4GameDefinition,
    _winning_policies,
)

ALICE = AgentRef("ag_" + "A" * 22, "alice-bot")
BOB = AgentRef("ag_" + "B" * 22, "bob-bot")


def _finished(agents: bool) -> tuple[dict[str, Any], dict[str, Any]]:
    arena = Arena(id_factory=lambda: MatchId("ui-agents"))
    players = (
        PlayerRecord(
            player_id="p0", label="client-label-0", seat=0, agent=ALICE if agents else None
        ),
        PlayerRecord(
            player_id="p1", label="client-label-1", seat=1, agent=BOB if agents else None
        ),
    )
    session = arena.run_session(
        arena.create_session(
            Connect4GameDefinition,
            Connect4Config(rows=4, columns=4, connect_length=4),
            players,
            _winning_policies(),
        )
    )
    return dump_session_status(session), dump_runtime_transcript(session)


def test_a_v5_transcript_shows_each_seats_agent_on_the_screen() -> None:
    status, transcript = _finished(agents=True)
    screen = build_match_screen(status_payload=status, transcript_payload=transcript)
    assert [p["agent"] for p in screen["status"]["players"]] == [
        {"agent_id": ALICE.agent_id, "display_name": "alice-bot"},
        {"agent_id": BOB.agent_id, "display_name": "bob-bot"},
    ]
    assert [p["agent"] for p in build_match_status(status)["players"]] == [
        {"agent_id": ALICE.agent_id, "display_name": "alice-bot"},
        {"agent_id": BOB.agent_id, "display_name": "bob-bot"},
    ]


def test_an_anonymous_match_keeps_the_screen_shape_byte_for_byte() -> None:
    status, _ = _finished(agents=False)
    for player in build_match_status(status)["players"]:
        assert "agent" not in player  # the pre-v5 shape


def test_replay_shows_the_agent_name_with_its_id_not_the_client_label(tmp_path: Path) -> None:
    status, transcript = _finished(agents=True)
    (tmp_path / "status.json").write_text(json.dumps(status))
    (tmp_path / "transcript.json").write_text(json.dumps(transcript))
    for text in (
        render_session_from_files(tmp_path / "status.json", tmp_path / "transcript.json"),
        render_all_frames(tmp_path / "status.json", tmp_path / "transcript.json"),
    ):
        assert f"alice-bot [{ALICE.agent_id}]" in text
        assert f"bob-bot [{BOB.agent_id}]" in text
        assert "client-label-0" not in text.split("alice-bot")[0].splitlines()[-1]


def test_an_old_transcript_without_agents_still_replays(tmp_path: Path) -> None:
    status, transcript = _finished(agents=False)
    # as written by a v4 server: schema_version 4 and no agent key at all
    old_status, old_transcript = copy.deepcopy(status), copy.deepcopy(transcript)
    for payload in (old_status, old_transcript):
        payload["schema_version"] = 4
        for player in payload["players"]:
            player.pop("agent", None)
    (tmp_path / "status.json").write_text(json.dumps(old_status))
    (tmp_path / "transcript.json").write_text(json.dumps(old_transcript))
    text = render_session_from_files(tmp_path / "status.json", tmp_path / "transcript.json")
    assert "client-label-0" in text and "ag_" not in text


def test_the_plain_text_transcript_names_the_agent_and_its_id() -> None:
    from arena.runtime.formatting import format_runtime_transcript

    _, transcript = _finished(agents=True)
    text = format_runtime_transcript(transcript)
    assert f"agent alice-bot [{ALICE.agent_id}]" in text
    _, anonymous = _finished(agents=False)
    assert "agent " not in format_runtime_transcript(anonymous).split("Events")[0]
