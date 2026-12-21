"""Connection smoke tests — and where each profile's identity gets recorded.

    pixi run check                      # every service, active profile
    pixi run check intervals            # just one
    pixi run check --profile alex       # another athlete
    pixi run check --all                # every profile under profiles/
    pixi run check --reset-identity     # the account behind a key changed on purpose

A passing check records who each service says the keys belong to in
`profiles/<name>/identity.json`. Writes are checked against that before they
go out — see trainer/identity.py. A check that finds a *different* account
from the recorded one fails instead of overwriting it.
"""

import argparse

from trainer.config import (
    ConfigError,
    NotConfigured,
    Profile,
    active_profile,
    announce,
    profile_names,
)
from trainer.identity import claimed_by, record
from trainer.strava import format_athlete_name


def check_intervals(profile: Profile, reset: bool = False) -> bool:
    from trainer import IntervalsClient

    with IntervalsClient(profile) as client:
        me = client.athlete()
    record(profile, "intervals", me.get("id"), me.get("name"), reset)
    ftp = me.get("icu_ftp")
    print(f"intervals.icu  OK — {me.get('name')} (id {me.get('id')})")
    if ftp:
        print(f"               FTP {ftp} W")
    else:
        print("               FTP not set — use absolute watts, % targets won't resolve")
    _warn_shared(profile, "intervals", me.get("id"))
    return True


def check_strava(profile: Profile, reset: bool = False) -> bool:
    from trainer import StravaClient

    with StravaClient(profile) as client:
        me = client.athlete()
        recent = client.activities(limit=5)
    name = format_athlete_name(me)
    record(profile, "strava", me.get("id"), name, reset)
    print(f"strava         OK — {name} (id {me.get('id')})")
    for a in recent:
        km = a["distance"] / 1000
        mins = a["moving_time"] / 60
        print(f"               {a['start_date_local'][:10]}  {a['type']:<10} {km:5.1f} km  {mins:4.0f} min  {a['name']}")
    _warn_shared(profile, "strava", me.get("id"))
    return True


def check_hevy(profile: Profile, reset: bool = False) -> bool:
    from trainer import HevyClient

    with HevyClient(profile) as client:
        me = client.user()
        count = client.workout_count()
        recent = client.workouts(limit=3)
    record(profile, "hevy", me.get("id"), me.get("name"), reset)
    print(f"hevy           OK — {me.get('name')} (id {me.get('id')})")
    print(f"               {count} workouts logged")
    for w in recent:
        sets = sum(len(e.get("sets") or []) for e in w.get("exercises") or [])
        print(f"               {w['start_time'][:10]}  {w['title'][:30]:<30} {sets:3} sets")
    _warn_shared(profile, "hevy", me.get("id"))
    return True


def _warn_shared(profile: Profile, service: str, account_id) -> None:
    if others := claimed_by(service, account_id, exclude=profile.name, base=profile.dir.parent):
        print(f"               WARNING: the same {service} account is recorded for {', '.join(others)}")


CHECKS = {"intervals": check_intervals, "strava": check_strava, "hevy": check_hevy}


def _check_profile(profile: Profile, services: list[str], reset_identity: bool) -> bool:
    failed = False
    for name in services:
        try:
            CHECKS[name](profile, reset_identity)
        except NotConfigured as e:  # missing credentials — expected, keep going
            print(f"{name:<14} skipped — {e}")
        except Exception as e:
            failed = True
            print(f"{name:<14} FAILED — {type(e).__name__}: {e}")
    if failed:
        print(f"\nCredentials live in {profile.env_path} — see README.md")
    return failed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "services", nargs="*", metavar="SERVICE", help=f"any of {', '.join(CHECKS)} (default: all)"
    )
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--profile", help="athlete profile (default: the active one)")
    target.add_argument("--all", action="store_true", help="check every profile under profiles/")
    parser.add_argument(
        "--reset-identity", action="store_true", help="replace a different recorded account"
    )
    args = parser.parse_args(argv)
    if unknown := set(args.services) - set(CHECKS):
        parser.error(f"unknown check(s) {', '.join(sorted(unknown))} — pick from {', '.join(CHECKS)}")

    if args.all:
        names = profile_names()
        if not names:
            print("No athlete profiles yet — nothing to check.")
            return 0
        profiles = [Profile.load(n, "--all") for n in names]
    else:
        try:
            profiles = [active_profile(args.profile)]
        except ConfigError as exc:
            raise SystemExit(str(exc)) from exc

    services = args.services or list(CHECKS)
    any_failed = False
    for index, profile in enumerate(profiles):
        if index:
            print()
        announce(profile)
        any_failed |= _check_profile(profile, services, args.reset_identity)

    return 1 if any_failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
