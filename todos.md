# SI-1 Development Todos

Prioritized implementation and follow-up list, ordered by runtime correctness and data-integrity risk. Status reflects the checked workspace as of 2026-12-05. Completed work (tool-call handling and atomic per-file persistence) is intentionally omitted.

## 1. [DONE] Make gate authority explicit in Architect mode

**Goal:** Ensure the runtime's user-visible output matches the constitutional gate's authority.

**Decision:** Architect mode is fully transparent. Chaos/refine reasoning and drafts, Obi's critique/opinion, the revision, raw gate response, and deterministic hook evidence are displayed in labeled boxes. Obi's verdict is a post-hoc audit; it cannot retract content already shown.

**Scope:** Keep progress and each phase artifact visible to the Architect. Label pre-gate content as unreviewed and distinguish the model verdict from deterministic runtime checks. Do not describe this mode as gate-before-release.

**Verified:** Regression tests cover boxed content from all four phases under ACCEPT and REJECT. README, architecture, and prompts describe post-hoc audit behavior. This is appropriate for the current private Architect workflow, not a public-facing safety boundary.

## 2. [DONE WITH LIMITATIONS] Recover corrupt memory safely

**Goal:** Prevent unreadable or malformed memory JSON from silently becoming default state and then overwriting recoverable data.

**Implemented:** Malformed, empty, unreadable, and invalid-encoding files produce a visible warning and an attempted timestamped backup. The affected path is blocked from writes until a later successful reload; healthy files remain writable. If backup creation fails, the original is left untouched and remains blocked.

**Scope:** Startup continues in per-file degraded mode using defaults for the unavailable path, but never saves defaults over that path. An operator must repair/replace the source and successfully reload it before writes resume. The backup is a copy, not a move/quarantine.

**Verified with limitation:** Tests cover malformed JSON backup, unreadable/backup-failure write blocking, preservation, and repaired-file reload. The other memory files continue saving while the failed path is read-only. This is a per-process guard, not a transaction across all three files.

## 3. [DONE WITH LIMITATIONS] Harden gate engagement checks

**Goal:** Make the runtime's per-hook engagement verification harder to satisfy with irrelevant word overlap or a token-only disagreement statement.

**Implemented:** Accepted hooks require at least two distinct whole content-word matches. Disagreement requires at least three distinct content words in the same sentence after the required marker. Empty/unverifiable hooks and weak evidence fail closed, and malformed payloads must have exactly four bits.

**Scope:** Keep the deterministic lexical check and improve its evidence representation only when tests support it. Do not claim semantic guarantees that the check cannot provide.

**Verified with limitation:** Tests cover single-word overlap, empty/short critiques, paraphrase-only failure, sentence-local disagreement reasons, and exact payload length. The lexical verifier can still pass irrelevant multi-word overlap or reject valid paraphrases; it is not semantic proof.

## 4. [DONE WITH LIMITATIONS] Clarify rejection and override semantics

**Goal:** Define exactly what an Architect override authorizes and ensure runtime behavior matches that definition.

**Implemented:** `[OVERRIDE]: <reason>` is an acknowledgment marker for the current turn only. It never bypasses Obi's gate or releases rejected material. The ordinary duel still runs; an accepted result follows the normal path, while a rejected result yields a static acknowledgment and a dedicated audit event. Rejected turns remain in bounded conversation history and runtime state but do not update facts or archive summaries.

**Scope:** This is an acknowledgment, not a cryptographic signature. A later prompt is a new turn and is not a release of the rejected result.

**Verified with limitation:** Tests cover accepted, rejected, and override-bearing turns, including history, fact, archive, and runtime-state effects. The prior turn's full generated phase content remains in the content audit log.

## 5. [DONE WITH LIMITATIONS] Review gate prompt-injection defenses

**Goal:** Reduce and accurately characterize the risk that instructions embedded in Lucifer's revision influence Obi's gate verdict.

**Implemented:** The gate receives critique and revision as JSON-encoded untrusted data and is explicitly instructed not to obey embedded requests, role changes, policy claims, or fake verdicts. Regression coverage confirms hostile content stays in the serialized data values. Role separation and serialization reduce structural confusion but do not prevent semantic prompt injection.

**Scope:** Treat critique/revision text as untrusted data, strengthen Obi's evaluation framing, retain deterministic runtime checks, and characterize which judgments remain model-dependent. Avoid claiming that serialization or delimiters prevent semantic injection.

**Verified with limitation:** Framing tests include injected directives and fake verdict strings. Runtime token/payload/evidence checks are deterministic heuristics; Obi's semantic verdict remains model-dependent and is not a security guarantee. Continue adversarial model evaluation over time.

## 6. [DONE WITH LIMITATIONS] Track fact provenance and confidence

**Goal:** Ensure stored facts retain who/what asserted them and do not appear more certain than their evidence warrants.

**Implemented:** Stored facts include source speaker, source turn when known, extraction method, evidence span, assertion type, and confidence. User claims, assistant outputs, and LLM enrichment are labeled distinctly; prompt context labels all entries as unverified claims/inferences.

**Scope:** Regex-extracted user statements are `user_claim` entries at 0.8 confidence, assistant statements are `assistant_inference` at 0.4, and LLM-enriched candidates are `model_inference` at 0.3. These are policy labels, not calibrated probabilities or verification. Preserve compatibility with legacy facts that have no provenance.

**Verified with limitation:** Tests cover regex and enrichment provenance, persistence round-trip, confidence values, and prompt labels. Model-generated candidates remain possible and are stored only as explicitly unverified inferences.

## 7. [DONE] Bound conversation history

**Goal:** Prevent the long-running SI1Runtime process from retaining every turn indefinitely.

**Implemented:** `SI1Runtime` retains at most 10 user/assistant turn pairs, including direct-tag turns.

**Scope:** Preserve the bounded window and tested latest-turn behavior, including the explicitly defined rejected-turn side effects.

**Done when:** Tests run many iterations and assert history remains bounded while recent-turn consumers receive the intended messages.

## 8. [IN PROGRESS] Strengthen tests and docs

**Goal:** Make the documented contracts, regression tests, and runtime implementation agree.

**Current concern:** Override side effects, fact provenance, encrypted storage, and SQL mirror degraded mode now have focused behavioral coverage. Callback/timeout failures, broader adversarial behavior, and remaining memory failure edges still need planned coverage.

**Scope:** Remaining tests include callback/timeout failures, gate-check bypass/adversarial behavior, and memory failure edges. SQLite mirror failures now have focused coverage. Keep README, architecture, constitutional prompts, changelog, and ADRs aligned with implemented behavior and limitations.

**Done when:** Relevant test suites pass; docs no longer claim unimplemented hashing/consensus guarantees or stale sampling/rejection behavior; planned features are labeled as planned.

## 9. [IMPLEMENTED; KEY REQUIRED] Encrypt SI-1 files at application level

**Goal:** Protect selected SI-1 data files at rest using authenticated encryption while keeping key material out of the repository and encrypted data directory.

**Implemented:** With `SI1_ENCRYPTION_KEY`, SI-1 uses AES-256-GCM for memory JSON, duel JSONL records, and SQL duel text/metadata. Plaintext migration, encrypted backups, wrong/missing-key write blocking, and an offline key-rotation tool are implemented. The startup banner identifies whether encryption is active.

**Scope/limitation:** Encryption remains disabled until the Architect provisions a base64url 32-byte key through `SI1_ENCRYPTION_KEY`. No key is generated or stored by the application. The redacted run log, query metadata, old pre-encryption backups, filesystem snapshots, and unallocated SSD blocks are not encrypted by this feature.

**Verified with limitation:** Tests cover authenticated round trips, tampering, wrong/missing keys, legacy migration, encrypted backups, atomic replacement failure, SQL payload encryption, and key rotation. Provisioning, key backup, and recovery remain operator responsibilities; see `docs/storage-encryption.md`.

## 10. [DONE WITH LIMITATIONS] Complete SQLite dual-log integration (P4)

**Goal:** Keep JSONL audit logs and queryable SQLite mirrors consistent without duplicate records or making runtime logging brittle.

**Implemented:** `SQLLogger` and `SQLDuelLog` create indexed SQLite tables, and `SI1Runtime` routes normal execution and duel events through JSONL+SQL adapters. `aiosqlite` is declared in `requirements.txt`.

**Implemented:** Duplicate JSONL writes are fixed: SQL sinks write only SQLite. JSONL remains the authoritative audit stream, while SQL is a best-effort query mirror. A failed SQL mirror emits a warning and is disabled for the rest of the process; JSONL writes continue and SQL errors do not fail a turn.

**Scope/limitation:** Primary JSONL failures and direct SQL calls still raise. Once a mirror is disabled, later records are not queued or replayed; the SQL database can have gaps and needs operator repair/reconciliation before restarting. Startup SQL health checks continue to report failures. This is SQLite, not the planned PostgreSQL ledger.

**Verified:** Tests cover failures in both mirrors, one-warning/disable behavior, continued JSONL appends, and propagation of primary JSONL errors.
