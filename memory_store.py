from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiofiles

import config
from models import ArchiveEntry, Fact, RuntimeState
from secure_storage import (
    ENCRYPTED_PREFIX,
    StorageCipher,
    StorageEncryptionError,
    StorageKeyUnavailable,
)


class MemoryStore:
    """Async JSON persistence for runtime state, facts, and archive.

    Each file is replaced atomically. If a file cannot be loaded, it is backed
    up when possible and excluded from subsequent saves by this store instance.
    A later successful load clears the write block for that file.
    """

    def __init__(
        self,
        runtime_file: Path = config.RUNTIME_FILE,
        facts_file: Path = config.FACTS_FILE,
        archive_file: Path = config.ARCHIVE_FILE,
        encryption_key: str | bytes | None = config.STORAGE_ENCRYPTION_KEY,
    ) -> None:
        self.runtime_file = Path(runtime_file)
        self.facts_file = Path(facts_file)
        self.archive_file = Path(archive_file)
        self._unavailable_paths: dict[Path, str] = {}
        self.cipher = StorageCipher(encryption_key) if encryption_key else None

    async def load(self) -> tuple[RuntimeState, list[Fact], list[ArchiveEntry]]:
        results = await asyncio.gather(
            self._load_json(self.runtime_file),
            self._load_json(self.facts_file),
            self._load_json(self.archive_file),
            return_exceptions=True,
        )
        runtime_raw, facts_raw, archive_raw = (
            result if not isinstance(result, BaseException) else None
            for result in results
        )
        load_errors = [
            f"{path}: {result!r}"
            for path, result in zip(
                (self.runtime_file, self.facts_file, self.archive_file),
                results,
            )
            if isinstance(result, BaseException)
        ]
        if load_errors:
            print(f"[MEMORY STORE WARNING] Load errors: {'; '.join(load_errors)}")
        return (
            RuntimeState.from_dict(runtime_raw),
            self._parse_facts(facts_raw),
            self._parse_archive(archive_raw),
        )

    async def save(
        self,
        runtime: RuntimeState,
        facts: list[Fact],
        archive: list[ArchiveEntry],
    ) -> None:
        paths = (self.runtime_file, self.facts_file, self.archive_file)
        payloads = (
            runtime.to_dict(),
            [fact.to_dict() for fact in facts],
            [entry.to_dict() for entry in archive],
        )
        blocked = [path for path in paths if path in self._unavailable_paths]
        if blocked:
            detail = "; ".join(
                f"{path}: {self._unavailable_paths[path]}" for path in blocked
            )
            print(
                "[MEMORY STORE WARNING] Skipping writes to files that failed "
                f"to load: {detail}"
            )

        writable = [
            (path, payload)
            for path, payload in zip(paths, payloads)
            if path not in self._unavailable_paths
        ]
        results = await asyncio.gather(
            *(
                self._save_json(path, payload, cipher=self.cipher)
                for path, payload in writable
            ),
            return_exceptions=True,
        )
        failures = [
            (path, result)
            for (path, _), result in zip(writable, results)
            if isinstance(result, BaseException)
        ]
        if failures:
            detail = "; ".join(f"{path}: {error!r}" for path, error in failures)
            raise OSError(f"Failed to persist SI-1 memory file(s): {detail}")

    async def _load_json(self, path: Path) -> Any:
        try:
            async with aiofiles.open(path, "rb") as source:
                raw = await source.read()
            encrypted = raw.startswith(ENCRYPTED_PREFIX)
            if encrypted:
                if self.cipher is None:
                    raise StorageKeyUnavailable(
                        f"{path} is encrypted; configure SI1_ENCRYPTION_KEY"
                    )
                raw = self.cipher.decrypt(raw)
            text = raw.decode("utf-8")
            if not text.strip():
                raise json.JSONDecodeError("empty JSON file", text, 0)
            data = json.loads(text)
            if self.cipher is not None and not encrypted:
                timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
                backup_path = path.with_name(
                    f"{path.stem}.migration.{timestamp}{path.suffix}.enc"
                )
                await self._write_bytes(backup_path, self.cipher.encrypt(raw))
                await self._write_bytes(path, self.cipher.encrypt(raw))
            self._unavailable_paths.pop(path, None)
            return data
        except FileNotFoundError:
            self._unavailable_paths.pop(path, None)
            return None
        except (json.JSONDecodeError, OSError, UnicodeError, StorageEncryptionError) as error:
            self._unavailable_paths[path] = repr(error)
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
            if isinstance(error, StorageEncryptionError):
                backup_status = "original ciphertext left untouched"
            else:
                label = (
                    "corrupt"
                    if isinstance(error, (json.JSONDecodeError, UnicodeError))
                    else "unreadable"
                )
                backup_suffix = f"{path.suffix}.enc" if self.cipher else path.suffix
                backup_path = path.with_name(
                    f"{path.stem}.{label}.{timestamp}{backup_suffix}"
                )
                try:
                    if self.cipher is not None:
                        raw = await asyncio.to_thread(path.read_bytes)
                        await self._write_bytes(backup_path, self.cipher.encrypt(raw))
                    else:
                        shutil.copy2(path, backup_path)
                    backup_status = f"backup preserved at {backup_path}"
                except OSError as backup_error:
                    backup_status = (
                        f"original left in place; backup failed: {backup_error!r}"
                    )
            print(
                f"[MEMORY STORE WARNING] Could not load {path}: {error!r}; "
                "writes to this file are blocked until a successful reload; "
                f"{backup_status}"
            )
            return None

    @staticmethod
    async def _save_json(
        path: Path,
        data: Any,
        *,
        compact: bool = True,
        cipher: StorageCipher | None = None,
    ) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            try:
                previous = await asyncio.to_thread(path.read_bytes)
            except FileNotFoundError:
                previous = b""
            if previous.startswith(ENCRYPTED_PREFIX):
                if cipher is None:
                    raise StorageKeyUnavailable(
                        f"{path} is encrypted; configure SI1_ENCRYPTION_KEY"
                    )
                cipher.decrypt(previous)
        payload = (
            json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            if compact
            else json.dumps(data, ensure_ascii=False, indent=2)
        )
        raw = payload.encode("utf-8")
        if cipher is not None:
            raw = cipher.encrypt(raw)
        await MemoryStore._write_bytes(path, raw)

    @staticmethod
    async def _write_bytes(path: Path, payload: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        def atomic_write() -> None:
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
                try:
                    directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                except (AttributeError, OSError):
                    return
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            finally:
                if temporary_path is not None:
                    try:
                        os.unlink(temporary_path)
                    except FileNotFoundError:
                        pass

        await asyncio.to_thread(atomic_write)

    @staticmethod
    def _parse_facts(raw: Any) -> list[Fact]:
        if not isinstance(raw, list):
            return []
        return [Fact.from_dict(item) for item in raw if isinstance(item, dict)]

    @staticmethod
    def _parse_archive(raw: Any) -> list[ArchiveEntry]:
        if not isinstance(raw, list):
            return []
        return [ArchiveEntry.from_dict(item) for item in raw if isinstance(item, dict)]
