# Durability and Crash-Certification Standard

Type: standard; document types 1. Version: 1. Platform capability backends (`atoms.fs`), volume bindings (`VolumeConfiguration`), and storage profiles (`StorageProfile`) conform to this standard when they satisfy the eight primitive filesystem capabilities, pass the runtime volume allowlist and SQLite-WAL coherence probe, and pass the nine-scenario QEMU power-cut replay matrix with zero invariants violated. This standard underpins the on-disk structures in [records.md](records.md) and the transaction and recovery state machines in [protocol.md](protocol.md); see [development.md](development.md) for running the certification harness.

## Capabilities

The coordinator and recovery executor never issue ambient path-based `os.*` mutations against
`project_root`. Project mutations go through `Backend` (`atoms.fs.backend.Backend`,
audited at runtime by `AuditedBackend`) and relies on eight explicit capabilities defined in
`Capability` (`atoms.core.capabilities`):

| `Capability` enum member | Required by (`ALWAYS_REQUIRED` / `variant_capabilities` / `required_capabilities`) | Semantic guarantee | `LinuxBackend` mechanism (`atoms.fs.linux` & `atoms.fs.probe`) |
|---|---|---|---|
| `ANCHORED_TRAVERSAL` | `ALWAYS_REQUIRED` | Opens and resolves relative paths strictly beneath a pinned root directory descriptor without following symlinks, crossing mount points, or traversing procfs magic links. | `openat2(2)` with `RESOLVE_BENEATH \| RESOLVE_NO_SYMLINKS \| RESOLVE_NO_XDEV`. |
| `NOFOLLOW_COHERENT_READ` | `ReplaceFile`, file deletion and `MoveNoClobber` | Inspects and reads regular files, directories, and symlinks at the terminal component without following a terminal symlink, returning coherent `(dev, ino, mode, size, sha256)` state. | `fstatat(AT_SYMLINK_NOFOLLOW)`, `readlinkat(2)`, and `openat(O_RDONLY \| O_NONBLOCK \| O_NOFOLLOW \| O_CLOEXEC)` followed by `fstat(2)` verification. |
| `DURABLE_PUBLISH` | `ALWAYS_REQUIRED` | Flushes file data/metadata and parent directory entries to non-volatile media so a completed rename, link, or unlink survives a subsequent power cut. | `fsync(2)` on regular file descriptors and `O_RDONLY \| O_DIRECTORY` parent directory descriptors. |
| `ADVISORY_PROJECT_LOCK` | `ALWAYS_REQUIRED` | Acquires an exclusive advisory lock on `<metadata_root>/lock` that rejects a contending open file description (`EACCES` / `EAGAIN`). | `flock(fd, LOCK_EX \| LOCK_NB)` on `<metadata_root>/lock` (verified at bind time by `_probe_lock` across a second open file description in the same process). |
| `NOCLOBBER_TRANSFER` | `ALWAYS_REQUIRED` | Atomically renames a directory entry to a destination leaf only when the destination leaf is absent (`EEXIST` on collision), without overwriting an existing entry. | `renameat2(olddirfd, old, newdirfd, new, RENAME_NOREPLACE)`. |
| `ATOMIC_EXCHANGE` | `ReplaceFile` | Atomically swaps two entries in one directory without leaving either path absent. | `renameat2(dirfd, first, dirfd, second, RENAME_EXCHANGE)`. |
| `IDENTITY_ANCHOR` | `MoveNoClobber` | Materializes a hardlink anchor (`.#~<txid>.<effect_id>.anchor`) to the source file so recovery can verify `(dev, ino)` identity and restore the exact preimage. | `linkat(2)` relative to the held source parent directory descriptor, followed by coherent file and identity verification. |
| `SYMLINK_FINGERPRINT` | `DeletePath` with a `SymlinkState` preimage | Reads and creates symbolic links without dereferencing their targets and fingerprints `(target, mode)` coherently. | `readlinkat(2)`, `symlinkat(2)`, and `fstatat(AT_SYMLINK_NOFOLLOW)`. |

During project approval, the resolver checks directory flags with `FS_IOC_GETFLAGS`.
For a casefold directory (`FS_CASEFOLD_FL`, `0x40000000`), it raises `ProjectApprovalRefused`
to prevent filename and scratch collisions.

## Volume binding and allowlist

When `bind_project_volume` (`atoms.fs.binding`) binds `(project_root, metadata_root)`, it
resolves the live kernel and mount configuration, reclaims attributable probe debris, then
checks the allowlist before creating the probe layout and running durability probes.

- Both `project_root` and `metadata_root` must have the same mount ID and `st_dev`. Their
  volume must match a certified allowlist entry under the caller's declared `StorageProfile`.
- `VolumeConfiguration` captures six fields from the backend, kernel, and mounted filesystem:
  - `backend_id`: `"linux"`
  - `backend_revision`: `"linux-4"` (`BACKEND_REVISION` in `atoms.fs.platform`)
  - `kernel_identifier`: `os.uname().release` (for example, `"7.2.2-arch1-1"`)
  - `filesystem_type`: `"ext4"`
  - `barrier_options`: sorted tuple of durability options from `/proc/self/mountinfo`, including
    normalized defaults for omitted options (`("async", "barrier=1", "commit=5", "data=ordered")`)
  - `durability_features`: tuple of ext4 superblock feature bitmasks read with
    `EXT4_IOC_GET_TUNE_SB_PARAM` on the held directory descriptor (`("compat=0x3c", "incompat=0x246", "ro_compat=0x46b")`)
- `StorageProfile` (`atoms.fs.volume`) declares the underlying block-device contract. The
  production profile has `profile_id = "flush-honoring-disk.v1"` and contract
  `"completed FLUSH makes all previously completed writes durable; a completed FUA write is durable at completion"`.
- `CERTIFIED_ALLOWLIST` (`atoms.fs.volume`) pairs each accepted
  `(VolumeConfiguration, StorageProfile)` tuple with its `certification_ref`, the record's path
  in the records repository (`docs/certification/<date>-ext4-linux-<kernel>.json`, or
  `docs/certification/<feature>/<date>-ext4-linux-<kernel>.json`, a subdirectory named for what
  sets the configuration apart, when another record has the same basename). Every configuration field and the storage profile
  must match one entry. Matching `findmnt` output alone cannot establish a match. On a mismatch,
  binding and lifecycle verification raise `CapabilityUnavailable` before the coordinator opens `atoms.db`
  or mutates `project_root`. The refusal lists the observed configuration, declared profile,
  and certified tuples with their evidence references. To obtain evidence for a new tuple,
  follow the [recertification procedure](development.md#crash-certification-and-recertification). Two
  entries are certified, both on Linux `7.3.6-arch1-1` ext4 over `flush-honoring-disk.v1`:
  `incompat=0x246` and `incompat=0x2c6` (the latter with `64bit`), each with its own record.

## SQLite-WAL probe

Allowlist membership alone does not prove that the running kernel, filesystem, and SQLite build
coordinate WAL writers across processes on the target mount. During `bind_project_volume`,
`certify_volume` invokes `certify_sqlite_wal` (`atoms.fs.probe`) on `<metadata_root>/probe/certify.db`:

1. **Parent setup** — the binding process opens the database, selects `WAL` mode (refusing if
   SQLite reports another mode), sets `synchronous = FULL`, and commits `user_version = 1`.
2. **Contender refusal** — the parent takes the write lock with `BEGIN IMMEDIATE` and holds it. A
   separate Python process with a zero busy timeout must read the committed `user_version` `1`,
   and its own `BEGIN IMMEDIATE` must fail with `SQLITE_BUSY`.
3. **Release** — the parent commits, releasing the lock, before it judges the contender's result.
4. **Child write** — a second process, with a 30-second busy timeout, takes the write lock, must
   still read `1`, sets `user_version = 2`, and commits.
5. **Parent observation** — the parent's original connection must read `2`.

Each child has a 60-second limit. A child failure or timeout, a wrong version, a contender that
gets the lock, or an SQLite operational error in the parent raises `CapabilityUnavailable`. The
probe then removes `certify.db`, `certify.db-wal`, and `certify.db-shm`. Binding also empties
`probe/` before and after its probes.

A successful result is cached in memory for the life of the process. The key is the whole
`CertifiedVolume` (`atoms.fs.probe`): the mount ID, the device number of `metadata_root`, the full
`/proc/self/mountinfo` entry (device, mount point, mount options, filesystem type, and superblock
options), and the `VolumeConfiguration`. A remount that changes any of these runs the probe again.
Failures are not cached. The allowlist match and the backend capability probes run on every bind.

The probe establishes only that a held write lock excludes another process and that each process
sees the other's committed WAL state. It does not simulate a crash, replay a WAL after power loss,
or checkpoint. The [crash-certification matrix](#crash-certification-matrix) supplies the
power-cut evidence. It runs under QEMU before a tuple is allowlisted, never during a bind.

## Ensured files

`ensure_files` flushes each verified file and its parent directory before
proceeding to the next item. It also flushes the directories up to the project
root unless it already made the corresponding child entry durable during this
call. The same rule applies to files and directories found on retry. The
operation runs on the certified tuple and is outside the transaction
crash-certification matrix.

The focused QEMU check records two ensured files on a dm-log-writes device
and inspects every replayed prefix before engine recovery or retry. It checks
fresh placement, retry after creating unflushed bucket directories, and reuse
after an unflushed rename into the final path. A listed file is always absent
or whole. The first file is whole from the start of the second item's work,
and both are whole from the return mark before unmount. The three workload
summaries are separate from the certification record.

## Same-directory renames in the persistence-cut model

The optional `ext4-jbd2` model assumes that a successful rename on a healthy volume,
after journal replay with flushes honored, contributes both name updates or neither.
The boundary is Linux 7.3.6-arch1-1, backend linux-4, ext4 with a full journal and
fast_commit off, async, barrier=1, commit=5, data=ordered, compat 0x3c, incompat
0x246 or 0x2c6, ro_compat 0x46b and storage flush-honoring-disk.v1.
[ext4 rename and exchange](https://github.com/gregkh/linux/blob/v7.3.6/fs/ext4/namei.c#L3669-L3985)
update the names under a single journal handle.
[JBD2 waits for updates](https://github.com/gregkh/linux/blob/v7.3.6/fs/jbd2/commit.c#L431-L455)
and [replays committed transactions](https://docs.kernel.org/filesystems/ext4/journal.html).
Runtime rename probes alone cannot establish this assumption. It says nothing about
failed operations, unflushed file data, other names or other platforms. Extending it
to another configuration requires a separate evidence review.

The [consumer sweep](development.md#consumer-path-persistence-cuts) uses this assumption
only for the effect's own live and staging or tombstone names. Production admission
and the nine physical scenarios are unchanged. Neither caught workload tests undo
of a completed file creation, deletion or replacement. Physical certification still
requires no halt, including one the recovery model agrees with.

## Crash-certification matrix

A `(VolumeConfiguration, StorageProfile)` tuple may be added to `CERTIFIED_ALLOWLIST` only after
passing the QEMU `dm-log-writes` crash-certification harness (`python/tools/certify/`). The
harness boots a QEMU/KVM guest running the exact host kernel and `e2fsprogs`, records every
block-layer `WRITE`, `FLUSH`, and `FUA` operation via `dm-log-writes` across nine required
scenarios (`CERTIFICATION_SCENARIOS` in `python/tools/certify/record.py`), and replays every crash
prefix on fresh ext4 images:

| Scenario name | Workload exercised across power-cut prefixes |
|---|---|
| `minimal-create` | Single-file `CreateFileNoClobber` commit and post-commit cleanup. |
| `minimal-replace` | Single-file `ReplaceFile` atomic exchange (`RENAME_EXCHANGE`), staging swap, and commit. |
| `minimal-delete` | Single-file `DeletePath` tombstone transfer and commit. |
| `minimal-move` | Single-file `MoveNoClobber` anchor creation, noclobber transfer, and commit. |
| `minimal-mkdir` | Single-directory `CreateDirectory` work-directory setup, creation, and commit. |
| `corpus-write` | Multi-effect transaction combining directory creation and file creation/replacement in effect order. |
| `archive-move` | Cross-directory `MoveNoClobber` and `CreateFileNoClobber` batch exercising multi-effect path timelines and parent-directory `fsync` barriers. |
| `caught-rollback` | Single replacement rolled back via `_roll_back` after an injected failure. |
| `caught-rollback-move` | Same-directory move and failed replacement rolled back via `_roll_back` and verified back at `initial_surface`. |

For every replayed block-log prefix across all nine scenarios, the harness runs
`resolve(binding, store)` and verifies that:

- Neither `MetadataStoreInvalid`, `ChainStateInvalid`, nor `TransactionHalted` is raised.
- After recovery settles, every path in `project_root` matches the recovery model's fixed point
  (`initial_surface` when settled `"rolled-back"` or before registration, or `final_surface` when
  settled `"committed"`), with no leftover `.#~<txid>.*` scratch leaves.
- `.#~chain/` and `atoms.db` agree on the transaction's terminal outcome.

The harness enters recovery twice for each prefix and applies the first rule to both entries.
An entry that ends in a halt or a refusal is a violation, even when the recovery model
predicts the halt, the stored diagnostic matches it, the second entry repeats it, or a
file mode explains the refusal. The violation text carries the diagnostic.

Records whose `atoms_commit` predates this rule in the harness were counted by a verifier
that accepted, in the first entry, a halt matching the model, a durably recorded halt
raised before classification, and a repeated refusal explained by a file mode. It did not
look at whether the second entry halted. Their `violations` of `0` excludes none of these,
and the record holds nothing that could show one; only a fresh sweep supplies that
evidence. Of the current allowlist records, this covers the `incompat=0x2c6` one,
`e79be095` of 2026-11-29. The `incompat=0x246` one, `672aea2` of 2026-12-27, was counted
with every halt and refusal as a violation.

The resulting canonical JSON evidence file (`record_version = 1`, integer counts only,
`zero_violations = true`, verified by `python/tests/test_certification_record.py` against
`CERTIFIED_ALLOWLIST`) is stored in the project's `records` repository
(`docs/certification/[<feature>/]<date>-ext4-linux-<kernel>.json`):

| Top-level JSON field | Type and schema constraint |
|---|---|
| `record_version` | Integer `1`. |
| `date` | ISO 8601 `YYYY-MM-DD` string. |
| `configuration` | Object with `backend_id`, `backend_revision`, `kernel_identifier`, `filesystem_type`, `barrier_options`, `durability_features` matching `VolumeConfiguration`. |
| `storage` | Object with `profile_id` and `contract` matching `StorageProfile`. |
| `harness` | Object with `qemu_command`, `cache_mode` (`"writeback"`), `mkfs_command`, `mount_command`, `versions` (`qemu`, `e2fsprogs`, `kernel`), `replay_log_commit`, `log_format_version`. |
| `atoms_commit` | Non-empty git commit SHA string tested by the sweep. |
| `scenarios` | 9-element array in `CERTIFICATION_SCENARIOS` order; each row has `name`, `marks`, `prefixes`, `violations` (`0`), and `declared_cap`. |
| `zero_violations` | Boolean `true`. |

Each scenario row in `scenarios` records the exact crash-prefix replay counts:

```json
{
  "declared_cap": null,
  "marks": 90,
  "name": "minimal-create",
  "prefixes": 310,
  "violations": 0
}
```

When a certification run detects any invariant violation (`violations > 0`), the writer sets
`zero_violations = false` so `test_certification_record.py` and the allowlist verifier reject the
artifact immediately.

Sweeps of a consumer's own write act with `atoms.persistence_cut` are model evidence, and kills of
its child process are process evidence. Neither cuts power, so neither adds a certified tuple. A
consumer inherits this matrix's physical evidence only by effect kind: its recorded effect kinds
must be among those the nine scenarios exercise (`CERTIFIED_EFFECT_KINDS`). A sweep whose verdict is
`inconclusive` certifies nothing, even when its unobserved positions match a pin. The
[development guide](development.md#consumer-path-persistence-cuts) describes the tool.

## Platform scope

- **Certified production tuple:** Linux (`backend_id = "linux"`, `backend_revision = "linux-4"`)
  on non-casefold `ext4` mounted with `barrier=1,data=ordered` over `flush-honoring-disk.v1`
  storage, for the kernel release and ext4 feature masks of each `CERTIFIED_ALLOWLIST` entry.
- **Uncertified Linux configurations:** Unlisted kernels, `xfs`, `btrfs` and `nobarrier` mounts
  fail the allowlist check. Test fixtures can use other volumes via `.atoms-test-volume`.
  Project approval rejects casefold directories.
- **Other operating systems:** No macOS (`Darwin`) or Windows capability backend is implemented;
  `select_backend` (`atoms.fs.platform`) refuses non-Linux hosts.

## Versions

- **1 — 2026-11-04:** Initial public durability and crash-certification standard extracted from
  the Linux capability backend (`linux-4`), runtime volume/WAL probes, and nine-scenario QEMU
  `dm-log-writes` certification harness.
