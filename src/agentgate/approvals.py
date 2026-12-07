"""Human-in-the-loop approvals, persisted in SQLite.

The flow is stateless from the agent's point of view:

1. The agent calls a tool that needs approval. The gateway records a *pending* request and
   returns its id instead of executing the call.
2. A human approves or denies it out of band (``agentgate approvals approve <id>``).
3. The agent calls the tool again with the same arguments. The gateway finds the approved
   request and executes the call once. The approval is then marked consumed.

An approval is bound to a hash of the exact arguments. Approving "delete order 42" does not
authorize "delete order 43", and an approval cannot be used twice.

SQLite lets the gateway process (often an MCP stdio subprocess) and the approver's CLI share
state without running a separate service.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any


class Status(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    CONSUMED = "consumed"


@dataclass(frozen=True)
class Approval:
    id: str
    tool: str
    role: str
    args_hash: str
    args_preview: str
    status: Status
    created_at: float
    expires_at: float
    decided_by: str | None = None
    reason: str | None = None

    def expired(self, now: float) -> bool:
        return now >= self.expires_at


def args_hash(tool: str, args: dict[str, Any]) -> str:
    canonical = json.dumps({"tool": tool, "args": args}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS approvals (
    id           TEXT PRIMARY KEY,
    tool         TEXT NOT NULL,
    role         TEXT NOT NULL,
    args_hash    TEXT NOT NULL,
    args_preview TEXT NOT NULL,
    status       TEXT NOT NULL,
    created_at   REAL NOT NULL,
    expires_at   REAL NOT NULL,
    decided_by   TEXT,
    reason       TEXT
);
CREATE INDEX IF NOT EXISTS approvals_lookup ON approvals (tool, role, args_hash, status);
"""


class ApprovalStore:
    def __init__(self, path: str | Path, clock: Callable[[], float] = time.time) -> None:
        self._path = str(path)
        self._clock = clock
        if self._path != ":memory:":
            Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        else:
            # A single shared connection; ":memory:" databases are per connection.
            self._memory_conn = sqlite3.connect(":memory:", check_same_thread=False)
        # executescript() manages its own transaction, so it runs outside _conn().
        if self._path == ":memory:":
            self._memory_conn.executescript(_SCHEMA)
        else:
            conn = sqlite3.connect(self._path, timeout=10)
            try:
                conn.executescript(_SCHEMA)
            finally:
                conn.close()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        if self._path == ":memory:":
            conn = self._memory_conn
            with conn:
                yield conn
            return
        conn = sqlite3.connect(self._path, timeout=10, isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    @staticmethod
    def _row(row: tuple[Any, ...]) -> Approval:
        return Approval(*row[:5], Status(row[5]), *row[6:])

    _COLUMNS = ", ".join(
        (
            "id",
            "tool",
            "role",
            "args_hash",
            "args_preview",
            "status",
            "created_at",
            "expires_at",
            "decided_by",
            "reason",
        )
    )

    def request(
        self, tool: str, role: str, digest: str, preview: str, ttl_seconds: int
    ) -> Approval:
        """Create a pending request, or return the live one for the same call.

        A denial also counts as live: retrying a call a human rejected returns the denial
        (until it expires) instead of opening a fresh request, so an agent cannot wear the
        approver down by asking again.
        """
        now = self._clock()
        with self._conn() as conn:
            row = conn.execute(
                f"SELECT {self._COLUMNS} FROM approvals WHERE tool=? AND role=? AND args_hash=? "
                "AND status IN ('pending','approved','denied') AND expires_at>? "
                "ORDER BY created_at DESC LIMIT 1",
                (tool, role, digest, now),
            ).fetchone()
            if row:
                return self._row(row)
            approval = Approval(
                id=uuid.uuid4().hex[:12],
                tool=tool,
                role=role,
                args_hash=digest,
                args_preview=preview,
                status=Status.PENDING,
                created_at=now,
                expires_at=now + ttl_seconds,
            )
            conn.execute(
                f"INSERT INTO approvals ({self._COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    approval.id,
                    tool,
                    role,
                    digest,
                    preview,
                    approval.status.value,
                    approval.created_at,
                    approval.expires_at,
                    None,
                    None,
                ),
            )
            return approval

    def consume(self, tool: str, role: str, digest: str) -> Approval | None:
        """Atomically take an approved, unexpired approval for exactly this call."""
        now = self._clock()
        with self._conn() as conn:
            row = conn.execute(
                f"SELECT {self._COLUMNS} FROM approvals WHERE tool=? AND role=? AND args_hash=? "
                "AND status='approved' AND expires_at>? ORDER BY created_at LIMIT 1",
                (tool, role, digest, now),
            ).fetchone()
            if not row:
                return None
            conn.execute("UPDATE approvals SET status='consumed' WHERE id=?", (row[0],))
            return self._row(row)

    def decide(self, approval_id: str, approve: bool, by: str, reason: str = "") -> Approval:
        now = self._clock()
        with self._conn() as conn:
            row = conn.execute(
                f"SELECT {self._COLUMNS} FROM approvals WHERE id=?", (approval_id,)
            ).fetchone()
            if not row:
                raise KeyError(f"no approval {approval_id!r}")
            current = self._row(row)
            if current.status is not Status.PENDING:
                raise ValueError(f"approval {approval_id} is already {current.status.value}")
            if current.expired(now):
                raise ValueError(f"approval {approval_id} has expired")
            status = Status.APPROVED if approve else Status.DENIED
            conn.execute(
                "UPDATE approvals SET status=?, decided_by=?, reason=? WHERE id=?",
                (status.value, by, reason or None, approval_id),
            )
        return self.get(approval_id)

    def get(self, approval_id: str) -> Approval:
        with self._conn() as conn:
            row = conn.execute(
                f"SELECT {self._COLUMNS} FROM approvals WHERE id=?", (approval_id,)
            ).fetchone()
        if not row:
            raise KeyError(f"no approval {approval_id!r}")
        return self._row(row)

    def list(self, status: Status | None = None) -> list[Approval]:
        query = f"SELECT {self._COLUMNS} FROM approvals"
        params: tuple[Any, ...] = ()
        if status is not None:
            query += " WHERE status=?"
            params = (status.value,)
        with self._conn() as conn:
            rows = conn.execute(query + " ORDER BY created_at DESC", params).fetchall()
        return [self._row(r) for r in rows]

    async def wait_for_decision(
        self, approval_id: str, timeout: float, poll_interval: float = 0.5
    ) -> Approval:
        """Poll until the request leaves ``pending`` or ``timeout`` elapses."""
        deadline = time.monotonic() + timeout
        while True:
            approval = self.get(approval_id)
            if approval.status is not Status.PENDING or time.monotonic() >= deadline:
                return approval
            await asyncio.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))
