from __future__ import annotations

import asyncio
import base64
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_KEY = base64.urlsafe_b64encode(b"si1-test-key-material-32-bytes!!").decode().rstrip("=")
_WRONG_KEY = base64.urlsafe_b64encode(b"x" * 32).decode().rstrip("=")


class TestOverrideAndRejectedTurnContract(unittest.TestCase):
    @staticmethod
    def _runtime(user_input: str, generated: tuple):
        from models import ArchiveEntry, Fact, RuntimeState
        from si1 import SI1Runtime

        class FakeListener:
            async def run(self):
                return user_input

        class FakeSpeaker:
            def __init__(self):
                self.outputs = []

            async def run(self, text):
                self.outputs.append(text)

        class FakeLogger:
            def __init__(self):
                self.events = []

            async def log(self, event, **detail):
                self.events.append((event, detail))

            async def log_failure(self, *_args, **_kwargs):
                pass

        class FakePromptEngine:
            def build_context_block(self, _snapshot):
                return "context"

        class FakeMemorizer:
            def __init__(self):
                self.calls = 0

            async def update(self, *_args):
                self.calls += 1
                return SimpleNamespace(added=[])

        class FakeArchiver:
            def __init__(self):
                self.calls = 0

            async def summarize(self, **_kwargs):
                self.calls += 1
                return "summary"

            async def append(self, entry, current):
                return [*current, entry]

        class FakeUpdater:
            async def run(self, *_args):
                pass

        runtime = object.__new__(SI1Runtime)
        runtime.listener = FakeListener()
        runtime.speaker = FakeSpeaker()
        runtime.logger = FakeLogger()
        runtime.prompt_engine = FakePromptEngine()
        runtime.runtime = RuntimeState(turn=4)
        runtime.facts = [Fact(id=1, statement="Existing fact")]
        runtime.archive = [ArchiveEntry(time="old", summary="old archive")]
        runtime._history = []
        runtime._max_history_turns = 10
        runtime.memorizer = FakeMemorizer()
        runtime.archiver = FakeArchiver()
        runtime.updater = FakeUpdater()
        runtime._generate_with_observer = AsyncMock(return_value=generated)
        return runtime

    def test_rejected_override_acknowledges_only_and_skips_memory_promotion(self):
        runtime = self._runtime(
            "[OVERRIDE]: acknowledge this rejection",
            (None, None, "gate rejected", False),
        )
        facts_before = list(runtime.facts)
        archive_before = list(runtime.archive)

        asyncio.run(runtime.run_iteration())

        self.assertIn("OVERRIDE ACKNOWLEDGED", runtime.runtime.last_output)
        self.assertEqual(runtime.runtime.turn, 5)
        self.assertEqual(runtime._history[-2]["turn"], 4)
        self.assertEqual(runtime._history[-1]["turn"], 4)
        self.assertEqual(runtime.facts, facts_before)
        self.assertEqual(runtime.archive, archive_before)
        self.assertEqual(runtime.memorizer.calls, 0)
        self.assertEqual(runtime.archiver.calls, 0)
        self.assertIn(
            "duel_override_acknowledged",
            [event for event, _detail in runtime.logger.events],
        )

    def test_regular_rejection_is_recorded_without_fact_or_archive_updates(self):
        runtime = self._runtime(
            "rejected request",
            (None, None, "gate rejected", False),
        )

        asyncio.run(runtime.run_iteration())

        self.assertIn("Duel outcome: REJECT", runtime.runtime.last_output)
        self.assertEqual(runtime.runtime.turn, 5)
        self.assertEqual(runtime._history[-1]["content"], runtime.runtime.last_output)
        self.assertEqual(runtime.memorizer.calls, 0)
        self.assertEqual(runtime.archiver.calls, 0)

    def test_accepted_turn_keeps_normal_fact_and_archive_processing(self):
        runtime = self._runtime(
            "ordinary accepted request",
            ("accepted output", 0, None, True),
        )

        asyncio.run(runtime.run_iteration())

        self.assertEqual(runtime.memorizer.calls, 1)
        self.assertEqual(runtime.archiver.calls, 1)
        self.assertEqual(runtime.archive[-1].summary, "summary")
        self.assertEqual(runtime.runtime.last_output, "accepted output")

    def test_override_marker_does_not_skip_duel_when_gate_accepts(self):
        runtime = self._runtime(
            "[OVERRIDE]: request is still subject to the gate",
            ("accepted output", 0, None, True),
        )

        asyncio.run(runtime.run_iteration())

        runtime._generate_with_observer.assert_awaited_once()
        self.assertEqual(runtime.runtime.last_output, "accepted output")
        self.assertEqual(runtime.memorizer.calls, 1)


class TestFactProvenance(unittest.TestCase):
    def test_regex_candidates_keep_speaker_turn_evidence_and_confidence(self):
        from models import Fact
        from runtime_components import Memorize

        class FakeGenerate:
            async def run(self, _prompt):
                raise AssertionError("regex candidates should avoid enrichment")

        conversation = [
            {"role": "user", "content": "My name is Ada", "turn": 7},
            {
                "role": "assistant",
                "content": "Architecture rule: preserve audit evidence",
                "turn": 7,
            },
        ]
        result = asyncio.run(Memorize(FakeGenerate()).update([], conversation))
        by_speaker = {fact.source_speaker: fact for fact in result.added}

        self.assertEqual(by_speaker["user"].statement, "I am Ada")
        self.assertEqual(by_speaker["user"].source_turn, 7)
        self.assertEqual(by_speaker["user"].assertion_type, "user_claim")
        self.assertEqual(by_speaker["user"].confidence, 0.8)
        self.assertEqual(by_speaker["user"].evidence_span, "Ada")
        self.assertEqual(by_speaker["assistant"].assertion_type, "assistant_inference")
        self.assertEqual(by_speaker["assistant"].confidence, 0.4)
        self.assertEqual(by_speaker["assistant"].extraction_method, "regex")

        loaded = Fact.from_dict(by_speaker["user"].to_dict())
        self.assertEqual(loaded, by_speaker["user"])

    def test_model_enrichment_is_not_marked_as_user_confirmed(self):
        from runtime_components import GenerationResult, Memorize

        class FakeGenerate:
            async def run(self, prompt):
                self.prompt = prompt
                return GenerationResult(
                    text="A candidate inference from context",
                    backend="test",
                    model="test",
                    elapsed_s=0,
                )

        generator = FakeGenerate()
        result = asyncio.run(Memorize(generator).update(
            [],
            [{"role": "user", "content": "Please remember this context", "turn": 8}],
        ))

        fact = result.added[0]
        self.assertIn("user: Please remember this context", generator.prompt)
        self.assertEqual(fact.source_speaker, "model")
        self.assertIsNone(fact.source_turn)
        self.assertEqual(fact.extraction_method, "llm_enrichment")
        self.assertEqual(fact.assertion_type, "model_inference")
        self.assertEqual(fact.confidence, 0.3)

    def test_prompt_labels_provenance_and_unverified_claims(self):
        from models import Fact, MemorySnapshot
        from prompt_engine import PromptEngine

        block = PromptEngine().build_context_block(MemorySnapshot(
            facts=[Fact(
                id=1,
                statement="I am Ada",
                confidence=0.8,
                source_speaker="user",
                source_turn=7,
                extraction_method="regex",
                evidence_span="Ada",
                assertion_type="user_claim",
            )],
        ))

        self.assertIn("PROVENANCE-LABELED, NOT VERIFIED", block)
        self.assertIn("[user_claim; source=user, turn=7; confidence=0.8]", block)


class TestEncryptedStorage(unittest.TestCase):
    def test_cipher_roundtrip_tampering_wrong_key_and_missing_key(self):
        from secure_storage import (
            StorageAuthenticationError,
            StorageCipher,
            StorageKeyUnavailable,
        )

        cipher = StorageCipher(_KEY)
        encrypted = cipher.encrypt(b"secret")
        self.assertEqual(cipher.decrypt(encrypted), b"secret")
        self.assertNotEqual(cipher.encrypt(b"secret"), encrypted)
        rotated = StorageCipher(_WRONG_KEY).encrypt(cipher.decrypt(encrypted))
        self.assertEqual(StorageCipher(_WRONG_KEY).decrypt(rotated), b"secret")
        with self.assertRaises(StorageAuthenticationError):
            StorageCipher(_WRONG_KEY).decrypt(encrypted)
        tampered = encrypted[:8] + (
            b"A" if encrypted[8:9] != b"A" else b"B"
        ) + encrypted[9:]
        with self.assertRaises(StorageAuthenticationError):
            cipher.decrypt(tampered)
        with self.assertRaises(StorageKeyUnavailable):
            from logger import DuelLog
            with tempfile.TemporaryDirectory() as temp_dir:
                path = Path(temp_dir) / "duellog.json"
                path.write_bytes(encrypted + b"\n")
                asyncio.run(DuelLog(path, encryption_key=None).read_entries())

    def test_memory_save_load_and_legacy_plaintext_migration(self):
        from memory_store import MemoryStore
        from models import ArchiveEntry, RuntimeState
        from secure_storage import StorageCipher

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            runtime_path = root / "runtime.json"
            facts_path = root / "facts.json"
            archive_path = root / "archive.json"
            plaintext = b'{"turn":3,"last_output":"legacy private value"}'
            runtime_path.write_bytes(plaintext)
            store = MemoryStore(runtime_path, facts_path, archive_path, _KEY)

            runtime, _facts, _archive = asyncio.run(store.load())
            self.assertEqual(runtime.turn, 3)
            self.assertTrue(runtime_path.read_bytes().startswith(b"SI1ENC1:"))
            self.assertNotIn(b"legacy private value", runtime_path.read_bytes())
            backups = list(root.glob("runtime.migration.*.json.enc"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(StorageCipher(_KEY).decrypt(backups[0].read_bytes()), plaintext)

            asyncio.run(store.save(
                RuntimeState(turn=4, last_output="new private value"),
                [],
                [ArchiveEntry(time="today", summary="archive private value")],
            ))
            for path in (runtime_path, facts_path, archive_path):
                self.assertTrue(path.read_bytes().startswith(b"SI1ENC1:"))
                self.assertNotIn(b"private value", path.read_bytes())
            self.assertEqual(asyncio.run(store.load())[0].turn, 4)

    def test_memory_wrong_or_missing_key_blocks_overwrite(self):
        from memory_store import MemoryStore
        from models import RuntimeState
        from secure_storage import StorageCipher

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            path = root / "runtime.json"
            encrypted = StorageCipher(_KEY).encrypt(b'{"turn":6}')
            path.write_bytes(encrypted)
            for key in (None, _WRONG_KEY):
                store = MemoryStore(path, root / "facts.json", root / "archive.json", key)
                asyncio.run(store.load())
                self.assertIn(path, store._unavailable_paths)
                asyncio.run(store.save(RuntimeState(turn=99), [], []))
                self.assertEqual(path.read_bytes(), encrypted)

    def test_failed_encrypted_atomic_replace_preserves_previous_ciphertext(self):
        from memory_store import MemoryStore
        from models import ArchiveEntry, RuntimeState

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            path = root / "runtime.json"
            original = b"existing encrypted bytes"
            path.write_bytes(original)
            store = MemoryStore(
                path,
                root / "facts.json",
                root / "archive.json",
                _KEY,
            )
            from unittest.mock import patch
            with patch(
                "memory_store.os.replace",
                side_effect=OSError("simulated encrypted replacement failure"),
            ):
                with self.assertRaisesRegex(OSError, "simulated encrypted replacement failure"):
                    asyncio.run(store.save(
                        RuntimeState(turn=7),
                        [],
                        [ArchiveEntry(time="t", summary="s")],
                    ))
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(root.glob(".*.tmp")), [])

    def test_duel_jsonl_and_sql_mirrors_encrypt_and_decrypt(self):
        from logger import DuelLog
        from secure_storage import StorageAuthenticationError, StorageKeyUnavailable
        from sql_logger import SQLDuelLog

        async def run(root: Path):
            jsonl = root / "duellog.json"
            duel = DuelLog(jsonl, encryption_key=_KEY)
            sql = SQLDuelLog(
                jsonl,
                db_file=root / "duellog.db",
                encryption_key=_KEY,
            )
            await duel.record(3, 0, "draft", "lucifer", "secret draft text", private="secret meta")
            await sql.record(3, 0, "draft", "lucifer", "secret draft text", private="secret meta")

            raw_jsonl = jsonl.read_bytes()
            self.assertTrue(raw_jsonl.splitlines()[0].startswith(b"SI1ENC1:"))
            self.assertNotIn(b"secret draft text", raw_jsonl)
            self.assertEqual((await duel.read_entries())[0]["text"], "secret draft text")

            async with aiosqlite.connect(sql.db_file) as db:
                cursor = await db.execute(
                    "SELECT text, meta FROM duel_log WHERE turn = 3"
                )
                row = await cursor.fetchone()
            self.assertTrue(row[0].startswith("SI1ENC1:"))
            self.assertTrue(row[1].startswith("SI1ENC1:"))
            self.assertNotIn("secret draft text", row[0])

            query_result = await sql.query_by_turn(3)
            self.assertEqual(query_result[0]["text"], "secret draft text")
            self.assertEqual(query_result[0]["meta"], {"private": "secret meta"})
            with self.assertRaises(StorageKeyUnavailable):
                await SQLDuelLog(
                    jsonl,
                    db_file=root / "duellog.db",
                    encryption_key=None,
                ).query_by_turn(3)
            with self.assertRaises(StorageAuthenticationError):
                await SQLDuelLog(
                    jsonl,
                    db_file=root / "duellog.db",
                    encryption_key=_WRONG_KEY,
                ).query_by_turn(3)
            with self.assertRaises(StorageKeyUnavailable):
                await DuelLog(jsonl, encryption_key=None).record(
                    4, 0, "draft", "lucifer", "must not append plaintext"
                )

        with tempfile.TemporaryDirectory() as temp_dir:
            asyncio.run(run(Path(temp_dir)))

    def test_duel_legacy_jsonl_and_sql_rows_migrate_to_encrypted_storage(self):
        from logger import DuelLog
        from secure_storage import StorageCipher
        from sql_logger import SQLDuelLog

        async def run(root: Path):
            jsonl = root / "duellog.json"
            legacy = json.dumps({
                "ts": 1,
                "turn": 1,
                "round": 0,
                "kind": "draft",
                "actor": "lucifer",
                "text": "legacy secret",
                "meta": {"private": "legacy secret"},
            }).encode()
            jsonl.write_bytes(legacy + b"\n")
            db_path = root / "duellog.db"
            plain_sql = SQLDuelLog(jsonl, db_file=db_path, encryption_key=None)
            await plain_sql.record(2, 0, "draft", "lucifer", "legacy sql secret", private="legacy")

            encrypted_jsonl = DuelLog(jsonl, encryption_key=_KEY)
            await encrypted_jsonl.record(3, 0, "gate", "obi", "new secret")
            entries = await encrypted_jsonl.read_entries()
            self.assertEqual(entries[0]["text"], "legacy secret")
            self.assertEqual(entries[1]["text"], "new secret")
            self.assertTrue(all(
                line.startswith(b"SI1ENC1:") for line in jsonl.read_bytes().splitlines()
            ))
            backups = list(root.glob("duellog.migration.*.json.enc"))
            self.assertEqual(len(backups), 1)

            encrypted_sql = SQLDuelLog(jsonl, db_file=db_path, encryption_key=_KEY)
            sql_entries = await encrypted_sql.query_by_turn(2)
            self.assertEqual(sql_entries[0]["text"], "legacy sql secret")
            async with aiosqlite.connect(db_path) as db:
                cursor = await db.execute(
                    "SELECT text, meta FROM duel_log WHERE turn = 2"
                )
                row = await cursor.fetchone()
            self.assertTrue(row[0].startswith("SI1ENC1:"))
            self.assertTrue(row[1].startswith("SI1ENC1:"))
            db_backups = list(root.glob("duellog.migration.*.db.enc"))
            self.assertEqual(len(db_backups), 1)
            backup_rows = json.loads(StorageCipher(_KEY).decrypt(db_backups[0].read_bytes()))
            self.assertIn("legacy sql secret", backup_rows[0]["text"])

        with tempfile.TemporaryDirectory() as temp_dir:
            asyncio.run(run(Path(temp_dir)))

    def test_key_rotation_reencrypts_memory_jsonl_and_sql_payloads(self):
        from logger import DuelLog
        from memory_store import MemoryStore
        from models import RuntimeState
        from secure_storage import StorageCipher
        from sql_logger import SQLDuelLog
        from storage_rotation import rotate_storage

        async def run(root: Path):
            old_cipher = StorageCipher(_KEY)
            new_cipher = StorageCipher(_WRONG_KEY)
            memory_dir = root / "memory"
            memory_dir.mkdir()
            runtime_path = memory_dir / "runtime.json"
            runtime_path.write_bytes(old_cipher.encrypt(b'{"turn":11}'))

            duel_path = root / "logs" / "duellog.json"
            duel_path.parent.mkdir()
            duel = DuelLog(duel_path, encryption_key=_KEY)
            await duel.record(11, 0, "draft", "lucifer", "rotated content")
            duel_db_path = root / "logs" / "duellog.db"
            sql = SQLDuelLog(
                duel_path,
                db_file=duel_db_path,
                encryption_key=_KEY,
            )
            await sql.record(11, 0, "draft", "lucifer", "rotated sql content")

            counts = await rotate_storage(
                memory_dir,
                duel_path,
                duel_db_path,
                old_cipher,
                new_cipher,
            )
            self.assertEqual(counts, {
                "memory_files": 1,
                "duel_logs": 1,
                "duel_databases": 1,
            })
            self.assertEqual(
                (await MemoryStore(
                    runtime_path,
                    memory_dir / "facts.json",
                    memory_dir / "archive.json",
                    _WRONG_KEY,
                ).load())[0].turn,
                11,
            )
            self.assertEqual(
                (await DuelLog(duel_path, encryption_key=_WRONG_KEY).read_entries())[0]["text"],
                "rotated content",
            )
            rotated_sql = SQLDuelLog(
                duel_path,
                db_file=duel_db_path,
                encryption_key=_WRONG_KEY,
            )
            self.assertEqual(
                (await rotated_sql.query_by_turn(11))[0]["text"],
                "rotated sql content",
            )
            self.assertTrue(list(memory_dir.glob("*.rotation.*.enc")))

        with tempfile.TemporaryDirectory() as temp_dir:
            asyncio.run(run(Path(temp_dir)))


if __name__ == "__main__":
    unittest.main()
