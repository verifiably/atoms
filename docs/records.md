# Records and On-Disk Formats

Type: data model; document types 1. `atoms` enforces `TransactionSpec` `schema_version` `2` at admission and SQLite `user_version` `4` (`application_id` `0x61746d73`, `"atms"`) on `atoms.db`; the `.#~chain/<sha256>` entry JSON envelopes are currently unversioned, while three root-creation documents carry enforced domains: the temporary `<project_root>/.#~root-claim` (`atoms.root-claim.v1`), the stored operation request (`atoms.root-operation.v1`), and the stored root snapshots (`atoms.root-snapshot.v1`). Approval evidence and halt diagnostics carry no version of their own. This document defines the durable on-disk structures and canonical encodings that [protocol.md](protocol.md) reads and mutates under the volume and storage guarantees in [durability.md](durability.md).

## Roots and reserved names

A managed project separates consumer-visible project files from coordinator recovery metadata
across two filesystem directory trees on the same certified volume:

- **`project_root`** — the working directory tree whose files, directories, and symlinks are
  mutated by transactions and files placed by `ensure_files`, together with the durable `.#~chain/` history directory, temporary
  pre-grant `.#~root-claim` bookkeeping at its root during root creation, and temporary per-effect
  scratch leaves inside target parent directories. Ensured files have no chain entry.
- **`metadata_root`** — the coordinator's private administrative directory, holding the SQLite
  WAL metadata store (`atoms.db`, `atoms.db-wal`, `atoms.db-shm`), the advisory project lock
  file (`lock`), the volume/WAL certification probe directory (`probe/certify.db`),
  content-addressed preimage blobs (`blobs/sha256/<64-hex>`), pre-commit blob staging
  (`staging/<txid>/`), ensured-file staging (`staging/<opid>/`), and temporary
  execution work directories (`work/<txid>/`).

Every name starting with `SCRATCH_SIGIL = ".#~"` (`atoms.core.scratch`) is reserved at every
directory depth inside `project_root`. Consumer specifications, path queries, and preimage
captures cannot name any path containing a `.#~` segment:

| On-disk path | Constant / module | Lifecycle and role |
|---|---|---|
| `<project_root>/.#~root-claim` | `ROOT_CLAIM_LEAF = ".#~root-claim"` (`atoms.core.scratch`) | Temporary pre-grant root-creation claim (`{"domain":"atoms.root-claim.v1","operation_id":...,"request_hash":...,"request_json":...}`, mode `0o600`), created via `create_exclusive` during `register_root`, `replicate_root`, or `fork_root` and unlinked (`remove_root_claim`) before completion. |
| `<project_root>/.#~chain/` | `CHAIN_LEAF = ".#~chain"` (`atoms.core.scratch`) | Content-addressed directory of immutable `<sha256>` JSON chain entries recording root genesis, transaction registration, transaction settlement, and standalone intents. |
| `<project_root>/.#~chain/.#~stage` | `STAGING_LEAF = ".#~stage"` (`atoms.chain.inspect`) | Flushed before publication as `<sha256>`. Detached inspection can report a staged registration extending the tip as pending. |
| `<parent>/.#~<txid>.<effect_id>.<role>` | `scratch_leaf(txid, effect_id, role)` (`atoms.core.scratch`) | Per-effect scratch leaf in the effect's target or source parent directory, where `<role>` is one of `SCRATCH_ROLES = frozenset({"staging", "tombstone", "anchor", "work"})` (`ScratchRole.STAGING`, `ScratchRole.TOMBSTONE`, `ScratchRole.ANCHOR`, `ScratchRole.WORK` in `atoms.core.recovery.model`). |
| `<metadata_root>/lock` | `acquire_project_lock` (`atoms.fs.lock`) | Advisory exclusive lock file (`HeldProjectLock`, `flock(LOCK_EX)`) serializing all mutating and recovery-lease operations on the root pair. |
| `<metadata_root>/atoms.db` | `open_store` (`atoms.store.connection`) | SQLite 3 metadata store in WAL mode (`synchronous = FULL`, `foreign_keys = ON`, `STRICT` tables). |
| `<metadata_root>/blobs/sha256/<64-hex>` | `BLOBS_PARENT` (`atoms.store.blobs`) | Immutable content-addressed regular-file preimages and payloads referenced by `blob.digest` (`sha256:<64-hex>`). |
| `<metadata_root>/staging/<txid>/` | `Workspace.staging_fd` (`atoms.store.workspace`) | Per-transaction pre-prepare staging directory (`create_workspace` / `reopen_workspace`) for captured preimages before promotion into `blobs/sha256/`. |
| `<metadata_root>/work/<txid>/` | `Workspace.work_fd` (`atoms.store.workspace`) | Holds `.#~<txid>.<effect_id>.work` directories before `CreateDirectory` publishes them. |

## Paths and path states

All consumer paths inside `project_root` are validated by `require_rel_path` (`atoms.core.paths`)
before compilation or path capture:

- Paths are relative POSIX strings using forward-slash (`/`) separators; leading or trailing `/`,
  empty string `""`, empty segments (`//`), `.` or `..` segments, NUL bytes (`\x00`), text that
  UTF-8 cannot encode, and any segment starting with `.#~` raise `SpecValidationError`. The `.#~`
  check also applies to each segment's NFC, NFD, and casefolded forms.
- Two paths conflict as ancestors when one is a strict path prefix of the other (`a` vs `a/b`).

A path's observed or declared state is represented by `PathState` (`atoms.core.fingerprint`):

| Type | Fields and invariants | Meaning |
|---|---|---|
| `AbsentState` (`ABSENT`) | Singleton (`atoms.core.fingerprint.ABSENT`, JSON `{"type": "absent"}`) | No directory entry exists at the relative path (`ENOENT` on `lstat`). |
| `FileState` | `content_hash: str`, `mode: int`, `byte_len: int` (JSON `"type": "file"`) | Regular file (`S_IFREG`) with `content_hash` in `sha256:<64 lowercase hex>` format, permission bits `0 <= mode <= 0o7777` (`stat.S_IMODE`), and `0 <= byte_len <= 2**63 - 1`. `byte_len` is `0` exactly when `content_hash` is the hash of empty content (`sha256:e3b0c442…b855`). |
| `DirectoryState` | `mode: int` (JSON `"type": "directory"`) | Directory (`S_IFDIR`) with permission bits `0 <= mode <= 0o7777`. |
| `SymlinkState` | `target: str`, `mode: int` (JSON `"type": "symlink"`) | Symbolic link (`S_IFLNK`) with a non-empty, NUL-free `target` that UTF-8 can encode, and `0 <= mode <= 0o7777`. |

`compile_spec` and the chain codec enforce these rules on every state they accept. They describe
any state a path can have. The states an effect may create are
[narrower](#limits-on-what-an-effect-may-create).

Special files (FIFOs, sockets, block or character devices) have no `PathState` representation.
`FileState` records a regular file's fingerprint without its link count or inode topology.
Fresh transaction approval refuses a declared path to a regular file with `st_nlink > 1`
with `ProjectApprovalRefused`. Initial-surface capture checks independently and raises
`PreconditionRefused` if it encounters such a file. `read_path_state` can report the
fingerprint of a multiply linked file. Recovery can observe and settle engine-created
hardlink anchors for an existing transaction.

## Effects and transaction specs

A transaction declares an ordered tuple of primitive filesystem effects (`atoms.core.effects`),
each identified by an `effect_id` matching `SAFE_IDENTIFIER = ^[A-Za-z0-9_-]{1,64}$`
(`atoms.core.identifiers`):

| Effect class (`EffectVariant`) | Fields | Pre-state -> Post-state | Scratch role allocated (`atoms.core.recovery.snapshot`) |
|---|---|---|---|
| `ReplaceFile` (`"replace_file"`) | `effect_id: str`, `path: str`, `pre: FileState`, `post: FileState` | `path: pre` -> `path: post` | `ScratchRole.STAGING` (`.#~<txid>.<effect_id>.staging`, swapped with `path` via `RENAME_EXCHANGE`) |
| `CreateFileNoClobber` (`"create_file_no_clobber"`) | `effect_id: str`, `path: str`, `post: FileState` | `path: ABSENT` -> `path: post` | `ScratchRole.STAGING` (`.#~<txid>.<effect_id>.staging`) |
| `DeletePath` (`"delete_path"`) | `effect_id: str`, `path: str`, `pre: FileState \| SymlinkState` | `path: pre` -> `path: ABSENT` | `ScratchRole.TOMBSTONE` (`.#~<txid>.<effect_id>.tombstone`) |
| `MoveNoClobber` (`"move_no_clobber"`) | `effect_id: str`, `source: str`, `destination: str`, `source_pre: FileState` | `source: source_pre`, `destination: ABSENT` -> `source: ABSENT`, `destination: source_pre` (regular files only, `source != destination`) | `ScratchRole.ANCHOR` in the `source` parent directory |
| `CreateDirectory` (`"create_directory"`) | `effect_id: str`, `path: str`, `post: DirectoryState` | `path: ABSENT` -> `path: post` | `ScratchRole.WORK` (`work/<txid>/.#~<txid>.<effect_id>.work` for publication) |

`TransactionSpec` (`atoms.core.spec`, constructed directly or via `build_spec` and validated by
`compile_spec` in `atoms.core.compiler`) bundles the effects with surface declarations and chain
lineage metadata:

| Field | Type | Constraint |
|---|---|---|
| `schema_version` | `int` | Must equal `SCHEMA_VERSION = 2`. |
| `consumer_tag` | `str` | Matches `SAFE_IDENTIFIER` (`^[A-Za-z0-9_-]{1,64}$`). |
| `intent_digest` | `str` | Matches `^sha256:[0-9a-f]{64}$`; records the caller's upstream intent digest. |
| `initial_surface` | `tuple[SurfaceEntry, ...]` | Sorted by `path` at compilation. Must cover the exact set of paths touched by `effects` (untouched paths are rejected with `SpecValidationError`). |
| `final_surface` | `tuple[SurfaceEntry, ...]` | Sorted by `path` at compilation. Matches the terminal state produced on each touched path by executing `effects` in timeline order. |
| `effects` | `tuple[Effect, ...]` | At least one effect, with unique IDs. Tuple order determines path timelines. Create parent directories before descendants. |
| `dependencies` | `tuple[Dependency, ...]` | Optional, unique edges between declared effects. Each must respect effect order. Compilation sorts by `(before, after)`. |
| `fulfills` | `str \| None` | Optional raw 64-hex chain digest (`^[0-9a-f]{64}$`) of a prior `IntentEntry` in `.#~chain/`. |
| `registered_paths` | `tuple[str, ...]` | Strictly sorted subset of touched paths whose `(initial, final)` surface states are published into the chain's `RegisteredEntry`. |

### Limits on what an effect may create

`compile_spec` refuses the following with `SpecValidationError`, in addition to the field
constraints above:

- A `ReplaceFile` or `CreateFileNoClobber` `post` whose mode lacks owner read (`0o400`), because
  the engine must read the file back to verify it.
- A `CreateDirectory` `post` whose mode lacks any of owner read, write, and execute (`0o700`).
- Two declared paths, or two effect IDs, that collide after NFC normalization, casefolding, and a
  second NFC normalization. `README.txt` and `readme.txt` cannot appear in one spec, and neither
  can effects `A` and `a`.
- A surface that declares a present entry beneath a path it declares as absent, a file, or a
  symlink. The descendant may appear only as absent, as it does in the initial surface of a spec
  that creates `d` and then `d/x`.

The mode rules bind only those `post` fields. A preimage, a `DeletePath` or `MoveNoClobber` source,
and a state read from disk may have any mode in `0..0o7777`. `ensure_files` applies the path and
state rules but not the owner-read rule.

### Serialized form

Canonical JSON serialization (`canonical_json` in `atoms.core.canonical`) uses UTF-8,
sorted object keys, compact separators, no trailing newline and integer-only numbers. At admission, `new_txid()`
(`atoms.coordinator.admission`) mints a fresh 128-bit random `txid` (`secrets.token_hex(16)`,
32 lowercase hex characters). The canonical `TransactionSpec` is persisted in
`transaction_record.spec_json` alongside `encode_approval_evidence(approved)` in
`transaction_record.approval_evidence`:

```json
{
  "consumer_tag": "ingest",
  "dependencies": [],
  "effects": [
    {
      "effect_id": "write-readme",
      "path": "README.txt",
      "post": {
        "byte_len": 12,
        "content_hash": "sha256:a948904f2f0f479b8f8197694b30184b0d2ed1c1cd2a1ec0fb85d299a192a447",
        "mode": 420,
        "type": "file"
      },
      "type": "CreateFileNoClobber"
    }
  ],
  "final_surface": [
    {
      "path": "README.txt",
      "state": {
        "byte_len": 12,
        "content_hash": "sha256:a948904f2f0f479b8f8197694b30184b0d2ed1c1cd2a1ec0fb85d299a192a447",
        "mode": 420,
        "type": "file"
      }
    }
  ],
  "fulfills": null,
  "initial_surface": [
    {
      "path": "README.txt",
      "state": {
        "type": "absent"
      }
    }
  ],
  "intent_digest": "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "registered_paths": [
    "README.txt"
  ],
  "schema_version": 2
}
```

## Project chain

`<project_root>/.#~chain/` stores an append-only, content-addressed, strictly linear chain of
JSON files (`atoms.chain.model`, `atoms.chain.read`, `atoms.chain.append`, `atoms.chain.inspect`).
Each entry is serialized as canonical JSON without a trailing newline (`_canonical_bytes`),
staged at `.#~chain/.#~stage` (`STAGING_LEAF`), flushed with `fsync`, and published under its
lowercase SHA-256 hex digest `<sha256>`. Readers verify that every filename in `.#~chain/`
(excluding `.#~stage`) is a 64-hex digest matching the SHA-256 of its file bytes, reject
duplicate JSON keys, unknown fields, or sibling branches (`DefectKind.SIBLING_BRANCH` /
`ChainStateInvalid`), and validate four `"class"` schemas:

| Entry class (`class`) | JSON fields (`atoms.chain.model`) | Linear chain invariants |
|---|---|---|
| `GenesisEntry` (`"genesis"`) | `class` (`"genesis"`), `payload` (base64 string of raw `bytes`), `baseline` (sorted array of `[path, state_json]` pairs), `previous` (`null`) | Exactly one genesis entry exists at index 0 (`previous: null`); any other entry with `previous: null` or a second genesis entry is rejected. |
| `RegisteredEntry` (`"registered"`) | `class` (`"registered"`), `txid` (an identifier; see below), `intent_digest` (`sha256:<64-hex>`), `consumer_tag`, `initial` (sorted `[path, state_json]` pairs for `registered_paths`), `final` (sorted `[path, state_json]` pairs for `registered_paths`), `fulfills` (64-hex digest of an `IntentEntry` or `null`), `previous` (64-hex digest of the current chain tip) | Appended before any filesystem effect executes; `previous` must name the single predecessor tip in `.#~chain/`. |
| `SettledEntry` (`"settled"`) | `class` (`"settled"`), `txid` (an identifier; see below), `registration` (64-hex digest of the matching `RegisteredEntry`), `outcome` (`"committed"` or `"rolled-back"`), `previous` (64-hex digest of the current chain tip) | Settles an earlier `RegisteredEntry` with the same `txid`; at most one `SettledEntry` may settle a given `registration` or `txid`. |
| `IntentEntry` (`"intent"`) | `class` (`"intent"`), `payload` (base64 string of raw `bytes`), `previous` (64-hex digest of the current chain tip) | Records an out-of-band caller intent without mutating project files; may be fulfilled by at most one committed `RegisteredEntry`. |

The decoder accepts any `txid` and `consumer_tag` matching `SAFE_IDENTIFIER`. The engine itself mints
`txid` values of 32 lowercase hex characters, which is a narrower form. Payloads must be canonical
base64.

### Path states in the chain

The `[path, state_json]` pairs do not use the object form found in `spec_json`. Here `state_json`
(`state_to_json` in `atoms.chain.model`) is an ordered array of `[key, value]` pairs whose values
are all strings:

| State | Keys, in this exact order |
|---|---|
| Absent | `kind` (`"absent"`) |
| File | `kind` (`"file"`), `content_hash`, `mode`, `byte_len` |
| Directory | `kind` (`"directory"`), `mode` |
| Symlink | `kind` (`"symlink"`), `target`, `mode` |

- `content_hash` is 64 lowercase hex characters with no `sha256:` prefix.
- `mode` is canonical octal text from `0o0` through `0o7777`, with no leading zeros after `0o`.
- `byte_len` is canonical decimal text from `0` through `9223372036854775807`. It is `"0"` exactly
  when `content_hash` is the hash of empty content.
- `target` is non-empty, has no NUL, and is encodable as UTF-8.

A surface is sorted by path, has no duplicate paths, and follows the path grammar above. The same
file state from the `README.txt` example, in `spec_json` and then in the chain:

```json
{"byte_len":12,"content_hash":"sha256:a948904f2f0f479b8f8197694b30184b0d2ed1c1cd2a1ec0fb85d299a192a447","mode":420,"type":"file"}
[["kind","file"],["content_hash","a948904f2f0f479b8f8197694b30184b0d2ed1c1cd2a1ec0fb85d299a192a447"],["mode","0o644"],["byte_len","12"]]
```

Unknown or reordered keys, a value outside its form, and an unknown `kind` raise
`ChainStateInvalid`. The detached inspector reports the same faults as `MalformedChain`. Root
snapshots and a checked fork's `required_states` use this encoding too.

### Reading the chain

The decoder memoizes successful decodes by exact envelope bytes. The per-process
cache holds up to 1,024 envelopes through 64 KiB, with a separate four-entry cache for
envelopes above 64 KiB through 512 KiB. Larger envelopes are decoded on every call.
Decoded entries are immutable. Each scan reads the files, checks their digest names,
and validates the chain's structure and entry relationships.

In `WellFormedChain` (`atoms.chain.inspect`), `pending` is a `tuple[tuple[str, str], ...]` of
`(txid, registration_digest)` pairs for every `RegisteredEntry` with no matching `SettledEntry`.
Pending registrations after recovery block transactions, intents and `ensure_files`
with `PendingUnresolved`. Detached `capture_states` does not check the chain.

## Metadata store

`<metadata_root>/atoms.db` is a SQLite 3 database configured with `PRAGMA journal_mode = WAL`,
`PRAGMA synchronous = FULL`, `PRAGMA foreign_keys = ON`, `PRAGMA application_id = 0x61746d73`
(`1635020147`, ASCII `"atms"`), and `PRAGMA user_version = 4` (`SCHEMA_VERSION = 4` in
`atoms.store.schema`). Opening a store with a mismatched `application_id`, a non-WAL journal
mode, an unknown `user_version`, or missing/extra tables, columns, or triggers raises
`MetadataStoreInvalid`. All six tables use SQLite `STRICT` typing:

| Table | Primary key | Columns and `CHECK` constraints (`atoms.store.schema`) | Purpose |
|---|---|---|---|
| `transaction_record` | `txid TEXT` | `spec_json TEXT NOT NULL`, `state TEXT NOT NULL` (`'prepared'`, `'applying'`, `'applied'`, `'committed'`, `'rolling_back'`, `'rolled_back'`, `'halted'`), `committed TEXT NOT NULL` (`'uncommitted'`, `'committed'`), `rollback_result TEXT` (`'restored'`, `'external_drift_preserved'`), `halt_diagnostic TEXT`, `registration_digest TEXT`, `settlement_digest TEXT`, `approval_evidence TEXT NOT NULL`, `assembly_halt TEXT` | Durable transaction state machine, canonical `TransactionSpec` (`spec_json`), encoded project approval evidence, chain linkage digests, and halt diagnostics. |
| `effect` | `(txid, effect_id)` | `txid TEXT NOT NULL REFERENCES transaction_record(txid)`, `effect_id TEXT NOT NULL`, `variant TEXT NOT NULL` (`'create_directory'`, `'create_file_no_clobber'`, `'delete_path'`, `'move_no_clobber'`, `'replace_file'`), `journal_state TEXT NOT NULL` (`'done'`, `'pending'`, `'started'`, `'undone'`, `'undo_started'`, `'preserving'`, `'preserved'`) | Per-effect execution and rollback journal (`pending -> started -> done` and either `undo_started -> undone` or `preserving -> preserved`). |
| `blob` | `digest TEXT` | `byte_len INTEGER NOT NULL CHECK (byte_len >= 0)` | Index of content-addressed regular-file contents, one row for every file state named by a stored spec (preimages and postimages), stored under `<metadata_root>/blobs/sha256/<64-hex>` (keyed in `blob` as `sha256:<64-hex>`). |
| `active` | `singleton INTEGER` | `CHECK (singleton = 0)`, `txid TEXT NOT NULL REFERENCES transaction_record(txid)` | Single-row pointer (`singleton = 0`) naming the currently active transaction; cleared only when `DetachActive` (`persist_detach`) completes. |
| `root_lifecycle` | `singleton INTEGER` | `CHECK (singleton = 0)`, `state TEXT NOT NULL` (`'writable'`, `'read-only-serviceable'`, `'read-only-unserviceable'`), `machine_id TEXT NOT NULL` (32-hex `/etc/machine-id`), `root_path TEXT NOT NULL`, `origin TEXT NOT NULL` (`'register'`, `'replicate'`, `'fork'`, `'read-serviceability'`, `'migration-v2'`) | Binds `metadata_root` to `(machine_id, root_path)` and records the root's lifecycle state and creation origin. |
| `root_operation` | `singleton INTEGER` | `CHECK (singleton = 0)`, `operation_id TEXT NOT NULL`, `kind TEXT NOT NULL` (`'register'`, `'replicate'`, `'fork'`), `phase TEXT NOT NULL` (`'recorded'`, `'source-snapshot-durable'`, `'tree-durable'`, `'complete'`), `request_json TEXT NOT NULL`, `request_hash TEXT NOT NULL`, `source_snapshot_json TEXT`, `destination_snapshot_json TEXT`, `genesis_digest TEXT` | Crash-recovery journal for multi-step `register_root`, `replicate_root`, and `fork_root` operations. |

Version 4 changes only the effect journal domain from version 3. Historical versions 2 and 3
allow the original five values on disk and in both halt diagnostic vectors. The explicit
[upgrade commands](protocol.md#root-lifecycle) rebuild the effect table atomically. Normal opens
reject either version. A version 3 engine cannot read version 4.

### Recorded evidence

These columns hold JSON documents, each validated where the table says. A fault found while loading
a transaction record or parsing a snapshot raises `MetadataStoreInvalid`.

| Column | Versioned by | Read and checked by |
|---|---|---|
| `root_operation.request_json` | `domain` `atoms.root-operation.v1` | Byte comparison with the request a command builds, or with the claim's. |
| `root_operation.source_snapshot_json` | `domain` `atoms.root-snapshot.v1` | `parse_snapshot` (`atoms.coordinator.lifecycle`), when a copy resumes or finishes |
| `root_operation.destination_snapshot_json` | `domain` `atoms.root-snapshot.v1` | Never parsed. Finishing a registration or a copy compares it byte for byte with a new snapshot of the tree, and a difference raises `RootOperationInvalid`. |
| `transaction_record.approval_evidence` | Unversioned | `atoms.fs.approval`, on every record load |
| `transaction_record.halt_diagnostic` | Unversioned | `atoms.store.records`, on every record load |
| `transaction_record.assembly_halt` | Unversioned | `atoms.core.assembly`, on every record load |

**Operation request.** Canonical JSON with sorted keys and no booleans or floats. `request_hash` is
the 64-hex SHA-256 of the exact `request_json` bytes, without a prefix. A register request holds
`domain`, `kind`, `project_root`, `metadata_root`, `storage_profile`, `genesis_payload_b64`, and
`registered_surface`. A replicate request holds `domain`, `kind`, `source_root`,
`source_metadata_root`, `dest_root`, `dest_metadata_root`, `storage_profile`, and `source_head`. A
fork request holds the same roots and profile, with `expected_source_head`, `genesis_payload_b64`,
`surface_paths` (an array or `null`), and `dest_overrides` (`path`, `payload_b64`, `mode`). A
checked fork adds `required_prefix` and `required_states`. `storage_profile` is an object holding
only `profile_id`. A retry must produce identical bytes, or it raises `RootOperationMismatch`. That
comparison is what enforces the fields and the domain. The claim decoder checks the exact fields of
the claim itself, but for the request inside it only the hash and the canonical form. Loading a
`root_operation` row checks only column types and hex forms: it neither parses `request_json` nor
recomputes `request_hash`.

**Root snapshot.** An object with `domain`, `chain_head`, and `entries`, an array of
`[path, state_json]` pairs sorted by path in the chain's state encoding. A register operation stores
only a destination snapshot. A snapshot omits `.#~root-claim`, and the source snapshot of a fork
also omits `.#~chain/`. Parsing a source snapshot checks canonical bytes, the domain, and the shape
of `entries`. It does not reject extra top-level fields, and each state is checked only when a copy
uses it.

**Approval evidence.** Records the directory topology that approval examined, so that recovery can
detect a change:

- `mount_id` — a non-negative integer.
- `directories` — an array sorted by `node`, without duplicates. Each item has `node`
  (`project_root`, `topology_directory:<n>`, or `persistent:<path>`), `path`, `identity` (`st_dev`
  and `st_ino`, or `null` for a directory the transaction will create), `lookup_proof`
  (`exact_bytes` or `unreproducible_casefold`), and `name_max`. Exactly one item is `project_root`,
  with path `""` and an identity. A node named `work_root`, with a null path and identity, is
  present exactly when the top-level `work_root` is an object.
- `work_root` — `null`, or an object with `identity`, `lookup_proof`, and `name_max` for the
  existing `<metadata_root>/work/` directory.

**Halt diagnostic.** Present exactly when `state` is `halted`:

- `pre_halt_state`, `commit_decision`, and `journals` record the transaction as it was found. The
  last two must equal the row and its `effect` rows.
- `projected_transaction_state` and `projected_journals` give the planned position at which
  classification stopped.
- `effect_id` (or `null`), `paths`, `expected`, and `observed` name the disputed evidence. Each
  observation has `slot` (`persistent:<path>` or `scratch:<effect_id>:<role>`), `state`,
  `has_unmodeled_child`, and `file_build_relation` (`exact`, `strict_prefix`, `diverged`, or
  `null`). A `state` uses `kind` with typed values: `mode` and `byte_len` are integers, and
  `content_hash` keeps its `sha256:` prefix. Its `kind` may also be `unrecognized` (with
  `st_mode`), `contended`, or `inaccessible`.
- `identity_relations` lists `left_slot`, `right_slot`, and `relation` (`same` or `different`). Each
  slot here is a slot name from above with an `expected:` or `observed:` prefix.
- `reason` is one of `journal_topology_invalid`, `commit_decision_conflict`,
  `active_binding_missing`, `effect_tuple_unattributable`, `directory_not_empty`,
  `committed_surface_mismatch`, `plan_precondition_changed`, or `mutation_denied`.
- `operator_action` is `repair_durable_metadata` for the first three reasons and
  `inspect_preserved_evidence` for the rest.

The decoder rejects missing, unknown, and duplicate fields and unknown enum values. Unlike the other
documents here, it accepts JSON that is not in canonical form.

**Assembly halt.** Holds `txid`, `reason` (`approval-evidence-mismatch`), `expected` (the record's
`approval_evidence`), `operator_action` (`restore-approved-topology`), and a non-empty `findings`
array. Each finding has `path`, `kind`, and `observed`, an array of `[key, value]` string pairs. The
record's `state` keeps its earlier value. The kind fixes the keys:

| Finding kind | Keys in `observed` |
|---|---|
| `node-missing`, `mount-boundary`, `access-denied` | None |
| `wrong-entry-kind` | `observed_kind` (`file`, `symlink`, or `other`) |
| `identity-changed` | `st_dev`, `st_ino` |
| `constraints-changed` | `lookup_proof`, `name_max` |
| `mount-changed` | `mount_id` |
| `work-root-changed` | `work_base` (`present` or `absent`) |

### Store invariants

Schema triggers and `CHECK` constraints enforce these on every write:

- **Write-once values.** `spec_json` and `approval_evidence` never change.
  `registration_digest`, `settlement_digest`, `assembly_halt`, both snapshots, and
  `genesis_digest` never change once set. The host, path, and origin of `root_lifecycle` and the
  ID, kind, and request of `root_operation` are fixed, and neither row can be deleted. No trigger
  makes `halt_diagnostic` write-once.
- **Transaction order.** Registration is recorded only while `prepared` with every effect
  `pending`, and the record leaves `prepared` only afterward. An effect starts only while
  `applying`. Settlement is recorded only on a registered terminal record. `active` is never
  updated, and is deleted only for a settled terminal record without an assembly halt. An assembly
  halt freezes the record and its journals.
- **Lifecycle pairs.** `register` and `fork` roots are `read-only-unserviceable` or `writable`,
  `replicate` roots are `read-only-unserviceable` or `read-only-serviceable`, `read-serviceability`
  roots are `read-only-serviceable`, and `migration-v2` roots are `writable`. The first three need an
  operation row of the same kind, and the last two forbid one.
- **Operation phases.** Copies advance `recorded`, `source-snapshot-durable`, `tree-durable`,
  `complete`. Registration skips `source-snapshot-durable`. A source snapshot exists only for a copy
  past `recorded`. A destination snapshot exists from `tree-durable`, with `genesis_digest` for
  `register` and `fork` but never for `replicate`.

Loading a record, and committing any write that takes the full check, also requires that the stored
spec is canonical and compiles, that the `effect` rows match it, that every file state it names has
a `blob` row of the declared length, and that `rollback_result` is set exactly when the state is
`rolled_back`. A terminal record with preservation markers must be uncommitted and
`rolled_back` with `external_drift_preserved`. In spec order the completed prefix contains only
`undone` and `preserved`, followed only by `pending`. Only a replacement with distinct states,
a file creation, a move or a directory creation may carry a preservation marker. Terminal
journal writes always take the full check. These rules apply before chain reconciliation.
A failure raises `MetadataStoreInvalid` on load and `ProtocolError` before a commit.
