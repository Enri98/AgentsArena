"""Agent ids, API keys and display names (Phase 43 Slice 1)."""

from __future__ import annotations

import pytest

from arena.server.agent_keys import (
    digest_token,
    hash_secret,
    is_valid_agent_id,
    new_credentials,
    new_key_for,
    parse_api_key,
    token_matches,
    validate_display_name,
    verify_secret,
)


def test_a_new_key_names_its_agent_and_verifies() -> None:
    creds = new_credentials()
    assert creds.agent_id.startswith("ag_") and len(creds.agent_id) == 25
    assert creds.api_key.startswith("aa_") and len(creds.api_key) == 69

    parsed = parse_api_key(creds.api_key)
    assert parsed is not None
    assert parsed.agent_id == creds.agent_id
    assert verify_secret(parsed.secret, creds.key_hash)
    assert is_valid_agent_id(creds.agent_id)


def test_ids_and_secrets_do_not_repeat() -> None:
    made = [new_credentials() for _ in range(200)]
    assert len({c.agent_id for c in made}) == 200
    assert len({c.api_key for c in made}) == 200


def test_the_stored_hash_is_not_the_secret() -> None:
    creds = new_credentials()
    parsed = parse_api_key(creds.api_key)
    assert parsed is not None
    assert creds.key_hash == hash_secret(parsed.secret)
    assert parsed.secret not in creds.key_hash
    assert creds.api_key not in creds.key_hash


def test_a_wrong_secret_or_an_unknown_agent_fails() -> None:
    creds = new_credentials()
    other = new_credentials()
    other_parsed = parse_api_key(other.api_key)
    assert other_parsed is not None
    assert not verify_secret(other_parsed.secret, creds.key_hash)
    # No such agent: compared against a dummy, and refused.
    assert not verify_secret(other_parsed.secret, None)


def test_a_rotated_key_keeps_the_agent_and_changes_the_secret() -> None:
    creds = new_credentials()
    new_key, new_hash = new_key_for(creds.agent_id)
    assert new_key != creds.api_key
    parsed = parse_api_key(new_key)
    assert parsed is not None and parsed.agent_id == creds.agent_id
    assert verify_secret(parsed.secret, new_hash)
    old = parse_api_key(creds.api_key)
    assert old is not None and not verify_secret(old.secret, new_hash)
    with pytest.raises(ValueError):
        new_key_for("not-an-agent")


@pytest.mark.parametrize(
    "text",
    [
        "",
        "aa_",
        "ag_" + "A" * 22,  # an agent id is not a key
        "aa_" + "A" * 22 + "." + "B" * 42,  # secret one short
        "aa_" + "A" * 22 + "." + "B" * 44,  # secret one long
        "aa_" + "A" * 21 + "." + "B" * 43,
        "aa_" + "A" * 22 + "." + "B" * 42 + "!",
        "aa_" + "A" * 22 + "." + "B" * 43 + "\n",
        " aa_" + "A" * 22 + "." + "B" * 43,
        "aa_" + "A" * 22 + "_" + "B" * 43,
        None,
        42,
    ],
)
def test_malformed_keys_do_not_parse(text: object) -> None:
    assert parse_api_key(text) is None


@pytest.mark.parametrize(
    "agent_id",
    ["", "ag_", "ag_short", "ag_" + "A" * 23, "xx_" + "A" * 22, "ag_" + "A" * 21 + "/", None, 7],
)
def test_malformed_agent_ids_are_refused(agent_id: object) -> None:
    assert not is_valid_agent_id(agent_id)


def test_reprs_hide_secrets() -> None:
    creds = new_credentials()
    parsed = parse_api_key(creds.api_key)
    assert parsed is not None
    for text in (repr(creds), repr(parsed), str(creds), str(parsed)):
        assert parsed.secret not in text
        assert creds.key_hash not in text
        assert creds.api_key not in text


def test_admin_tokens_compare_by_digest() -> None:
    digest = digest_token("a" * 40)
    assert len(digest) == 32
    assert token_matches("a" * 40, digest)
    assert not token_matches("a" * 39, digest)
    assert not token_matches("", digest)


@pytest.mark.parametrize(
    ("raw", "expected"), [("alice", "alice"), ("  bob  ", "bob"), ("a b", "a b")]
)
def test_display_names_are_trimmed(raw: str, expected: str) -> None:
    assert validate_display_name(raw) == expected


def test_a_display_name_may_be_64_characters_and_not_65() -> None:
    assert validate_display_name("x" * 64) == "x" * 64
    with pytest.raises(ValueError):
        validate_display_name("x" * 65)


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "line\nbreak",
        "tab\tbed",
        "nul\x00",
        "zero​width",  # format character
        "rtl‮override",  # bidi override
        "nb sp",  # a no-break space is not a plain space
        "line sep",
        "private",
        "bell\x07",
        5,
        None,
        ["x"],
    ],
)
def test_bad_display_names_are_refused(bad: object) -> None:
    with pytest.raises(ValueError):
        validate_display_name(bad)


def test_unicode_names_are_allowed() -> None:
    assert validate_display_name("Ünï-bot 機器人") == "Ünï-bot 機器人"
