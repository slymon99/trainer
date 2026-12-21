"""Incremental pull from intervals.icu, Strava and Hevy into the local warehouse.

    pixi run sync                      # bring everything up to date
    pixi run sync --since 2025-09-01   # backfill further back
    pixi run sync --streams 5          # also pull per-second data for 5 rides
    pixi run sync --profile alex       # another athlete than the active one
    pixi run sync --all                # every profile under profiles/

Safe to re-run: every step works out what it already holds and asks only for
what's missing. Strava's 100-requests-per-15-minutes is the binding constraint,
so activity detail is fetched under a live budget — a big backfill takes a few
runs, and each one keeps what it got.
"""

import argparse
import gzip
import json
import os
import sys
import tempfile
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import pyarrow as pa
import requests

from trainer.config import (
    ConfigError,
    NotConfigured,
    Profile,
    active_profile,
    announce,
    profile_names,
)
from trainer.hevy import HevyClient
from trainer.http import RateLimitExceeded
from trainer.intervals import IntervalsClient
from trainer.store import Store
from trainer.strava import StravaClient
from trainer.tables import streams_arrow

# intervals.icu is not meaningfully rate limited — a year of calendar is one
# request — so its windows are set by how far back data can still *change*,
# not by what we can afford. Only Strava's steps economise.
WELLNESS_LOOKBACK = 45
EVENTS_PAST = 365
EVENTS_FUTURE = 240
ACTIVITIES_LOOKBACK = 365
FIRST_RUN_DAYS = 365

# Stop this far short of Strava's wall, leaving room for an interactive query.
BUDGET_RESERVE = 5

# Hevy pages 10 workouts at a time. Edits and deletions older than this window
# are applied directly from Hevy's events feed without re-paging old history.
HEVY_LOOKBACK = 30

# Commit streams in small batches so memory stays bounded and partial progress
# survives quota stops or interrupts.
STREAM_BATCH_SIZE = 10

STREAM_KEYS = [
    "time",
    "watts",
    "heartrate",
    "cadence",
    "velocity_smooth",
    "altitude",
    "distance",
    "grade_smooth",
    "temp",
    "moving",
]

_NOT_FOUND_MARKER = {"_not_found": True}


class Sync:
    def __init__(
        self,
        store: Store,
        today: date,
        since: date | None = None,
        iv: IntervalsClient | None = None,
        st: StravaClient | None = None,
        hv: HevyClient | None = None,
        raw: Path | None = None,
        profile: Profile | None = None,
    ):
        self.store = store
        self.today = today
        self.since = since
        self._raw = raw
        self._profile = profile
        self._iv = iv
        self._st = st
        self._hv = hv
        self.pending: list[str] = []

    def close(self) -> None:
        for client in (self._iv, self._st, self._hv):
            if client is not None and hasattr(client, "close"):
                client.close()

    def __enter__(self) -> "Sync":
        return self

    def __exit__(self, *_) -> None:
        self.close()

    # Clients, the profile and the raw cache are resolved on demand so a
    # wellness-only sync doesn't require Strava authorization to be set up.
    @property
    def profile(self) -> Profile:
        if self._profile is None:
            self._profile = active_profile()
        return self._profile

    @property
    def raw(self) -> Path:
        if self._raw is None:
            self._raw = self.profile.raw
        return self._raw

    @property
    def iv(self) -> IntervalsClient:
        if self._iv is None:
            self._iv = IntervalsClient(self.profile)
        return self._iv

    @property
    def st(self) -> StravaClient:
        if self._st is None:
            self._st = StravaClient(self.profile)
        return self._st

    @property
    def hv(self) -> HevyClient:
        if self._hv is None:
            self._hv = HevyClient(self.profile)
        return self._hv

    def start_for(self, table: str, lookback: int) -> date:
        """Where to resume: back from the watermark, or `--since` if given."""
        if self.since is not None:
            return self.since
        held = self.store.max_date(table)
        if held is None:
            return self.today - timedelta(days=FIRST_RUN_DAYS)
        start = held - timedelta(days=lookback)
        stale = self.store.missing_since(table)
        return start if stale is None else min(start, stale)

    # --- steps -------------------------------------------------------------

    def wellness(self) -> int:
        start = self.start_for("iv_wellness", WELLNESS_LOOKBACK)
        rows = []
        for chunk_start, chunk_end in _chunks(start, self.today):
            rows += self.iv.wellness(oldest=str(chunk_start), newest=str(chunk_end))
        return self.store.write("iv_wellness", rows, replace_range=(start, self.today))

    def events(self) -> int:
        start = self.since or self.today - timedelta(days=EVENTS_PAST)
        end = self.today + timedelta(days=EVENTS_FUTURE)
        rows = []
        for chunk_start, chunk_end in _chunks(start, end):
            rows += self.iv.events(oldest=str(chunk_start), newest=str(chunk_end))
        return self.store.write("iv_events", rows, replace_range=(start, end))

    def activities(self) -> int:
        start = self.start_for("iv_activities", ACTIVITIES_LOOKBACK)
        rows = []
        for chunk_start, chunk_end in _chunks(start, self.today):
            rows += self.iv.activities(oldest=str(chunk_start), newest=str(chunk_end))
        return self.store.write("iv_activities", rows, replace_range=(start, self.today))

    def athlete(self) -> int:
        settings = self.iv.athlete().get("sportSettings") or []
        snapshot = [
            {**s, "captured_on": self.today, "sport": (s.get("types") or [None])[0]}
            for s in settings
        ]
        return self.store.write("iv_athlete", snapshot)

    def hevy(self) -> int:
        """Sync gym sessions and sets: apply events directly, then refresh the short lookback."""
        sync_started = datetime.now(timezone.utc).replace(microsecond=0)
        events_written = self._apply_hevy_events()

        start = self.start_for("hevy_workouts", HEVY_LOOKBACK)
        workouts = self.hv.workouts(since=f"{start}T00:00:00Z")
        self.store.write("hevy_sets", _hevy_set_rows(workouts), replace_range=(start, self.today))
        written = self.store.write("hevy_workouts", workouts, replace_range=(start, self.today))
        self.store.set_meta("hevy_events_cursor", sync_started.strftime("%Y-%m-%dT%H:%M:%SZ"))
        return max(written, events_written)

    def hevy_templates(self, refresh: bool = False) -> int:
        """The exercise catalogue. Static enough to fetch once and leave alone."""
        if not refresh and self.store.count("hevy_exercise_templates"):
            return 0
        return self.store.write("hevy_exercise_templates", self.hv.exercise_templates())

    def _apply_hevy_events(self) -> int:
        """Apply updates and deletions reported by Hevy's events feed directly."""
        cursor = self.store.get_meta("hevy_events_cursor")
        if cursor is None:
            row = self.store.sql("SELECT epoch(max(_synced_at)) FROM hevy_workouts").fetchone()
            last = row[0] if row else None
            if last is None:
                return 0
            cursor = datetime.fromtimestamp(last, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        deleted_ids: list[str] = []
        updated_workouts: list[dict] = []
        for event in self.hv.workout_events(since=cursor):
            if event.get("type") == "deleted":
                if event.get("id") is not None:
                    deleted_ids.append(str(event["id"]))
            elif workout := event.get("workout"):
                updated_workouts.append(workout)

        if deleted_ids:
            self.store.delete_ids("hevy_sets", deleted_ids, column="workout_id")
            self.store.delete_ids("hevy_workouts", deleted_ids)

        if updated_workouts:
            updated_ids = [str(w["id"]) for w in updated_workouts if w.get("id") is not None]
            self.store.delete_ids("hevy_sets", updated_ids, column="workout_id")
            self.store.write("hevy_sets", _hevy_set_rows(updated_workouts))
            return self.store.write("hevy_workouts", updated_workouts)
        return 0

    def strava_summaries(self) -> int:
        """Strava's own activity list — the index, one request per 200 rides.

        Rows already enriched with laps are left alone: a summary would
        overwrite the detail with a thinner version of the same activity.
        """
        start = self.start_for("strava_activities", 7)
        after = int(datetime.combine(start, time.min, tzinfo=timezone.utc).timestamp())
        detailed = self.store.ids("strava_activities", where="has_detail")
        summaries = [
            a
            for a in self.st.activities(after=after, limit=None)
            if str(a["id"]) not in detailed
        ]
        return self.store.write("strava_activities", summaries)

    def strava_details(self, budget: int, refresh: bool = False) -> int:
        """Full detail (and therefore laps) for activities that lack it.

        One request each, so this is what the rate limit actually bites on.
        Responses are cached as compressed JSON — an activity never changes once
        uploaded, and re-deriving tables from disk beats re-fetching.
        """
        wanted = self._needing_detail(refresh)
        free, paid = self._split_cached(wanted, None if refresh else self._detail_stem)

        details: list[dict] = []
        laps: list[dict] = []
        deferred = 0
        try:
            for activity_id in free:
                detail = self._detail(activity_id, refresh=False)
                if detail is None:
                    continue
                details.append(detail)
                laps += _lap_rows(activity_id, detail)

            if paid:
                deferred = self._run_paid(
                    paid,
                    budget,
                    lambda aid: self._collect_detail(aid, refresh, details, laps),
                )
        finally:
            if details:
                if refresh:
                    self.store.delete_ids(
                        "strava_laps", [str(d["id"]) for d in details], column="activity_id"
                    )
                self.store.write("strava_activities", details)
                self.store.write("strava_laps", laps)

        if deferred:
            self.pending.append(f"{deferred} activities still need detail")
        return len(details)

    def _collect_detail(
        self, activity_id: str, refresh: bool, details: list[dict], laps: list[dict]
    ) -> None:
        detail = self._detail(activity_id, refresh=refresh)
        if detail is None:
            return
        details.append(detail)
        laps += _lap_rows(activity_id, detail)

    def strava_streams(self, budget: int) -> int:
        """Per-second series. Opt-in: one request and ~10k rows per activity."""
        if budget <= 0:
            return 0
        have = self.store.ids("strava_streams", column="activity_id")
        candidates = self.store.sql(
            "SELECT id, date FROM strava_activities WHERE has_detail ORDER BY date DESC"
        ).fetchall()
        dates = {r[0]: r[1] for r in candidates if r[0] not in have}
        wanted = list(dates)
        free, paid = self._split_cached(wanted, self._stream_stem)

        written = 0
        pending_tables: list[pa.Table] = []

        def flush() -> None:
            nonlocal written
            if not pending_tables:
                return
            combined = (
                pending_tables[0] if len(pending_tables) == 1 else pa.concat_tables(pending_tables)
            )
            pending_tables.clear()
            written += self.store.write_arrow("strava_streams", combined)

        def handle(activity_id: str) -> None:
            tbl = self._streams_arrow(activity_id, dates[activity_id])
            if tbl.num_rows > 0:
                pending_tables.append(tbl)
                if len(pending_tables) >= STREAM_BATCH_SIZE:
                    flush()

        deferred = 0
        try:
            for activity_id in free:
                handle(activity_id)
            if paid:
                deferred = self._run_paid(paid, budget, handle)
        finally:
            flush()

        if deferred:
            self.pending.append(f"{deferred} activities still need streams")
        return written

    # --- helpers -----------------------------------------------------------

    def _split_cached(self, wanted: list[str], stem_fn) -> tuple[list[str], list[str]]:
        if stem_fn is None:
            return [], list(wanted)
        free = [a for a in wanted if _has_cache(stem_fn(a))]
        paid = [a for a in wanted if not _has_cache(stem_fn(a))]
        return free, paid

    def _run_paid(self, paid: list[str], budget: int, work) -> int:
        """Run `work(item)` up to `budget` and Strava's live quota, returning deferred count.

        Checks `self.st.budget.remaining` before every call so a sync started
        mid-window stops cleanly at BUDGET_RESERVE instead of hitting 429.
        """
        if budget <= 0 or not paid:
            return len(paid)

        calls = 0
        # Track allowance locally too so static mocks that don't mutate budget still cap cleanly.
        allowance = min(budget, max(0, self.st.budget.remaining - BUDGET_RESERVE))
        for idx, item in enumerate(paid):
            if calls >= budget or allowance <= 0:
                return len(paid) - idx
            before = self.st.budget
            work(item)
            calls += 1
            after = self.st.budget
            if after != before:
                allowance = min(budget - calls, max(0, after.remaining - BUDGET_RESERVE))
            else:
                allowance -= 1
        return 0

    def _detail_stem(self, activity_id: str) -> Path:
        return self.raw / str(activity_id)

    def _stream_stem(self, activity_id: str) -> Path:
        return self.raw / "streams" / str(activity_id)

    def _needing_detail(self, refresh: bool) -> list[str]:
        """Activity ids known to either source but without laps stored."""
        clause = "" if refresh else "WHERE NOT COALESCE(has_detail, false)"
        rows = self.store.sql(
            f"""
            SELECT id FROM (
                SELECT s.id, s.date, s.has_detail FROM strava_activities s
                UNION
                SELECT COALESCE(i.strava_id, i.id), i.date, false FROM iv_activities i
                WHERE COALESCE(i.strava_id, i.id) NOT IN (SELECT id FROM strava_activities)
                  AND regexp_full_match(COALESCE(i.strava_id, i.id), '[0-9]+')
            ) {clause}
            ORDER BY date DESC
            """
        ).fetchall()
        return [r[0] for r in rows]

    def _detail(self, activity_id: str, refresh: bool = False) -> dict | None:
        stem = self._detail_stem(activity_id)
        if not refresh and (cached := _read_cache(stem)) is not None:
            return None if cached.get("_not_found") else cached
        try:
            detail = self.st.activity(activity_id)
        except requests.HTTPError as exc:  # one unreadable activity shouldn't end the run
            print(f"  ! {activity_id}: {exc}", file=sys.stderr)
            if exc.response is not None and exc.response.status_code == 404:
                _write_cache(stem, _NOT_FOUND_MARKER)
            return None
        _write_cache(stem, detail)
        return detail

    def _streams_arrow(self, activity_id: str, day: date | None) -> pa.Table:
        stem = self._stream_stem(activity_id)
        payload = _read_cache(stem)
        if payload is None:
            try:
                payload = self.st.activity_streams(activity_id, keys=STREAM_KEYS)
            except requests.HTTPError as exc:
                print(f"  ! streams {activity_id}: {exc}", file=sys.stderr)
                return streams_arrow(activity_id, {}, day)
            _write_cache(stem, payload)
        return streams_arrow(activity_id, payload, day)


def _lap_rows(activity_id: str, detail: dict) -> list[dict]:
    return [{**lap, "activity": {"id": activity_id}} for lap in detail.get("laps") or []]


def _has_cache(stem: Path) -> bool:
    return stem.with_suffix(".json.gz").exists() or stem.with_suffix(".json").exists()


def _read_cache(stem: Path) -> dict | None:
    gz = stem.with_suffix(".json.gz")
    if gz.exists():
        with gzip.open(gz, "rt", encoding="utf-8") as handle:
            return json.load(handle)
    plain = stem.with_suffix(".json")
    if plain.exists():
        return json.loads(plain.read_text(encoding="utf-8"))
    return None


def _write_cache(stem: Path, payload: dict) -> None:
    target = stem.with_suffix(".json.gz")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as raw_handle:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw_handle, mtime=0) as gz:
                gz.write(json.dumps(payload).encode("utf-8"))
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _hevy_set_rows(workouts: list[dict]) -> list[dict]:
    """Flatten Hevy's nested workout payload into one row per set."""
    rows = []
    for workout in workouts:
        day = date.fromisoformat(workout["start_time"][:10])
        for e_pos, exercise in enumerate(workout.get("exercises") or []):
            e_index = exercise.get("index")
            for s_pos, entry in enumerate(exercise.get("sets") or []):
                s_index = entry.get("index")
                rows.append(
                    {
                        **entry,
                        "workout_id": workout["id"],
                        "date": day,
                        "exercise_index": e_pos if e_index is None else e_index,
                        "set_index": s_pos if s_index is None else s_index,
                        "exercise_title": exercise.get("title"),
                        "exercise_template_id": exercise.get("exercise_template_id"),
                        "supersets_id": exercise.get("supersets_id"),
                        "exercise_notes": exercise.get("notes"),
                    }
                )
    return rows


def _chunks(start: date, end: date, days: int = 365):
    """Split a long span into windows the APIs will answer in one response."""
    cursor = start
    while cursor <= end:
        stop = min(end, cursor + timedelta(days=days - 1))
        yield cursor, stop
        cursor = stop + timedelta(days=1)


STEPS = (
    "wellness",
    "events",
    "activities",
    "athlete",
    "strava",
    "details",
    "streams",
    "lifts",
    "exercises",
)


def print_summary(store: Store, *, show_header: bool = False) -> None:
    if show_header:
        print(f"{'table':<22}{'rows':>10}  span")
    for name, rows, first, last in store.summary():
        span = f"{first} → {last}" if rows else "empty"
        if show_header:
            print(f"{name:<22}{rows:>10,}  {span}")
        else:
            print(f"  {name:<20} {rows:>9,} rows   {span}")


def _sync_profile(profile: Profile, steps: list[str], args: argparse.Namespace) -> bool:
    stopped_early = False
    with Store(profile.warehouse) as store, Sync(
        store, today=args.today, since=args.since, profile=profile
    ) as sync:
        plan = {
            "wellness": sync.wellness,
            "events": sync.events,
            "activities": sync.activities,
            "athlete": sync.athlete,
            "strava": sync.strava_summaries,
            "details": lambda: sync.strava_details(args.details, refresh=args.refresh),
            "streams": lambda: sync.strava_streams(args.streams),
            "lifts": sync.hevy,
            "exercises": lambda: sync.hevy_templates(refresh=args.refresh),
        }

        for name in steps:
            try:
                written = plan[name]()
            except RateLimitExceeded as exc:
                print(f"\n{exc}", file=sys.stderr)
                stopped_early = True
                break
            except NotConfigured as exc:  # a service this athlete hasn't set up
                print(f"  {name:<11} skipped — {exc}")
                continue
            print(f"  {name:<11} {written:>7,} rows")

        print()
        print_summary(store)
        if sync._st is not None:
            print(f"\n  strava budget: {sync.st.budget.remaining} requests left in this window")
        for note in sync.pending:
            print(f"  pending: {note} — re-run to continue")

    return stopped_early


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--since",
        type=date.fromisoformat,
        help="backfill from this date instead of resuming from what's stored",
    )
    parser.add_argument(
        "--tables",
        default=",".join(STEPS),
        help=f"comma-separated subset of: {', '.join(STEPS)}",
    )
    parser.add_argument(
        "--details", type=int, default=50, help="max Strava activity detail fetches (default 50)"
    )
    parser.add_argument(
        "--streams", type=int, default=0, help="max Strava stream fetches (default 0 — opt in)"
    )
    parser.add_argument(
        "--refresh", action="store_true", help="re-fetch activity detail already stored"
    )
    parser.add_argument("--today", type=date.fromisoformat, default=date.today())
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--profile", help="athlete profile (default: the active one)")
    target.add_argument("--all", action="store_true", help="sync every profile under profiles/")
    args = parser.parse_args(argv)

    steps = [s.strip() for s in args.tables.split(",") if s.strip()]
    unknown = set(steps) - set(STEPS)
    if unknown:
        parser.error(f"unknown step(s): {', '.join(sorted(unknown))}. Known: {', '.join(STEPS)}")

    if args.all:
        names = profile_names()
        if not names:
            raise SystemExit(
                "No athlete profiles yet. Create one with `pixi run profiles new <name>` "
                "or `pixi run bootstrap-profiles`."
            )
        profiles = [Profile.load(n, "--all") for n in names]
    else:
        try:
            profiles = [active_profile(args.profile)]
        except ConfigError as exc:
            raise SystemExit(str(exc)) from exc

    stopped_early = False
    for index, profile in enumerate(profiles):
        if index:
            print()
        announce(profile)
        stopped_early |= _sync_profile(profile, steps, args)

    return 1 if stopped_early else 0


if __name__ == "__main__":
    raise SystemExit(main())
