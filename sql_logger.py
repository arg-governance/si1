"""SQLite sinks used alongside SI-1's primary JSONL loggers.

The runtime's dual adapters call ``Logger``/``DuelLog`` for one JSONL append
and these classes for one SQLite insert. SQL sinks never write JSONL.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import aiosqlite

import config
from secure_storage import (
    ENCRYPTED_PREFIX,
    StorageCipher,
    StorageKeyUnavailable,
)


# Detail keys whose values are treated as potentially-sensitive content
# (full prompts, context blocks, user-supplied freeform text). When present,
# the value is replaced by a length marker so the log stays small and free
# of accidental PII / IP leaks. Add more keys here as needed.
_REDACT_KEYS: frozenset[str] = frozenset({
    "prompt",
    "system_prompt",
    "context_block",
    "user_input",
    "input",
    "output",
    "proposed",
    "msg",
    "raw",
})


def _redact(detail: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of *detail* with sensitive values replaced by
    a length marker. Non-string values for sensitive keys are also redacted
    because we never want raw model responses or prompts landing in the log.
    """
    out: dict[str, Any] = {}
    for k, v in detail.items():
        if k in _REDACT_KEYS:
            if isinstance(v, str):
                out[k] = f"<redacted len={len(v)}>"
            else:
                out[k] = f"<redacted type={type(v).__name__}>"
        else:
            out[k] = v
    return out


@dataclass
class SQLRunLogEvent:
    """Represents a runtime log event for SQL storage."""
    ts: float
    event: str
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class SQLDuelLogEvent:
    """Represents a duel log event for SQL storage."""
    ts: int
    turn: int
    round: int
    kind: str
    actor: str
    text: str
    meta: dict[str, Any] = field(default_factory=dict)


class SQLLogger:
    """
    Async SQLite sink for execution events.

    JSONL is written by the primary ``Logger`` through the runtime's dual
    adapter. ``log_file`` is retained as the default database location source;
    this class never appends to JSONL itself.
    """

    def __init__(self,
                 log_file: Path = config.RUN_LOG_FILE,
                 db_file: Optional[Path] = None) -> None:
        self.log_file = log_file  # Used only to derive the default database path.
        self.db_file = db_file or (log_file.parent / f"{log_file.stem}.db")
        self._lock = asyncio.Lock()
        self._initialized = False

    async def _initialize_db(self) -> None:
        async with self._lock:
            await self._initialize_db_once()

    async def _initialize_db_once(self) -> None:
        """Initialize the SQLite database with required tables."""
        if self._initialized:
            return

        self.db_file.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.db_file) as db:
            # Create run_log table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS run_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    event TEXT NOT NULL,
                    detail JSON NOT NULL
                )
            """)

            # Create index on timestamp for efficient time-based queries
            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_run_log_ts ON run_log(ts)
            """)

            # Create index on event type for filtering
            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_run_log_event ON run_log(event)
            """)

            await db.commit()

        self._initialized = True

    async def log(self, event: str, **detail: Any) -> None:
        """Insert a redacted execution event into SQLite."""
        # Redact sensitive details
        redacted_detail = _redact(detail)

        # Create log event
        evt = SQLRunLogEvent(
            ts=time.time(),
            event=event,
            detail=redacted_detail,
        )

        await self._append_to_sql(evt)

    async def log_failure(self, event: str, error: BaseException, **detail: Any) -> None:
        """Insert a redacted failure event into SQLite."""
        # Redact sensitive details and add error info
        redacted_detail = _redact({**detail, "error": repr(error)})

        # Create log event
        evt = SQLRunLogEvent(
            ts=time.time(),
            event=event,
            detail=redacted_detail,
        )

        await self._append_to_sql(evt)

    async def _append_to_sql(self, evt: SQLRunLogEvent) -> None:
        """Append event to SQL database."""
        # Ensure database is initialized
        await self._initialize_db()

        # Insert into database
        async with aiosqlite.connect(self.db_file) as db:
            await db.execute(
                """
                INSERT INTO run_log (ts, event, detail)
                VALUES (?, ?, ?)
                """,
                (evt.ts, evt.event, json.dumps(evt.detail, ensure_ascii=False))
            )
            await db.commit()

    async def query_recent_events(self, limit: int = 10) -> list[dict[str, Any]]:
        """Return the newest run-log events from the SQLite database."""
        await self._initialize_db()
        async with aiosqlite.connect(self.db_file) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT * FROM run_log
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ) as cursor:
                rows = await cursor.fetchall()
                return [dict(row) for row in rows]


class SQLDuelLog:
    """Async SQLite sink for duel events.

    The primary ``DuelLog`` owns the JSONL audit stream; this class only
    inserts into SQLite so the runtime dual adapter cannot duplicate lines.
    """

    def __init__(self,
                 log_file: Path = config.DUEL_LOG_FILE,
                 db_file: Optional[Path] = None,
                 encryption_key: str | bytes | None = config.STORAGE_ENCRYPTION_KEY) -> None:
        self.log_file = log_file  # Used only to derive the default database path.
        self.db_file = db_file or (log_file.parent / f"{log_file.stem}.db")
        self.cipher = StorageCipher(encryption_key) if encryption_key else None
        self._lock = asyncio.Lock()
        self._initialized = False

    async def _initialize_db(self) -> None:
        """Initialize the SQLite database with required tables."""
        if self._initialized:
            return

        self.db_file.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.db_file) as db:
            if self.cipher is not None:
                await db.execute("PRAGMA secure_delete = ON")
            # Create duel_log table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS duel_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts INTEGER NOT NULL,
                    turn INTEGER NOT NULL,
                    round INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    text TEXT NOT NULL,
                    meta JSON NOT NULL
                )
            """)

            # Create indexes for common query patterns
            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_duel_log_turn ON duel_log(turn)
            """)

            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_duel_log_kind ON duel_log(kind)
            """)

            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_duel_log_actor ON duel_log(actor)
            """)

            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_duel_log_ts ON duel_log(ts)
            """)

            # Composite index for common turn+kind queries
            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_duel_log_turn_kind ON duel_log(turn, kind)
            """)

            if self.cipher is not None:
                await self._encrypt_existing_rows(db)
            await db.commit()
            if self.cipher is not None:
                await db.execute("VACUUM")

        self._initialized = True

    async def _encrypt_existing_rows(self, db: aiosqlite.Connection) -> None:
        async with db.execute("SELECT id, text, meta FROM duel_log") as cursor:
            rows = await cursor.fetchall()
        updates: list[tuple[str, str, int]] = []
        legacy_rows: list[dict[str, Any]] = []
        for row_id, text, meta in rows:
            stored_text = str(text)
            stored_meta = str(meta)
            legacy = False
            if stored_text.startswith(ENCRYPTED_PREFIX.decode("ascii")):
                self.cipher.decrypt_text(stored_text)
            else:
                stored_text = self.cipher.encrypt_text(stored_text)
                legacy = True
            if stored_meta.startswith(ENCRYPTED_PREFIX.decode("ascii")):
                self.cipher.decrypt_text(stored_meta)
            else:
                stored_meta = self.cipher.encrypt_text(stored_meta)
                legacy = True
            if stored_text != text or stored_meta != meta:
                updates.append((stored_text, stored_meta, row_id))
            if legacy:
                legacy_rows.append({
                    "id": row_id,
                    "text": text,
                    "meta": meta,
                })
        if legacy_rows:
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
            backup = self.db_file.with_name(
                f"{self.db_file.stem}.migration.{timestamp}{self.db_file.suffix}.enc"
            )
            payload = self.cipher.encrypt(
                json.dumps(legacy_rows, ensure_ascii=False).encode("utf-8")
            )
            await asyncio.to_thread(self._write_encrypted_backup, backup, payload)
        for stored_text, stored_meta, row_id in updates:
            await db.execute(
                "UPDATE duel_log SET text = ?, meta = ? WHERE id = ?",
                (stored_text, stored_meta, row_id),
            )

    @staticmethod
    def _write_encrypted_backup(path: Path, payload: bytes) -> None:
        temporary_path: str | None = None
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            descriptor, temporary_path = tempfile.mkstemp(
                prefix=f".{path.name}.",
                suffix=".tmp",
                dir=path.parent,
            )
            with os.fdopen(descriptor, "wb") as target:
                target.write(payload)
                target.flush()
                os.fsync(target.fileno())
            os.replace(temporary_path, path)
            temporary_path = None
        finally:
            if temporary_path is not None:
                try:
                    os.unlink(temporary_path)
                except FileNotFoundError:
                    pass

    def _decode_rows(self, rows: list[aiosqlite.Row]) -> list[dict[str, Any]]:
        decoded = []
        prefix = ENCRYPTED_PREFIX.decode("ascii")
        for row in rows:
            item = dict(row)
            text = str(item["text"])
            meta = str(item["meta"])
            if text.startswith(prefix) or meta.startswith(prefix):
                if self.cipher is None:
                    raise StorageKeyUnavailable(
                        "duel database content is encrypted; configure SI1_ENCRYPTION_KEY"
                    )
                item["text"] = self.cipher.decrypt_text(text)
                item["meta"] = json.loads(self.cipher.decrypt_text(meta))
            else:
                item["meta"] = json.loads(meta)
            decoded.append(item)
        return decoded

    async def record(
        self,
        turn: int,
        round: int,
        kind: str,
        actor: str,
        text: str,
        **meta: Any,
    ) -> None:
        """Insert a duel event into SQLite."""
        # Create duel log entry
        entry = SQLDuelLogEvent(
            ts=int(time.time()),
            turn=turn,
            round=round,
            kind=kind,
            actor=actor,
            text=text or "",
            meta=dict(meta),
        )
        await self._append_to_sql(entry)

    async def _append_to_sql(self, entry: SQLDuelLogEvent) -> None:
        """Append entry to SQL database."""
        # Ensure database is initialized
        await self._initialize_db()

        # Insert into database
        async with aiosqlite.connect(self.db_file) as db:
            if self.cipher is None:
                async with db.execute(
                    """
                    SELECT 1 FROM duel_log
                    WHERE text LIKE 'SI1ENC1:%' OR meta LIKE 'SI1ENC1:%'
                    LIMIT 1
                    """
                ) as cursor:
                    if await cursor.fetchone():
                        raise StorageKeyUnavailable(
                            "duel database content is encrypted; "
                            "configure SI1_ENCRYPTION_KEY"
                        )
            text = entry.text
            meta = json.dumps(entry.meta, ensure_ascii=False)
            if self.cipher is not None:
                text = self.cipher.encrypt_text(text)
                meta = self.cipher.encrypt_text(meta)
            await db.execute(
                """
                INSERT INTO duel_log (ts, turn, round, kind, actor, text, meta)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.ts,
                    entry.turn,
                    entry.round,
                    entry.kind,
                    entry.actor,
                    text,
                    meta,
                )
            )
            await db.commit()

    # Additional query methods for enhanced SQL functionality

    async def query_recent_turns(self, limit: int = 10) -> list[dict[str, Any]]:
        """Query recent duel log entries by turn number."""
        await self._initialize_db()

        async with aiosqlite.connect(self.db_file) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT * FROM duel_log
                ORDER BY turn DESC, round DESC
                LIMIT ?
                """,
                (limit,)
            ) as cursor:
                rows = await cursor.fetchall()
                return self._decode_rows(rows)

    async def query_by_kind(self, kind: str, limit: int = 100) -> list[dict[str, Any]]:
        """Query duel log entries by kind (e.g., 'gate', 'critique')."""
        await self._initialize_db()

        async with aiosqlite.connect(self.db_file) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT * FROM duel_log
                WHERE kind = ?
                ORDER BY turn DESC, round DESC
                LIMIT ?
                """,
                (kind, limit)
            ) as cursor:
                rows = await cursor.fetchall()
                return self._decode_rows(rows)

    async def query_by_turn(self, turn: int) -> list[dict[str, Any]]:
        """Query all duel log entries for a specific turn."""
        await self._initialize_db()

        async with aiosqlite.connect(self.db_file) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT * FROM duel_log
                WHERE turn = ?
                ORDER BY round ASC
                """,
                (turn,)
            ) as cursor:
                rows = await cursor.fetchall()
                return self._decode_rows(rows)

    async def get_turn_summary(self, turn: int) -> dict[str, Any]:
        """Get a summary of events for a specific turn."""
        await self._initialize_db()

        async with aiosqlite.connect(self.db_file) as db:
            # Get counts by kind
            async with db.execute(
                """
                SELECT kind, COUNT(*) as count
                FROM duel_log
                WHERE turn = ?
                GROUP BY kind
                """,
                (turn,)
            ) as cursor:
                kind_counts = {row[0]: row[1] for row in await cursor.fetchall()}

            # Get gate verdict if exists
            async with db.execute(
                """
                SELECT accepted, reason
                FROM duel_log
                WHERE turn = ? AND kind = 'gate'
                ORDER BY round DESC
                LIMIT 1
                """,
                (turn,)
            ) as cursor:
                gate_row = await cursor.fetchone()
                gate_verdict = {
                    "accepted": bool(gate_row[0]) if gate_row else None,
                    "reason": gate_row[1] if gate_row else None
                } if gate_row else None

            return {
                "turn": turn,
                "kind_counts": kind_counts,
                "gate_verdict": gate_verdict
            }