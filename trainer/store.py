"""The local warehouse: a single DuckDB database per athlete profile.

Each athlete profile gets one self-contained database file:

    profiles/<name>/data/warehouse.duckdb

Tables carry explicit PRIMARY KEY constraints and evolve automatically via
`ALTER TABLE ADD COLUMN` when new fields are added to `trainer/tables.py`.
Writes are transactional (`DELETE` for `replace_range` + `INSERT OR REPLACE`),
so re-syncing is idempotent and an interrupted write rolls back cleanly.

    from trainer.store import Store

    with Store() as store:
        store.sql("SELECT date, ctl, atl FROM iv_wellness ORDER BY date DESC LIMIT 7").show()
"""

from datetime import date
from pathlib import Path

import duckdb
import pyarrow as pa

from trainer import tables
from trainer.config import active_profile
from trainer.tables import Table

# Views defined over the raw tables, so the common joins are one name, not a
# paragraph of SQL. Kept here rather than in tables.py because they are query
# conveniences, not storage.
VIEWS = {
    "activities": """
        -- Every completed activity, intervals.icu's index joined to Strava's
        -- measurements, one row per activity. Strava-sourced activities share
        -- one id across both systems; Garmin/upload/manual ones have an `i…`
        -- id in intervals.icu, which names its Strava twin in strava_id.
        -- `id` is the Strava id wherever there is one (what strava_laps uses);
        -- `iv_id` is intervals.icu's (what the calendar pairs on).
        SELECT
            COALESCE(s.id, i.id)                        AS id,
            i.id                                        AS iv_id,
            COALESCE(s.date, i.date)                    AS date,
            COALESCE(s.name, i.name)                    AS name,
            COALESCE(s.type, i.type)                    AS type,
            i.source,
            COALESCE(s.moving_time, i.moving_time)      AS moving_time,
            s.elapsed_time,
            s.distance,
            s.total_elevation_gain,
            s.average_watts,
            COALESCE(s.weighted_average_watts, i.icu_weighted_avg_watts) AS np,
            s.max_watts,
            s.average_heartrate,
            s.max_heartrate,
            s.average_cadence,
            s.kilojoules,
            s.trainer,
            i.icu_training_load,
            i.icu_intensity,
            i.icu_eftp,
            s.has_detail,
            s.lap_count
        FROM iv_activities i
        FULL OUTER JOIN strava_activities s ON s.id = COALESCE(i.strava_id, i.id)
    """,
    "lift_sets": """
        -- Every logged set with its exercise metadata and an estimated 1RM.
        -- Epley: 1RM ≈ w × (1 + reps/30). That's a model, not a measurement,
        -- and it drifts high past about 12 reps — NULL there rather than
        -- quietly wrong. Warm-ups are kept; filter on set_type yourself.
        SELECT
            s.date,
            s.workout_id,
            w.title                     AS session,
            s.exercise_title,
            s.exercise_template_id,
            t.primary_muscle_group,
            t.equipment_category,
            s.set_index,
            s.set_type,
            s.weight_kg,
            s.reps,
            s.rpe,
            s.volume_kg,
            CASE WHEN s.weight_kg > 0 AND s.reps BETWEEN 1 AND 12
                 THEN round(s.weight_kg * (1 + s.reps / 30.0), 1) END AS est_1rm_kg
        FROM hevy_sets s
        LEFT JOIN hevy_workouts w ON w.id = s.workout_id
        LEFT JOIN hevy_exercise_templates t ON t.id = s.exercise_template_id
    """,
    "planned_vs_actual": """
        -- The prescription next to what was done, on intervals.icu's own
        -- pairing. Planned sessions with no activity show NULL actuals.
        SELECT
            e.date,
            e.name                  AS planned_name,
            e.icu_training_load     AS planned_load,
            e.moving_time           AS planned_secs,
            e.description           AS prescription,
            a.id                    AS activity_id,
            a.name                  AS actual_name,
            a.moving_time           AS actual_secs,
            a.np                    AS actual_np,
            a.average_heartrate     AS actual_avg_hr,
            a.lap_count
        FROM iv_events e
        LEFT JOIN activities a ON a.iv_id = e.paired_activity_id
        WHERE e.category = 'WORKOUT'
    """,
}

_META_DDL = "CREATE TABLE IF NOT EXISTS _meta (key VARCHAR PRIMARY KEY, value VARCHAR)"


def _resolve_db_path(path: Path | str | None) -> Path | str:
    if path is None:
        return active_profile().warehouse
    if str(path) == ":memory:":
        return ":memory:"
    candidate = Path(path)
    if candidate.suffix == ".duckdb":
        return candidate
    return candidate / "warehouse.duckdb"


class Store:
    def __init__(self, path: Path | str | None = None, *, read_only: bool = False):
        self.path: Path | str = _resolve_db_path(path)
        self.read_only = read_only
        self._con: duckdb.DuckDBPyConnection | None = None

    def close(self) -> None:
        if self._con is not None:
            self._con.close()
            self._con = None

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *_) -> None:
        self.close()

    # --- connection & schema -----------------------------------------------

    @property
    def con(self) -> duckdb.DuckDBPyConnection:
        if self._con is None:
            if self.path == ":memory:":
                self._con = duckdb.connect(":memory:")
                self._init_schema(self._con)
            elif self.read_only:
                if not self.path.exists():
                    # Empty warehouse in read-only mode: expose empty tables/views
                    # in memory so queries return empty results instead of failing.
                    self._con = duckdb.connect(":memory:")
                    self._init_schema(self._con)
                else:
                    self._con = duckdb.connect(str(self.path), read_only=True)
            else:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._con = duckdb.connect(str(self.path))
                self._init_schema(self._con)
        return self._con

    def _init_schema(self, con: duckdb.DuckDBPyConnection) -> None:
        con.execute(_META_DDL)
        for spec in tables.TABLES.values():
            con.execute(spec.create_sql())
            existing = {r[1] for r in con.execute(f"PRAGMA table_info('{spec.name}')").fetchall()}
            added = False
            for col in spec.schema:
                if col.name not in existing:
                    con.execute(
                        f"ALTER TABLE {spec.name} ADD COLUMN {col.name} {tables.duckdb_type(col.type)}"
                    )
                    added = True
            if added and spec.date_column is not None:
                earliest = con.execute(f"SELECT min({spec.date_column}) FROM {spec.name}").fetchone()[0]
                if earliest is not None:
                    self._record_missing_since(con, spec.name, earliest)
        for name, body in VIEWS.items():
            con.execute(f"CREATE OR REPLACE VIEW {name} AS {body}")

    def _record_missing_since(
        self, con: duckdb.DuckDBPyConnection, table: str, earliest: date
    ) -> None:
        key = f"missing_since:{table}"
        row = con.execute("SELECT value FROM _meta WHERE key = ?", [key]).fetchone()
        if row and row[0]:
            earliest = min(earliest, date.fromisoformat(row[0]))
        con.execute("INSERT OR REPLACE INTO _meta (key, value) VALUES (?, ?)", [key, str(earliest)])

    # --- metadata ----------------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        row = self.con.execute("SELECT value FROM _meta WHERE key = ?", [key]).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str | None) -> None:
        if value is None:
            self.con.execute("DELETE FROM _meta WHERE key = ?", [key])
        else:
            self.con.execute("INSERT OR REPLACE INTO _meta (key, value) VALUES (?, ?)", [key, value])

    # --- reading -----------------------------------------------------------

    def sql(self, query: str, *params) -> duckdb.DuckDBPyRelation:
        """Run a query against the warehouse. Every table and view is in scope."""
        return self.con.sql(query, params=list(params) if params else None)

    def max_date(self, table: str) -> date | None:
        """Newest date held for a table — the watermark an incremental sync resumes from."""
        spec = tables.get(table)
        if spec.date_column is None:
            return None
        row = self.sql(f"SELECT max({spec.date_column}) FROM {spec.name}").fetchone()
        return row[0] if row else None

    def ids(self, table: str, column: str = "id", where: str = "true") -> set[str]:
        spec = tables.get(table)
        if column not in spec.column_names:
            raise ValueError(f"{spec.name} has no column {column!r}")
        rows = self.sql(f"SELECT DISTINCT {column} FROM {spec.name} WHERE {where}").fetchall()
        return {r[0] for r in rows if r[0] is not None}

    def missing_since(self, table: str) -> date | None:
        """Earliest date held when a new column was added to `table` via ALTER TABLE.

        Allows watermark-based sync steps to reach back once and populate the
        newly added column, then clears automatically once that span is written.
        """
        spec = tables.get(table)
        if spec.date_column is None:
            return None
        value = self.get_meta(f"missing_since:{spec.name}")
        return date.fromisoformat(value) if value else None

    def count(self, table: str) -> int:
        if table not in tables.TABLES and table not in VIEWS:
            raise KeyError(f"unknown table or view {table!r}")
        return self.sql(f"SELECT count(*) FROM {table}").fetchone()[0]

    def summary(self) -> list[tuple]:
        out = []
        for name, spec in tables.TABLES.items():
            date_col = spec.date_column or "NULL"
            row = self.sql(
                f"SELECT count(*), min({date_col})::VARCHAR, max({date_col})::VARCHAR FROM {name}"
            ).fetchone()
            out.append((name, *row))
        return out

    # --- writing -----------------------------------------------------------

    def write(
        self,
        table: str,
        payloads: list[dict],
        *,
        replace_range: tuple[date, date] | None = None,
    ) -> int:
        """Merge API payloads into a table, returning the number merged in.

        Rows are keyed by the table's primary `key`; an incoming row replaces
        the held one. `replace_range` additionally drops held rows in that date
        span before inserting, which is how a re-fetched window notices deletions.
        """
        spec = tables.get(table)
        rows = spec.rows(payloads)
        if not rows and replace_range is None:
            return 0
        arrow = pa.Table.from_pylist(rows, schema=spec.schema)
        return self.write_arrow(table, arrow, replace_range=replace_range)

    def write_arrow(
        self,
        table: str,
        arrow: pa.Table,
        *,
        replace_range: tuple[date, date] | None = None,
    ) -> int:
        """Atomically upsert an Arrow table matching `table`'s schema."""
        spec = tables.get(table)
        if arrow.num_rows == 0 and replace_range is None:
            return 0

        con = self.con
        staging = f"_incoming_{spec.name}"
        cols = ", ".join(spec.column_names)
        pk = ", ".join(spec.key)

        con.begin()
        try:
            if replace_range is not None:
                con.execute(
                    f"DELETE FROM {spec.name} WHERE {spec.date_column} BETWEEN ? AND ?",
                    list(replace_range),
                )
            if arrow.num_rows > 0:
                con.register(staging, arrow)
                try:
                    # Deduplicate within the incoming batch (keeping the last row) so
                    # overlapping API chunks never trigger a duplicate-key error.
                    con.execute(
                        f"INSERT OR REPLACE INTO {spec.name} ({cols}) "
                        f"SELECT {cols} FROM ("
                        f"  SELECT *, row_number() OVER () AS _ord FROM {staging}"
                        f") QUALIFY row_number() OVER (PARTITION BY {pk} ORDER BY _ord DESC) = 1"
                    )
                finally:
                    con.unregister(staging)
            self._maybe_clear_missing_since(con, spec, replace_range)
            con.commit()
        except BaseException:
            con.rollback()
            raise
        return arrow.num_rows

    def _maybe_clear_missing_since(
        self,
        con: duckdb.DuckDBPyConnection,
        spec: Table,
        replace_range: tuple[date, date] | None,
    ) -> None:
        key = f"missing_since:{spec.name}"
        row = con.execute("SELECT value FROM _meta WHERE key = ?", [key]).fetchone()
        if not row or not row[0]:
            return
        if spec.date_column is None or (
            replace_range is not None and replace_range[0] <= date.fromisoformat(row[0])
        ):
            con.execute("DELETE FROM _meta WHERE key = ?", [key])

    def delete_ids(self, table: str, ids: list[str], *, column: str = "id") -> int:
        """Delete rows whose `column` is in `ids`. Returns the number of rows deleted."""
        spec = tables.get(table)
        if column not in spec.column_names:
            raise ValueError(f"{spec.name} has no column {column!r}")
        clean = [str(i) for i in ids if i is not None]
        if not clean:
            return 0
        con = self.con
        con.begin()
        try:
            before = con.execute(f"SELECT count(*) FROM {spec.name}").fetchone()[0]
            con.execute(
                f"DELETE FROM {spec.name} WHERE {column} IN (SELECT unnest(?::VARCHAR[]))",
                [clean],
            )
            after = con.execute(f"SELECT count(*) FROM {spec.name}").fetchone()[0]
            con.commit()
            return before - after
        except BaseException:
            con.rollback()
            raise

    # --- legacy Parquet import ---------------------------------------------

    def import_parquet_dir(self, parquet_root: Path) -> dict[str, int]:
        """One-time migration helper: load legacy per-month Parquet directories into DuckDB."""
        counts: dict[str, int] = {}
        con = self.con
        for name, spec in tables.TABLES.items():
            table_dir = parquet_root / name
            files = sorted(table_dir.rglob("*.parquet")) if table_dir.is_dir() else []
            if not files:
                counts[name] = 0
                continue
            str_files = [str(f) for f in files]
            present = {
                r[0]
                for r in con.execute(
                    "DESCRIBE SELECT * FROM read_parquet(?, union_by_name=true)", [str_files]
                ).fetchall()
            }
            select_exprs = [
                f"{col.name}::{tables.duckdb_type(col.type)} AS {col.name}"
                if col.name in present
                else f"NULL::{tables.duckdb_type(col.type)} AS {col.name}"
                for col in spec.schema
            ]
            cols = ", ".join(spec.column_names)
            pk = ", ".join(spec.key)
            con.begin()
            try:
                con.execute(
                    f"INSERT OR REPLACE INTO {name} ({cols}) "
                    f"SELECT {', '.join(select_exprs)} "
                    f"FROM read_parquet(?, union_by_name=true) "
                    f"QUALIFY row_number() OVER (PARTITION BY {pk}) = 1",
                    [str_files],
                )
                con.commit()
            except BaseException:
                con.rollback()
                raise
            counts[name] = self.count(name)
        return counts
