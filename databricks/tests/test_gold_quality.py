from datetime import datetime, timedelta, timezone

import gold_pipeline as gold
import pytest


def test_coverage_counts_utc_slots_and_temperature_order_is_an_alert(spark):
    observations = spark.createDataFrame([
        ("fr_paris", datetime(2026, 10, 25, hour, tzinfo=timezone.utc)) for hour in (0, 2)
    ], "city_id string, hour_utc timestamp")
    daily = spark.createDataFrame([
        (2.0, 4.0, 6.0), (5.0, 4.0, 6.0), (None, None, None),
    ], "temperature_min_c double, temperature_avg_c double, temperature_max_c double")
    collections = spark.createDataFrame([
        (f"c{hour}", datetime(2026, 10, 25, hour, tzinfo=timezone.utc)) for hour in range(4)
    ], "ingestion_id string, collected_at_utc timestamp")
    valid = spark.createDataFrame([(f"c{hour}", "fr_paris", 1) for hour in range(4)],
                                  "ingestion_id string, city_id string, observation_valid long")
    report = gold.gold_quality({"fact_observation_hourly": observations, "fact_forecast_daily": daily,
                                "dim_collection": collections, "fact_collection_city": valid})
    # Two responses can describe the same slot: the collection is still complete.
    assert report["collection_coverage"][0]["coverage_pct"] == 100.0
    city = report["observation_coverage"][0]
    assert city["observed_hours"] == 2 and city["expected_hours"] == 3
    assert city["coverage_pct"] == pytest.approx(200 / 3)
    assert report["daily_temperature_order_alerts"] == 1


@pytest.mark.parametrize("threshold", [-1, 101, float("nan")])
def test_invalid_threshold_fails_before_reading_storage(threshold):
    with pytest.raises(ValueError, match="minimum_coverage_pct"):
        gold.run_gold(None, silver_root="file:///unused/silver", gold_root="file:///unused/gold",
                      minimum_coverage_pct=threshold)


def test_empty_observation_build_cannot_pass_production_coverage():
    with pytest.raises(ValueError, match="no observations"):
        gold._enforce_gold_coverage({"collection_coverage": []}, 98)
    gold._enforce_gold_coverage({"collection_coverage": []}, 0)


def test_missing_required_city_cannot_pass_production_coverage():
    quality = {"collection_coverage": [{"city_id": "fr_paris", "coverage_pct": 100.0}]}
    with pytest.raises(ValueError, match="required city"):
        gold._enforce_gold_coverage(quality, 98)


def test_collection_gate_covers_the_last_30_days_and_sees_a_silent_city(spark):
    """An old gap does not block; a city that stopped answering does."""
    last = datetime(2026, 12, 20, tzinfo=timezone.utc)
    hours = range(0, 24 * 60)
    collections = spark.createDataFrame(
        [(f"c{h}", last - timedelta(hours=h)) for h in hours], "ingestion_id string, collected_at_utc timestamp")
    rows = [(f"c{h}", "fr_paris", int(h < 30 * 24 or h == 59 * 24)) for h in hours]        # empty first month
    rows += [(f"c{h}", "be_brussels", int(h >= 24)) for h in hours]                         # silent for a day
    rows += [(f"c{h}", "gb_london", int(h < 48)) for h in hours]                            # two days of history
    valid = spark.createDataFrame(rows, "ingestion_id string, city_id string, observation_valid long")
    coverage = {r["city_id"]: r for r in gold.gold_collection_coverage(
        {"dim_collection": collections, "fact_collection_city": valid})}
    assert (coverage["fr_paris"]["collected_hours"], coverage["fr_paris"]["expected_hours"]) == (720, 720)
    assert (coverage["be_brussels"]["collected_hours"], coverage["be_brussels"]["expected_hours"]) == (696, 720)
    assert (coverage["gb_london"]["collected_hours"], coverage["gb_london"]["expected_hours"]) == (48, 48)
    with pytest.raises(ValueError, match="last 30 days"):
        gold._enforce_gold_coverage({"collection_coverage": list(coverage.values())}, 98)
    coverage["be_brussels"]["coverage_pct"] = 98.0
    gold._enforce_gold_coverage({"collection_coverage": list(coverage.values())}, 98)
