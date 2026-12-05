"""Offline key rotation for SI-1's encrypted memory and duel storage."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite

import config
from memory_store import MemoryStore
from secure_storage import (
    ENCRYPTED_PREFIX,
    StorageCipher,
    StorageEncryptionError,
    parse_encryption_key,
)


def _decrypt_with_either_key(
    envelope: bytes,
    old_cipher: StorageCipher,
    new_cipher: StorageCipher,
) -> tuple[bytes, bool]:
    try:
        return old_cipher.decrypt(envelope), False
    except StorageEncryptionError as old_error:
        try:
            return new_cipher.decrypt(envelope), True
        except StorageEncryptionError:
            raise old_error


async def _rotate_envelope_file(
    path: Path,
    old_cipher: StorageCipher,
    new_cipher: StorageCipher,
    timestamp: str,
) -> bool:
    if not path.is_file():
        return False
    original = await asyncio.to_thread(path.read_bytes)
    if original.startswith(ENCRYPTED_PREFIX):
        plaintext, already_rotated = _decrypt_with_either_key(
            original, old_cipher, new_cipher
        )
        if already_rotated:
            return False
    else:
        plaintext = original
    backup_path = path.with_name(
        f"{path.name}.rotation.{timestamp}.enc"
    )
    await MemoryStore._write_bytes(backup_path, old_cipher.encrypt(original))
    await MemoryStore._write_bytes(path, new_cipher.encrypt(plaintext))
    return True


async def _rotate_duel_jsonl(
    path: Path,
    old_cipher: StorageCipher,
    new_cipher: StorageCipher,
    timestamp: str,
) -> bool:
    if not path.is_file():
        return False
    original = await asyncio.to_thread(path.read_bytes)
    new_lines: list[bytes] = []
    changed = False
    for line in original.splitlines():
        if not line:
            continue
        if line.startswith(ENCRYPTED_PREFIX):
            plaintext, already_rotated = _decrypt_with_either_key(
                line, old_cipher, new_cipher
            )
            json.loads(plaintext.decode("utf-8"))
            if already_rotated:
                new_lines.append(line)
                continue
        else:
            plaintext = line
            json.loads(plaintext.decode("utf-8"))
        new_lines.append(new_cipher.encrypt(plaintext))
        changed = True
    if not changed:
        return False
    backup_path = path.with_name(f"{path.name}.rotation.{timestamp}.enc")
    await MemoryStore._write_bytes(backup_path, old_cipher.encrypt(original))
    await MemoryStore._write_bytes(path, b"\n".join(new_lines) + b"\n")
    return True


async def _rotate_duel_database(
    path: Path,
    old_cipher: StorageCipher,
    new_cipher: StorageCipher,
    timestamp: str,
) -> bool:
    if not path.is_file():
        return False
    raw_database = await asyncio.to_thread(path.read_bytes)
    backup_path = path.with_name(f"{path.name}.rotation.{timestamp}.enc")
    await MemoryStore._write_bytes(backup_path, old_cipher.encrypt(raw_database))

    changed = False
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA secure_delete = ON")
        async with db.execute("SELECT id, text, meta FROM duel_log") as cursor:
            rows = await cursor.fetchall()
        for row_id, raw_text, raw_meta in rows:
            text_value, text_changed = _rotate_text_value(
                str(raw_text), old_cipher, new_cipher
            )
            meta_value, meta_changed = _rotate_text_value(
                str(raw_meta), old_cipher, new_cipher
            )
            if text_changed or meta_changed:
                await db.execute(
                    "UPDATE duel_log SET text = ?, meta = ? WHERE id = ?",
                    (text_value, meta_value, row_id),
                )
                changed = True
        await db.commit()
        if changed:
            await db.execute("VACUUM")
    return changed


def _rotate_text_value(
    value: str,
    old_cipher: StorageCipher,
    new_cipher: StorageCipher,
) -> tuple[str, bool]:
    if value.startswith(ENCRYPTED_PREFIX.decode("ascii")):
        plaintext, already_rotated = _decrypt_with_either_key(
            value.encode("ascii"), old_cipher, new_cipher
        )
        if already_rotated:
            return value, False
    else:
        plaintext = value.encode("utf-8")
    return new_cipher.encrypt_text(plaintext.decode("utf-8")), True


async def rotate_storage(
    memory_dir: Path,
    duel_log_path: Path,
    duel_db_path: Path,
    old_cipher: StorageCipher,
    new_cipher: StorageCipher,
) -> dict[str, int]:
    """Re-encrypt existing protected files and SQLite content under a new key."""
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    counts = {"memory_files": 0, "duel_logs": 0, "duel_databases": 0}
    for path in sorted(memory_dir.glob("*.json")) + sorted(memory_dir.glob("*.enc")):
        if await _rotate_envelope_file(path, old_cipher, new_cipher, timestamp):
            counts["memory_files"] += 1
    for path in sorted(duel_log_path.parent.glob("*.enc")):
        if await _rotate_envelope_file(path, old_cipher, new_cipher, timestamp):
            counts["duel_logs"] += 1
    if await _rotate_duel_jsonl(
        duel_log_path, old_cipher, new_cipher, timestamp
    ):
        counts["duel_logs"] += 1
    if await _rotate_duel_database(
        duel_db_path, old_cipher, new_cipher, timestamp
    ):
        counts["duel_databases"] += 1
    return counts


async def _main() -> None:
    old_key = config.STORAGE_ENCRYPTION_KEY
    new_key = os.environ.get("SI1_NEW_ENCRYPTION_KEY")
    if not old_key or not new_key:
        raise ValueError(
            "Set SI1_ENCRYPTION_KEY (current key) and "
            "SI1_NEW_ENCRYPTION_KEY (new key) in the process environment."
        )
    if parse_encryption_key(old_key) == parse_encryption_key(new_key):
        raise ValueError("The new storage key must differ from the current key")
    old_cipher = StorageCipher(old_key)
    new_cipher = StorageCipher(new_key)
    counts = await rotate_storage(
        config.MEMORY_DIR,
        config.DUEL_LOG_FILE,
        config.LOG_DIR / "duellog.db",
        old_cipher,
        new_cipher,
    )
    print(f"Storage key rotation completed: {counts}")


if __name__ == "__main__":
    try:
        asyncio.run(_main())
    except Exception as error:
        print(f"Storage key rotation failed: {error!r}", file=sys.stderr)
        raise SystemExit(1) from error
