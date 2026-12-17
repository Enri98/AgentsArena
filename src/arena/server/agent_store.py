"""Persistence for agent identities (Phase 43).

An agent record holds the public profile and the SHA-256 of the agent's current
key secret (never the key). Two backends share one contract
(``tests/unit/server/test_agent_store.py``):

* :class:`MemoryAgentStore`, the default: lost on restart;
* :class:`SqliteAgentStore`: one table in a SQLite file, created mode 0600.

There is no files backend. The transcript store's file backend suits immutable
blobs written once; an agent record is small and mutable (rotation, revocation),
and those updates must be atomic, which SQLite gives for free.

Stores are thread-safe; the server calls them from worker threads. A capacity
(``max_agents``) bounds what open registration can grow.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

DEFAULT_MAX_AGENTS: int = 100_000


class AgentStoreFull(RuntimeError):
    """The store holds ``max_agents`` agents."""


class AgentExists(RuntimeError):
    """An agent with this id is already stored (a collision, in practice never)."""


class AgentStoreClosed(RuntimeError):
    pass


@dataclass(frozen=True)
class AgentRecord:
    agent_id: str
    display_name: str
    created_at: float
    #: SHA-256 of the key's secret, hex. Never serialised, never shown.
    key_hash: str = field(repr=False)
    revoked_at: float | None = None

    @property
    def revoked(self) -> bool:
        return self.revoked_at is not None


class AgentStore(Protocol):
    def add(self, record: AgentRecord) -> None:
        """Store a new agent. ``AgentStoreFull`` at capacity, ``AgentExists`` on a clash."""

    def get(self, agent_id: str) -> AgentRecord | None: ...

    def replace_key(self, agent_id: str, expected_hash: str, new_hash: str) -> bool:
        """Swap the key hash if it is still ``expected_hash`` and the agent is not revoked.

        A compare-and-swap: of two concurrent rotations with the same key, one wins.
        """

    def revoke(self, agent_id: str, now: float) -> AgentRecord | None:
        """Mark the agent revoked (idempotent; the first date stays). ``None`` if unknown."""

    def purge_revoked(self) -> int:
        """Delete every revoked agent, freeing its place; returns how many."""

    def count(self) -> int: ...

    def close(self) -> None: ...


class MemoryAgentStore:
    def __init__(self, max_agents: int = DEFAULT_MAX_AGENTS) -> None:
        self.max_agents = max_agents
        self._lock = threading.Lock()
        self._agents: dict[str, AgentRecord] = {}

    def add(self, record: AgentRecord) -> None:
        with self._lock:
            if record.agent_id in self._agents:
                raise AgentExists(record.agent_id)
            if len(self._agents) >= self.max_agents:
                raise AgentStoreFull(f"The agent registry holds {self.max_agents} agents.")
            self._agents[record.agent_id] = record

    def get(self, agent_id: str) -> AgentRecord | None:
        with self._lock:
            return self._agents.get(agent_id)

    def replace_key(self, agent_id: str, expected_hash: str, new_hash: str) -> bool:
        with self._lock:
            record = self._agents.get(agent_id)
            if record is None or record.revoked or record.key_hash != expected_hash:
                return False
            self._agents[agent_id] = AgentRecord(
                agent_id, record.display_name, record.created_at, new_hash, record.revoked_at
            )
            return True

    def revoke(self, agent_id: str, now: float) -> AgentRecord | None:
        with self._lock:
            record = self._agents.get(agent_id)
            if record is None:
                return None
            if not record.revoked:
                record = AgentRecord(
                    agent_id, record.display_name, record.created_at, record.key_hash, now
                )
                self._agents[agent_id] = record
            return record

    def purge_revoked(self) -> int:
        with self._lock:
            doomed = [a for a, r in self._agents.items() if r.revoked]
            for agent_id in doomed:
                del self._agents[agent_id]
            return len(doomed)

    def count(self) -> int:
        with self._lock:
            return len(self._agents)

    def close(self) -> None:
        pass


class SqliteAgentStore:
    """One row per agent in a SQLite database file."""

    def __init__(self, path: str | os.PathLike[str], max_agents: int = DEFAULT_MAX_AGENTS) -> None:
        self.max_agents = max_agents
        self.path = Path(path)
        if self.path.parent != Path("."):
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        # The file holds key digests: owner-only from the first byte. The main
        # file is created 0600 before SQLite opens it (a chmod afterwards left a
        # window), and a restrictive umask covers the WAL and shared-memory
        # sidecars, which SQLite creates with its own default mode.
        old_umask = os.umask(0o077)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
            with contextlib.suppress(OSError):
                os.chmod(self.path, 0o600)  # an existing, looser file
            # One connection serialised by the lock; the server calls in from
            # worker threads, hence check_same_thread=False.
            self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS agents ("
                " agent_id TEXT PRIMARY KEY,"
                " display_name TEXT NOT NULL,"
                " created_at REAL NOT NULL,"
                " key_hash TEXT NOT NULL,"
                " revoked_at REAL)"
            )
            # Force the sidecars into existence while the umask is in force.
            self._db.execute("SELECT COUNT(*) FROM agents").fetchone()
            self._db.execute("BEGIN IMMEDIATE")
            self._db.execute("COMMIT")
            for suffix in ("-wal", "-shm"):
                with contextlib.suppress(OSError):
                    os.chmod(f"{self.path}{suffix}", 0o600)
        finally:
            os.umask(old_umask)
        self._closed = False

    def _check_open(self) -> None:
        if self._closed:
            raise AgentStoreClosed("The agent store is closed.")

    def add(self, record: AgentRecord) -> None:
        with self._lock:
            self._check_open()
            self._db.execute("BEGIN IMMEDIATE")
            try:
                (count,) = self._db.execute("SELECT COUNT(*) FROM agents").fetchone()
                if count >= self.max_agents:
                    raise AgentStoreFull(f"The agent registry holds {self.max_agents} agents.")
                try:
                    self._db.execute(
                        "INSERT INTO agents (agent_id, display_name, created_at, key_hash,"
                        " revoked_at) VALUES (?, ?, ?, ?, ?)",
                        (
                            record.agent_id,
                            record.display_name,
                            record.created_at,
                            record.key_hash,
                            record.revoked_at,
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    raise AgentExists(record.agent_id) from exc
                self._db.execute("COMMIT")
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise

    @staticmethod
    def _record(row: tuple[object, ...]) -> AgentRecord:
        agent_id, display_name, created_at, key_hash, revoked_at = row
        return AgentRecord(
            str(agent_id),
            str(display_name),
            float(created_at),  # type: ignore[arg-type]
            str(key_hash),
            None if revoked_at is None else float(revoked_at),  # type: ignore[arg-type]
        )

    _COLUMNS = "agent_id, display_name, created_at, key_hash, revoked_at"

    def get(self, agent_id: str) -> AgentRecord | None:
        with self._lock:
            if self._closed:
                return None
            row = self._db.execute(
                f"SELECT {self._COLUMNS} FROM agents WHERE agent_id = ?", (agent_id,)
            ).fetchone()
            return None if row is None else self._record(row)

    def replace_key(self, agent_id: str, expected_hash: str, new_hash: str) -> bool:
        with self._lock:
            self._check_open()
            cursor = self._db.execute(
                "UPDATE agents SET key_hash = ? WHERE agent_id = ? AND key_hash = ?"
                " AND revoked_at IS NULL",
                (new_hash, agent_id, expected_hash),
            )
            return cursor.rowcount == 1

    def revoke(self, agent_id: str, now: float) -> AgentRecord | None:
        with self._lock:
            self._check_open()
            self._db.execute(
                "UPDATE agents SET revoked_at = ? WHERE agent_id = ? AND revoked_at IS NULL",
                (now, agent_id),
            )
            row = self._db.execute(
                f"SELECT {self._COLUMNS} FROM agents WHERE agent_id = ?", (agent_id,)
            ).fetchone()
            return None if row is None else self._record(row)

    def purge_revoked(self) -> int:
        with self._lock:
            self._check_open()
            cursor = self._db.execute("DELETE FROM agents WHERE revoked_at IS NOT NULL")
            return max(cursor.rowcount, 0)

    def count(self) -> int:
        with self._lock:
            if self._closed:
                return 0
            (count,) = self._db.execute("SELECT COUNT(*) FROM agents").fetchone()
            return int(count)

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._db.close()


def open_agent_store(spec: str, max_agents: int = DEFAULT_MAX_AGENTS) -> AgentStore:
    """Build a store from a spec: ``memory`` or ``sqlite:PATH``.

    Raises ``ValueError`` for a malformed spec, and ``OSError`` / ``sqlite3.Error``
    when the location cannot be opened.
    """

    kind, _, target = spec.partition(":")
    target = target.strip()
    if spec == "memory":
        return MemoryAgentStore(max_agents)
    if kind == "sqlite" and target and target != ":memory:" and not target.startswith("file:"):
        return SqliteAgentStore(target, max_agents)
    raise ValueError(
        f"Unknown agent store {spec!r}: expected 'memory' or 'sqlite:PATH' (a real file path)."
    )


__all__ = [
    "DEFAULT_MAX_AGENTS",
    "AgentExists",
    "AgentRecord",
    "AgentStore",
    "AgentStoreClosed",
    "AgentStoreFull",
    "MemoryAgentStore",
    "SqliteAgentStore",
    "open_agent_store",
]
