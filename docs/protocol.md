# Transaction and Recovery Protocol

Type: protocol; document types 1. Currently unversioned. This document specifies the runtime coordination protocol between callers, the coordinator
(`atoms.coordinator`), the metadata store (`atoms.db`), the project chain (`.#~chain/`), and the filesystem capability backend (`atoms.fs`), operating over
the on-disk structures in [records.md](records.md) and the durability contract in [durability.md](durability.md). For contributor workflows and test
commands, see [development.md](development.md).

## Participants and leases

Every coordinator operation runs across five participants:

1. **Caller** — invokes the public entry points in `atoms.coordinator.commands` with a `Backend`, `project_root`, `metadata_root`, `StorageProfile`, and
   command-specific arguments.
2. **Coordinator (`atoms.coordinator`)** — compiles and approves specifications, acquires project leases, drives capture/prepare/execute/commit/rollback, and
   runs crash recovery on lease entry.
3. **Advisory project lock (`<metadata_root>/lock`)** — an exclusive `flock` descriptor (`HeldProjectLock` in `atoms.fs.lock`) held for the entire duration of
   any mutating or recovery-capable lease.
4. **Metadata store (`<metadata_root>/atoms.db`) and workspace (`blobs/sha256/`, `staging/`, `work/`)** — persists the authoritative transaction state, effect
   journal, preimage blobs, and root-lifecycle binding (`atoms.store`).
5. **Project root (`<project_root>`) and capability backend (`atoms.fs.backend.Backend`)** — executes anchored, nofollow filesystem operations through
   `AuditedBackend` (wrapping `LinuxBackend` on Linux) against `<project_root>` and `<project_root>/.#~chain/`.

Lease context managers in `atoms.coordinator.root` establish the invariants required before a command touches the project tree or store. Every helper
first takes `<metadata_root>/lock` and then, with the lock held, enters the same leased stack (`_leased_stack`):

1. Reclaim debris left in `probe/` by an earlier bind.
2. `bind_project_volume` — match `CERTIFIED_ALLOWLIST`, probe the backend, and certify SQLite WAL
   ([durability.md](durability.md#volume-binding-and-allowlist)).
3. `open_store` — create or reopen `atoms.db`.
4. Reclaim orphans — remove every `staging/` or `work/` workspace whose ID has no `transaction_record` row, and every blob file with no `blob` row.
5. Yield `Lease(binding, store)`.

Orphans are therefore reclaimed on every leased entry and before any recovery, even when recovery then refuses or halts. The helpers differ in how they
take the lock, what they check before the stack, and whether they call `resolve`:

| Lease helper | Lock | Gate before the leased stack | Calls `resolve` | Used by |
| ---|---|---|---|--- |
| `_project_lease` | Blocking; creates `metadata_root` and `lock` if absent. | None. | No. `inspect_chain` calls it itself. | `inspect_chain` (writable branch) and inside `_recovery_lease` |
| `_recovery_lease` | As `_project_lease`. | None. Callers classify the lifecycle first, under an earlier and separate hold of the lock. | Yes | `register_root`, `read_chain` (writable branch) |
| `_writable_recovery_lease` | Blocking; existing lock only. A missing lock raises `PreconditionRefused` and creates nothing. | Classifies the lifecycle with reads alone under the same lock, and refuses any state but `WRITABLE` before a probe, reclamation, or store write. | Yes | `run_transaction`, `append_intent`, `ensure_files`, `read_preimage`, `read_path_state` (writable branch), `_copy_source` (writable branch) |
| `_claimed_destination_lease` | Nonblocking; creates `metadata_root` and `lock` if absent. A busy lock raises `PreconditionRefused`. | None. The copy code compares the claim and the operation row with its request. | No | Destination side of `replicate_root`, `fork_root`, and `resume_fork_root` |
| `_creation_lease` | As `_project_lease`. | None. The grant checks the lifecycle and the tree before entering. | No | `grant_read_serviceability` (metadata-less branch) |

A copy that needs its source takes the source lock first and then tries the destination lock. Reads of a root that is not writable hold only an existing
metadata lock: they bind no volume and run no probe, reclamation, or recovery.

## Root lifecycle

`atoms.coordinator.lifecycle` classifies every `(project_root, metadata_root)` pair into one of five `LifecycleState` values. `read_lifecycle_state`
returns the value, creates nothing, and runs no recovery. Classification reads the metadata root, the host's `/etc/machine-id`, and the project root's
identity. It does not examine `.#~root-claim` or the operation phase, so commands check those separately.

| `LifecycleState` | Evidence |
| ---|--- |
| `WRITABLE` | The `root_lifecycle` row matches this host and path and stores `writable`. |
| `READ_ONLY_SERVICEABLE` | The row matches and stores `read-only-serviceable`: a granted replica or a cold-admitted tree. |
| `READ_ONLY_UNSERVICEABLE` | The row matches and stores `read-only-unserviceable`: a completed replica awaiting its grant, or a `register`, `replicate`, or `fork` whose operation is not `complete`. Every `user_version = 2` store also reads as this state, with no row. |
| `METADATA_LESS` | No grant exists. The metadata root is absent; or it holds no lock and no database; or its database is absent, an empty pre-stamp file, or a complete version 4 store with no `root_lifecycle` row (an unstamped copy or an interrupted creation). A claim may still exist. |
| `BINDING_MISMATCHED` | A `root_lifecycle` row exists, but its `(machine_id, root_path)` is not this host and project path, or the project root is absent. |

A missing grant and a mismatched one are different states: `METADATA_LESS` has no row to compare, and `BINDING_MISMATCHED` has a row naming another host
or path. Neither an incomplete operation nor a surviving claim produces `BINDING_MISMATCHED`. A database without its lock file, an unknown
`user_version`, a wrong schema, a surviving non-empty rollback journal, or a WAL without its `-shm` file raises `MetadataStoreInvalid` instead of yielding
a state. An uncertified volume or an unreadable machine ID raises `CapabilityUnavailable`.

Version 3 raises `MetadataStoreInvalid` with `migrate_root_to_store_v4` guidance before ordinary
store open or lifecycle classification can return. This includes `read_lifecycle_state`,
`inspect_chain`, `read_path_state` and `migrate_root_to_lifecycle_v3`. Detached inspection reads
no carrier. Only the explicit store upgrade reads version 3 for migration.

Outcomes by state, where "refuses" means `PreconditionRefused`:

| Command | `WRITABLE` | `READ_ONLY_SERVICEABLE` | `READ_ONLY_UNSERVICEABLE` | `METADATA_LESS` | `BINDING_MISMATCHED` |
| ---|---|---|---|---|--- |
| `run_transaction`, `append_intent`, `ensure_files`, `read_preimage` | Runs after recovery | Refuses | Refuses | Refuses | Refuses |
| `read_chain` | Recovers, then reads | Quiescent read | Quiescent read; refuses version 2 and an incomplete operation | Refuses | Refuses |
| `inspect_chain` | Inspects, recovers unless malformed, inspects again | Inspects without recovery | Inspects without recovery, version 2 and incomplete operations included | Inspects without a lock | Refuses |
| `read_path_state` | Recovers, then reads | Quiescent read | `ReadNotAttempted` (lifecycle state) | `ReadNotAttempted` (lifecycle state) | `ReadNotAttempted` (lifecycle state) |
| `replicate_root`, `fork_root` (as source) | Recovers, then copies | Quiescent copy | Quiescent copy; refuses version 2 and an incomplete operation | Refuses | Refuses |
| `grant_read_serviceability` | Refuses | Rechecks, writes nothing | Grants when the operation is `complete`; refuses version 2 | Admits an existing chain | Refuses |
| `register_root` | Accepts only an exact retry of its own registration | Refuses | Resumes its own interrupted registration; otherwise refuses | Registers | Refuses |
| `migrate_root_to_lifecycle_v3` | Returns unchanged if already migrated; otherwise refuses | Refuses | Migrates version 2; otherwise refuses | Refuses | Refuses |
| `migrate_root_to_store_v4` | Upgrades version 3 or returns unchanged on version 4 | Same | Same, including incomplete operations. Refuses version 2 with lifecycle migration guidance | Raises `MetadataStoreInvalid` for an empty pre-stamp database. Otherwise refuses, including when metadata or the database is absent | Refuses |

- A **quiescent read** holds the existing metadata lock and runs no recovery. It requires a complete operation, no `.#~chain/.#~stage`, and a registered
  chain. Otherwise `read_chain` and the copies refuse, and `read_path_state` returns `ReadNotAttempted` with the quiescence prerequisite. `read_chain` and
  `read_path_state` treat an active transaction the same way. The copies do not check for one on a source that is not writable.
- An active transaction on a root without a usable grant raises `ChainStateInvalid` in place of the outcome above: for `read_chain` when metadata-less or
  mismatched, for `inspect_chain` when metadata-less, and for `read_path_state` in all three states that return the lifecycle prerequisite. A version 2 store
  is the exception: classification does not read its `active` row, so no command reports an active transaction there.
- `inspect_chain` on a root that is not writable reports a staged registration extending the tip as pending.

Lifecycle commands:

- **`register_root(backend, project_root, metadata_root, storage, genesis_payload, registered_surface)`** — writes `.#~root-claim`; inserts the
  `register` `root_operation` (`recorded`) and a `root_lifecycle` row (`read-only-unserviceable`, `origin = "register"`) in one store transaction;
  captures the baseline for `registered_surface` and publishes `GenesisEntry(genesis_payload, baseline)`; records the tree proof (`tree-durable`); removes
  the claim; and sets `writable` and `complete` in one store transaction. A retry must repeat the request exactly. A different request raises
  `RootOperationMismatch`. A well-formed chain with neither a grant nor a claim is refused, not adopted.
- **`replicate_root(backend, source_root, source_metadata_root, dest_root, dest_metadata_root, storage)`** — copies a source at its captured tip into a
  fresh destination. The destination directory is published already holding its claim, then the operation advances `recorded -> source-snapshot-durable ->
  tree-durable -> complete`. The result is `READ_ONLY_UNSERVICEABLE` until `grant_read_serviceability` admits it. An occupied destination is refused
  unless its claim or operation row matches the request. A retry
  needs the source until the destination holds every entry of the snapshot. Until then, even after `source-snapshot-durable`, a source tip that has moved
  raises `SourceSnapshotMoved`.
- **`grant_read_serviceability(backend, root, metadata_root, storage)`** — requires no claim, no `.#~chain/.#~stage`, and a well-formed registered
  chain. It moves a completed replica to `READ_ONLY_SERVICEABLE`, or creates a store for a metadata-less tree with `origin = "read-serviceability"`. The
  grant admits the structure of the chain. It does not compare project files with any recorded state.
- **`fork_root` / `resume_fork_root` / `read_pending_fork_operation`** — copies a source into a new `WRITABLE` root (`origin = "fork"`) with a fresh
  `GenesisEntry` and optional `DestinationOverride` files, through the same phases. `resume_fork_root` continues a pending fork from whatever evidence its
  destination holds: the claim alone before the store is stamped, or the operation row at any phase before `complete`. A metadata-less destination without
  a claim and a completed fork both have no pending operation, so resuming either raises `RootOperationMismatch`. So does a claim that
  disagrees with the row, or a pending operation that is not a fork. A mismatched or version 2 destination refuses.
- **`migrate_root_to_lifecycle_v3`** — upgrades a `user_version = 2` store directly to `SCHEMA_VERSION = 4` (`origin = "migration-v2"`, `state =
  "writable"`) after verifying a well-formed registered `.#~chain/` with no pending staged registration.
  A matching writable migration-v2 grant on version 4 permits a read-only retry.
- **`migrate_root_to_store_v4(backend, root, metadata_root, storage)`** upgrades a version 3 store
  under its existing metadata lock on the certified volume. It requires a matching host and
  canonical root binding and preserves the lifecycle and operation rows. It never creates a
  missing carrier, runs recovery or edits the chain. A valid matching version 4 retry writes nothing.

Before conversion, coordinate all readers, back up the database with its sidecars and rehearse
on copies. Older engines reject version 4. Both operators check the persisted WAL format even
on read-only retries. During upgrades they pin the original database file across the handoff
between the reader and writer. Both commands validate the exact historical catalog,
records and diagnostic journal domains before changing the store. Corruption raises
`MetadataStoreInvalid`. An active `ROLLING_BACK` with `UNDO_STARTED` or `UNDONE` refuses pending operator inspection because a prior
recovery may already have discarded preservation evidence. The next recovering lease resolves any other valid active transaction.

A fork may bind its source snapshot to a required set of states under a
project-relative prefix. `required_prefix` uses the same canonical relative
path grammar as the registered surface. `required_states` is sorted by path
and has no duplicates. Each state is a complete file or symlink state below
the prefix. With explicit `surface_paths`, the required paths must be exactly
the registered surface below the prefix. A checked fork can instead pass
`surface_paths=None` to derive its baseline from all non-directory paths
of the retained source snapshot with no dot-prefixed component. Required paths
in this form must also have no dot-prefixed component. The request retains its
choice of surface across interruption. A checked fork takes no destination overrides. Invalid
arguments refuse before claiming the destination. A fork without a prefix
takes no required states and keeps its original request format and identity.

At the first source snapshot, the non-directory entries below the prefix must
exactly match the required paths and their full states, including modes.
`SourceSnapshotRefused` leaves the destination without a writable grant. The
engine persists the snapshot only after this comparison passes. Resume uses the
check in the retained request and any snapshot that already passed it. With
`resume_fork_root(..., required_prefix=prefix)`, a missing or different retained
prefix raises `RootOperationMismatch` before resuming. A caller that passes
`require_snapshot_surface=True` also requires the retained snapshot-derived
surface and receives `RootOperationMismatch` for an explicit surface. A resume
needs the source until the destination holds the bytes and evidence needed to
complete.

`read_pending_fork_genesis_payload` reads a pending fork's intended genesis bytes
by operation ID, using the destination claim before stamping and the row
afterward. If both exist, their requests must agree. It needs no source access. A missing or different pending operation ID raises
`RootOperationMismatch`.

## Transactions

`run_transaction(backend, project_root, metadata_root, storage, spec, payloads) -> TransactionOutcome` executes a ten-stage protocol:

```
compile_spec(spec)
  -> _writable_recovery_lease (bind_project_volume + lock + resolve(binding, store))
  -> _registered_root + _require_no_pending + _require_admissible_fulfills
  -> admit(lease, compiled) [new_txid() + approve_for_project up to SCRATCH_ATTEMPTS = 3]
  -> create_workspace + capture_initial_surface (verify initial_surface & stage preimages)
  -> prepare_transaction (promote_staging + SQLite prepared/uncommitted + active row)
  -> append_entry (RegisteredEntry) + SQLite applying (registration_digest)
  -> for each effect (JournalState.STARTED -> mutate -> JournalState.DONE)
     + SQLite applied + verify_committed_surface
  -> finalize_commit:
       1. SQLite atomic CommitDecision.COMMITTED + TransactionState.COMMITTED
       2. append_entry (SettledEntry, ChainOutcome.COMMITTED)
       3. SQLite set_settlement_digest
       4. observe recovery snapshot -> run_plan (post-commit scratch cleanup + DetachActive)
```

1. **Compilation (`compile_spec`)** — validates `TransactionSpec` (`schema_version == 2`, identifiers, digests, exact surface coverage of touched paths,
   `dependencies` respecting `spec.effects` order `order[before] < order[after]`, and exact per-path timeline transitions from `initial_surface` to
   `final_surface`), producing a `CompiledSpec`.
2. **Lease entry and recovery (`_writable_recovery_lease`)** — acquires `<metadata_root>/lock`, verifies `LifecycleState.WRITABLE`,
   binds the volume and store, and runs `resolve(binding, store)` so any prior interrupted transaction is settled before new work is considered.
3. **Chain gate (`_registered_root`, `_require_no_pending`, `_require_admissible_fulfills`)** — reads and validates `.#~chain/`, refuses with
   `PendingUnresolved` if any `RegisteredEntry` is unsettled, and verifies that `spec.fulfills` (if set) names an existing `IntentEntry` in `.#~chain/` not
   already fulfilled by a committed settlement.
4. **Admission and scratch approval (`admit`)** — mints `txid = new_txid()` (`secrets.token_hex(16)`) and calls `approve_for_project(compiled,
   ProjectContext(binding, txid))` up to `SCRATCH_ATTEMPTS = 3` times, verifying that parents exist or are planned and non-casefold, no
   `.#~<txid>.<effect_id>.<role>` scratch leaf collides on disk, and all required backend capabilities are present (`ProjectApprovedSpec`).
   Fresh project approval raises `ProjectApprovalRefused` if a declared path resolves to a regular file with more than one link, using the same descriptor
   observation for kind, identity, and link count.
5. **Coherent capture (`capture_initial_surface`)** — creates `staging/<txid>/` and `work/<txid>/` under `metadata_root` (`create_workspace`), captures every
   path in `initial_surface` without following symlinks, verifies exact `PathState` equality against `initial_surface` (raising `PreconditionRefused` on
   mismatch), stages regular-file preimages into `staging/<txid>/`, and stages caller-supplied `PayloadSource` streams by digest in the same directory
   (raising `ProtocolError` if `PayloadSource.open` raises `KeyError`). It independently checks the opened regular file's link count and raises
   `PreconditionRefused` before durable preparation if the count exceeds one. The check includes traversal blockers and files whose digest was already staged.
6. **Preparation (`prepare_transaction`)** — promotes staged preimage blobs from `staging/<txid>/` into `<metadata_root>/blobs/sha256/<hex>`
   (`promote_staging`) and commits `transaction_record` (`TransactionState.PREPARED`, `CommitDecision.UNCOMMITTED`), `effect` rows (`JournalState.PENDING`),
   `blob` rows, and the singleton `active` row in one `atoms.db` transaction.
7. **Chain registration (`append_entry` and store writes)** — appends `RegisteredEntry` to `.#~chain/` with `previous` set to the current chain tip
   and persists `registration_digest` and `TransactionState.APPLYING` in `atoms.db`.
8. **Effect execution and postimage verification (`_apply_effect` and `verify_committed_surface`)** — for each effect in `spec.effects` order, persists
   `JournalState.STARTED`, executes the forward filesystem mutation (applying `exchange`, `transfer_noclobber`, `link_anchor`, `mkdir_child`, or `unlink_child`
   with parent directory `fsync`), and persists `JournalState.DONE`. Once all effects reach `DONE`, persists `TransactionState.APPLIED` and verifies
   postimages (`verify_committed_surface`, raising `EffectMismatch` on any discrepancy).
9. **Commit finalization (`finalize_commit`)** — (a) atomically persists `CommitDecision.COMMITTED` and `TransactionState.COMMITTED` in one `atoms.db`
   transaction (the durable commit point); (b) appends `SettledEntry(outcome=ChainOutcome.COMMITTED)` to `.#~chain/`; (c) persists `settlement_digest` in
   `atoms.db`; (d) observes a recovery snapshot and runs `run_plan(lease, approved, table, classify_recovery(snapshot))` to remove anchors/tombstones/work
   directories and detach `active` (raising `TransactionHalted` on `HaltPlan`), returning `TransactionOutcome(txid, outcome, registration, settlement,
   final_states)`.
10. **Caught execution rollback (`_roll_back`)** — on failure from registration through verification (except chain or store corruption
    and SQLite integrity errors), `_roll_back` reconciles chain registration, observes a recovery snapshot, and runs
    `run_plan(lease, approved, table, classify_recovery(snapshot))`. That plan persists `TransactionState.ROLLING_BACK`, executes reverse undo transforms and
    scratch removals, persists `TransactionState.ROLLED_BACK`, appends `SettledEntry(outcome=ChainOutcome.ROLLED_BACK)` and persists `settlement_digest` during
    `DetachActive`, and clears `active`. `_roll_back` then re-raises the caught exception (translating `EffectMismatch` to `PreconditionRefused`, or raising
    `TransactionHalted` if classification returns `HaltPlan`).

The Store can reuse a successful full coherence check for a subsequent write that changes only one
journal row of the same present, nonterminal, non-halted transaction with no halt diagnostic.
Journal writes on `COMMITTED` and `ROLLED_BACK` always take the full check. After acquiring the
SQLite writer lock it checks the private connection identity, data version, main and temporary schema
versions, and total row changes. It verifies one typed journal mutation, exactly one changed row,
and unchanged schema versions at the barrier. The checked schema has the expected tables and
triggers and an empty temporary catalog. The Store carries the new row count forward only after
COMMIT succeeds, using the versions sampled under the lock. Other writes and invalidated checks
take the full barrier, and public record loads always check full coherence. STARTED and DONE keep
their individual commits and liveness gates.

Standalone `append_intent(backend, project_root, metadata_root, storage, payload) -> str` enters `_writable_recovery_lease`, verifies no pending
registration exists, appends an `IntentEntry(payload)` after the current chain tip, and returns its 64-hex digest.

## Ensured files

`ensure_files(backend, project_root, metadata_root, storage, items, payloads)` takes
an ordered tuple of project-relative paths and file states (digest, length and
creation mode). The payload source opens fresh binary streams by digest. One
writable recovery lease covers the entire call. The root must be registered and
writable, with no transaction left unsettled after recovery. Before creating any
workspace or target, the command rejects malformed paths, reserved components
and duplicates. File declarations must have a valid digest, byte length, and
creation mode. The project resolver checks each target for containment,
mount membership, lookup constraints and path limits.

For each item in order:

- A present file must be regular, have one link, and match the declared digest
  and length when read in full. Its permission mode is ignored. A mismatch or
  wrong path kind refuses without replacing the occupant.
- For an absent file, the command creates missing parent directories, streams
  the payload into the private `staging/<opid>/` workspace, and verifies its
  digest and length. It sets the declared mode, flushes the staged file, and
  transfers it without clobbering. If another file occupies the destination by
  the time of transfer, the command verifies it as a present file. For a file
  it publishes, the command checks the live name against the staged inode and
  checks the file's bytes, length and mode again.
- The command flushes the verified file and its parent, then flushes the
  directory entries up to the root. It can skip a directory flush only for an
  entry it already made durable in this call. Each item is durable before the
  next is created, including items left visible by an earlier attempt.

Success returns the created paths in input order. Each listed file was verified
under the lease and its bytes and full path made durable. The command adds no
chain entry. Recovery on entry may register or settle an earlier transaction.

The operation has no rollback. A refusal leaves the item's target as it was,
and later items are untouched. An error after publication can leave a whole
file visible whose durability is unknown. A retry reads and flushes it before
relying on it. Under the lease, the command skips workspace IDs owned by any retained
transaction record and refuses if all three attempts collide. On an acquisition error,
the store attempts to remove the empty directories it created and flush their parents,
preserving the original error and any foreign occupant. This also applies to transaction workspace
acquisition. Once acquired, the ensured-file workspace is removed on return or error.
Process interruption or failed cleanup can leave a private metadata workspace for the
next lease to reclaim. Reclamation removes unowned workspaces, removing regular staged
files and refusing other occupants.

## Recovery

Every entry into `_recovery_lease` or `_writable_recovery_lease` invokes `resolve(binding, store)` (`atoms.coordinator.recover`) before returning control
to the command, and `inspect_chain` invokes it on a writable root whose chain is not malformed. Orphan workspaces and blobs are already gone by then: the
leased stack removes them, not `resolve`.

1. **Chain validation** — reads `active` and the complete `.#~chain/`. An absent chain with no active transaction returns at once. An existing chain is
   validated **even when no transaction is active**, so a malformed chain raises `ChainStateInvalid` on an otherwise idle root. An active
   transaction with an absent or empty chain raises it too.
2. **Chain reconciliation (`_derive_reconciliation`)** — compares the chain with the active `transaction_record` without writing. If a matching
   `RegisteredEntry` or `SettledEntry` exists whose digest is not yet in the record, the plan backfills it. If the record is `PREPARED` with every journal
   `PENDING` and no `RegisteredEntry` exists, the plan appends one before rolling back. A terminal record without a `SettledEntry` gets one appended.
   Contradictory or duplicate bindings raise `ChainStateInvalid`.
3. **Earlier halts** — a record already halted on either path below raises `TransactionHalted` with its stored diagnostic, before any reconciliation write.
4. **Reconciliation writes** — finishes or removes a surviving `.#~chain/.#~stage`, makes at most one append, and records the digests. A stale staging leaf
   is removed even when no transaction is active. With no active transaction, `resolve` then returns.
5. **Approval** — recompiles `spec_json`, decodes `approval_evidence`, and compares the recorded directory topology with the live one. A difference takes
   the assembly halt path below.
6. **Snapshot observation (`_observe_snapshot`)** — inspects the live state and inode identity (`(dev, ino)`) of every effect path and scratch path. An
   engine-created hardlink anchor is part of the effect's tuple, so recovery accepts a regular file while its anchor exists. For a possible unfinished file build,
   recovery compares the observed staging descriptor with the planned blob.
7. **Classification (`classify_recovery` in `atoms.core.recovery.classifier`)** — maps the snapshot to a plan or a `HaltPlan`, without side effects.
8. **Plan execution (`run_plan`)** — applies the plan as described under [Plan execution and halts](#plan-execution-and-halts).

### Choosing a direction

A commit decision that contradicts the transaction state halts, and so does an illegal sequence of effect journals. Otherwise the state decides:

- **`ROLLED_BACK`** — only `DetachActive` remains, and the live paths are not judged. In every other state, an effect or scratch path holding a special
  file, an inaccessible entry, or an entry that changed while it was read halts first.
- **`COMMITTED`** — cleanup. Every persistent path must equal `final_surface`. Cleanup then removes each retained staging file, tombstone, or anchor, which
  must match the effect's preimage. A leftover scratch entry for a created file or directory halts. Cleanup never preserves drift.
- **`PREPARED`, `APPLYING`, `APPLIED`, `ROLLING_BACK`** — rollback, in reverse effect order.

### Rollback decisions

Ordinary undo moves through `UNDO_STARTED` to `UNDONE`. When a started effect must preserve
another writer's entry, recovery commits `PRESERVING` before any exchange or removal. A move or
directory can also enter `PRESERVING` from `UNDO_STARTED` when the evidence below selects
preservation. After cleanup and its flushes, recovery commits `PRESERVED`. Pending drift never
changes the effect journal. Only the terminal transaction writes the rollback result.

"External" means a state that is neither the effect's preimage nor its postimage. Any tuple
outside these rules halts.

| `EffectVariant` | `JournalState` | Live tuple | Decision |
| ---|---|---|--- |
| any | `PENDING` | Scratch absent, target in an admissible frontier state | No action |
| any | `PENDING` | Scratch absent, target drifted | Preserve the target |
| any | `UNDONE` | Scratch absent, target in an admissible frontier state | No action |
| `replace_file` | `STARTED`, `UNDO_STARTED` | Target `pre`; staging absent, unfinished, or `post` | Remove any staging |
| `replace_file` | `STARTED`, `DONE`, `UNDO_STARTED` | Target `post`, staging `pre` | Exchange back, remove staging |
| `replace_file` | `STARTED` | Target `post`, staging external | Exchange back so the external bytes return to the target, remove staging, preserve |
| `create_file_no_clobber` | `STARTED`, `UNDO_STARTED` | Target absent; staging absent, unfinished, or `post` | Remove any staging |
| `create_file_no_clobber` | `STARTED`, `DONE`, `UNDO_STARTED` | Target `post`, staging absent | Move the target to staging, remove it |
| `create_file_no_clobber` | `STARTED` | Target `post` with staging present, or target external; staging absent, unfinished, or `post` | Remove any staging, preserve the target |
| `delete_path` | `STARTED`, `DONE`, `UNDO_STARTED` | Target absent, tombstone `pre` | Move the tombstone back |
| `delete_path` | `STARTED`, `UNDO_STARTED` | Target `pre`, tombstone absent | No filesystem change |
| `move_no_clobber` | `STARTED`, `DONE`, `UNDO_STARTED` | Source absent; destination and anchor one inode holding `source_pre` | Move the destination back, remove the anchor |
| `move_no_clobber` | `STARTED`, `UNDO_STARTED` | Source `source_pre`, destination absent; anchor absent or the same inode | Remove any anchor |
| `move_no_clobber` | `STARTED`, `UNDO_STARTED` | Source, destination, and anchor all one inode holding `source_pre` | Remove the destination and the anchor |
| `move_no_clobber` | `STARTED`, `UNDO_STARTED` | Source and destination absent, anchor `source_pre` | Link the source from the anchor, remove the anchor |
| `move_no_clobber` | `STARTED`, `UNDO_STARTED` | Source and anchor one inode holding `source_pre`, destination external | Remove the anchor, preserve the destination |
| `create_directory` | `STARTED`, `UNDO_STARTED` | Target absent; work directory absent or attributable | Remove any work directory |
| `create_directory` | `STARTED`, `DONE`, `UNDO_STARTED` | Target `post` and empty, work directory absent | Remove the target |
| `create_directory` | `STARTED`, `UNDO_STARTED` | Target `post`, work directory the same inode | Remove both |
| `create_directory` | `STARTED`, `UNDO_STARTED` | Target `post` or external, work directory attributable but another inode | Remove the work directory, preserve the target |

On resuming `PRESERVING`, each of these decisions preserves the target or move destination.

| Effect | Live tuple | Remaining work |
| --- | --- | --- |
| Replacement with distinct states | Target `post`, external staging | Exchange once, remove postimage staging |
| Same replacement after exchange | External target, staging `post` or absent | Remove remaining staging |
| File creation | Target `post` or external, staging unfinished, `post` or absent | Remove remaining staging |
| Move | Source `source_pre`, external destination, anchor absent or the same inode as source | Remove remaining anchor |
| Directory creation | Target `post` or external, work absent or an attributable empty directory with a different identity | Remove remaining work |

A `PRESERVED` effect requires the cleaned form with absent scratch. A move's source may have
been reversed further and must match its reconstructed frontier. No transition or mutation is
repeated for a completed effect. Both markers contribute `external_drift_preserved` even when
only metadata work remains. If an earlier effect would change a protected entry, including its
identity, the entire proposal halts before execution. Other completed effects still require
independent evidence.

A regular file staged for creation requires comparison with the postimage blob in `STARTED`
and `PRESERVING`, including a fresh comparison before removal. For `PRESERVED`, unexpected
staging halts rollback without a blob comparison.

An unfinished build can be a strict byte prefix of the postimage blob, including an empty file for a nonempty blob. Recovery compares the bytes again
if it finds short staging beside the unchanged target in `UNDO_STARTED`. Divergent bytes halt recovery and leave the evidence intact.
A prefix may itself match the replacement preimage.

A writer can also die between the last write and the final mode change. The reserved
staging name then counts as unfinished if it holds a readable regular file at exactly
`0600`, the final mode differs, and length, digest and a byte comparison all match the
postimage, including for an empty file. Any live entry must be distinct. The same rule
covers equal-state and mode-only replacement with the original target intact, even when
the staged file matches the preimage. It authorizes only scratch removal in the unfinished
rows above. A masked creation mode earns no additional authority. An outsider who writes
identical bytes at that mode in the reserved slot can be indistinguishable from the writer.

Recovery repeats the comparison after restarting undo or preservation and again before
removal. A changed precondition halts before unlink. Existing stored halts keep their
diagnostic.

A work directory is attributable when it holds the effect's postimage, or is an empty
directory with no permissions beyond `0o700`. A directory that recovery would remove but that is not empty halts with `directory_not_empty`. When a
replacement has equal `pre` and `post`, the target must equal that state and rollback only removes staging. For `PENDING` and `UNDONE`, a target's
admissible frontier states are the postimage of the latest prior `DONE` effect on that path, either preimage or postimage of a latest prior `STARTED` or
`UNDO_STARTED` or `PRESERVING` effect, or the initial surface when none remains. Both
`UNDONE` and `PRESERVED` drop out of the frontier. Reverse journals allow a `DONE` prefix, one
optional `UNDO_STARTED` or `PRESERVING`, a sequence of `UNDONE` or `PRESERVED`, then a `PENDING` tail.

Recovery distinguishes four outcomes for evidence it did not expect:

- **Preservation** leaves another writer's bytes at the target and continues. Recovery then settles `"rolled-back"`, with
  `rollback_result` `external_drift_preserved` instead of `restored`.
- **Refusal** (`PreconditionRefused`, `ProjectApprovalRefused`, `PendingUnresolved`) declines a request. It records no halt.
- **Halt** (`TransactionHalted`) freezes the transaction because its effects cannot be attributed safely.
- **Invalidation** (`ChainStateInvalid`, `MetadataStoreInvalid`) means the chain or store cannot be trusted. It writes no halt row and attempts no
  rollback. A missing or corrupt blob file is in this class.

Once evidence selects preservation, interruptions during rollback preserve the same external
entry and settlement on restart, assuming no further writer intervenes. This includes a file
or directory matching the intended postimage while distinct scratch survives. A matching
creation first seen alone still follows ordinary undo.

### Plan execution and halts

`run_plan` persists each journal and state step in its own store transaction. Before each filesystem mutation it observes again what that step
covers and authorizes the step against it. During rollback that is the effect's own paths and scratch entry. During committed cleanup it is only the
scratch entry being removed. Drift anywhere else does not stop the step. `DetachActive` first makes the matching `SettledEntry` durable and records `settlement_digest`, then clears `active`.

A transaction can halt in two ways, and each is persisted before it is raised:

1. **Classification or execution halt.** Classification returned `HaltPlan`, an observation changed before a mutation (`plan_precondition_changed`), or the
   filesystem denied a mutation (`mutation_denied`). `run_plan` sets `state` to `halted` and writes `halt_diagnostic` in one store transaction,
   then **returns** the `HaltPlan`. Its callers (`resolve`, `_roll_back`, and `finalize_commit`) raise `TransactionHalted`.
2. **Assembly halt.** The directory topology no longer matches the approval. `resolve` writes `assembly_halt` and raises `TransactionHalted`. The record's
   `state` does not change to `halted`. Only `resolve` takes this path, and it runs no plan.

Both leave `active` attached and the effect journals unchanged from then on, and every later `resolve` raises the stored diagnostic. The engine has no
command that clears a halt. [records.md](records.md#recorded-evidence) describes both documents and their operator actions.

## Inspection and reads

On writable roots, reads and inspections that run recovery can change project files
and append chain entries before returning.

- **`read_chain(backend, project_root, metadata_root, storage) -> ChainView`** — on a `WRITABLE` root, enters `_recovery_lease` and returns
  `ChainView(genesis_digest, entries, tip)` (`atoms.coordinator.commands`); on a `READ_ONLY_SERVICEABLE` root, validates and returns the quiescent chain view.
- **`inspect_chain(backend, project_root, metadata_root, storage) -> ChainInspection`** — on writable roots, inspects first. Unless malformed, it runs recovery
  and inspects again. Returns `WellFormedChain(genesis_digest, entries, tip, pending)`, `MalformedChain(defect)` or `AbsentChain`.
- **`inspect_chain_detached(backend, project_root) -> ChainInspection`** — inspects `<project_root>/.#~chain/` directly without opening `metadata_root` or
  acquiring a project lock.
- **`capture_states(backend, root, paths) -> tuple[tuple[str, PathState], ...]`** — takes a 3-argument `(backend, root, paths)` call (where `paths` is a
  duplicate-free `tuple[str, ...]`) without acquiring a metadata lease, and returns `(path, PathState)` pairs in the caller's tuple order.
- **`read_path_state(backend, project_root, metadata_root, storage, path) -> PathReadResult`** — returns `PathObserved(state)`, `ReadNotAttempted`
  for a failed read prerequisite, or `ReadUnestablished` for an unrepresentable entry or routine I/O failure. Recovery halts propagate.
  A successful read can report a `FileState` for a regular file with more than one link.
- **`read_preimage(backend, project_root, metadata_root, storage, txid, path, *, max_bytes) -> bytes`** — enters `_writable_recovery_lease`, looks up the
  settled (`COMMITTED` or `ROLLED_BACK`) `transaction_record` and `RegisteredEntry` for `txid`, verifies that `path` was a regular `FileState` in the
  registered `initial_surface` with `byte_len <= max_bytes`, reads and verifies the content-addressed blob from `<metadata_root>/blobs/sha256/<digest>`, and
  returns its bytes. Unavailable history or excess length raises `PreconditionRefused`. A missing or corrupt indexed blob raises `MetadataStoreInvalid`.

## Failure

All domain errors inherit from `AtomsError` (`atoms.core.errors`):

| Exception class | Module | When raised and protocol post-condition |
| ---|---|--- |
| `ProtocolError` | `atoms.core.errors` | Caller violated a synchronous API contract: passed non-exact argument types, omitted a required `PayloadSource` digest (`KeyError`), attempted a nested store write transaction, or passed an unapproved or mismatched `ProjectApprovedSpec`. |
| `SpecValidationError` | `atoms.core.errors` | Malformed `TransactionSpec`, invalid relative path or identifier, non-canonical digest/mode, surface coverage mismatch, or dependency ordering violation during `compile_spec`. Raised before acquiring a project lease. |
| `CapabilityUnavailable` | `atoms.core.errors` | Volume tuple is not in `CERTIFIED_ALLOWLIST`, SQLite-WAL probe fails, or a required `Capability` is missing. The transaction cannot proceed. |
| `ProjectApprovalRefused` | `atoms.core.errors` | Approval encounters an unplanned missing parent, a non-directory parent, a symlink, mount boundary or casefold directory during traversal, or a regular file with `st_nlink > 1`. Raised before `prepare_transaction`. |
| `PreconditionRefused` | `atoms.core.errors` | Root lifecycle state or `(machine_id, root_path)` binding refuses the operation (including subclasses `RootOperationMismatch` and `SourceSnapshotMoved` in `atoms.coordinator.lifecycle`; note `RootOperationInvalid` subclasses `AtomsError` directly when on-disk root-operation state is malformed), admission exhausts three txid attempts, live `PathState` mismatches `initial_surface`, initial-surface capture observes a regular file with `st_nlink > 1`, `read_preimage` cannot serve a requested preimage, or `verify_committed_surface` detects an `EffectMismatch` (after `_roll_back` settles `ROLLED_BACK`). |
| `PendingUnresolved` | `atoms.chain.errors` | `.#~chain/` contains an unsettled `RegisteredEntry` that recovery could not resolve. Refuses new transactions and intents. |
| `TransactionHalted` | `atoms.core.errors` | Recovery could not attribute an effect's live state, could not complete an authorized step, or found the approved directory topology changed. The halt is stored in `halt_diagnostic` (with `TransactionState.HALTED`) or in `assembly_halt` (state unchanged), and `active` stays attached. Later recovering lease entries raise it again. |
| `MetadataStoreInvalid` | `atoms.store.errors` | `atoms.db` fails SQLite header, pragma, schema (`SCHEMA_VERSION = 4`), foreign-key, or row-decode validation, or an indexed blob file is missing or corrupt. Propagates immediately without a halt or a rollback. |
| `ChainStateInvalid` | `atoms.chain.errors` | `.#~chain/` contains non-canonical JSON, duplicate keys, unknown fields, digest mismatches, sibling branches, or conflicting settlements; or an active transaction has no chain or contradicts it. A malformed chain raises even when no transaction is active. Propagates immediately without a halt or a rollback. |
