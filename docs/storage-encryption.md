# SI-1 Storage Encryption

## Protected data and boundaries

When `SI1_ENCRYPTION_KEY` is configured, SI-1 uses AES-256-GCM for:

- `memory/runtime.json`, `memory/facts.json`, and `memory/archive.json`
- each record in `logs/duellog.json`
- the `text` and `meta` columns in `logs/duellog.db`
- encrypted migration and rotation backups produced by SI-1

Memory files are encrypted as one authenticated envelope. Duel JSONL records
are encrypted independently, one envelope per line. SQLite keeps non-content
query fields such as turn, round, kind, actor, and timestamps visible; only the
text and metadata payloads are encrypted. The execution run log is redacted
but is not encrypted. This is application-level content encryption, not whole
disk, database-file, filesystem-snapshot, or backup encryption.

The format prefix is `SI1ENC1:`. The payload is base64url-encoded
`nonce || AES-GCM(ciphertext and tag)`, with the prefix as authenticated
additional data. A fresh 96-bit nonce is generated for every encryption.

## Provisioning

Encryption is active only when a valid key is provided. SI-1 never creates or
stores a key; rotation is only performed when an operator explicitly invokes
the offline rotation tool. Generate 32 random bytes, for example:

```powershell
python -c "import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip('='))"
```

Store the value in an OS-managed secret store and expose it to the SI-1 process
as `SI1_ENCRYPTION_KEY`. Do not put it in source control, `.env` files,
workspace settings, logs, or beside encrypted data. The value must be
base64url-encoded and decode to exactly 32 bytes. Keep a recoverable, access-
controlled copy separate from the machine that stores the ciphertext. Anyone
who can read the process environment or memory may be able to obtain the key.

The startup banner reports `Content encryption: AES-256-GCM enabled` or
`Content encryption: DISABLED`. In disabled mode, new memory and duel content
continues to be written in plaintext. Do not treat files as protected until
the banner confirms encryption is enabled.

## Plaintext migration and failure behavior

With a key configured, a successful load migrates a plaintext memory JSON file
to an encrypted envelope. Before replacing it, SI-1 creates an encrypted
`.migration.*.enc` recovery copy, then uses a same-directory atomic replace.
Plaintext duel JSONL is migrated on the first write or read; the old contents
are retained in an encrypted migration backup. Existing SQLite duel rows are
encrypted transactionally when the database is opened, exported to an
encrypted migration-recovery copy, and then compacted.

Malformed memory files stay write-blocked under the existing recovery policy.
If an encrypted file has no key, a wrong key is supplied, or authentication
fails, SI-1 preserves the original and refuses to overwrite it. Duel-log and
SQLite content access also fails explicitly without the correct key. A missing
or lost key makes ciphertext unrecoverable; there is no password-reset or
escrow bypass.

Legacy corrupt/unreadable backups created before encryption was enabled are
not automatically rewritten. Review them as potentially sensitive plaintext
and encrypt or securely remove them according to the operator's retention
policy. Atomic replacement and encrypted backups do not guarantee secure
erasure from SSDs, snapshots, journals, or filesystem-level backups.

## Rotation and recovery

Stop SI-1 before rotating a key. Keep the old key until all data and recovery
copies have been verified with the new key. Set both `SI1_ENCRYPTION_KEY`
(current key) and `SI1_NEW_ENCRYPTION_KEY` (new 32-byte base64url key) in the
process environment, then run:

```powershell
python -m storage_rotation
```

The tool re-encrypts the memory JSON files and their `.json`/`.enc` backups,
duel JSONL records and encrypted log backups, plus duel SQLite payloads. It
writes encrypted, old-key recovery copies before replacing files. It can be
rerun after an interrupted rotation: records already encrypted by the new key
are left unchanged. The SQLite rows are updated in a transaction and vacuumed
after commit. Rotation is not a single transaction across all files; if it
fails partway through, keep both keys and restore or rerun only after
inspecting which files were rotated. After successful verification, replace
`SI1_ENCRYPTION_KEY` with the new key and remove `SI1_NEW_ENCRYPTION_KEY`
before restarting SI-1.

For recovery, restore the matching key and encrypted backup, verify a load and
query before retiring older copies, and retain the key needed by every backup
that remains in retention. Never discard the old key merely because the live
files now use the new key.
