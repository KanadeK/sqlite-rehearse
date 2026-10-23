"""Disposable WAL snapshot and recovery demonstration, with real CLI commands."""

import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path


def main():
    checks = Path(__file__).with_name("checks.toml")
    with tempfile.TemporaryDirectory(prefix="sqlite-rehearse-demo-") as directory:
        root = Path(directory)
        source, bundle = root / "live.sqlite3", root / "bundle"
        with closing(sqlite3.connect(source)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, value TEXT)")
            writer.execute("INSERT INTO events VALUES (1, 'baseline')")
            writer.commit()
            writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            writer.execute("INSERT INTO events VALUES (2, 'committed-in-wal')")
            writer.commit()
            for arguments in (
                ["snapshot", str(source), str(bundle)],
                ["drill", str(bundle)],
            ):
                result = subprocess.run(  # noqa: S603 - fixed interpreter and module, argv only
                    [
                        sys.executable,
                        "-m",
                        "sqlite_rehearse",
                        *arguments,
                        "--checks",
                        str(checks),
                        "--format",
                        "json",
                    ],
                    check=False,
                    timeout=30,
                )
                if result.returncode:
                    return result.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
