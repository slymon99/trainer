"""Sync behaviour that costs API budget — or silent staleness — to get wrong.

Strava allows 100 requests per 15 minutes, so these drive the sync with a fake
client that counts calls, rather than the real one.
"""

import json
from datetime import date, timedelta

import pytest
import requests

from trainer.http import RateLimitExceeded
from trainer.store import Store
from trainer.strava import Budget
from trainer.sync import ACTIVITIES_LOOKBACK, HEVY_LOOKBACK, Sync

TODAY = date(2026, 8, 13)


class FakeStrava:
    """Stands in for StravaClient, counting requests and failing on demand."""

    def __init__(
        self,
        details: dict[str, dict],
        remaining: int = 100,
        fail_after: int | None = None,
        live_quota: list[Budget] | None = None,
    ):
        self.details = details
        self.budget = Budget(used=0, limit=remaining, daily_used=0, daily_limit=1000)
        self.fail_after = fail_after
        self.live_quota = list(live_quota) if live_quota else []
        self.calls: list[str] = []

    def _tick_quota(self):
        if self.live_quota:
            self.budget = self.live_quota.pop(0)

    def activity(self, activity_id):
        self.calls.append(activity_id)
        self._tick_quota()
        if self.fail_after is not None and len(self.calls) > self.fail_after:
            raise RateLimitExceeded("quota exhausted")
        if activity_id not in self.details:
            resp = requests.Response()
            resp.status_code = 404
            raise requests.HTTPError(f"404 for {activity_id}", response=resp)
        return self.details[activity_id]

    def activity_streams(self, activity_id, keys=None):
        self.calls.append(activity_id)
        self._tick_quota()
        return {
            "time": {"data": [0, 1, 2]},
            "watts": {"data": [200, 210, 220]},
            "heartrate": {"data": [140, 142]},  # short on purpose: streams can disagree
        }


def detail(activity_id: str, day: str, laps: int = 2) -> dict:
    return {
        "id": int(activity_id),
        "start_date_local": f"{day}T06:00:00",
        "name": "3x12 threshold",
        "weighted_average_watts": 245,
        "laps": [
            {
                "id": int(f"{activity_id}{i}"),
                "lap_index": i,
                "start_date_local": f"{day}T06:{i:02d}:00",
                "average_watts": 245.0 + i,
                "moving_time": 720,
            }
            for i in range(1, laps + 1)
        ],
    }


class FakeIntervals:
    """Stands in for IntervalsClient, serving whatever the calendar says today."""

    def __init__(self, events=(), activities=()):
        self.rows = {"events": list(events), "activities": list(activities)}
        self.windows: list[tuple[str, str]] = []

    def _serve(self, kind, oldest, newest):
        self.windows.append((oldest, newest))
        return [r for r in self.rows[kind] if oldest <= r["start_date_local"][:10] <= newest]

    def events(self, oldest, newest):
        return self._serve("events", oldest, newest)

    def activities(self, oldest, newest):
        return self._serve("activities", oldest, newest)


def workout(id_, day, name="3x12 threshold", description="3x12min @ 95% FTP", load=60):
    return {
        "id": id_,
        "start_date_local": f"{day}T06:00:00",
        "category": "WORKOUT",
        "name": name,
        "description": description,
        "icu_training_load": load,
    }


def ride(id_, day, name="Morning ride", load=60):
    return {
        "id": id_,
        "start_date_local": f"{day}T06:00:00",
        "name": name,
        "type": "Ride",
        "icu_training_load": load,
    }


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "warehouse.duckdb") as s:
        yield s


def make_sync(store, tmp_path, strava, **kwargs):
    return Sync(store, today=TODAY, st=strava, raw=tmp_path / "raw", **kwargs)


def test_details_and_laps_land_in_separate_tables(store, tmp_path):
    store.write("iv_activities", [{"id": "1", "start_date_local": "2026-08-11T06:00:00"}])
    strava = FakeStrava({"1": detail("1", "2026-08-11")})

    make_sync(store, tmp_path, strava).strava_details(budget=10)

    assert store.sql("SELECT name, lap_count, has_detail FROM strava_activities").fetchone() == (
        "3x12 threshold",
        2,
        True,
    )
    assert store.sql(
        "SELECT activity_id, lap_index, average_watts FROM strava_laps ORDER BY lap_index"
    ).fetchall() == [("1", 1, 246.0), ("1", 2, 247.0)]
    # Cache is written compressed (.json.gz).
    assert (tmp_path / "raw" / "1.json.gz").exists()


def test_second_run_fetches_nothing_new(store, tmp_path):
    """The whole point: re-running must not spend the API budget again."""
    store.write("iv_activities", [{"id": "1", "start_date_local": "2026-08-11T06:00:00"}])
    strava = FakeStrava({"1": detail("1", "2026-08-11")})

    make_sync(store, tmp_path, strava).strava_details(budget=10)
    calls_after_first = len(strava.calls)
    make_sync(store, tmp_path, strava).strava_details(budget=10)

    assert calls_after_first == 1
    assert strava.calls == ["1"]


def test_budget_caps_fetches_and_reports_the_remainder(store, tmp_path):
    store.write(
        "iv_activities",
        [{"id": str(i), "start_date_local": "2026-08-11T06:00:00"} for i in range(1, 6)],
    )
    strava = FakeStrava({str(i): detail(str(i), "2026-08-11") for i in range(1, 6)})

    sync = make_sync(store, tmp_path, strava)
    sync.strava_details(budget=2)

    assert len(strava.calls) == 2
    assert sync.pending == ["3 activities still need detail"]


def test_low_quota_overrides_the_requested_budget(store, tmp_path):
    store.write(
        "iv_activities",
        [{"id": str(i), "start_date_local": "2026-08-11T06:00:00"} for i in range(1, 6)],
    )
    strava = FakeStrava({str(i): detail(str(i), "2026-08-11") for i in range(1, 6)})
    strava.budget = Budget(used=94, limit=100, daily_used=0, daily_limit=1000)  # 6 left

    make_sync(store, tmp_path, strava).strava_details(budget=50)

    assert len(strava.calls) == 1  # 6 remaining, minus the reserve of 5


def test_live_quota_header_mid_loop_stops_before_hitting_429(store, tmp_path):
    """When starting without prior headers, the first response's quota caps the loop."""
    store.write(
        "iv_activities",
        [{"id": str(i), "start_date_local": "2026-08-11T06:00:00"} for i in range(1, 6)],
    )
    strava = FakeStrava(
        {str(i): detail(str(i), "2026-08-11") for i in range(1, 6)},
        live_quota=[
            Budget(used=94, limit=100, daily_used=100, daily_limit=1000),  # 6 left after call 1
            Budget(used=95, limit=100, daily_used=101, daily_limit=1000),  # 5 left after call 2 -> stop!
        ],
    )
    strava.budget = Budget()  # unknown quota before first call (remaining=100 placeholder)

    sync = make_sync(store, tmp_path, strava)
    sync.strava_details(budget=50)

    assert len(strava.calls) == 2
    assert sync.pending == ["3 activities still need detail"]


def test_running_out_mid_run_keeps_what_was_fetched(store, tmp_path):
    """A quota stop must not throw away the activities already paid for."""
    store.write(
        "iv_activities",
        [{"id": str(i), "start_date_local": "2026-08-11T06:00:00"} for i in range(1, 6)],
    )
    strava = FakeStrava(
        {str(i): detail(str(i), "2026-08-11") for i in range(1, 6)}, fail_after=2
    )

    with pytest.raises(RateLimitExceeded):
        make_sync(store, tmp_path, strava).strava_details(budget=10)

    assert store.count("strava_activities") == 2
    assert store.count("strava_laps") == 4


def test_cached_activities_are_free_including_legacy_plain_json(store, tmp_path):
    """Raw JSON (plain or gzipped) on disk is re-read, not re-bought, even with no quota left."""
    raw = tmp_path / "raw"
    raw.mkdir()
    (raw / "1.json").write_text(json.dumps(detail("1", "2026-08-11")))
    store.write("iv_activities", [{"id": "1", "start_date_local": "2026-08-11T06:00:00"}])
    strava = FakeStrava({}, remaining=0)
    strava.budget = Budget(used=100, limit=100, daily_used=0, daily_limit=1000)

    sync = make_sync(store, tmp_path, strava)
    sync.strava_details(budget=10)

    assert strava.calls == []
    assert store.count("strava_laps") == 2
    assert sync.pending == []


def test_one_broken_activity_does_not_end_the_run_and_404_is_tombstoned(store, tmp_path):
    store.write(
        "iv_activities",
        [{"id": str(i), "start_date_local": "2026-08-11T06:00:00"} for i in (1, 2)],
    )
    strava = FakeStrava({"2": detail("2", "2026-08-11")})  # 1 is missing -> 404

    make_sync(store, tmp_path, strava).strava_details(budget=10)
    assert store.ids("strava_activities") == {"2"}
    assert set(strava.calls) == {"1", "2"}

    # Second run must not re-spend Strava quota on the tombstoned 404 activity.
    strava.calls.clear()
    make_sync(store, tmp_path, strava).strava_details(budget=10)
    assert strava.calls == []


def test_refresh_replaces_stale_laps(store, tmp_path):
    store.write("iv_activities", [{"id": "1", "start_date_local": "2026-08-11T06:00:00"}])
    strava = FakeStrava({"1": detail("1", "2026-08-11", laps=3)})
    make_sync(store, tmp_path, strava).strava_details(budget=10)
    assert store.count("strava_laps") == 3

    strava.details["1"] = detail("1", "2026-08-11", laps=1)
    make_sync(store, tmp_path, strava).strava_details(budget=10, refresh=True)
    assert store.count("strava_laps") == 1


def test_streams_transpose_to_one_row_per_sample(store, tmp_path):
    store.write(
        "strava_activities",
        [{"id": "1", "start_date_local": "2026-08-11T06:00:00", "laps": []}],
    )
    strava = FakeStrava({})

    make_sync(store, tmp_path, strava).strava_streams(budget=1)

    assert store.sql(
        "SELECT t, watts, heartrate FROM strava_streams ORDER BY t"
    ).fetchall() == [(0, 200.0, 140.0), (1, 210.0, 142.0), (2, 220.0, None)]
    assert store.sql("SELECT DISTINCT date FROM strava_streams").fetchone()[0] == date(2026, 8, 11)


def test_summaries_do_not_overwrite_fetched_detail(store, tmp_path):
    """The list endpoint has no laps; merging it in must not erase them."""
    store.write("iv_activities", [{"id": "1", "start_date_local": "2026-08-11T06:00:00"}])
    strava = FakeStrava({"1": detail("1", "2026-08-11")})
    make_sync(store, tmp_path, strava).strava_details(budget=10)

    strava.activities = lambda after=None, limit=None: [
        {"id": 1, "start_date_local": "2026-08-11T06:00:00", "name": "Renamed"}
    ]
    make_sync(store, tmp_path, strava).strava_summaries()

    assert store.sql("SELECT name, lap_count FROM strava_activities").fetchone() == (
        "3x12 threshold",
        2,
    )


# --- intervals.icu staleness ------------------------------------------------


def sync_events(store, iv):
    Sync(store, today=TODAY, iv=iv).events()


def sync_activities(store, iv):
    Sync(store, today=TODAY, iv=iv).activities()


def test_edited_workout_refreshes(store):
    iv = FakeIntervals(events=[workout("e1", "2026-08-14")])
    sync_events(store, iv)

    iv.rows["events"] = [
        workout("e1", "2026-08-14", name="4x12 threshold", description="4x12min @ 98%", load=85)
    ]
    sync_events(store, iv)

    assert store.sql("SELECT name, description, icu_training_load FROM iv_events").fetchall() == [
        ("4x12 threshold", "4x12min @ 98%", 85)
    ]


def test_workout_deleted_from_the_calendar_disappears(store):
    iv = FakeIntervals(events=[workout("e1", "2026-08-14"), workout("e2", "2026-08-16")])
    sync_events(store, iv)

    iv.rows["events"] = [workout("e1", "2026-08-14")]
    sync_events(store, iv)

    assert store.ids("iv_events") == {"e1"}


def test_workout_moved_to_another_day_is_not_duplicated(store):
    iv = FakeIntervals(events=[workout("e1", "2026-08-18")])
    sync_events(store, iv)

    iv.rows["events"] = [workout("e1", "2026-08-20")]
    sync_events(store, iv)

    assert store.sql("SELECT id, date FROM iv_events").fetchall() == [("e1", date(2026, 8, 20))]


def test_calendar_window_covers_a_block_pushed_months_ahead(store):
    far = str(TODAY + timedelta(days=200))
    iv = FakeIntervals(events=[workout("e1", far)])

    sync_events(store, iv)

    assert store.ids("iv_events") == {"e1"}


def test_activity_deleted_from_intervals_disappears(store):
    iv = FakeIntervals(activities=[ride("a1", "2026-08-11"), ride("a2", "2026-08-12")])
    sync_activities(store, iv)

    iv.rows["activities"] = [ride("a1", "2026-08-11")]
    sync_activities(store, iv)

    assert store.ids("iv_activities") == {"a1"}


def test_activity_edited_long_after_the_fact_refreshes(store):
    old = str(TODAY - timedelta(days=90))
    iv = FakeIntervals(activities=[ride("a1", old), ride("a2", str(TODAY))])
    sync_activities(store, iv)

    iv.rows["activities"][0] = ride("a1", old, name="Renamed", load=140)
    sync_activities(store, iv)

    assert store.sql(
        "SELECT name, icu_training_load FROM iv_activities WHERE id = 'a1'"
    ).fetchall() == [("Renamed", 140)]


def test_activities_outside_the_window_are_left_alone(store):
    ancient = ride("old", str(TODAY - timedelta(days=800)))
    recent = ride("a1", "2026-08-12")
    store.write("iv_activities", [ancient, recent])
    iv = FakeIntervals(activities=[recent])

    sync_activities(store, iv)

    assert store.ids("iv_activities") == {"old", "a1"}


# --- Hevy -------------------------------------------------------------------


class FakeHevy:
    """Stands in for HevyClient, serving a mutable workout list and its events."""

    def __init__(self, workouts=(), events=()):
        self.workouts_held = list(workouts)
        self.events = list(events)
        self.since: list[str] = []

    def workouts(self, limit=None, since=None):
        self.since.append(since)
        return [w for w in self.workouts_held if not since or w["start_time"] >= since]

    def workout_events(self, since):
        return self.events

    def exercise_templates(self):
        return [{"id": "T1", "title": "Back Squat (Barbell)", "type": "weight_reps"}]


def session(id_, day, sets=((100.0, 5),), warmups=1):
    """One workout payload, nested the way Hevy nests it."""
    entries = [
        {"index": i, "type": "warmup", "weight_kg": 40.0, "reps": 8}
        for i in range(warmups)
    ]
    entries += [
        {"index": warmups + i, "type": "normal", "weight_kg": w, "reps": r, "rpe": 8.0}
        for i, (w, r) in enumerate(sets)
    ]
    return {
        "id": id_,
        "title": "Tue — Heavy",
        "start_time": f"{day}T18:00:00Z",
        "end_time": f"{day}T18:45:00Z",
        "exercises": [
            {
                "index": 0,
                "title": "Back Squat (Barbell)",
                "exercise_template_id": "T1",
                "sets": entries,
            }
        ],
    }


def sync_lifts(store, hv):
    Sync(store, today=TODAY, hv=hv).hevy()


def test_sets_flatten_to_one_row_each(store):
    hv = FakeHevy([session("w1", "2026-08-11", sets=((100.0, 5), (102.5, 5)))])

    sync_lifts(store, hv)

    assert store.sql(
        "SELECT set_index, set_type, weight_kg, reps, volume_kg FROM hevy_sets ORDER BY set_index"
    ).fetchall() == [
        (0, "warmup", 40.0, 8, 320.0),
        (1, "normal", 100.0, 5, 500.0),
        (2, "normal", 102.5, 5, 512.5),
    ]


def test_warmups_are_excluded_from_session_volume(store):
    hv = FakeHevy([session("w1", "2026-08-11", sets=((100.0, 5), (100.0, 5)))])

    sync_lifts(store, hv)

    assert store.sql(
        "SELECT set_count, working_set_count, volume_kg FROM hevy_workouts"
    ).fetchall() == [(3, 2, 1000.0)]


def test_session_deleted_in_the_app_disappears(store):
    hv = FakeHevy([session("w1", "2026-08-11"), session("w2", "2026-08-12")])
    sync_lifts(store, hv)
    assert store.ids("hevy_workouts") == {"w1", "w2"}

    hv.workouts_held = [w for w in hv.workouts_held if w["id"] != "w2"]
    hv.events = [{"type": "deleted", "id": "w2", "deleted_at": "2026-08-13T09:00:00Z"}]
    sync_lifts(store, hv)

    assert store.ids("hevy_workouts") == {"w1"}
    assert store.ids("hevy_sets", column="workout_id") == {"w1"}


def test_deleting_an_old_session_removes_it_directly_without_repulling_history(store):
    """Events feed deletes old sessions directly without widening the list-endpoint window."""
    old = str(TODAY - timedelta(days=200))
    hv = FakeHevy([session("w1", old), session("w2", "2026-08-12")])
    sync_lifts(store, hv)

    hv.workouts_held = [w for w in hv.workouts_held if w["id"] != "w1"]
    hv.events = [{"type": "deleted", "id": "w1", "deleted_at": "2026-08-13T09:00:00Z"}]
    sync_lifts(store, hv)

    assert store.ids("hevy_workouts") == {"w2"}
    assert store.ids("hevy_sets", column="workout_id") == {"w2"}
    assert hv.since[-1] >= str(TODAY - timedelta(days=HEVY_LOOKBACK + 1))


def test_an_edited_old_session_refreshes_and_drops_removed_sets(store):
    old = str(TODAY - timedelta(days=200))
    hv = FakeHevy([session("w1", old, sets=((100.0, 5), (102.5, 5))), session("w2", "2026-08-12")])
    sync_lifts(store, hv)

    updated = session("w1", old, sets=((90.0, 8),))
    hv.workouts_held = [updated, session("w2", "2026-08-12")]
    hv.events = [{"type": "updated", "workout": updated}]
    sync_lifts(store, hv)

    assert store.sql(
        "SELECT weight_kg, reps FROM hevy_sets WHERE workout_id = 'w1' AND set_type = 'normal'"
    ).fetchall() == [(90.0, 8)]
    assert hv.since[-1] >= str(TODAY - timedelta(days=HEVY_LOOKBACK + 1))


def test_a_quiet_sync_does_not_reach_back_past_the_lookback(store):
    hv = FakeHevy([session("w1", "2026-08-12")])
    sync_lifts(store, hv)
    sync_lifts(store, hv)

    assert hv.since[-1] >= str(TODAY - timedelta(days=HEVY_LOOKBACK + 1))


def test_templates_are_fetched_once(store):
    hv = FakeHevy()
    sync = Sync(store, today=TODAY, hv=hv)

    assert sync.hevy_templates() == 1
    assert sync.hevy_templates() == 0
    assert sync.hevy_templates(refresh=True) == 1


def test_intervals_native_ids_are_swapped_for_their_strava_twin(store, tmp_path):
    store.write(
        "iv_activities",
        [
            {"id": "1", "start_date_local": "2026-08-11T06:00:00"},
            {"id": "i100847559", "start_date_local": "2026-08-12T06:00:00", "source": "GARMIN_CONNECT"},
            {
                "id": "i100847560",
                "start_date_local": "2026-08-13T06:00:00",
                "source": "UPLOAD",
                "strava_id": "2",
            },
        ],
    )
    strava = FakeStrava({"1": detail("1", "2026-08-11"), "2": detail("2", "2026-08-13")})
    make_sync(store, tmp_path, strava).strava_details(budget=10)
    assert strava.calls == ["2", "1"]


def test_column_added_later_is_backfilled_once(tmp_path):
    """Rows written before iv_activities had strava_id are re-read once, then watermark resumes."""
    db_path = tmp_path / "warehouse.duckdb"
    old_day = TODAY - timedelta(days=ACTIVITIES_LOOKBACK + 200)
    recent_day = TODAY - timedelta(days=3)

    with Store(db_path) as store:
        store.write("iv_activities", [ride("i1", str(old_day)), ride("i2", str(recent_day))])
        # Simulate an older schema before `strava_id` existed.
        store.con.execute("DROP VIEW planned_vs_actual")
        store.con.execute("DROP VIEW activities")
        store.con.execute("ALTER TABLE iv_activities DROP COLUMN strava_id")

    iv = FakeIntervals(activities=[ride("i1", str(old_day)), ride("i2", str(recent_day))])
    with Store(db_path) as store:
        Sync(store, today=TODAY, iv=iv).activities()
        assert iv.windows[0][0] == str(old_day)

    iv.windows.clear()
    with Store(db_path) as store:
        Sync(store, today=TODAY, iv=iv).activities()
        assert iv.windows[0][0] == str(TODAY - timedelta(days=3 + ACTIVITIES_LOOKBACK))
