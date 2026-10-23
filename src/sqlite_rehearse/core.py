"""Consistent snapshots and isolated drills; no live database replacement."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import tempfile
import time
import tomllib
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

DATABASE = "backup.sqlite3"
RECEIPT = "manifest.json"
MAX_CHECK_FILE = 1_048_576
MAX_MANIFEST = 65_536


class RehearseError(ValueError):
    """Fixed machine code; never includes SQL, query results, or local paths."""

    def __init__(self, code: str, *, operational=False):
        super().__init__(code)
        self.exit_status = 2 if operational else 1


@dataclass(frozen=True)
class Check:
    sql: str
    expect: str | int | float | bool | None


class Deadline:
    def __init__(self, seconds):
        if not math.isfinite(seconds) or not 0 < seconds <= 3600:
            raise RehearseError("invalid_timeout", operational=True)
        self.end = time.monotonic() + seconds

    def expired(self):
        return time.monotonic() >= self.end

    def check(self):
        if self.expired():
            raise RehearseError("deadline_exceeded")


def load_checks(path: Path) -> list[Check]:
    if path.stat().st_size > MAX_CHECK_FILE:
        raise RehearseError("check_file_too_large", operational=True)
    try:
        with path.open("rb") as stream:
            raw = tomllib.load(stream)
    except (tomllib.TOMLDecodeError, UnicodeError):
        raise RehearseError("invalid_check_toml", operational=True) from None
    checks = raw.get("checks")
    if set(raw) != {"checks"} or not isinstance(checks, list) or not 1 <= len(checks) <= 100:
        raise RehearseError("invalid_checks", operational=True)
    result = []
    for check in checks:
        if not isinstance(check, dict) or set(check) - {"name", "sql", "expect", "expect_null"}:
            raise RehearseError("invalid_check", operational=True)
        if "name" in check and not isinstance(check["name"], str):
            raise RehearseError("invalid_check_name", operational=True)
        sql = check.get("sql")
        if not isinstance(sql, str) or not sql.strip() or "\0" in sql:
            raise RehearseError("invalid_check_sql", operational=True)
        if ("expect" in check) == ("expect_null" in check):
            raise RehearseError("check_requires_one_expectation", operational=True)
        if "expect_null" in check:
            if check["expect_null"] is not True:
                raise RehearseError("invalid_null_expectation", operational=True)
            expected = None
        else:
            expected = check["expect"]
            if type(expected) not in (str, int, float, bool) or (
                isinstance(expected, float) and not math.isfinite(expected)
            ):
                raise RehearseError("invalid_expectation", operational=True)
        result.append(Check(sql, expected))
    return result


def regular_file(path: Path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & getattr(
        stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0
    ):
        raise RehearseError("regular_file_required", operational=True)


def readonly(path: Path, deadline: Deadline, *, isolated=False) -> sqlite3.Connection:
    if sqlite3.sqlite_version_info < (3, 31, 0):
        raise RehearseError("sqlite_version_unsupported", operational=True)
    regular_file(path)
    uri = path.resolve(strict=True).as_uri() + "?mode=ro" + ("&immutable=1" if isolated else "")
    connection = sqlite3.connect(uri, uri=True, timeout=0.25)
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 16 * 1024 * 1024)
        connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, MAX_CHECK_FILE)
        connection.set_progress_handler(lambda: int(deadline.expired()), 1000)
    except Exception:
        connection.close()
        raise
    return connection


def authorizer(action, arg1, arg2, database, trigger):
    allowed = {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
        sqlite3.SQLITE_RECURSIVE,
    }
    if action not in allowed:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() in {
        "load_extension",
        "readfile",
        "writefile",
        "eval",
    }:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def inspect(path: Path, checks: list[Check], deadline: Deadline) -> dict:
    """Structural checks first, then restricted scalar checks on a detached copy."""
    deadline.check()
    with closing(readonly(path, deadline, isolated=True)) as connection:
        try:
            if connection.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise RehearseError("integrity_failed")
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise RehearseError("foreign_keys_failed")
        except sqlite3.DatabaseError:
            if deadline.expired():
                raise RehearseError("deadline_exceeded") from None
            raise RehearseError("database_check_failed") from None
        connection.set_authorizer(authorizer)
        results = []
        for index, check in enumerate(checks, 1):
            deadline.check()
            item = {"check": index, "status": "pass"}
            try:
                cursor = connection.execute(check.sql)
                rows = cursor.fetchmany(2)
                if len(rows) != 1 or len(rows[0]) != 1:
                    item.update(status="fail", code="non_scalar_result")
                elif rows[0][0] != check.expect:
                    item.update(status="fail", code="expectation_failed")
            except sqlite3.Error:
                if deadline.expired():
                    raise RehearseError("deadline_exceeded") from None
                item.update(status="error", code="query_denied_or_invalid")
            results.append(item)
        return {
            "ok": all(r["status"] == "pass" for r in results),
            "integrity": "ok",
            "foreign_keys": "ok",
            "application_checks": results,
        }


def copy_hash(source: Path, target: Path, deadline: Deadline) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with source.open("rb") as incoming, target.open("xb") as outgoing:
        while True:
            deadline.check()
            chunk = incoming.read(1024 * 1024)
            if not chunk:
                break
            outgoing.write(chunk)
            digest.update(chunk)
            size += len(chunk)
        outgoing.flush()
        os.fsync(outgoing.fileno())
    return digest.hexdigest(), size


def snapshot(source: Path, bundle: Path, checks: list[Check] | None = None, *, timeout=30) -> dict:
    deadline = Deadline(timeout)
    regular_file(source)
    if bundle.exists() or bundle.is_symlink():
        raise RehearseError("bundle_exists", operational=True)
    if not bundle.parent.is_dir():
        raise RehearseError("bundle_parent_missing", operational=True)
    with source.open("rb") as stream:
        if stream.read(16) != b"SQLite format 3\0":
            raise RehearseError("sqlite_header_required")
    with tempfile.TemporaryDirectory(prefix="sqlite-rehearse-") as work:
        temporary = Path(work) / DATABASE
        with (
            closing(readonly(source, deadline)) as origin,
            closing(sqlite3.connect(temporary)) as target,
        ):
            origin.backup(target, pages=128, progress=lambda *args: deadline.check(), sleep=0.05)
            target.execute("PRAGMA journal_mode=DELETE")
        result = inspect(temporary, checks or [], deadline)
        result["operation"] = "snapshot"
        if not result["ok"]:
            return result
        # Reserve the new destination exclusively. The receipt is written last;
        # a partial bundle without its receipt is never accepted as valid.
        bundle.mkdir(mode=0o700)
        created = []
        try:
            created.append(bundle / DATABASE)
            digest, size = copy_hash(temporary, bundle / DATABASE, deadline)
            manifest = {
                "format_version": 1,
                "created_at": dt.datetime.now(dt.UTC).isoformat(),
                "sqlite_version": sqlite3.sqlite_version,
                "sha256": digest,
                "bytes": size,
                "integrity": "ok",
                "foreign_keys": "ok",
            }
            created.append(bundle / RECEIPT)
            with (bundle / RECEIPT).open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(json.dumps(manifest, indent=2) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            for path in reversed(created):
                path.unlink(missing_ok=True)
            bundle.rmdir()
            raise
        result.update(sha256=digest, bytes=size, receipt_version=1)
        return result


def load_manifest(path: Path) -> dict:
    regular_file(path)
    if path.stat().st_size > MAX_MANIFEST:
        raise RehearseError("manifest_too_large")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate_key")
            result[key] = value
        return result

    def invalid_constant(value):
        raise ValueError("non_finite")

    try:
        raw = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=pairs,
            parse_constant=invalid_constant,
        )
        if not isinstance(raw, dict) or set(raw) != {
            "format_version",
            "created_at",
            "sqlite_version",
            "sha256",
            "bytes",
            "integrity",
            "foreign_keys",
        }:
            raise ValueError("keys")
        if type(raw["format_version"]) is not int or raw["format_version"] != 1:
            raise ValueError("version")
        if type(raw["bytes"]) is not int or raw["bytes"] < 1:
            raise ValueError("bytes")
        if not isinstance(raw["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", raw["sha256"]):
            raise ValueError("hash")
        if not isinstance(raw["created_at"], str) or dt.datetime.fromisoformat(
            raw["created_at"]
        ).utcoffset() != dt.timedelta(0):
            raise ValueError("date")
        if not isinstance(raw["sqlite_version"], str) or not re.fullmatch(
            r"[0-9]+\.[0-9]+\.[0-9]+", raw["sqlite_version"]
        ):
            raise ValueError("sqlite_version")
        if raw["integrity"] != "ok" or raw["foreign_keys"] != "ok":
            raise ValueError("status")
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise RehearseError("invalid_manifest") from None
    return raw


def drill(bundle: Path, checks: list[Check] | None = None, *, timeout=30) -> dict:
    deadline = Deadline(timeout)
    info = bundle.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & getattr(
        stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0
    ):
        raise RehearseError("bundle_directory_required", operational=True)
    manifest = load_manifest(bundle / RECEIPT)
    source = bundle / DATABASE
    regular_file(source)
    if any((bundle / (DATABASE + suffix)).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise RehearseError("bundle_has_sidecars")
    if source.stat().st_size != manifest["bytes"]:
        raise RehearseError("size_mismatch")
    with tempfile.TemporaryDirectory(prefix="sqlite-rehearse-drill-") as work:
        restored = Path(work) / DATABASE
        digest, size = copy_hash(source, restored, deadline)
        if digest != manifest["sha256"] or size != manifest["bytes"]:
            raise RehearseError("checksum_mismatch")
        result = inspect(restored, checks or [], deadline)
        result.update(operation="drill", sha256=digest, bytes=size, receipt_version=1)
        return result
