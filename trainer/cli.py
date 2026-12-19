"""Unified CLI entrypoint for trainer.

    python -m trainer.cli sync [...]
    python -m trainer.cli sql [...]
    python -m trainer.cli check [...]
    python -m trainer.cli profiles [...]
    python -m trainer.cli activate [...]
    python -m trainer.cli strava-auth [...]
    python -m trainer.cli migrate-warehouse [--profile NAME]
"""

import argparse
import sys

from trainer import check, profiles, query, strava_auth, sync
from trainer.config import ConfigError, active_profile, announce
from trainer.store import Store


def _migrate_warehouse(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="trainer migrate-warehouse",
        description="Import legacy Parquet partitions (data/warehouse/) into data/warehouse.duckdb",
    )
    parser.add_argument("--profile", help="athlete profile (default: the active one)")
    args = parser.parse_args(argv)
    try:
        profile = announce(active_profile(args.profile))
    except ConfigError as exc:
        raise SystemExit(str(exc)) from exc

    legacy = profile.legacy_warehouse
    if not legacy.is_dir():
        raise SystemExit(f"No legacy Parquet warehouse found at {legacy}")

    with Store(profile.warehouse) as store:
        counts = store.import_parquet_dir(legacy)
    for name, count in counts.items():
        if count:
            print(f"  {name:<24} {count:>10,} rows")
    print(f"\nMigrated into {profile.warehouse}")
    return 0


COMMANDS = {
    "sync": sync.main,
    "sql": query.main,
    "check": check.main,
    "profiles": profiles.main,
    "activate": lambda argv: profiles.main(["activate", *argv]),
    "strava-auth": strava_auth.main,
    "migrate-warehouse": _migrate_warehouse,
}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print("usage: trainer <command> [args...]\n")
        print("commands:")
        for name in COMMANDS:
            print(f"  {name}")
        return 0
    cmd, rest = args[0], args[1:]
    handler = COMMANDS.get(cmd)
    if handler is None:
        print(
            f"unknown command {cmd!r} — pick from: {', '.join(COMMANDS)}",
            file=sys.stderr,
        )
        return 2
    return handler(rest) or 0


if __name__ == "__main__":
    raise SystemExit(main())
