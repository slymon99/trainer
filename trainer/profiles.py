"""Manage athlete profiles — one directory of credentials and data per athlete.

    pixi run profiles                         # list them, marking the active one
    pixi run profiles new alex                # profiles/alex/.env from .env.example
    pixi run profiles new alex --env FILE     # adopt an existing env file (moved in)
    pixi run profiles migrate simon           # move the pre-profile setup into one
    pixi run profiles bootstrap [name]        # seed profile(s) from environment variables
    pixi run activate alex                    # make alex active (profiles/.active)
    pixi run activate --clear                 # forget it

`TRAINER_PROFILE` overrides `profiles/.active`, and `--profile` overrides both —
see trainer/config.py for the full order.

Environment-variable bootstrapping reads unprefixed keys (`INTERVALS_API_KEY`,
`INTERVALS_ATHLETE_ID`, `STRAVA_*`, `HEVY_API_KEY`) for the default profile
(`simon`, or `TRAINER_DEFAULT_PROFILE`), plus `<PROFILE>_<KEY>` for any other
athlete (for example `DAD_INTERVALS_API_KEY` and `DAD_INTERVALS_ATHLETE_ID`
seed `profiles/dad/`).
"""

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path

from dotenv import dotenv_values

from trainer.config import (
    ACTIVE_FILE,
    ENV_VAR,
    NAME,
    PROFILES,
    ROOT,
    ConfigError,
    active_profile,
    profile_names,
    write_json_atomic,
)
from trainer.identity import recorded_for


def _list() -> int:
    names = profile_names()
    if not names:
        print("No profiles yet — `pixi run profiles new <name>`.")
        return 0
    try:
        current = active_profile().name
    except ConfigError as exc:
        current = None
        print(exc, file=sys.stderr)
    for name in names:
        held = recorded_for(name)
        who = ", ".join(f"{svc} {v['name']}" for svc, v in held.items()) or "no identity — run check"
        print(f"{'*' if name == current else ' '} {name:<14} {who}")
    return 0


def _activate(name: str | None, clear: bool) -> int:
    path = PROFILES / ACTIVE_FILE
    if clear:
        path.unlink(missing_ok=True)
        print("No profile active.")
        return 0
    if name is None:
        return _list()
    if name not in profile_names():
        raise SystemExit(f"No profile {name!r}. Known: {', '.join(profile_names()) or 'none'}.")
    path.write_text(name + "\n")
    print(f"Active profile: {name}")
    if (env := os.environ.get(ENV_VAR, "").strip()) and env != name:
        print(f"Note: {ENV_VAR}={env} is set in this shell and takes precedence.", file=sys.stderr)
    return 0


def _new(name: str, env: Path | None) -> int:
    if not NAME.match(name):
        raise SystemExit(f"Profile names are lowercase letters, digits, - and _: {name!r}")
    directory = PROFILES / name
    if directory.exists():
        raise SystemExit(f"{directory} already exists.")
    directory.mkdir(parents=True)
    if env is not None:
        shutil.move(env, directory / ".env")
        print(f"Moved {env} → {directory / '.env'}")
    else:
        shutil.copy(ROOT / ".env.example", directory / ".env")
        print(f"Created {directory / '.env'} — fill in the athlete's keys.")
    print(f"Then: `pixi run check --profile {name}` to record who the keys belong to.")
    return 0


def _migrate(name: str) -> int:
    """Move the single-athlete layout (.env, .strava_tokens.json, data/) into a profile."""
    if not NAME.match(name):
        raise SystemExit(f"Profile names are lowercase letters, digits, - and _: {name!r}")
    moves = [
        (ROOT / ".env", PROFILES / name / ".env"),
        (ROOT / ".strava_tokens.json", PROFILES / name / "strava_tokens.json"),
        (ROOT / "data", PROFILES / name / "data"),
    ]
    present = [(src, dst) for src, dst in moves if src.exists()]
    if not present:
        raise SystemExit("Nothing to migrate — no .env, .strava_tokens.json or data/ at the repo root.")
    if clash := [dst for _, dst in present if dst.exists()]:
        raise SystemExit(f"Refusing to overwrite: {', '.join(map(str, clash))}")
    (PROFILES / name).mkdir(parents=True, exist_ok=True)
    for src, dst in present:
        shutil.move(src, dst)
        print(f"Moved {src.relative_to(ROOT)} → {dst.relative_to(ROOT)}")
    print(f"Then: `pixi run check --profile {name}` to record who the keys belong to.")
    return 0


DEFAULT_BOOTSTRAP_PROFILE = "simon"
DEFAULT_PROFILE_ENV_VAR = "TRAINER_DEFAULT_PROFILE"
_ENV_PREFIX = re.compile(r"^[A-Z0-9](?:[A-Z0-9_]*[A-Z0-9])?$")

BOOTSTRAP_ENV_KEYS = (
    "INTERVALS_API_KEY",
    "INTERVALS_ATHLETE_ID",
    "STRAVA_CLIENT_ID",
    "STRAVA_CLIENT_SECRET",
    "HEVY_API_KEY",
)
BOOTSTRAP_TOKEN_KEYS = (
    "STRAVA_ACCESS_TOKEN",
    "STRAVA_REFRESH_TOKEN",
    "STRAVA_EXPIRES_AT",
)
_ALL_BOOTSTRAP_KEYS = BOOTSTRAP_ENV_KEYS + BOOTSTRAP_TOKEN_KEYS


def _format_env_value(value: str) -> str:
    if any(ch in value for ch in (" ", "\t", "\n", "\r", "#", '"', "'")):
        return json.dumps(value)
    return value


def _write_text_atomic(path: Path, content: str, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        os.chmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _discover_bootstrap_env(
    env: Mapping[str, str], default_name: str = DEFAULT_BOOTSTRAP_PROFILE
) -> dict[str, dict[str, str]]:
    """Group credential environment variables by profile name.

    Unprefixed keys (`INTERVALS_API_KEY`, ...) belong to `default_name`.
    Prefixed keys (`<PROFILE>_INTERVALS_API_KEY`, ...) belong to `<profile>`
    (lowercased) and override unprefixed keys when both target `default_name`.
    """
    unprefixed: dict[str, str] = {}
    prefixed: dict[str, dict[str, str]] = {}

    for raw_key, raw_val in env.items():
        value = raw_val.strip()
        if not value:
            continue
        if raw_key in _ALL_BOOTSTRAP_KEYS:
            unprefixed[raw_key] = value
            continue
        for key in _ALL_BOOTSTRAP_KEYS:
            suffix = f"_{key}"
            if raw_key.endswith(suffix):
                prefix = raw_key[: -len(suffix)]
                if _ENV_PREFIX.match(prefix):
                    prefixed.setdefault(prefix.lower(), {})[key] = value
                break

    merged: dict[str, dict[str, str]] = {}
    if unprefixed:
        merged[default_name] = dict(unprefixed)
    for profile_name, values in prefixed.items():
        merged.setdefault(profile_name, {}).update(values)

    return {
        profile_name: values
        for profile_name, values in sorted(merged.items())
        if any(k in values for k in BOOTSTRAP_ENV_KEYS)
        or "STRAVA_ACCESS_TOKEN" in values
        or "STRAVA_REFRESH_TOKEN" in values
    }


def _bootstrap_profile(
    profiles_dir: Path, name: str, values: Mapping[str, str], *, force: bool
) -> None:
    found_env = {k: values[k] for k in BOOTSTRAP_ENV_KEYS if k in values}
    refresh_token = values.get("STRAVA_REFRESH_TOKEN", "")
    access_token = values.get("STRAVA_ACCESS_TOKEN", "")
    expires_raw = values.get("STRAVA_EXPIRES_AT", "")

    directory = profiles_dir / name
    directory.mkdir(parents=True, exist_ok=True)

    if found_env:
        env_path = directory / ".env"
        merged: dict[str, str] = {}
        if env_path.exists() and not force:
            merged = {k: v for k, v in dotenv_values(env_path).items() if v is not None}
        merged.update(found_env)
        lines = [f"{k}={_format_env_value(v)}" for k, v in merged.items()]
        _write_text_atomic(env_path, "\n".join(lines) + "\n", mode=0o600)
        print(f"Wrote {env_path} ({', '.join(found_env)})")

    if refresh_token or access_token:
        tokens_path = directory / "strava_tokens.json"
        if tokens_path.exists() and not force:
            print(f"Kept existing {tokens_path} (use --force to overwrite)")
        else:
            expires_at = int(expires_raw) if expires_raw.isdigit() else 0
            payload = {
                "access_token": access_token,
                "refresh_token": refresh_token,
                "expires_at": expires_at,
            }
            write_json_atomic(tokens_path, payload, mode=0o600)
            print(f"Wrote {tokens_path}")


def _bootstrap(
    name: str | None = None,
    *,
    force: bool = False,
    default_profile: str | None = None,
    base: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Seed one or all profiles' .env and strava_tokens.json from process environment variables."""
    env = os.environ if environ is None else environ
    resolved_default = (
        default_profile
        if default_profile is not None
        else env.get(DEFAULT_PROFILE_ENV_VAR, "")
    ).strip() or DEFAULT_BOOTSTRAP_PROFILE

    if not NAME.match(resolved_default):
        raise SystemExit(
            f"Profile names are lowercase letters, digits, - and _: {resolved_default!r}"
        )
    if name is not None and not NAME.match(name):
        raise SystemExit(f"Profile names are lowercase letters, digits, - and _: {name!r}")

    discovered = _discover_bootstrap_env(env, default_name=resolved_default)
    if name is not None:
        if name not in discovered:
            prefix = name.upper()
            hint = (
                f"unprefixed or {prefix}_* credential environment variables"
                if name == resolved_default
                else f"{prefix}_* credential environment variables "
                f"(e.g. {prefix}_INTERVALS_API_KEY, {prefix}_INTERVALS_ATHLETE_ID)"
            )
            print(f"No {hint} found; nothing to bootstrap.")
            return 0
        targets = {name: discovered[name]}
    else:
        if not discovered:
            print("No trainer credential environment variables found; nothing to bootstrap.")
            return 0
        targets = discovered

    profiles_dir = base or PROFILES
    for profile_name, values in targets.items():
        _bootstrap_profile(profiles_dir, profile_name, values, force=force)

    active_path = profiles_dir / ACTIVE_FILE
    all_profiles = profile_names(profiles_dir)
    if not active_path.exists():
        if len(all_profiles) == 1:
            active_path.write_text(all_profiles[0] + "\n")
            print(f"Active profile: {all_profiles[0]}")
        elif len(all_profiles) > 1:
            print(
                f"Multiple profiles ({', '.join(all_profiles)}) — none activated. "
                f"Run `pixi run activate <name>`, set {ENV_VAR}, or pass --profile."
            )

    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("list", help="list profiles (the default)")
    activate = sub.add_parser("activate", help="make a profile active")
    activate.add_argument("name", nargs="?")
    activate.add_argument("--clear", action="store_true", help="remove profiles/.active")
    new = sub.add_parser("new", help="create a profile")
    new.add_argument("name")
    new.add_argument("--env", type=Path, help="existing env file to move in")
    migrate = sub.add_parser("migrate", help="move the pre-profile layout into a profile")
    migrate.add_argument("name")
    bootstrap = sub.add_parser(
        "bootstrap", help="seed profile(s) from unprefixed and <PROFILE>_* environment variables"
    )
    bootstrap.add_argument(
        "name",
        nargs="?",
        default=None,
        help="only bootstrap this profile (default: all profiles found in the environment)",
    )
    bootstrap.add_argument(
        "--default-profile",
        default=None,
        help=(
            "profile name for unprefixed env vars "
            f"(default: ${DEFAULT_PROFILE_ENV_VAR} or {DEFAULT_BOOTSTRAP_PROFILE})"
        ),
    )
    bootstrap.add_argument(
        "--force", action="store_true", help="overwrite existing .env and strava_tokens.json"
    )
    args = parser.parse_args(argv)

    if args.command == "activate":
        return _activate(args.name, args.clear)
    if args.command == "new":
        return _new(args.name, args.env)
    if args.command == "migrate":
        return _migrate(args.name)
    if args.command == "bootstrap":
        return _bootstrap(args.name, force=args.force, default_profile=args.default_profile)
    return _list()


if __name__ == "__main__":
    raise SystemExit(main())
