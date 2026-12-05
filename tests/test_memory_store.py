from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class TestAtomicMemoryPersistence(unittest.TestCase):
    def test_corrupt_json_is_backed_up_and_not_overwritten(self) -> None:
        from memory_store import MemoryStore
        from models import ArchiveEntry, RuntimeState

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime_path = root / "runtime.json"
            original = b'{"turn": broken'
            runtime_path.write_bytes(original)
            store = MemoryStore(
                runtime_file=runtime_path,
                facts_file=root / "facts.json",
                archive_file=root / "archive.json",
            )

            runtime, facts, archive = asyncio.run(store.load())
            self.assertEqual(runtime.turn, 0)
            self.assertEqual(facts, [])
            self.assertEqual(archive, [])

            backups = list(root.glob("runtime.corrupt.*.json"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), original)

            asyncio.run(store.save(RuntimeState(turn=8), [], [ArchiveEntry("t", "s")]))
            self.assertEqual(runtime_path.read_bytes(), original)
            self.assertTrue((root / "facts.json").exists())
            self.assertTrue((root / "archive.json").exists())

    def test_unreadable_json_remains_write_blocked_if_backup_fails(self) -> None:
        from memory_store import MemoryStore
        from models import ArchiveEntry, RuntimeState

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime_path = root / "runtime.json"
            original = b'{"turn": 4}'
            runtime_path.write_bytes(original)
            store = MemoryStore(
                runtime_file=runtime_path,
                facts_file=root / "facts.json",
                archive_file=root / "archive.json",
            )

            with patch("memory_store.aiofiles.open", side_effect=PermissionError("denied")):
                with patch("memory_store.shutil.copy2", side_effect=OSError("backup denied")):
                    self.assertIsNone(asyncio.run(store._load_json(runtime_path)))

            asyncio.run(store.save(RuntimeState(turn=9), [], [ArchiveEntry("t", "s")]))
            self.assertEqual(runtime_path.read_bytes(), original)

    def test_repaired_memory_file_reloads_and_resumes_saves(self) -> None:
        from memory_store import MemoryStore
        from models import ArchiveEntry, RuntimeState

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime_path = root / "runtime.json"
            runtime_path.write_text("{broken", encoding="utf-8")
            store = MemoryStore(
                runtime_file=runtime_path,
                facts_file=root / "facts.json",
                archive_file=root / "archive.json",
            )

            asyncio.run(store.load())
            self.assertIn(runtime_path, store._unavailable_paths)

            runtime_path.write_text('{"turn": 4}', encoding="utf-8")
            runtime, _facts, _archive = asyncio.run(store.load())
            self.assertEqual(runtime.turn, 4)
            self.assertNotIn(runtime_path, store._unavailable_paths)

            asyncio.run(store.save(RuntimeState(turn=5), [], [ArchiveEntry("t", "s")]))
            self.assertEqual(json.loads(runtime_path.read_text(encoding="utf-8"))["turn"], 5)
    def test_save_replaces_json_and_leaves_no_temp_file(self) -> None:
        from memory_store import MemoryStore
        from models import ArchiveEntry, RuntimeState

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime_path = root / "memory" / "runtime.json"
            facts_path = root / "memory" / "facts.json"
            archive_path = root / "memory" / "archive.json"
            runtime_path.parent.mkdir(parents=True)
            runtime_path.write_text('{"old":true}', encoding="utf-8")
            store = MemoryStore(runtime_path, facts_path, archive_path)

            asyncio.run(store.save(RuntimeState(turn=7), [], [ArchiveEntry("t", "s")]))

            self.assertEqual(json.loads(runtime_path.read_text(encoding="utf-8"))["turn"], 7)
            self.assertEqual(json.loads(facts_path.read_text(encoding="utf-8")), [])
            self.assertEqual(len(json.loads(archive_path.read_text(encoding="utf-8"))), 1)
            self.assertEqual(list(runtime_path.parent.glob(".*.tmp")), [])

    def test_atomic_replace_failure_preserves_old_file_and_is_reported(self) -> None:
        from memory_store import MemoryStore
        from models import ArchiveEntry, RuntimeState

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "runtime.json"
            path.write_text('{"old":true}', encoding="utf-8")

            with patch("memory_store.os.replace", side_effect=OSError("simulated replace failure")):
                with self.assertRaisesRegex(OSError, "simulated replace failure"):
                    asyncio.run(MemoryStore._save_json(path, {"new": True}))

            self.assertEqual(path.read_text(encoding="utf-8"), '{"old":true}')
            self.assertEqual(list(path.parent.glob(".*.tmp")), [])

            invalid_destination = path.parent / "runtime-directory"
            invalid_destination.mkdir()
            store = MemoryStore(
                runtime_file=invalid_destination,
                facts_file=path.parent / "facts.json",
                archive_file=path.parent / "archive.json",
            )
            with self.assertRaisesRegex(OSError, "runtime-directory"):
                asyncio.run(store.save(RuntimeState(), [], [ArchiveEntry("t", "s")]))


if __name__ == "__main__":
    unittest.main()
