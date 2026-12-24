# Development and Verification Guide

Type: guide; document types 1. This guide covers setting up a development environment, running the local hygiene and test gates, configuring the test volume, understanding hosted CI coverage, and running the QEMU crash-certification harness. For the authoritative contracts, see [records.md](records.md), [protocol.md](protocol.md), and [durability.md](durability.md).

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
| `python/src/atoms/store/` | SQLite 3 WAL metadata store connection and pragma enforcement (`connection.py`), `SCHEMA_VERSION = 3` DDL (`schema.py`), typed row models (`records.py`: `StoredRecord`, `EffectJournalState`, `RootLifecycleRow`, `RootOperationRow`, `AssemblyHalt`), content-addressed preimage storage (`blobs.py`), and per-txid workspace management (`workspace.py`: `create_workspace`, `reopen_workspace`, `list_workspaces`, `remove_workspace`, `Workspace`). |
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
