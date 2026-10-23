# Release review: 0.1.0

Reviewed 2026-10-23 against the original recovery-evidence use case.

- The WAL test reproduces a real failure: a main-file-only copy is structurally
  sound but lacks a committed row. The online snapshot and isolated drill retain
  the row and pass independent scalar expectations.
- The source is opened read-only with WAL awareness. Only a detached temporary
  copy uses immutable mode; using that flag on a live source would be incorrect.
- Snapshot publication reserves a new directory exclusively and writes the
  receipt last. Existing user files/directories are preserved. Failed assertions
  do not publish a bundle. Incomplete bundles cannot pass a later drill.
- A drill verifies the bytes it actually copies, then inspects the copy. Strict
  JSON receipt parsing rejects duplicate keys, extra path fields, invalid types
  and unsupported versions. Artifact filenames are fixed, not receipt-controlled.
- Queries use query-only connections and a deny-by-default authorizer. Mutation,
  attach, schema operations, extensions and multiple statements are tested.
  Recursive queries and locked-source backup hit actual callback deadlines.
- Outputs never include SQL/results/check labels/source paths; subprocess
  privacy canaries test both assertion failure and malformed configuration.
- Windows testing exposed unclosed test fixture connections: SQLite's connection
  context manager handles transactions rather than closing. Fixtures now close
  explicitly, and the suite also passes with ResourceWarning treated as an error.
  Production connections already use explicit closing before temporary cleanup.
- Dependencies remain stdlib-only; no third-party source is copied. License
  compatibility and separate development tools are documented in THIRD_PARTY.md.
- Limits are explicit: plaintext data, trusted local filesystem/checks, best-effort
  deadlines, no application startup proof, no atomic multi-file power-loss promise,
  and no freshness claim without suitable assertions. SQLite before 3.31 is refused
  rather than silently ignoring a requested trusted-schema control.

40 tests pass locally on Windows/Python 3.13.16, exercising real SQLite and CLI
execution, corruption and tampering, foreign keys, configuration edge cases and
cleanup. Release gates additionally check Ruff security/correctness rules,
formatting, source/wheel builds, isolated wheel install/tests and uninstall.
Remote platform results are reported by GitHub Actions, not assumed here.
No known severe unresolved defect remained after this review.
