"""Merge semantics, schema evolution, and views for the DuckDB warehouse."""

from datetime import date

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from trainer import tables
from trainer.store import Store
from trainer.tables import IV_WELLNESS, Table, streams_arrow


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "warehouse.duckdb") as s:
        yield s


def wellness(day: str, **fields) -> dict:
    """A wellness payload as intervals.icu sends it — camelCase, id is the date."""
    return {"id": day, **fields}


def test_roundtrip_normalises_names_and_types(store):
    store.write("iv_wellness", [wellness("2026-08-01", ctl=48.5, restingHR=44, sleepSecs=27000)])

    row = store.sql("SELECT date, ctl, resting_hr, sleep_secs FROM iv_wellness").fetchone()
    assert row == (date(2026, 8, 1), 48.5, 44, 27000)


def test_missing_fields_are_null_not_absent(store):
    store.write("iv_wellness", [wellness("2026-08-01", ctl=48.5)])

    assert store.sql("SELECT hrv, weight FROM iv_wellness").fetchone() == (None, None)


def test_write_is_upsert_on_key(store):
    store.write("iv_wellness", [wellness("2026-08-01", ctl=48.5)])
    store.write("iv_wellness", [wellness("2026-08-01", ctl=51.0)])

    assert store.count("iv_wellness") == 1
    assert store.sql("SELECT ctl FROM iv_wellness").fetchone()[0] == 51.0


def test_upsert_across_month_boundary_does_not_duplicate_key(store):
    """Moving an event across a month boundary replaces the old row globally."""
    store.write("iv_events", [_event("e1", "2026-08-31")])
    store.write("iv_events", [_event("e1", "2026-09-02")])

    assert store.sql("SELECT id, date FROM iv_events").fetchall() == [("e1", date(2026, 9, 2))]


def test_duplicate_keys_within_one_batch_keep_last(store):
    store.write(
        "iv_wellness",
        [wellness("2026-08-01", ctl=48.0), wellness("2026-08-01", ctl=52.0)],
    )
    assert store.count("iv_wellness") == 1
    assert store.sql("SELECT ctl FROM iv_wellness").fetchone()[0] == 52.0


def test_writing_one_month_leaves_other_months_intact(store):
    store.write("iv_wellness", [wellness("2026-07-15", ctl=40.0), wellness("2026-08-01", ctl=48.5)])
    store.write("iv_wellness", [wellness("2026-09-02", ctl=55.0)])

    assert store.count("iv_wellness") == 3
    assert store.path.exists() and store.path.suffix == ".duckdb"


def test_replace_range_drops_rows_the_api_no_longer_returns(store):
    """A workout deleted from the calendar has to disappear from the store too."""
    store.write("iv_events", [_event("1", "2026-08-10"), _event("2", "2026-08-11")])
    store.write(
        "iv_events",
        [_event("1", "2026-08-10")],
        replace_range=(date(2026, 8, 1), date(2026, 8, 31)),
    )

    assert store.ids("iv_events") == {"1"}


def test_replace_range_leaves_rows_outside_the_window_alone(store):
    store.write("iv_events", [_event("1", "2026-07-20"), _event("2", "2026-08-11")])
    store.write("iv_events", [], replace_range=(date(2026, 8, 1), date(2026, 8, 31)))

    assert store.ids("iv_events") == {"1"}


def test_replace_range_can_empty_table_cleanly(store):
    store.write("iv_events", [_event("1", "2026-08-11")])
    store.write("iv_events", [], replace_range=(date(2026, 8, 1), date(2026, 8, 31)))

    assert store.count("iv_events") == 0


def test_delete_ids_removes_matching_rows(store):
    store.write("iv_events", [_event("1", "2026-08-10"), _event("2", "2026-08-11")])
    deleted = store.delete_ids("iv_events", ["1", "999"])

    assert deleted == 1
    assert store.ids("iv_events") == {"2"}


def test_unpartitioned_snapshot_table_appends_by_date_key(store):
    store.write("iv_athlete", [{"captured_on": "2026-08-13", "id": 953869, "ftp": 268}])
    store.write("iv_athlete", [{"captured_on": "2026-08-14", "id": 953869, "ftp": 272}])

    assert store.sql("SELECT ftp FROM iv_athlete ORDER BY captured_on").fetchall() == [
        (268,),
        (272,),
    ]


def test_column_added_after_tables_were_written_reads_as_null(tmp_path, monkeypatch):
    """Adding a column to tables.py evolves the DuckDB table automatically."""
    db_path = tmp_path / "warehouse.duckdb"
    with Store(db_path) as store:
        store.write("iv_wellness", [wellness("2026-08-01", ctl=48.5)])

    widened = Table(
        name=IV_WELLNESS.name,
        columns=[*IV_WELLNESS.columns, ("brand_new", pa.float64())],
        key=IV_WELLNESS.key,
    )
    monkeypatch.setitem(tables.TABLES, "iv_wellness", widened)
    with Store(db_path) as fresh:
        assert fresh.sql("SELECT ctl, brand_new FROM iv_wellness").fetchone() == (48.5, None)
        assert fresh.missing_since("iv_wellness") == date(2026, 8, 1)


def test_read_only_store_works_on_missing_and_existing_db(tmp_path):
    db_path = tmp_path / "warehouse.duckdb"
    with Store(db_path, read_only=True) as empty_ro:
        assert empty_ro.count("iv_wellness") == 0
        assert empty_ro.sql("SELECT * FROM planned_vs_actual").fetchall() == []
    assert not db_path.exists()

    with Store(db_path) as rw:
        rw.write("iv_wellness", [wellness("2026-08-01", ctl=48.5)])

    with Store(db_path, read_only=True) as ro1, Store(db_path, read_only=True) as ro2:
        assert ro1.count("iv_wellness") == 1
        assert ro2.sql("SELECT ctl FROM iv_wellness").fetchone() == (48.5,)


def test_max_date_is_the_sync_watermark(store):
    assert store.max_date("iv_wellness") is None

    store.write("iv_wellness", [wellness("2026-08-01"), wellness("2026-08-09")])

    assert store.max_date("iv_wellness") == date(2026, 8, 9)


def test_queries_work_before_anything_is_written(store):
    """An empty warehouse answers queries instead of erroring."""
    assert store.count("iv_wellness") == 0
    assert store.sql("SELECT * FROM planned_vs_actual").fetchall() == []


def test_ids_of_activities_needing_detail(store):
    store.write("strava_activities", [{"id": 1, "start_date_local": "2026-08-11T06:00:00"}])
    store.write(
        "strava_activities",
        [{"id": 2, "start_date_local": "2026-08-12T06:00:00", "laps": [{"id": 9}]}],
    )

    assert store.ids("strava_activities", where="NOT has_detail") == {"1"}


def test_bad_value_names_the_column_it_choked_on(store):
    with pytest.raises(ValueError, match="iv_wellness.ctl"):
        store.write("iv_wellness", [wellness("2026-08-01", ctl="not a number")])


def test_strict_bool_and_timestamp_and_scalar_str_coercion(store):
    # String booleans parse accurately rather than bool("false") -> True.
    store.write("iv_wellness", [wellness("2026-08-01", locked="false", comments=date(2026, 8, 1))])
    assert store.sql("SELECT locked, comments FROM iv_wellness").fetchone() == (False, "2026-08-01")

    with pytest.raises(ValueError, match="iv_wellness.updated"):
        store.write("iv_wellness", [wellness("2026-08-02", updated="not-a-timestamp")])


def test_streams_arrow_columnar_roundtrip(store):
    payload = {
        "time": {"data": [0, 1, 2]},
        "watts": {"data": [200, 210, 220]},
        "heartrate": {"data": [140, 142]},
        "moving": {"data": [True, True, False]},
    }
    tbl = streams_arrow("42", payload, date(2026, 8, 11))
    assert store.write_arrow("strava_streams", tbl) == 3
    assert store.sql(
        "SELECT activity_id, t, watts, heartrate, moving FROM strava_streams ORDER BY t"
    ).fetchall() == [
        ("42", 0, 200.0, 140.0, True),
        ("42", 1, 210.0, 142.0, True),
        ("42", 2, 220.0, None, False),
    ]


def test_import_parquet_dir_migrates_legacy_layout(tmp_path):
    legacy = tmp_path / "legacy"
    part = legacy / "iv_wellness" / "month=2026-08"
    part.mkdir(parents=True)
    # Write a legacy Parquet file missing many newer columns.
    tbl = pa.table({"date": [date(2026, 8, 1)], "ctl": [50.5]})
    pq.write_table(tbl, part / "data_0.parquet")

    with Store(tmp_path / "warehouse.duckdb") as store:
        counts = store.import_parquet_dir(legacy)
        assert counts["iv_wellness"] == 1
        assert store.sql("SELECT date, ctl, hrv FROM iv_wellness").fetchone() == (
            date(2026, 8, 1),
            50.5,
            None,
        )


def _event(event_id: str, day: str) -> dict:
    return {"id": event_id, "start_date_local": f"{day}T00:00:00", "category": "WORKOUT"}


def test_garmin_activity_joins_its_strava_twin_once(store):
    """intervals.icu's `i…` id and Strava's id are one ride — one row, paired to the calendar."""
    store.write(
        "iv_activities",
        [
            {
                "id": "i9",
                "start_date_local": "2026-08-11T06:00:00",
                "source": "GARMIN_CONNECT",
                "strava_id": "77",
                "icu_training_load": 60,
            }
        ],
    )
    store.write(
        "strava_activities",
        [{"id": 77, "start_date_local": "2026-08-11T06:00:00", "average_watts": 200}],
    )
    store.write(
        "iv_events",
        [
            {
                "id": 5,
                "start_date_local": "2026-08-11T00:00:00",
                "category": "WORKOUT",
                "name": "Z2",
                "paired_activity_id": "i9",
            }
        ],
    )

    rows = store.sql("SELECT id, iv_id, average_watts, icu_training_load FROM activities").fetchall()
    assert rows == [("77", "i9", 200.0, 60)]
    paired = store.sql("SELECT activity_id FROM planned_vs_actual").fetchall()
    assert paired == [("77",)]


def test_joins_across_tables_run(store):
    store.write(
        "strava_activities",
        [
            {
                "id": i,
                "start_date_local": "2026-08-11T06:00:00",
                "type": "Ride" if i % 2 else "Run",
            }
            for i in range(200)
        ],
    )
    store.write(
        "strava_laps",
        [
            {
                "id": i,
                "activity": {"id": i % 200},
                "start_date_local": "2026-08-11T06:10:00",
                "moving_time": 300,
                "average_watts": 320,
            }
            for i in range(20_000)
        ],
    )

    rows = store.sql(
        "SELECT count(*) FROM strava_laps l "
        "JOIN activities a ON l.activity_id = a.id WHERE a.type = 'Ride'"
    ).fetchall()
    assert rows == [(10_000,)]
