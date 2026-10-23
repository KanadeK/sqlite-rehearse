# sqlite-rehearse

[![CI](https://github.com/KanadeK/sqlite-rehearse/actions/workflows/ci.yml/badge.svg)](https://github.com/KanadeK/sqlite-rehearse/actions/workflows/ci.yml)

Create a consistent local SQLite snapshot, then rehearse recovery with your own
read-only data assertions. Python 3.11+, SQLite 3.31+ through Python's `sqlite3`,
no runtime package dependencies. [中文说明](README.zh-CN.md)

For maintainers of desktop apps, local automations and small self-hosted services:
a main-file copy can pass `integrity_check` while missing committed WAL rows.
sqlite-rehearse uses SQLite's online backup API, checks the detached copy, writes
a checksum receipt, and later restores that bundle into a temporary directory to
test it again. It never replaces a live database or runs an application server.

## Install and run the complete demo

```sh
git clone https://github.com/KanadeK/sqlite-rehearse.git
cd sqlite-rehearse
python -m venv .venv
# Linux/macOS:
. .venv/bin/activate
# Windows PowerShell instead: .\.venv\Scripts\Activate.ps1
python -m pip install .
python examples/demo.py
```

Expected: two JSON reports, both with `"ok": true`, two passing application
checks, and exit **0**. The demo creates a synthetic WAL database, checkpoints a
baseline row, commits a second row into WAL while keeping the writer open, then
runs the actual `snapshot` and `drill` commands. All its temporary data is removed.

If activation is restricted, use `.venv\Scripts\python.exe examples/demo.py` on
Windows or `.venv/bin/python examples/demo.py` on Unix. You can invoke the CLI as
`python -m sqlite_rehearse`. Installation comes from this repository; no PyPI
publication is implied.

## Use your own database

Create a check file describing data that must survive. This example assumes an
`events` table; adapt it to your application before using it on your own database:

```toml
[[checks]]
name = "Expected event count"
sql = "SELECT count(*) FROM events"
expect = 2

[[checks]]
name = "Required row"
sql = "SELECT value FROM events WHERE id = 2"
expect = "committed-in-wal"
```

Save as `checks.toml`, then run with your real local paths:

```sh
sqlite-rehearse snapshot app.sqlite3 backup-20261023 --checks checks.toml --format json
sqlite-rehearse drill backup-20261023 --checks checks.toml --format json
```

The source must be an existing regular SQLite file with a valid header. WAL and
rollback-journal databases are supported; missing input never creates a database.
The bundle's parent directory must already exist, and the bundle path must be
new. Existing files/directories are refused. A failed prepublication assertion
creates no bundle. A snapshot is a consistent state obtained during the backup
call; it is not guaranteed to represent exactly the instant the command started.

`snapshot` opens the source with `mode=ro` and does not checkpoint, rewrite or
change the source schema. SQLite may need/manage its normal shared-memory
sidecar when reading a live WAL database. All WAL files and writer coordination
must remain under SQLite's control. Never delete or manually copy live sidecars
as part of this workflow.

A completed bundle contains:

```text
backup-20261023/
  backup.sqlite3
  manifest.json
```

The versioned receipt records a SHA-256 digest, byte count, UTC creation time,
SQLite version and successful mechanical checks. It contains no source path,
table names, SQL, result values or check labels. The snapshot itself contains
the database's data, including any SQLite free pages; this tool does not redact
or encrypt it. Keep bundles and temporary storage private.

`drill` requires that receipt, rejects ambiguous SQLite sidecars, copies and
hashes the database into a private temporary directory, compares the receipt,
opens the detached copy read-only/immutable, runs full `integrity_check` and
`foreign_key_check`, and evaluates the supplied assertions. Temporary connections
close before their files are removed. The original bundle stays unchanged.

## Assertion semantics and reports

- A check must return **exactly one row and one column**. Zero/multiple rows or
  columns fail. Ordinary SELECT/CTE/aggregate queries work.
- Each check has exactly one `expect` (string/integer/finite float/boolean) or
  `expect_null = true`. Comparison uses Python/SQLite scalar equality; booleans
  correspond to 0/1. Use exact text or integer representations for money when
  floating-point equality would be inappropriate.
- Unknown configuration options, malformed UTF-8/TOML and unsupported types
  fail. At most 100 checks and a 1 MiB check file are accepted.
- `name` is an optional human label in your check file. Output uses only the
  one-based check position, status and fixed failure code; it does not echo SQL,
  labels, expected/actual values, or exception text.
- Write/schema/transaction/PRAGMA/ATTACH operations and extension loading are
  denied by a SQLite authorizer. Query-only connections add another write guard.
  Single-statement execution rejects appended statements.

`--format json` writes one JSON object to stdout. Exit **0** means the requested
checks passed; **1** means failed verification/assertions or a SQLite error;
**2** means arguments/configuration/filesystem failure. `application_checks: []`
means no business assertion was requested. Without `--checks`, a passing report
proves structural checks only, and does not establish application usability,
freshness or completeness. Add an assertion for the latest expected batch/row
when those properties matter. Data checks cannot prove recovery of your whole
application, credentials, attachments, configuration or deployment.

## Resource and trust boundaries

`--timeout 30` supplies a best-effort command deadline (maximum 3,600 seconds).
Backup progress, copy/hash chunks and SQLite VM progress are checked; a recursive
query and a locked-source backup have real deadline regression tests. OS I/O,
fsync, individual SQLite builtins and scheduling cannot be forcibly preempted
by these callbacks, so this is not a hard wall-clock or memory sandbox.
SQL/result values are limited to 16 MiB and SQL text to 1 MiB per connection.
Databases requiring larger values, encryption extensions or custom collations/
functions may fail verification and are outside the initial supported scope.

Use trusted local databases, check files and filesystem parents without concurrent
adversarial changes. Direct symbolic-link/reparse-point files and bundles are
refused. Ancestor filesystem permissions and races remain your environment's
responsibility. SHA-256 receipts detect accidental change against a trusted
receipt; a person able to rewrite both files can forge a new receipt. Receipts
are not signatures or independent proof of origin. There is no network client.

Allow temporary storage for a database copy, plus the final bundle when taking
a snapshot; drills need one additional database copy. The output directory is
reserved exclusively and its receipt written last. File contents are fsynced;
the multi-file bundle is not an atomic filesystem transaction or power-loss
guarantee. A partial bundle without a valid receipt fails a drill. Abrupt process
termination can leave temporary or incomplete output files for manual cleanup.

## Alternatives

[SQLite's official rsync tool](https://www.sqlite.org/rsync.html) makes consistent
copies; [Litestream](https://litestream.io/) provides continuous replication;
[RestoreVerify](https://github.com/RestoreVerify/restoreverify) supports multiple
engines and execution strategies. The existing
[sqlite-restore-drill](https://github.com/jg-noncelogic/sqlite-restore-drill) is a
useful educational WAL exercise. sqlite-rehearse focuses on reusable local
snapshot bundles, strict TOML scalar assertions, bounded queries and value-free
reports using the Python standard library. It does not provide remote storage,
scheduling, retention, point-in-time recovery or live production restores.
The implementation and fixtures were written independently.

## Test, uninstall and cleanup

```sh
python -m unittest discover -s tests -v
python -m pip uninstall sqlite-rehearse
```

Tests run real SQLite backups and subprocess CLI workflows. They exercise the
WAL omission failure, wrong expectations, denied SQL, deadlines, tampered and
corrupt bundles, foreign keys, strict receipt parsing and output privacy.
See [review](REVIEW.md), [contribution guide](CONTRIBUTING.md),
[security reporting](SECURITY.md), and [third-party notes](THIRD_PARTY.md).

Uninstalling leaves your deliberately created backup bundles intact. Remove a
specific bundle only after deciding you no longer need that backup. Demos clean
themselves; after an abrupt termination, inspect the specific `sqlite-rehearse-*`
temporary directory before deleting it, ensuring no process still uses it.
Delete the clone and virtual environment to remove a source installation.

MIT license. Version 0.1.0; [changelog](CHANGELOG.md).
