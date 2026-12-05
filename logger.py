from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from dataclasses import dataclass, asdict, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiofiles

import config
import models as M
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
class RunLogEvent:
    ts: float
    event: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, separators=(",", ":"))


class Logger:
    """
    Async append-only JSONL execution logger.

    - log() / log_failure() are awaitable
    - File is opened once per write (aiofiles handles append safely)
    - Serial writes are gated by an asyncio.Lock to avoid interleaving
      when multiple coroutines log concurrently
    - Detail values whose keys match _REDACT_KEYS are replaced with a
      length marker before being written, so the log never embeds full
      prompts, user inputs, or model outputs.
    """

    def __init__(self, log_file: Path = config.RUN_LOG_FILE) -> None:
        self.log_file = log_file
        self._lock = asyncio.Lock()

    async def log(self, event: str, **detail: Any) -> None:
        evt = RunLogEvent(
            ts=time.time(),
            event=event,
            detail=_redact(detail),
        )
        await self._append(evt.to_json())

    async def log_failure(self, event: str, error: BaseException, **detail: Any) -> None:
        evt = RunLogEvent(
            ts=time.time(),
            event=event,
            detail=_redact({**detail, "error": repr(error)}),
        )
        await self._append(evt.to_json())

    async def _append(self, line: str) -> None:
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        async with self._lock:
            async with aiofiles.open(self.log_file, "a", encoding="utf-8") as f:
                await f.write(line + "\n")


class DuelLog:
    """Async content log for the four-phase duel loop.

    Writes to ``config.DUEL_LOG_FILE`` (default: ./logs/duellog.json) using
    JSONL semantics: one JSON object per line, appended in arrival order.
    The file extension is .json but each line is a self-contained record.

    Unlike ``Logger``, this log does NOT redact values. When the storage key is
    configured, each record is authenticated-encrypted at rest; otherwise it
    is plaintext and must be protected by filesystem permissions.

    ``record()`` is the single entry point. Pass:
        - turn:  SI-1 monotonic turn counter (from RuntimeState)
        - round: 0 for the initial draft, 1+ for revise rounds
        - kind:  'draft' | 'critique' | 'mutation' | 'gate' | 'rejection'
        - actor: 'lucifer' | 'obi' | 'runtime'
        - text:  the actual content
        - meta:  any extra metadata (score, elapsed, gate reason, ...)
    """

    def __init__(
        self,
        log_file: Path = config.DUEL_LOG_FILE,
        encryption_key: str | bytes | None = config.STORAGE_ENCRYPTION_KEY,
    ) -> None:
        self.log_file = Path(log_file)
        self._lock = asyncio.Lock()
        self.cipher = StorageCipher(encryption_key) if encryption_key else None
        self._encrypted_ready = False

    async def record(
        self,
        turn: int,
        round: int,
        kind: str,
        actor: str,
        text: str,
        **meta: Any,
    ) -> None:
        entry = M.DuelLogEntry(
            ts=int(time.time()),
            turn=turn,
            round=round,
            kind=kind,
            actor=actor,
            text=text or "",
            meta=dict(meta),
        )
        line = json.dumps(entry.to_dict(), ensure_ascii=False, separators=(",", ":"))
        await self._append(line)

    async def _append(self, line: str) -> None:
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        async with self._lock:
            if self.cipher is not None:
                await asyncio.to_thread(self._migrate_plaintext_log)
                line = self.cipher.encrypt_text(line)
            elif self.log_file.exists():
                existing = await asyncio.to_thread(self.log_file.read_bytes)
                if any(
                    entry.startswith(ENCRYPTED_PREFIX)
                    for entry in existing.splitlines()
                ):
                    raise StorageKeyUnavailable(
                        "duel log is encrypted; configure SI1_ENCRYPTION_KEY"
                    )
            async with aiofiles.open(self.log_file, "a", encoding="utf-8") as f:
                await f.write(line + "\n")

    def _migrate_plaintext_log(self) -> None:
        if self._encrypted_ready:
            return
        if not self.log_file.exists():
            self._encrypted_ready = True
            return

        raw = self.log_file.read_bytes()
        lines = [line for line in raw.splitlines() if line]
        encrypted_lines: list[bytes] = []
        needs_migration = False
        for line in lines:
            if line.startswith(ENCRYPTED_PREFIX):
                self.cipher.decrypt(line)
                encrypted_lines.append(line)
            else:
                json.loads(line.decode("utf-8"))
                encrypted_lines.append(self.cipher.encrypt(line))
                needs_migration = True
        if needs_migration:
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
            backup = self.log_file.with_name(
                f"{self.log_file.stem}.migration.{timestamp}{self.log_file.suffix}.enc"
            )
            self._atomic_write(backup, self.cipher.encrypt(raw))
            self._atomic_write(self.log_file, b"\n".join(encrypted_lines) + b"\n")
        self._encrypted_ready = True

    @staticmethod
    def _atomic_write(path: Path, payload: bytes) -> None:
        temporary_path: str | None = None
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

    async def read_entries(self) -> list[dict[str, Any]]:
        """Read duel entries, decrypting them only when the matching key is set."""
        if not self.log_file.exists():
            return []
        async with self._lock:
            if self.cipher is not None:
                await asyncio.to_thread(self._migrate_plaintext_log)
            lines = await asyncio.to_thread(self.log_file.read_bytes)
        entries: list[dict[str, Any]] = []
        for line in lines.splitlines():
            if not line:
                continue
            if line.startswith(ENCRYPTED_PREFIX):
                if self.cipher is None:
                    raise StorageKeyUnavailable(
                        "duel log is encrypted; configure SI1_ENCRYPTION_KEY"
                    )
                line = self.cipher.decrypt(line)
            entries.append(json.loads(line.decode("utf-8")))
        return entries