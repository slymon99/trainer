"""Tests for individual-baseline readiness summaries."""

from datetime import date, timedelta

import pytest

from trainer.stats import readiness
from trainer.store import Store


def _series(hrvs, rhrs, start=date(2026, 8, 1)):
    return [
        {"date": start + timedelta(days=i), "hrv": h, "resting_hr": r}
        for i, (h, r) in enumerate(zip(hrvs, rhrs, strict=True))
    ]


def test_readiness_normal_mixed_and_elevated():
    base_hrv = [60, 62, 58, 61, 59, 63, 57]
    base_rhr = [48, 48, 49, 48, 47, 48, 48]

    normal = readiness(_series(base_hrv + [60, 61, 59], base_rhr + [48, 49, 48]))
    assert normal["status"] == "normal"
    assert normal["signal_days"] == 0

    mixed = readiness(_series(base_hrv + [60, 50, 60], base_rhr + [48, 48, 48]))
    assert mixed["status"] == "mixed"
    assert mixed["signal_days"] == 1

    elevated = readiness(_series(base_hrv + [50, 60, 60], base_rhr + [48, 52, 48]))
    assert elevated["status"] == "elevated"
    assert elevated["signal_days"] == 2


def test_readiness_handles_reverse_ordered_rows():
    rows = _series(
        [60, 62, 58, 61, 59, 63, 57, 50, 51, 60],
        [48, 48, 49, 48, 47, 48, 48, 48, 48, 48],
    )
    asc = readiness(rows)
    desc = readiness(list(reversed(rows)))
    assert asc == desc
    assert asc["status"] == "elevated"


def test_readiness_uses_calendar_windows_across_date_gaps():
    # Day 1 is 20 days before the recent window — must not bleed into the 7-day baseline.
    rows = [
        {"date": date(2026, 7, 15), "hrv": 10.0, "resting_hr": 80},
        *_series([60, 62, 58, 61, 59, 63], [48, 48, 49, 48, 47, 48], start=date(2026, 8, 1)),
        # Gap on Aug 7; recent window is Aug 8..10
        {"date": date(2026, 8, 8), "hrv": 60.0, "resting_hr": 48},
        {"date": date(2026, 8, 9), "hrv": 61.0, "resting_hr": 48},
        {"date": date(2026, 8, 10), "hrv": 59.0, "resting_hr": 48},
    ]
    res = readiness(rows)
    assert res["baseline"]["days"] == 6
    assert res["baseline"]["hrv_mean"] == pytest.approx(60.5)
    assert res["status"] == "normal"


def test_readiness_flags_hrv_drop_when_baseline_sd_is_zero():
    rows = _series([60] * 7 + [50, 50, 60], [48] * 10)
    res = readiness(rows)
    assert res["baseline"]["hrv_sd"] == 0.0
    assert res["status"] == "elevated"
    assert res["signal_days"] == 2


def test_readiness_respects_custom_thresholds():
    rows = _series([60, 62, 58, 61, 59, 63, 57, 60, 60, 60], [48] * 7 + [50, 50, 48])
    assert readiness(rows)["status"] == "normal"
    assert readiness(rows, rhr_bpm_threshold=2.0)["status"] == "elevated"


def test_readiness_accepts_store_directly():
    with Store(":memory:") as store:
        payloads = [
            {"id": str(date(2026, 8, 1) + timedelta(days=i)), "hrv": 60.0 + (i % 3), "restingHR": 48}
            for i in range(10)
        ]
        store.write("iv_wellness", payloads)
        res = readiness(store)
        assert res["status"] == "normal"
        assert res["baseline"]["days"] == 7


def test_readiness_validation_errors():
    with pytest.raises(ValueError):
        readiness([])
    with pytest.raises(ValueError):
        readiness([], baseline_days=0)
    with pytest.raises(ValueError, match="no HRV or resting_hr"):
        readiness([{"date": date(2026, 8, 1) + timedelta(days=i)} for i in range(10)])
