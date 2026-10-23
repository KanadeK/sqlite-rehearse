"""CLI: fixed codes and check positions, with no SQL/result/path disclosure."""

import argparse
import json
import math
import sqlite3
from pathlib import Path

from . import __version__
from .core import RehearseError, drill, load_checks, snapshot


def seconds(value):
    number = float(value)
    if not math.isfinite(number) or not 0 < number <= 3600:
        raise argparse.ArgumentTypeError("timeout must be finite, >0 and <=3600 seconds")
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Rehearse SQLite recovery without replacing a live database."
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    take = commands.add_parser("snapshot", help="create a new verified snapshot bundle")
    take.add_argument("source", type=Path)
    take.add_argument("bundle", type=Path)
    verify = commands.add_parser(
        "drill", help="verify and restore a bundle into a temporary directory"
    )
    verify.add_argument("bundle", type=Path)
    for command in (take, verify):
        command.add_argument("--checks", type=Path, help="trusted TOML scalar expectations")
        command.add_argument("--timeout", type=seconds, default=30)
        command.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)
    try:
        checks = load_checks(args.checks) if args.checks else []
        if args.command == "snapshot":
            result = snapshot(args.source, args.bundle, checks, timeout=args.timeout)
        else:
            result = drill(args.bundle, checks, timeout=args.timeout)
        status = 0 if result["ok"] else 1
    except RehearseError as error:
        result = {"ok": False, "operation": args.command, "error": str(error)}
        status = error.exit_status
    except sqlite3.Error:
        result = {"ok": False, "operation": args.command, "error": "sqlite_error"}
        status = 1
    except OSError:
        result = {"ok": False, "operation": args.command, "error": "io_error"}
        status = 2
    if args.format == "json":
        print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    elif "error" in result:
        print("FAIL " + result["error"])
    else:
        print(
            f"{'PASS' if result['ok'] else 'FAIL'} {result['operation']} integrity=ok foreign_keys=ok application_checks={len(result['application_checks'])}"
        )
        for item in result["application_checks"]:
            print(json.dumps(item, sort_keys=True))
    return status
