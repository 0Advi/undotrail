"""The journal: every action and every change to it, in SQLite.

Each change says which state and owner it expects. If another process got there first, it doesn't apply.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS actions (
    id TEXT PRIMARY KEY, run TEXT NOT NULL, server TEXT NOT NULL, tool TEXT NOT NULL, args TEXT NOT NULL,
    fingerprint TEXT NOT NULL, state TEXT NOT NULL, owner TEXT, attempts INTEGER NOT NULL DEFAULT 0,
    result TEXT, value TEXT, note TEXT NOT NULL DEFAULT '', undoes TEXT REFERENCES actions(id),
    created REAL NOT NULL, updated REAL NOT NULL, asked INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS actions_fingerprint ON actions(fingerprint, created);
CREATE INDEX IF NOT EXISTS actions_state ON actions(state);
CREATE INDEX IF NOT EXISTS actions_run ON actions(run, created);
CREATE INDEX IF NOT EXISTS actions_undoes ON actions(undoes);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT NOT NULL REFERENCES actions(id),
    at REAL NOT NULL, state TEXT NOT NULL, note TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_action ON events(action);
CREATE TABLE IF NOT EXISTS owners (id TEXT PRIMARY KEY, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, client TEXT NOT NULL, folder TEXT NOT NULL, started REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS looks (id TEXT PRIMARY KEY, works INTEGER NOT NULL, at REAL NOT NULL);
"""
VERSION = 2

# These block an identical call: always while the outcome is open, otherwise within the time window.
OPEN = ("sending", "unknown")
SETTLED = ("waiting", "approved", "done", "denied")


@dataclass(frozen=True)
class Action:
    id: str
    run: str
    server: str
    tool: str
    args: dict[str, Any]
    fingerprint: str
    state: str
    owner: str | None
    attempts: int
    result: dict[str, Any] | None
    value: Any
    note: str
    undoes: str | None
    created: float
    updated: float
    asked: int = 1

    @property
    def marker(self) -> str:
        return f"ut-{self.id}"

    @property
    def name(self) -> str:
        return f"{self.server}.{self.tool}"


class Journal:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            # Arguments can hold private data, so only the owner may read the file.
            os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        self.db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA foreign_keys=ON")
        with self._write():
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if version > VERSION:
                raise ValueError(f"{self.path} was made by a newer undotrail; please update")
            if version == 1:
                self.db.execute("ALTER TABLE actions ADD COLUMN asked INTEGER NOT NULL DEFAULT 1")
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    self.db.execute(statement)
            self.db.execute(f"PRAGMA user_version={VERSION}")

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def _write(self) -> Iterator[None]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    @staticmethod
    def _action(row: sqlite3.Row) -> Action:
        d = dict(row)
        for k in ("args", "result", "value"):
            d[k] = json.loads(d[k]) if d[k] is not None else None
        return Action(**d)

    def _event(self, action: str, state: str, note: str) -> None:
        self.db.execute(
            "INSERT INTO events (action, at, state, note) VALUES (?, ?, ?, ?)", (action, time.time(), state, note)
        )

    # -- actions ------------------------------------------------------------------------------------------

    def claim(
        self,
        *,
        run: str,
        server: str,
        tool: str,
        args: dict[str, Any],
        fingerprint: str,
        state: str,
        owner: str,
        window: float | None,
        undoes: str | None = None,
    ) -> tuple[Action, bool]:
        """The existing action that this call repeats, or a new one. The bool says whether it is new."""
        now = time.time()
        marks = ",".join("?" * len(SETTLED))
        with self._write():
            row = self.db.execute(
                f"""SELECT * FROM actions WHERE fingerprint = ? AND
                    (state IN ('sending', 'unknown') OR (state IN ({marks}) AND created >= ?))
                    ORDER BY created DESC, rowid DESC LIMIT 1""",  # noqa: S608 - only question marks
                (fingerprint, *SETTLED, 0 if window is None else now - window),
            ).fetchone()
            if row:
                self.db.execute("UPDATE actions SET asked = asked + 1 WHERE id = ?", (row["id"],))
                self._event(row["id"], row["state"], "asked again")
                return self._action(row), False
            new = uuid.uuid4().hex[:16]
            self.db.execute(
                """INSERT INTO actions
                   (id, run, server, tool, args, fingerprint, state, owner, undoes, created, updated)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (new, run, server, tool, json.dumps(args), fingerprint, state, owner, undoes, now, now),
            )
            self._event(new, state, "")
        action = self.get(new)
        assert action  # noqa: S101 - just inserted
        return action, True

    def move(
        self,
        action: Action,
        to: str,
        *,
        owner: str | None,
        note: str = "",
        result: dict[str, Any] | None = None,
        value: Any = None,
        sent: bool = False,
    ) -> bool:
        """Change an action that is still as we last saw it. False if it isn't."""
        now = time.time()
        with self._write():
            done = self.db.execute(
                """UPDATE actions SET state = ?, owner = ?, note = ?, updated = ?, attempts = attempts + ?,
                       result = COALESCE(?, result), value = COALESCE(?, value)
                   WHERE id = ? AND state = ? AND owner IS ?""",
                (
                    to,
                    owner,
                    note,
                    now,
                    int(sent),
                    None if result is None else json.dumps(result),
                    None if value is None else json.dumps(value),
                    action.id,
                    action.state,
                    action.owner,
                ),
            ).rowcount
            if done:
                self._event(action.id, to, note)
                if to == "done" and action.undoes:
                    undone = self.db.execute(
                        "UPDATE actions SET state = 'undone', updated = ? WHERE id = ? AND state = 'done'",
                        (now, action.undoes),
                    ).rowcount
                    if undone:
                        self._event(action.undoes, "undone", f"by {action.id}")
        return bool(done)

    def get(self, action_id: str) -> Action | None:
        row = self.db.execute("SELECT * FROM actions WHERE id = ?", (action_id,)).fetchone()
        return self._action(row) if row else None

    def find(self, prefix: str) -> list[Action]:
        """Actions whose id starts with this, so that people can type the first few characters."""
        prefix = prefix.removeprefix("ut-")
        rows = self.db.execute("SELECT * FROM actions WHERE substr(id, 1, ?) = ? LIMIT 5", (len(prefix), prefix))
        return [self._action(r) for r in rows]

    def recent(self, *, run: str | None = None, state: str | None = None, limit: int = 50) -> list[Action]:
        """Newest first."""
        rows = self.db.execute(
            """SELECT * FROM actions WHERE (? IS NULL OR run = ?) AND (? IS NULL OR state = ?)
               ORDER BY created DESC, rowid DESC LIMIT ?""",
            (run, run, state, state, limit),
        )
        return [self._action(r) for r in rows]

    def events(self, action_id: str) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT at, state, note FROM events WHERE action = ? ORDER BY seq", (action_id,))
        return [dict(r) for r in rows]

    def note(self, action: Action, text: str) -> None:
        """Add to the history of an action without changing it."""
        with self._write():
            self._event(action.id, action.state, text)

    def since(self, seq: int, limit: int = 500) -> tuple[int, list[Action]]:
        """The actions with something new after this event, and the number of the last event."""
        last = self.db.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0]
        rows = self.db.execute(
            """SELECT * FROM actions WHERE id IN (SELECT DISTINCT action FROM events WHERE seq > ? AND seq <= ?)
               ORDER BY created DESC, rowid DESC LIMIT ?""",
            (seq, last, limit),
        )
        return last, [self._action(r) for r in rows]

    def undo_of(self, action_id: str) -> Action | None:
        """The latest attempt to undo this action."""
        row = self.db.execute(
            "SELECT * FROM actions WHERE undoes = ? ORDER BY created DESC, rowid DESC LIMIT 1", (action_id,)
        ).fetchone()
        return self._action(row) if row else None

    def open_run(self, run: str, owner: str, client: str, folder: str) -> None:
        with self._write():
            self.db.execute(
                "INSERT INTO runs VALUES (?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET client = excluded.client",
                (run, owner, client, folder, time.time()),
            )

    def runs(self, limit: int = 50) -> list[dict[str, Any]]:
        """Sessions that changed something or tried to, the latest first."""
        rows = self.db.execute(
            """SELECT a.run AS id, MIN(a.created) AS first, MAX(a.updated) AS last, COUNT(*) AS actions,
                      r.client AS client, r.folder AS folder,
                      EXISTS (SELECT 1 FROM owners o WHERE o.id = r.owner AND o.expires >= ?) AS connected
               FROM actions a LEFT JOIN runs r ON r.id = a.run
               GROUP BY a.run ORDER BY MAX(a.created) DESC LIMIT ?""",
            (time.time(), limit),
        )
        return [dict(r) | {"connected": bool(r["connected"])} for r in rows]

    def decide(self, action: Action, verdict: str, reason: str = "") -> str:
        """A person's decision. Returns the new state, or raises ValueError if it doesn't apply."""
        moves = {
            "approve": ("waiting", "approved"),
            "deny": ("waiting", "denied"),
            "happened": ("unknown", "done"),
            "nothing": ("unknown", "failed"),
            "withdraw": ("approved", "waiting"),
        }
        before, after = moves[verdict]
        said = f"a person said: {verdict}" + (f": {reason}" if reason else "")
        if action.state != before or not self.move(action, after, owner=None, note=said):
            now = self.get(action.id)
            raise ValueError(f"{action.id} is {now.state if now else 'gone'}, not {before}")
        return after

    # -- looks: does a verify rule see what it should? ----------------------------------------------------

    def look_works(self, look: str) -> bool | None:
        """Whether it was seen to work, seen to fail, or never tried."""
        row = self.db.execute("SELECT works FROM looks WHERE id = ?", (look,)).fetchone()
        return bool(row[0]) if row else None

    def record_look(self, look: str, works: bool) -> None:
        with self._write():
            self.db.execute(
                """INSERT INTO looks VALUES (?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET works = excluded.works, at = excluded.at""",
                (look, works, time.time()),
            )

    # -- owners -------------------------------------------------------------------------------------------

    def renew(self, owner: str, seconds: float) -> None:
        now = time.time()
        with self._write():
            self.db.execute(
                "INSERT INTO owners VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET expires = excluded.expires",
                (owner, now + seconds),
            )
            self.db.execute("DELETE FROM owners WHERE expires < ?", (now - 86400,))

    def leave(self, owner: str) -> None:
        with self._write():
            self.db.execute("DELETE FROM owners WHERE id = ?", (owner,))

    def alive(self, owner: str | None) -> bool:
        row = self.db.execute(
            "SELECT 1 FROM owners WHERE id = ? AND expires >= ?", (owner, time.time())
        ).fetchone()
        return row is not None
