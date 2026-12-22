"""Additive forecast scores of the dashboards: grain, anomalies, rain calibration."""
from datetime import date, datetime, timedelta, timezone

import pytest

import gold_dashboard as gold
from test_gold_daily_aggregate import _city, _observation, _record

ISSUED = datetime(2026, 8, 16, 21, tzinfo=timezone.utc)
INCIDENT = datetime(2026, 8, 17, 8, tzinfo=timezone.utc)


def _error(lead, error, issued=ISSUED, **values):
    return _record("fact_forecast_hourly_error", city_id="fr_paris", issued_at_utc=issued,
                   target_hour_utc=issued + timedelta(hours=lead), temperature_error_c=error,
                   absolute_temperature_error_c=abs(error), squared_temperature_error_c=error ** 2, **values)


def _tables(spark, **rows):
    names = ("dim_city", "fact_observation_hourly", "fact_forecast_hourly", "fact_forecast_hourly_error")
    rows = {"dim_city": [_city()], **rows}
    return {name: spark.createDataFrame(rows.get(name, []), gold.GOLD_SCHEMAS[name]) for name in names}


def test_forecast_skill_is_additive_per_local_day_hour_and_lead_range(spark):
    # 21:00 UTC is 23:00 in Paris: +1 h falls on the next local day.
    tables = _tables(spark, fact_forecast_hourly_error=[
        _error(1, 2.0), _error(1, -1.0, issued=ISSUED - timedelta(hours=24)),
        _error(6, 1.0), _error(7, -3.0), _error(1, -22.0, is_anomaly=True)])
    frame = gold.build_gold_forecast_skill(tables)
    rows = {(r.target_local_date, r.local_hour, r.lead_bucket_h): r for r in frame.collect()}
    assert set(rows) == {(date(2026, 8, 17), 0, 6), (date(2026, 8, 16), 0, 6), (date(2026, 8, 17), 5, 6),
                         (date(2026, 8, 17), 6, 12)}
    first = rows[date(2026, 8, 17), 0, 6]
    assert (first.n, first.n_anomaly, first.sum_error_c, first.sum_squared_error_c2) == (1, 1, 2.0, 4.0)
    late = rows[date(2026, 8, 17), 6, 12]
    assert (late.sum_error_c, late.sum_absolute_error_c, late.sum_squared_error_c2) == (-3.0, 3.0, 9.0)
    assert gold.validate_gold_forecast_skill(frame, tables["fact_forecast_hourly_error"]) == 4
    with pytest.raises(ValueError, match="lost or added"):
        gold.validate_gold_forecast_skill(frame.where("lead_bucket_h = 6"), tables["fact_forecast_hourly_error"])


def test_rain_skill_calibration_bins_and_incident_exclusion(spark):
    def forecast(lead, probability, issued=ISSUED):
        return _record("fact_forecast_hourly", city_id="fr_paris", issued_at_utc=issued, lead_time_hours=float(lead),
                       target_hour_utc=issued + timedelta(hours=lead), chance_of_rain_pct=probability)
    observations = [_observation(ISSUED + timedelta(hours=1), precipitation_mm=0.4),
                    _observation(ISSUED + timedelta(hours=2), precipitation_mm=0.0),
                    _observation(ISSUED + timedelta(hours=3), precipitation_mm=5.0, is_anomaly=True),
                    _observation(INCIDENT + timedelta(hours=12), precipitation_mm=1.0)]
    tables = _tables(spark, fact_observation_hourly=observations, fact_forecast_hourly=[
        forecast(1, 100.0), forecast(2, 40.0), forecast(3, 50.0), forecast(2, None, ISSUED - timedelta(hours=1)),
        forecast(12, 80.0, INCIDENT)])
    frame = gold.build_gold_rain_skill(tables)
    rows = {r.probability_bin_pct: r for r in frame.collect()}
    assert set(rows) == {90, 40}                      # 100 % joins the last bin; incident left out
    assert (rows[90].n, rows[90].n_rain, rows[90].sum_probability, rows[90].sum_brier) == (1, 1, 1.0, 0.0)
    assert (rows[40].n, rows[40].n_rain) == (1, 0)
    assert rows[40].sum_brier == pytest.approx(0.16)
    assert gold.validate_gold_rain_skill(frame) == 2
