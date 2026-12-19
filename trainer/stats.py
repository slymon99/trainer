"""Small, deliberately conservative training-readiness statistics.

These functions operate on rows from ``Store`` (or directly on a ``Store``).
They do not diagnose illness or decide what someone should train; they
summarize recent values against that athlete's own preceding baseline.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta
from statistics import mean, stdev
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from trainer.store import Store

HRV_SD_THRESHOLD = 1.0
RHR_BPM_THRESHOLD = 3.0
ELEVATED_SIGNAL_DAYS = 2


def _number(row: Mapping, key: str) -> float | None:
    value = row.get(key)
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _as_date(value) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _rows_from_store(store: Store, *, baseline_days: int, recent_days: int) -> list[dict]:
    window = baseline_days + recent_days + 7
    rows = store.sql(
        """
        SELECT date, hrv, resting_hr
        FROM iv_wellness
        WHERE date >= (SELECT max(date) FROM iv_wellness) - (? * INTERVAL 1 DAY)
        ORDER BY date
        """,
        window,
    ).fetchall()
    return [{"date": r[0], "hrv": r[1], "resting_hr": r[2]} for r in rows]


def readiness(
    source: Store | Iterable[Mapping],
    *,
    baseline_days: int = 7,
    recent_days: int = 3,
    hrv_sd_threshold: float = HRV_SD_THRESHOLD,
    rhr_bpm_threshold: float = RHR_BPM_THRESHOLD,
    elevated_signal_days: int = ELEVATED_SIGNAL_DAYS,
) -> dict:
    """Summarize recent HRV and resting-HR changes against a preceding baseline.

    ``source`` may be a ``Store`` instance or any iterable of mappings containing
    ``hrv``, ``resting_hr``, and (recommended) ``date``. When ``date`` is
    present, rows are sorted chronologically and windows are computed by calendar
    date so missing days or reverse-sorted queries never distort the baseline.

    A signal is counted on a recent day when HRV falls below
    ``baseline_mean - hrv_sd_threshold * baseline_sd`` (or below ``baseline_mean``
    when ``baseline_sd == 0``) or resting HR is at least ``rhr_bpm_threshold``
    bpm above baseline mean.
    """
    if baseline_days <= 0 or recent_days <= 0:
        raise ValueError("baseline_days and recent_days must be positive")

    if hasattr(source, "sql"):
        values = _rows_from_store(source, baseline_days=baseline_days, recent_days=recent_days)
    else:
        values = list(source)

    if not values:
        raise ValueError("need at least baseline and recent observations")

    dated = [(_as_date(row.get("date")), row) for row in values]
    if all(d is not None for d, _ in dated):
        dated.sort(key=lambda pair: pair[0])
        latest = dated[-1][0]
        recent_start = latest - timedelta(days=recent_days - 1)
        baseline_start = recent_start - timedelta(days=baseline_days)
        baseline = [row for d, row in dated if baseline_start <= d < recent_start]
        recent = [row for d, row in dated if d >= recent_start]
        if not baseline or not recent:
            raise ValueError("need observations in both baseline and recent calendar windows")
    else:
        if len(values) < baseline_days + recent_days:
            raise ValueError("need at least baseline_days + recent_days rows")
        baseline = values[-(baseline_days + recent_days) : -recent_days]
        recent = values[-recent_days:]

    hrv = [v for row in baseline if (v := _number(row, "hrv")) is not None]
    rhr = [v for row in baseline if (v := _number(row, "resting_hr")) is not None]
    if not hrv and not rhr:
        raise ValueError("baseline has no HRV or resting_hr values")

    hrv_mean = mean(hrv) if hrv else None
    hrv_sd = stdev(hrv) if len(hrv) >= 2 else None
    rhr_mean = mean(rhr) if rhr else None

    days = []
    for row in recent:
        hv, hr = _number(row, "hrv"), _number(row, "resting_hr")
        if hv is not None and hrv_mean is not None and hrv_sd is not None:
            hrv_low = hv < (hrv_mean - hrv_sd_threshold * hrv_sd) if hrv_sd > 0 else hv < hrv_mean
        else:
            hrv_low = False
        rhr_high = bool(
            hr is not None and rhr_mean is not None and hr >= rhr_mean + rhr_bpm_threshold
        )
        days.append(
            {
                "date": row.get("date"),
                "hrv": hv,
                "resting_hr": hr,
                "hrv_low": hrv_low,
                "rhr_high": rhr_high,
                "signal": hrv_low or rhr_high,
            }
        )

    signals = sum(day["signal"] for day in days)
    status = "elevated" if signals >= elevated_signal_days else "mixed" if signals >= 1 else "normal"
    return {
        "status": status,
        "signal_days": signals,
        "recent_days": days,
        "baseline": {
            "hrv_mean": hrv_mean,
            "hrv_sd": hrv_sd,
            "resting_hr_mean": rhr_mean,
            "days": len(baseline),
        },
    }
