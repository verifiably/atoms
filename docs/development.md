# Development and Verification Guide

Type: guide; document types 1. This guide covers setting up a development environment, running the local hygiene and test gates, configuring the test volume, sweeping a consumer through persistence cuts, understanding hosted CI coverage, and running the QEMU crash-certification harness. For the authoritative contracts, see [records.md](records.md), [protocol.md](protocol.md), and [durability.md](durability.md).

## Setup and layout

Install the locked Python environment and enable the repository git hooks from a checkout or
worktree root:

```sh
cd python && uv sync --frozen
git config core.hooksPath .githooks
```

The package lives under `python/src/atoms/` with strict downward dependency layers
(`persistence_cut -> coordinator -> {store, chain, fs, core}` and `{store, chain, fs} -> core`;
`persistence_cut` also uses the layers beneath `coordinator`), accompanied by the QEMU
crash-certification harness under `python/tools/certify/`:

| Path | Responsibility |
|---|---|
| `python/src/atoms/core/` | Pure domain types and algorithms: relative paths (`paths.py`), `PathState` fingerprints (`fingerprint.py`), `.#~` scratch naming (`scratch.py`), primitive effects (`effects.py`), `TransactionSpec` (`spec.py`), `compile_spec` (`compiler.py`), timelines (`timeline.py`), RFC 8785 JCS (`canonical.py`), `Capability` (`capabilities.py`), and pure recovery classification (`recovery/`). |
| `python/src/atoms/fs/` | Capability backend protocol and `AuditedBackend` descriptor provenance tracker (`backend.py`), Linux syscall backend (`linux.py`), platform revision (`platform.py`), volume configuration and `CERTIFIED_ALLOWLIST` (`volume.py`), volume binding (`binding.py`), runtime volume and SQLite-WAL probes (`probe.py`), anchored path resolution (`resolve.py`, `lookup.py`, `observe.py`), and project approval (`approval.py`, `judgment.py`, `topology.py`). |
| `python/src/atoms/store/` | SQLite 3 WAL metadata store connection and pragma enforcement (`connection.py`), `SCHEMA_VERSION = 4` DDL (`schema.py`), typed row models (`records.py`: `StoredRecord`, `EffectJournalState`, `RootLifecycleRow`, `RootOperationRow`, `AssemblyHalt`), content-addressed preimage storage (`blobs.py`), and per-txid workspace management (`workspace.py`: `create_workspace`, `reopen_workspace`, `list_workspaces`, `remove_workspace`, `Workspace`). |
| `python/src/atoms/chain/` | Project-local `.#~chain/` entry schemas (`model.py`), canonical reader (`read.py`), staged atomic publication (`append.py`), and chain validation/inspection (`inspect.py`). |
| `python/src/atoms/coordinator/` | Lease wrapper (`lease.py`), project/recovery/creation lease context managers (`root.py`), root lifecycle helpers (`lifecycle.py`), private copy/fork orchestration (`_copy.py`), admission (`admission.py`: `admit`), coherent initial-surface capture (`capture.py`), SQLite preparation (`prepare.py`), forward effect execution and rollback (`execute.py`: `apply_effects`), postimage verification and commit finalization (`commit.py`: `verify_prepared_postimages`, `finalize_commit`), crash recovery (`recover.py`: `resolve`, `run_plan`), state transitions (`transitions.py`), and public entry points (`commands.py`). |
| `python/src/atoms/persistence_cut/` | Persistence-cut model, inert unless imported: the recorded event stream (`stream.py`), backend and store-commit recorder (`recorder.py`), durable world at a cut (`state.py`), survivor enumeration (`cells.py`), on-disk rebuild (`rebuild.py`), store and chain read-back, by transaction (`projection.py`), per-cell judgment through the consumer's own entry (`judge.py`), falsification arms (`sabotage.py`), the allocated workspace a consumer's root must lie in, with the checks every rebuild and discard in it runs first (`workspace.py`), the recording of one consumer act with one root under cut, with the arm that makes one effect fail so the act rolls back (`workload.py`), the named stages of a recording and the identity of each position (`stages.py`), the cut policy, the enumeration of a recording under it, the sweep that recovers each state in place and reports a verdict (`sweep.py`), the facts and cause of each position it could not observe, with the one-to-one match of a pin that names known ones (`pin.py`), the points at which a consumer's child process can be killed and their arming in it (`kill.py`), and the effect kinds the certified physical scenarios exercise (`effect_kinds.py`). |
| `python/tools/certify/` | QEMU/KVM `dm-log-writes` power-cut recording, prefix replay harness, self-check suite (`self_check.py`), and canonical JSON evidence writer (`record.py`). |
| `python/tools/check_doc_links.py` | Markdown relative-link and heading-anchor verifier run by `just check-hygiene` and CI. |
| `python/tests/` | Pytest suites covering unit, property, and integration tests. Coordinator, store and persistence-cut suites live in `coordinator/`, `store/` and `persistence_cut/`, with their builders and subprocess entry points under `fixtures/`. |

## Gates and test policy

Every `just` recipe runs through the timing and policy wrapper `tools/tt`, configured by
`.tt.toml` at the repository root (`automatic_broad = false`). Under that policy, mandatory
hygiene and the code checks always run locally while full-suite runs are skipped unless forced
or run in hosted CI:

| Command | Scope | Policy behavior |
|---|---|---|
| `just check-hygiene` | Runs `python3 tools/ops-check`, `python3 tools/ops-docs check`, `tasks check`, and `python3 python/tools/check_doc_links.py`. | Always runs (mandatory on every `pre-commit` and `pre-push`). |
| `just test-one <pytest args>` | Runs `pytest` on focused files, tests, or `-k` expressions (paths relative to `python/`, e.g. `just test-one tests/test_compiler_structure.py`). | Always runs; primary inner-loop verification command. |
| `just check-code` | Runs `ruff check` and `pyright` inside `python/`. | Always runs (on every `pre-commit` and `pre-push`, and in `just check`). |
| `just test-fast` | Runs `pytest --testmon` across xdist workers sized by `host-budget run`, excluding the three long subprocess suites (`tests/coordinator/test_coordinator_kill_matrix.py`, `tests/persistence_cut/test_synthetic_matrix.py`, `tests/test_exerciser.py`), the five sweep suites of a consumer recording (`tests/persistence_cut/test_sweep.py`, `test_sweep_falsifications.py`, `test_sweep_confinement.py`, `test_pin.py` and `test_rollback.py`) and its kill suite (`tests/persistence_cut/test_kill.py`). | Broad target; force with `TT_FORCE=1 just test-fast`. |
| `just test` / `just test-full` | Runs the complete pytest suite across `xdist` workers sized by `host-budget run` (`-n auto --dist worksteal`). | `just test` obeys `.tt.toml`; `just test-full [pytest args]` forces the full suite unconditionally. |
| `just docs` | Runs `python3 tools/ops-docs write` to regenerate the `ops:identity` and `ops:family` regions in `README.md` and `AGENTS.md` from `identity.toml` and `tools/family.toml`. | Always runs when invoked. |

Each checkout keeps its testmon database in `python/.testmondata`. Run one testmon session per
checkout at a time and wait for it to finish before editing files. The testmon header lets
the timing wrapper distinguish affected runs from runs widened by a new database or changed
dependencies.

## Test volume and capability tests

Filesystem capability and coordinator integration tests require a real Linux filesystem (`ext4`,
`xfs`, or `btrfs` for low-level backend tests, and non-casefold `ext4` for project approval and
coordinator tests) rather than `tmpfs`. Test volume resolution in `python/tests/fs_support.py`
(`resolve_test_volume`) follows two rules:

1. **`ATOMS_TEST_VOLUME` override** — if the `ATOMS_TEST_VOLUME` environment variable is set to an
   existing writable directory on `ext4`, `xfs`, or `btrfs`, tests allocate their temporary
   directories inside it.
2. **Repository `.atoms-test-volume` directory** — otherwise, if the repository checkout itself
   sits on `ext4`, `xfs`, or `btrfs`, tests create and use `<repo>/.atoms-test-volume/`
   automatically.

Two additional optional environment variables control specialized test fixtures:

- **`ATOMS_CASEFOLD_VOLUME`** — path to a writable directory on an `ext4` volume formatted with
  `-O casefold`, used by `python/tests/test_fs_resolve_casefold.py` to test kernel
  `FS_CASEFOLD_FL` rejection on live casefold directories. When unset, those 7 tests skip cleanly.
- **`ATOMS_CERTIFICATION_DIR`** — path to a directory laid out like the records repository's
  `docs/certification/` (each `certification_ref` resolves to its path below that directory, so
  `docs/certification/64bit/<name>.json` reads `<dir>/64bit/<name>.json`), used by
  `python/tests/test_certification_record.py` in place of an in-tree certification
  directory or a local `records` checkout.

On the certified developer host (whose kernel and ext4 mount match `CERTIFIED_ALLOWLIST`),
coordinator tests exercise the production volume allowlist directly. On uncertified kernels or
runner filesystems, `python/tests/conftest.py` supplies an explicit test-only allowlist fixture
where appropriate while keeping production `certify_volume` fail-closed tests intact.

## Consumer-path persistence cuts

`atoms.persistence_cut` sweeps a consumer's own write act through every crash state the
persistence model allows, and lets the consumer judge what its own recovery and read return.
It holds no second recovery authority: each state is recovered by the engine, through the
consumer's entry. A consumer drives it from a test:

```python
import pytest
from atoms.fs.platform import select_backend
from atoms.fs.volume import CERTIFIED_ALLOWLIST
from atoms.persistence_cut import CutPolicy, CutRoot, Workload, allocate_workspace, record, sweep

workspace = allocate_workspace(parent)            # a new private directory on the test volume
root = CutRoot(project_root, metadata_root)       # both inside workspace.path, already seeded
workload = Workload(name="publish", workspace=workspace, root=root, bystanders=(other_root,), act=act)
recording = record(workload, backend=select_backend(), patcher=pytest.MonkeyPatch())
report = sweep(
    recording,
    observe=observe,                              # a fresh entry and read, called twice per state
    expect=lambda position: new if position.decided else old,
    storage=storage,
    allowlist=CERTIFIED_ALLOWLIST,
    patcher=pytest.MonkeyPatch(),
    policy=CutPolicy(pre_record="boundary"),
)
assert report.verdict == "zero-violation"
```

- **The act** receives the recording backend and passes it wherever its composition root hands a
  backend to the engine. It must commit exactly one transaction, on the root under cut. Every
  other root it enters is declared as a bystander, which it may lock and probe but not write;
  `record` refuses anything else with `RecordingRefused`. All roots are absolute, normalised paths,
  and neither directory of the root under cut may hold the other.
- **The workspace** bounds what a sweep may destroy. By default each state is rebuilt in place, at
  the recorded paths, because the store binds its root's path. Before every rebuild the harness
  checks that the workspace is the one this process allocated, that the directories of every root
  recorded in it are the ones it recorded or last rebuilt, and that every bystander directory is the
  one that was there when its recording began, or the harness's own rebuild of it, and overlaps
  nothing the harness removes. A failed check raises `WorkspaceRefused` before anything is removed.
  A sweep given `roots` instead rebuilds each state in the absent or empty directories that callable
  names, and removes them once the state is judged; it runs the same checks before both steps, and
  removes nothing either if a directory is no longer the one it rebuilt in.
  `workspace.discard()` runs the workspace checks, removes the roots and returns whatever else it
  left there. A real root never belongs in one.
- **The patcher** must be made for the call. `record` and `sweep` undo every patch on it, the
  caller's included, by calling `patcher.undo()`; pass a new `pytest.MonkeyPatch()`, never a shared
  fixture.
- **The default policy** sweeps every subset of the pending writes at each cut, up to `pending_cap`.
  `pre_record="boundary"` narrows only the cuts before the act's `prepared` commit, to the subsets
  with none, all, each one alone and each one absent, and the report counts what it left out.
  Bystanders are never cut: they keep their live state through the whole sweep, so a sweep says
  nothing about a crash that leaves one of them half written.

### Rename policies

`CutPolicy(rename_model="independent")` keeps each pending key separate, including
both halves of every rename. Use this default for adversarial regression checks.
`rename_model="ext4-jbd2"` requires a recording. From the prepared commit on,
each successful same-parent exchange or no-clobber transfer between an effect's
live name and its own staging or tombstone counts as one choice, forward or undo.
Choose neither endpoint change or both. When an unflushed staging insertion
precedes the rename, choose no change, insertion alone, or insertion followed by
both changes. Replay the insertion where it occurred, before intervening data
and mode units. Moves, work directories, chain entries, probes and file state keep
their existing rules. The cap still counts the original transactional keys.
Partial barriers, inconsistent inputs or ambiguous pairs raise `ValueError`.

Both models run on test hosts. To claim the
[ext4 bound](durability.md#same-directory-renames-in-the-persistence-cut-model),
match the actual directories against the production allowlist and pass the matching
entry to `atoms.persistence_cut.require_ext4_jbd2(entry)`. It raises
`CapabilityUnavailable` outside the reviewed configurations. It grants no capability.

`PositionIdentity.predecessors` lists reduced keys whose earlier insertion survives,
separately from last-write survivors. A position and its representative cell retain
the corresponding raw keys. Enumeration accounting and complete sweep reports
include `rename_model` and `rename_cuts`. Each affected stage and offset records
both keys, the optional predecessor, two excluded singleton masks and the legal
choices per pair. The independent product minus removed plus added combinations
equals the legal product, also the sum of structural skips, new cells and deduplicated
positions. Pre-record omissions stay in `left_out`. These fields survive `to_json()`.
A direct subset sweep reports a null model and no enumeration claim.

### Verdict

`SweepReport.verdict` is one of three values, and only the first supports the consumer's claim:

| Verdict | Meaning |
|---|---|
| `zero-violation` | Every covered position was observed on both entries and matched `expect`, with no residue. |
| `inconclusive` | Nothing contradicted `expect`, but some positions could not be observed: recovery halted as its model says it must, or refused access for an explained reason. Each is listed in `report.unobserved`. It certifies nothing. |
| `violation` | A disagreement, a change on the second entry, a failed side check or residue at a path of an undecided act. A reader that returns a value, or raises a refusal, where recovery halted is one: its answer is not an observation. |

### Pinning known unobserved positions

A test can hold a known `inconclusive` sweep steady with a pin: one `(PositionIdentity, cause)`
pair for each unobserved position, written out in the test and naming the open task that tracks
the cause. `report.check_pin(pin)` returns every mismatch and is empty only for a one-to-one match,
so the test fails when a known position starts to be observed, a new one appears or a cause
changes. Assert it beside `report.verdict == "inconclusive"` and keep every other assertion strict.
A pin is a regression check and certifies nothing; never widen one to make a test pass.

`halt_cause` derives the cause from what recovery observed and the act's recorded effect. The
classifier also recognizes historical staging diagnostics. A complete 0600 build that meets
the [rollback conditions](protocol.md#rollback-decisions) now recovers.

| Cause | What recovery finds |
|---|---|
| `staging-at-creation-mode` | The effect's staging file holds the whole postimage at the mode it was created with, before its final mode became durable. |
| `exchange-half-durable` | A replacement's new file is live, and the staging name that should hold the displaced one is absent. |
| `undo-half-durable` | While undoing a create, one file is present under both its live and staging names. |

Anything else is `unrecognised`, which a pin cannot name. Position identities are equal between two
recordings of one act from its `prepared` commit on, not before it, so `check_pin` refuses a pin
that names an earlier position.

### Rollback and process kills

`record(..., fail_effect=n)` makes the act's effect number `n`, counted from 0, fail before it writes
anything, so the recording holds the engine's rollback. `kill_points(recording)` lists both sides of
every store commit and of the marks `registration-durable`, `settlement-durable` and
`lease-released`. The consumer writes its own child process, sends it a pickled point, and runs the
act there on the backend `arm_kill` returns. Call `arm_kill` immediately before the act, after any
transaction that sets the child up: it takes the first transaction prepared after it, on any store,
for the act. Only death by `SIGKILL` counts as a kill, so the child must exit with a status of its
own when the stage never comes. Have the child also report what it entered and completed: kills on
opposite sides of one write can recover to the same value.

### What each tier claims

| Tier | Evidence | Claim |
|---|---|---|
| Model | `sweep` | The consumer's recovery and read in every state of the root under cut that the policy covers. |
| Process | Kills through `arm_kill` | The same outcome after a real process death, with the page cache intact. |
| Physical | The [crash-certification matrix](durability.md#crash-certification-matrix) | Power-cut behaviour of the engine's effects on a certified tuple. A consumer inherits it by effect kind, by asserting that `recording.effect_kinds` is a subset of `CERTIFIED_EFFECT_KINDS`. |

## Hosted CI

GitHub Actions (`.github/workflows/ci.yml` and `.github/workflows/release.yml`) runs
`just ci-python` forced on every branch push and `v*` release tag:

1. Runs `python3 tools/ops-check`, `python3 tools/ops-docs check`,
   `python3 python/tools/check_doc_links.py`, `ruff check`, and `pyright`.
2. Runs the full pytest suite on xdist workers and writes JUnit XML (`python/junit.xml`).
3. Runs `.github/scripts/check_ci_coverage.py` to verify that the JUnit report accounts for every
   test collected by `pytest --collect-only` and that only approved capability/environment skips
   occurred.

On standard GitHub-hosted Ubuntu runners, 11 tests skip by design across 6327 collected tests in
101 modules:

- **7 casefold-volume tests** in `python/tests/test_fs_resolve_casefold.py`
  (`ATOMS_CASEFOLD_VOLUME` unset).
- **3 bind-mount traversal tests** in `python/tests/test_fs_binding.py` and
  `python/tests/test_fs_resolve_conformance.py` (unprivileged user/mount namespaces unavailable on
  the runner).
- **1 allowlist record verification test**
  (`test_certification_record_matches_the_production_allowlist` in
  `python/tests/test_certification_record.py`) when the private `records` repository is not paired
  with the checkout. On a paired workstation where `tasks where --json` resolves
  `project.records`, this test runs and fails closed if the referenced JSON file is missing or
  invalid.

Hosted CI proves functional and crash-model correctness on the runner's kernel, but never
substitutes for running `just test-full` on the certified ext4 host tuple.

## Crash certification and recertification

The QEMU `dm-log-writes` certification harness (`python/tools/certify/`) requires a Linux host
with `/dev/kvm`, `qemu-system-x86_64`, `e2fsprogs`, and a readable host kernel image
(`/boot/vmlinuz-$(uname -r)` or `/lib/modules/$(uname -r)/vmlinuz`).

Before running a full guest sweep, verify the harness's own replay and invariant-detection logic
with its fast self-check:

```sh
(cd python && uv run --frozen python -m tools.certify self-check)
```

To run the certification harness without writing a permanent evidence file (for example, a single
scenario or an exploratory trial):

```sh
just certify --scenario minimal-replace --accel kvm
```

To check `ensure_files` against power loss, run each focused workload:

```sh
just certify-focus --workload fresh --accel kvm
just certify-focus --workload retry-after-bucket --accel kvm
just certify-focus --workload reuse-unflushed --accel kvm
```

The source checkout must be clean. When its volume differs from the certified
volume, pass `--target` with a directory on the certified volume. The guest
still runs the source checkout's code. Each run prints a `FOCUS-JSON` summary
with counts before item two, from item two until return, and from return onward.
All three windows must have replayed prefixes. The focus command takes no
`--record` and leaves the certification matrix unchanged.

Recording a canonical certification artifact is always opt-in via `--record <dir>`, where `<dir>`
is an existing directory (or one whose parent directory exists) and the run covers `--all`
scenarios with `--trials 1`:

```sh
# Write into the paired records repository:
RECORDS_DIR="$(tasks where | jq -er '.project.records // empty')" && \
  just certify --all --accel kvm --record "$RECORDS_DIR/docs/certification"

# Or write into a local scratch directory on an unpaired checkout:
just certify --all --accel kvm --record /tmp/atoms-certification
```

When recertifying after a host kernel upgrade (`chore/recertify-<kernel>`):

1. A kernel upgrade invalidates every `CERTIFIED_ALLOWLIST` entry, and the sweep certifies only
   the volume of the host it runs on, so each certified configuration needs its own sweep on a
   host with that volume. Run the full 9-scenario sweep with
   `--record "$RECORDS_DIR/docs/certification"` and commit the new
   `<date>-ext4-linux-<kernel>.json` file in `records`. When that basename would collide with
   another configuration's record, record into a subdirectory named for what sets the
   configuration apart (`--record "$RECORDS_DIR/docs/certification/64bit"`), never for the host.
2. Update each entry in `CERTIFIED_ALLOWLIST` in `python/src/atoms/fs/volume.py` to reference the
   new kernel identifier and its record's path as `certification_ref`
   (`docs/certification/[<feature>/]<date>-ext4-linux-<kernel>.json`).
3. Run `just check` and `just test-full` on each newly certified host, confirming
   `test_certification_record_matches_the_production_allowlist` passes against the new records
   before merging the branch.
