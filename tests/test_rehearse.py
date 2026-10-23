import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from sqlite_rehearse.core import (
    DATABASE,
    RECEIPT,
    Check,
    Deadline,
    RehearseError,
    drill,
    load_checks,
    load_manifest,
    snapshot,
)

ROOT = Path(__file__).resolve().parents[1]


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "source.sqlite3"
        self.connection = sqlite3.connect(self.source)
        self.addCleanup(self.connection.close)
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA wal_autocheckpoint=0")
        self.connection.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, value TEXT)")
        self.connection.execute("INSERT INTO events VALUES (1, 'baseline')")
        self.connection.commit()
        self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.connection.execute("INSERT INTO events VALUES (2, 'committed-in-wal')")
        self.connection.commit()
        self.bundle = self.root / "bundle"
        self.checks = [
            Check("SELECT count(*) FROM events", 2),
            Check("SELECT value FROM events WHERE id=2", "committed-in-wal"),
        ]

    def test_live_wal_snapshot_restores_committed_data(self):
        # The deliberately wrong copy really passes integrity but misses a row.
        wrong = self.root / "wrong.sqlite3"
        shutil.copyfile(self.source, wrong)
        with closing(sqlite3.connect(wrong)) as connection:
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(connection.execute("SELECT count(*) FROM events").fetchone(), (1,))
        self.assertTrue(snapshot(self.source, self.bundle, self.checks)["ok"])
        result = drill(self.bundle, self.checks)
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["application_checks"]), 2)

    def test_source_main_and_wal_bytes_are_unchanged(self):
        wal = Path(str(self.source) + "-wal")
        before = [p.read_bytes() for p in (self.source, wal)]
        snapshot(self.source, self.bundle)
        self.assertEqual(before, [p.read_bytes() for p in (self.source, wal)])

    def test_bundle_contains_only_detached_database_and_receipt(self):
        snapshot(self.source, self.bundle)
        self.assertEqual({p.name for p in self.bundle.iterdir()}, {DATABASE, RECEIPT})
        manifest = load_manifest(self.bundle / RECEIPT)
        self.assertEqual(
            manifest["sha256"], hashlib.sha256((self.bundle / DATABASE).read_bytes()).hexdigest()
        )

    def test_existing_bundle_is_never_overwritten(self):
        self.bundle.mkdir()
        sentinel = self.bundle / "mine.txt"
        sentinel.write_text("keep", encoding="utf-8")
        with self.assertRaisesRegex(RehearseError, "bundle_exists"):
            snapshot(self.source, self.bundle)
        self.assertEqual(sentinel.read_text(), "keep")

    def test_existing_file_destination_is_preserved(self):
        self.bundle.write_bytes(b"keep")
        with self.assertRaisesRegex(RehearseError, "bundle_exists"):
            snapshot(self.source, self.bundle)
        self.assertEqual(self.bundle.read_bytes(), b"keep")

    def test_failed_snapshot_assertion_publishes_nothing(self):
        result = snapshot(self.source, self.bundle, [Check("SELECT count(*) FROM events", 99)])
        self.assertFalse(result["ok"])
        self.assertFalse(self.bundle.exists())

    def test_wrong_expectation_is_a_failed_drill(self):
        snapshot(self.source, self.bundle)
        result = drill(self.bundle, [Check("SELECT count(*) FROM events", 99)])
        self.assertFalse(result["ok"])
        self.assertEqual(result["application_checks"][0]["code"], "expectation_failed")

    def test_missing_recent_row_can_be_checked(self):
        snapshot(self.source, self.bundle)
        result = drill(self.bundle, [Check("SELECT value FROM events WHERE id=99", "expected")])
        self.assertEqual(result["application_checks"][0]["code"], "non_scalar_result")

    def test_non_scalar_shapes_fail(self):
        snapshot(self.source, self.bundle)
        for query in ("SELECT * FROM events", "SELECT id FROM events", "SELECT 1 WHERE 0"):
            with self.subTest(query=query):
                self.assertFalse(drill(self.bundle, [Check(query, 1)])["ok"])

    def test_sql_null_and_boolean(self):
        snapshot(self.source, self.bundle)
        self.assertTrue(
            drill(self.bundle, [Check("SELECT NULL", None), Check("SELECT 1", True)])["ok"]
        )

    def test_denied_queries_cannot_write_or_attach(self):
        snapshot(self.source, self.bundle)
        original = (self.bundle / DATABASE).read_bytes()
        for query in (
            "DELETE FROM events",
            "DROP TABLE events",
            "PRAGMA user_version=5",
            "ATTACH ':memory:' AS outside",
            "CREATE TEMP TABLE nope(x)",
            "SELECT load_extension('PRIVATE_CANARY')",
            "VACUUM",
            "SELECT 1; DELETE FROM events",
        ):
            with self.subTest(query=query):
                result = drill(self.bundle, [Check(query, 1)])
                self.assertFalse(result["ok"])
                self.assertEqual(result["application_checks"][0]["code"], "query_denied_or_invalid")
        self.assertEqual((self.bundle / DATABASE).read_bytes(), original)

    def test_schema_sql_error_is_sanitized(self):
        snapshot(self.source, self.bundle)
        result = drill(self.bundle, [Check("SELECT PRIVATE_CANARY FROM missing", 1)])
        self.assertNotIn("PRIVATE_CANARY", json.dumps(result))

    def test_long_recursive_query_hits_deadline(self):
        snapshot(self.source, self.bundle)
        query = "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n) SELECT sum(x) FROM n"
        start = time.monotonic()
        with self.assertRaisesRegex(RehearseError, "deadline_exceeded"):
            drill(self.bundle, [Check(query, 1)], timeout=0.05)
        self.assertLess(time.monotonic() - start, 5)

    def test_same_size_tampering_is_detected(self):
        snapshot(self.source, self.bundle)
        database = self.bundle / DATABASE
        data = bytearray(database.read_bytes())
        data[-1] ^= 1
        database.write_bytes(data)
        with self.assertRaisesRegex(RehearseError, "checksum_mismatch"):
            drill(self.bundle)

    def test_truncated_database_is_detected(self):
        snapshot(self.source, self.bundle)
        (self.bundle / DATABASE).write_bytes(b"short")
        with self.assertRaisesRegex(RehearseError, "size_mismatch"):
            drill(self.bundle)

    def test_structural_corruption_is_detected_even_with_updated_receipt(self):
        snapshot(self.source, self.bundle)
        path = self.bundle / DATABASE
        data = b"x" * path.stat().st_size
        path.write_bytes(data)
        manifest = load_manifest(self.bundle / RECEIPT)
        manifest["sha256"] = hashlib.sha256(data).hexdigest()
        (self.bundle / RECEIPT).write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaises((RehearseError, sqlite3.Error)):
            drill(self.bundle)

    def test_foreign_key_violation_stops_snapshot(self):
        self.connection.execute("CREATE TABLE child (parent INTEGER REFERENCES events(id))")
        self.connection.execute("INSERT INTO child VALUES (999)")
        self.connection.commit()
        with self.assertRaisesRegex(RehearseError, "foreign_keys_failed"):
            snapshot(self.source, self.bundle)
        self.assertFalse(self.bundle.exists())

    def test_rollback_database_is_supported(self):
        source = self.root / "rollback.sqlite3"
        with closing(sqlite3.connect(source)) as connection:
            connection.execute("CREATE TABLE counts(n)")
            connection.execute("INSERT INTO counts VALUES (4)")
            connection.commit()
        self.assertTrue(snapshot(source, self.bundle, [Check("SELECT n FROM counts", 4)])["ok"])

    def test_source_filename_uri_characters_are_escaped(self):
        source = self.root / "a #percent%.sqlite3"
        with closing(sqlite3.connect(source)) as connection:
            connection.execute("CREATE TABLE x(n)")
            connection.commit()
        self.assertTrue(snapshot(source, self.bundle)["ok"])

    def test_invalid_source_header(self):
        bad = self.root / "bad.db"
        bad.write_bytes(b"not a database")
        with self.assertRaisesRegex(RehearseError, "sqlite_header_required"):
            snapshot(bad, self.bundle)

    def test_sidecars_are_rejected(self):
        snapshot(self.source, self.bundle)
        (self.bundle / (DATABASE + "-wal")).write_bytes(b"x")
        with self.assertRaisesRegex(RehearseError, "bundle_has_sidecars"):
            drill(self.bundle)

    def test_receipt_contains_no_source_path_or_cells(self):
        snapshot(self.source, self.bundle)
        receipt = (self.bundle / RECEIPT).read_text(encoding="utf-8")
        self.assertNotIn(str(self.source), receipt)
        self.assertNotIn("committed-in-wal", receipt)

    def test_drill_does_not_modify_bundle(self):
        snapshot(self.source, self.bundle)
        before = {p.name: p.read_bytes() for p in self.bundle.iterdir()}
        drill(self.bundle, self.checks)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.bundle.iterdir()})

    def test_sql_result_limit(self):
        snapshot(self.source, self.bundle)
        result = drill(self.bundle, [Check("SELECT zeroblob(17000000)", "x")])
        self.assertFalse(result["ok"])

    def test_locked_rollback_source_hits_backup_deadline(self):
        source = self.root / "locked.db"
        with closing(sqlite3.connect(source)) as writer:
            writer.execute("CREATE TABLE x(n)")
            writer.commit()
            writer.execute("BEGIN EXCLUSIVE")
            with self.assertRaisesRegex(RehearseError, "deadline_exceeded"):
                snapshot(source, self.bundle, timeout=0.05)
            writer.rollback()
        self.assertFalse(self.bundle.exists())

    def test_strict_manifest_field_validation(self):
        snapshot(self.source, self.bundle)
        path = self.bundle / RECEIPT
        original = load_manifest(path)
        for key, value in (
            ("format_version", True),
            ("format_version", 99),
            ("bytes", False),
            ("bytes", -1),
            ("sha256", "../elsewhere"),
            ("sha256", []),
            ("created_at", "2026-10-23"),
            ("created_at", "invalid"),
            ("sqlite_version", "unknown"),
            ("integrity", "bad"),
            ("foreign_keys", "bad"),
        ):
            altered = {**original, key: value}
            path.write_text(json.dumps(altered), encoding="utf-8")
            with self.subTest(key=key, value=value), self.assertRaises(RehearseError):
                load_manifest(path)

    def test_manifest_cannot_select_arbitrary_file(self):
        snapshot(self.source, self.bundle)
        path = self.bundle / RECEIPT
        manifest = load_manifest(path)
        manifest["file"] = "../source.sqlite3"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(RehearseError, "invalid_manifest"):
            drill(self.bundle)

    def test_incomplete_bundle_is_rejected(self):
        self.bundle.mkdir()
        (self.bundle / DATABASE).write_bytes(b"partial")
        with self.assertRaises(FileNotFoundError):
            drill(self.bundle)

    def test_missing_bundle_parent_is_not_created(self):
        missing = self.root / "absent" / "backup"
        with self.assertRaisesRegex(RehearseError, "bundle_parent_missing"):
            snapshot(self.source, missing)
        self.assertFalse(missing.parent.exists())


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_strict_check_configuration(self):
        inputs = [
            "",
            "checks=[]",
            "checks=1",
            "private=[",
            "other=1\n[[checks]]\nsql='SELECT 1'\nexpect=1",
            "[[checks]]\nsql='SELECT 1'",
            "[[checks]]\nsql='SELECT 1'\nexpect_null=false",
            "[[checks]]\nsql='SELECT 1'\nexpect=1\nexpect_null=true",
            "[[checks]]\nsql=''\nexpect=1",
            "[[checks]]\nsql='SELECT 1'\nexpect=[]",
            "[[checks]]\nsql='SELECT 1'\nexpect=nan",
            "[[checks]]\nsql='SELECT 1'\nexpect=1979-05-27",
            "[[checks]]\nsql='SELECT 1'\nexpect=1\nunknown=true",
        ]
        path = self.root / "checks.toml"
        for text in inputs:
            path.write_text(text, encoding="utf-8")
            with self.subTest(text=text), self.assertRaises(RehearseError):
                load_checks(path)

    def test_null_configuration(self):
        path = self.root / "checks.toml"
        path.write_text("[[checks]]\nsql='SELECT NULL'\nexpect_null=true", encoding="utf-8")
        self.assertEqual(load_checks(path), [Check("SELECT NULL", None)])

    def test_invalid_utf8_check_file(self):
        path = self.root / "checks.toml"
        path.write_bytes(b"\xff")
        with self.assertRaisesRegex(RehearseError, "invalid_check_toml"):
            load_checks(path)

    def test_oversized_check_file(self):
        path = self.root / "checks.toml"
        path.write_bytes(b" " * 1_048_577)
        with self.assertRaisesRegex(RehearseError, "check_file_too_large"):
            load_checks(path)

    def test_manifest_rejects_duplicate_and_nonfinite(self):
        path = self.root / RECEIPT
        for content in ('{"sha256":"a","sha256":"b"}', '{"bytes":NaN}', "[]", "{", '"x"'):
            path.write_text(content, encoding="utf-8")
            with self.subTest(content=content), self.assertRaises(RehearseError):
                load_manifest(path)

    def test_invalid_timeout(self):
        for value in (0, -1, float("inf"), float("nan"), 3601):
            with self.assertRaises(RehearseError):
                Deadline(value)


class CliTests(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "sqlite_rehearse", *args], capture_output=True, timeout=20
        )

    def test_example_end_to_end_and_uninstall_independent_demo(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "examples/demo.py")], capture_output=True, timeout=30
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(b'"ok": true', result.stdout)

    def test_missing_source_and_bundle(self):
        for args in (
            ("snapshot", "PRIVATE_MISSING", "PRIVATE_BUNDLE"),
            ("drill", "PRIVATE_MISSING"),
        ):
            result = self.run_cli(*args, "--format", "json")
            self.assertEqual(result.returncode, 2)
            self.assertNotIn(b"PRIVATE", result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout)["error"], "io_error")

    def test_cli_good_and_bad_expectation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.db"
            with closing(sqlite3.connect(source)) as connection:
                connection.execute("CREATE TABLE x(v)")
                connection.execute("INSERT INTO x VALUES ('PRIVATE_VALUE_CANARY')")
                connection.commit()
            bundle = root / "bundle"
            result = self.run_cli("snapshot", str(source), str(bundle), "--format", "json")
            self.assertEqual(result.returncode, 0, result.stderr)
            checks = root / "checks.toml"
            checks.write_text(
                "[[checks]]\nname='PRIVATE_NAME_CANARY'\nsql='SELECT v FROM x'\nexpect='WRONG_PRIVATE_EXPECTATION'",
                encoding="utf-8",
            )
            result = self.run_cli("drill", str(bundle), "--checks", str(checks), "--format", "json")
            self.assertEqual(result.returncode, 1)
            self.assertNotIn(b"PRIVATE", result.stdout + result.stderr)
            self.assertNotIn(b"SELECT", result.stdout + result.stderr)

    def test_invalid_config_and_argument_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "checks.toml"
            path.write_text("PRIVATE=[", encoding="utf-8")
            result = self.run_cli("drill", "anything", "--checks", str(path), "--format", "json")
            self.assertEqual(result.returncode, 2)
            self.assertNotIn(b"PRIVATE", result.stdout + result.stderr)
        self.assertEqual(self.run_cli("drill", "x", "--timeout", "nan").returncode, 2)

    def test_version(self):
        self.assertEqual(self.run_cli("--version").stdout.strip(), b"0.1.0")


if __name__ == "__main__":
    unittest.main()
