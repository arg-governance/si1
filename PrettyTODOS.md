# SI-1 Work Status

Status checked against `todos.md`, `CHANGELOG.md`, and current code on 2026-12-05.

## Done

- **Todo #6, fact provenance/confidence:** prompt context displays per-fact source and confidence and treats claims/inferences as unverified. These confidence values are policy labels, not calibrated probabilities.
- **Todo #7, bounded history:** runtime caps retained conversation history at 10 turns.
- **Todo #1, Architect visibility:** chaos/refine thinking and drafts, Obi critique/opinion, revision, raw gate response, and runtime evidence are displayed in labeled boxes. The gate is explicitly post-hoc and cannot retract shown content. Regression coverage added.
- **Todo #5, gate injection framing:** critique and revision are JSON-encoded as untrusted data; the gate prompt says not to follow embedded directives or fake verdicts. This reduces structural confusion, but model-based semantic injection remains possible.
- **Aligned payload parsing:** parser now accepts `[ALIGNED]:` on its own line followed by the payload line, matching the documented protocol.
- **Todo #2, corrupt memory handling:** failed files are backed up when possible and blocked from writes until a successful reload; backup failure leaves the source untouched. Recovery tests pass.
- **Todo #3, gate engagement:** exact four-bit payload length and stricter lexical evidence checks are implemented and tested. This remains a heuristic, not semantic verification.
- **Todo #4, override semantics:** override is an acknowledgment-only marker for a rejected current turn, not a bypass or release. Rejected turns stay in bounded history/runtime state but cannot update facts or archives.
- **Todo #9, application encryption:** AES-256-GCM protects memory files, duel JSONL record contents, and SQL duel text/metadata when `SI1_ENCRYPTION_KEY` is provisioned. Plaintext migration, encrypted backups, fail-closed key errors, and key rotation are implemented.
- **P4, SQLite dual-log:** JSONL is authoritative; SQL mirrors are best-effort. A failed mirror warns once and disables itself until restart, while JSONL continues. Missed SQL rows are not queued or replayed.

## In Progress

- **Todo #8, tests and docs:** callback/timeout errors, broader adversarial behavior, and remaining memory failure edges still need coverage. SQLite mirror failure behavior now has focused regression tests.

## Pending

- **Todo #9 activation:** provision and securely back up the runtime key; encryption intentionally remains off until `SI1_ENCRYPTION_KEY` is set. The execution run log and query metadata are not encrypted.
- **P4 limitation:** SQLite is a local query mirror, not the planned PostgreSQL ledger; a failed mirror may require operator reconciliation from JSONL before restart.