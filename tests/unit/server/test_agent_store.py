"""The agent store contract, run against every backend (Phase 43 Slice 1)."""

from __future__ import annotations

import os
import stat
import sys
import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from arena.server.agent_keys import hash_secret
from arena.server.agent_store import (
    AgentExists,
    AgentRecord,
    AgentStore,
    AgentStoreClosed,
    AgentStoreFull,
    MemoryAgentStore,
    SqliteAgentStore,
    open_agent_store,
)

AID = "ag_" + "A" * 22
H1 = hash_secret("s" * 43)
H2 = hash_secret("t" * 43)
H3 = hash_secret("u" * 43)

Factory = Callable[[int], AgentStore]


def _record(agent_id: str = AID, key_hash: str = H1, name: str = "alice") -> AgentRecord:
    return AgentRecord(agent_id, name, 1_700_000_000.0, key_hash)


@pytest.fixture(params=["memory", "sqlite"])
def make(request: pytest.FixtureRequest, tmp_path: Path) -> Factory:
    def factory(max_agents: int = 100) -> AgentStore:
        if request.param == "memory":
            return MemoryAgentStore(max_agents)
        return SqliteAgentStore(tmp_path / "agents.sqlite3", max_agents)

    return factory


def test_add_then_get(make: Factory) -> None:
    store = make(100)
    store.add(_record())
    got = store.get(AID)
    assert got == _record()
    assert not got.revoked
    assert store.get("ag_" + "B" * 22) is None
    assert store.count() == 1


def test_a_duplicate_id_is_refused_and_changes_nothing(make: Factory) -> None:
    store = make(100)
    store.add(_record())
    with pytest.raises(AgentExists):
        store.add(_record(key_hash=H2, name="mallory"))
    assert store.get(AID) == _record()


def test_the_capacity_is_enforced(make: Factory) -> None:
    store = make(2)
    store.add(_record("ag_" + "A" * 22))
    store.add(_record("ag_" + "B" * 22))
    with pytest.raises(AgentStoreFull):
        store.add(_record("ag_" + "C" * 22))
    assert store.count() == 2
    assert store.get("ag_" + "C" * 22) is None


def test_replace_key_swaps_only_on_the_expected_hash(make: Factory) -> None:
    store = make(100)
    store.add(_record())
    assert not store.replace_key(AID, H2, H3)  # wrong expected hash
    assert store.get(AID).key_hash == H1  # type: ignore[union-attr]
    assert store.replace_key(AID, H1, H2)
    assert store.get(AID).key_hash == H2  # type: ignore[union-attr]
    assert not store.replace_key(AID, H1, H3)  # the old hash is dead
    assert not store.replace_key("ag_" + "B" * 22, H1, H2)  # unknown agent


def test_replace_key_keeps_the_profile(make: Factory) -> None:
    store = make(100)
    store.add(_record(name="bob"))
    store.replace_key(AID, H1, H2)
    got = store.get(AID)
    assert got is not None
    assert (got.display_name, got.created_at, got.revoked_at) == ("bob", 1_700_000_000.0, None)


def test_revoke_is_idempotent_and_keeps_the_first_date(make: Factory) -> None:
    store = make(100)
    store.add(_record())
    first = store.revoke(AID, 1_700_000_100.0)
    assert first is not None and first.revoked and first.revoked_at == 1_700_000_100.0
    again = store.revoke(AID, 1_700_000_999.0)
    assert again is not None and again.revoked_at == 1_700_000_100.0
    assert store.get(AID).revoked  # type: ignore[union-attr]
    assert store.revoke("ag_" + "B" * 22, 1.0) is None


def test_a_revoked_agent_cannot_have_its_key_replaced(make: Factory) -> None:
    store = make(100)
    store.add(_record())
    store.revoke(AID, 5.0)
    assert not store.replace_key(AID, H1, H2)
    assert store.get(AID).key_hash == H1  # type: ignore[union-attr]


def test_of_concurrent_rotations_exactly_one_wins(make: Factory) -> None:
    store = make(100)
    store.add(_record())
    results: list[bool] = []
    barrier = threading.Barrier(8)

    def rotate(n: int) -> None:
        barrier.wait()
        results.append(store.replace_key(AID, H1, hash_secret(f"{n:043d}")))

    threads = [threading.Thread(target=rotate, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 1


def test_a_record_does_not_show_its_hash_in_repr() -> None:
    assert H1 not in repr(_record())


def test_sqlite_survives_a_reopen(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "agents.sqlite3"
    store = SqliteAgentStore(path)
    store.add(_record(name="carol"))
    store.replace_key(AID, H1, H2)
    other = "ag_" + "B" * 22
    store.add(_record(other, key_hash=H3, name="dave"))
    store.revoke(other, 42.0)
    store.close()

    reopened = SqliteAgentStore(path)
    try:
        assert reopened.count() == 2
        carol = reopened.get(AID)
        assert carol is not None
        assert (carol.display_name, carol.key_hash, carol.revoked) == ("carol", H2, False)
        dave = reopened.get(other)
        assert dave is not None and dave.revoked and dave.revoked_at == 42.0
        # The rotation survived: only the new hash is current.
        assert not reopened.replace_key(AID, H1, H3)
        assert reopened.replace_key(AID, H2, H3)
    finally:
        reopened.close()


def test_sqlite_stores_no_plain_key_material(tmp_path: Path) -> None:
    from arena.server.agent_keys import new_credentials, parse_api_key

    path = tmp_path / "agents.sqlite3"
    creds = new_credentials()
    parsed = parse_api_key(creds.api_key)
    assert parsed is not None
    store = SqliteAgentStore(path)
    store.add(AgentRecord(creds.agent_id, "eve", 1.0, creds.key_hash))
    store.close()
    raw = b"".join(p.read_bytes() for p in tmp_path.iterdir())
    assert parsed.secret.encode() not in raw
    assert creds.api_key.encode() not in raw
    assert creds.key_hash.encode() in raw


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_the_sqlite_file_is_owner_only(tmp_path: Path) -> None:
    path = tmp_path / "agents.sqlite3"
    SqliteAgentStore(path).close()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_a_closed_sqlite_store_refuses_writes(tmp_path: Path) -> None:
    store = SqliteAgentStore(tmp_path / "agents.sqlite3")
    store.add(_record())
    store.close()
    store.close()  # closing twice is safe
    assert store.get(AID) is None
    with pytest.raises(AgentStoreClosed):
        store.add(_record("ag_" + "B" * 22))


def test_open_agent_store_specs(tmp_path: Path) -> None:
    assert isinstance(open_agent_store("memory", 5), MemoryAgentStore)
    store = open_agent_store(f"sqlite:{tmp_path / 'a.sqlite3'}", 5)
    try:
        assert isinstance(store, SqliteAgentStore)
        assert store.max_agents == 5
    finally:
        store.close()
    for bad in ("", "file:x", "sqlite:", "sqlite::memory:", "postgres:x", "memory:x"):
        with pytest.raises(ValueError):
            open_agent_store(bad)
