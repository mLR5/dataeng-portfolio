"""Real Delta proof of incremental Gold (CI): MERGE batches equal the full reference.

One frozen Silver history (gold_scenario) is published in three arrival batches.
The incremental root admits each batch with MERGE; the reference root is one full
build of the final Silver state. The scenario contains a late observation closer
to the round hour, an observation arriving after the forecasts targeting it, a
change then return of Paris's reported coordinates (type 1 on dim_city: no new
version, modal pair updated in place) and a registry change (SCD 2 version).
"""
from datetime import datetime, timedelta, timezone
import json

from deltalake import DeltaTable
import pytest

import gold_pipeline as gold
import silver_pipeline as silver
from gold_scenario import PARIS_LATITUDE, PARIS_MOVED, START, batches, bronze_variant

MONDAY = datetime(2026, 11, 16, 2, tzinfo=timezone.utc)
SUNDAY = datetime(2026, 11, 15, 2, tzinfo=timezone.utc)
LATE_MOVE = START + timedelta(hours=5, minutes=30)
REVISED_AT, REVISED_NAME = START + timedelta(hours=3), "Paris (registre révisé)"
INSERT_ONLY = [name for name, strategy in gold.GOLD_LOAD_STRATEGIES.items() if strategy == "insert"]


def _publish(spark, paths, items):
    return silver.process_sources(spark, paths, [silver.Source(blob, raw) for blob, raw in items])


def _rows(frame):
    return sorted((json.dumps(r.asDict(recursive=True), sort_keys=True, default=str) for r in frame.collect()))


def _state(spark, root):
    """Sorted rows of the ten tables and both control tables of the last build."""
    plan = gold.gold_read_plan(spark, root)
    return {name: _rows(gold.read_gold(spark, plan, name))
            for name in (*gold.GOLD_SCHEMAS, *gold.GOLD_CONTROL_SCHEMAS)}


def _physical_versions(root):
    names = (*gold.GOLD_SCHEMAS, *gold.GOLD_CONTROL_SCHEMAS)
    paths = gold.GoldPaths(root)
    return {name: DeltaTable(paths.table(name)).version() for name in names}


def _merge_metrics(spark, root, name, since):
    """operationMetrics of the MERGE commits of ``name`` after version ``since``."""
    path = gold.GoldPaths(root).table(name)
    history = spark.sql(f"DESCRIBE HISTORY delta.`{path}`").where(f"version > {since}").collect()
    return [(row["operation"], dict(row["operationMetrics"])) for row in history]


@pytest.fixture(scope="module")
def scenario(spark_session, tmp_path_factory):
    if not spark_session.delta_enabled:
        pytest.skip("Delta Lake jars unavailable in this environment")
    spark = spark_session
    base = tmp_path_factory.mktemp("gold-incremental")
    silver_paths = silver.SilverPaths(f"file://{base}/silver")
    silver.ensure_tables(spark, silver_paths)
    incremental, reference = f"file://{base}/incremental", f"file://{base}/reference"
    reports, states, metrics = [], [], []
    for batch in batches():
        _publish(spark, silver_paths, batch)
        before = _physical_versions(incremental) if reports else None
        reports.append(gold.run_gold(spark, silver_root=silver_paths.root, gold_root=incremental, now=MONDAY))
        states.append(_state(spark, incremental))
        if before is not None:
            metrics.append({name: _merge_metrics(spark, incremental, name, before[name]) for name in INSERT_ONLY})
    full = gold.run_gold(spark, silver_root=silver_paths.root, gold_root=reference, mode="full", now=MONDAY)
    replay_versions = _physical_versions(incremental)
    replay_plan = gold.gold_read_plan(spark, incremental)
    replay = gold.run_gold(spark, silver_root=silver_paths.root, gold_root=incremental, now=MONDAY)
    after_replay = (_physical_versions(incremental), gold.gold_read_plan(spark, incremental))
    weekly = gold.run_gold(spark, silver_root=silver_paths.root, gold_root=incremental,
                           now=SUNDAY, full_rebuild_weekday=6)
    weekly_state = _state(spark, incremental)
    # A reviewed registry change effective before consumed collections rewrites
    # published SCD 2 history: the next incremental request becomes full. The
    # late collection that triggers the run also reports other Paris coordinates.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gold, "GOLD_CITY_REGISTRY_CHANGES", (("fr_paris", REVISED_AT, {"city_name": REVISED_NAME}),))
        _publish(spark, silver_paths, [bronze_variant(LATE_MOVE, observed=LATE_MOVE - timedelta(minutes=5),
                                                      paris_latitude=PARIS_MOVED)])
        fallback = gold.run_gold(spark, silver_root=silver_paths.root, gold_root=incremental, now=MONDAY)
    return {"reports": reports, "states": states, "metrics": metrics,
            "full": full, "reference": _state(spark, reference), "replay": replay,
            "replay_before": (replay_versions, replay_plan), "replay_after": after_replay,
            "weekly": weekly, "weekly_state": weekly_state,
            "fallback": fallback, "fallback_state": _state(spark, incremental)}


def test_incremental_batches_equal_one_full_build(scenario):
    reports = scenario["reports"]
    assert [r["load_mode"] for r in reports] == ["full", "incremental", "incremental"]
    assert reports[0]["load_reason"] == "first_build"
    final, reference = scenario["states"][-1], scenario["reference"]
    for name in reference:
        assert final[name] == reference[name], name
    assert reports[-1]["row_counts"] == scenario["full"]["row_counts"]
    assert reports[-1]["quality"] == scenario["full"]["quality"]


def test_scenario_exercises_late_truth_canonical_change_and_city_versions(scenario):
    states = [{name: [json.loads(r) for r in rows] for name, rows in state.items()}
              for state in scenario["states"]]
    # The observation of 22:00 UTC on 18 October (C_24) arrives in the last batch,
    # after forecasts issued by earlier batches targeting that hour.
    target = "2026-10-18 22:00:00"
    errors = [[e for e in s["fact_forecast_hourly_error"] if str(e["target_hour_utc"]) == target] for s in states]
    earlier = {str(r["collected_at_utc"]) for r in states[1]["dim_collection"]}
    assert not errors[1]
    assert len([e for e in errors[2] if e["issued_at_utc"] in earlier]) > 2
    # The closer late observation of 00:00 UTC (L_2, batch 2) replaced C_2's.
    def canonical(state, hour):
        return {o["city_id"]: (o["distance_to_hour_min"], o["temperature_c"])
                for o in state["fact_observation_hourly"] if str(o["hour_utc"]) == hour}
    first, after = canonical(states[0], "2026-10-18 00:00:00"), canonical(states[1], "2026-10-18 00:00:00")
    assert {d for d, _ in first.values()} == {5.0} and {d for d, _ in after.values()} == {0.0}
    assert all(after[c][1] == pytest.approx(first[c][1] + 1.5) for c in first)
    # Daily errors of 18 October appear with a complete day, then follow L_20's truth.
    def day_avg(state):
        return {(e["city_id"], e["issued_at_utc"]): e["observed_temperature_avg_c"]
                for e in state["fact_forecast_daily_error"] if str(e["target_local_date"]) == "2026-10-18"}
    assert not day_avg(states[0]) and day_avg(states[1])
    assert all(day_avg(states[2])[key] == pytest.approx(value + 1.5 / 24) for key, value in day_avg(states[1]).items())
    # dim_city: Paris's reported point moves at C_6 and returns at C_18, yet every
    # state keeps one version per city from the origin, with a stable city_sk.
    # The type 1 coordinates are the modal pair: moved after batch 1 (6 against 6,
    # lowest latitude), original from batch 2 on (13 against 12, then 15 against 12).
    origin = str(gold.GOLD_CITY_VALID_FROM_ORIGIN.replace(tzinfo=None))
    paris_sk = gold.gold_city_sk("fr_paris", gold.GOLD_CITY_VALID_FROM_ORIGIN)
    for state, latitude in zip(states, (PARIS_MOVED, PARIS_LATITUDE, PARIS_LATITUDE)):
        assert len(state["dim_city"]) == 3
        assert all((c["valid_from_utc"], c["valid_to_utc"], c["is_current"]) == (origin, None, True)
                   for c in state["dim_city"])
        paris = [c for c in state["dim_city"] if c["city_id"] == "fr_paris"]
        assert [(c["city_sk"], c["latitude"]) for c in paris] == [(paris_sk, latitude)]
        for name in gold.GOLD_CITY_SK_INSTANTS:
            assert {f["city_sk"] for f in state[name] if f["city_id"] == "fr_paris"} <= {paris_sk}, name
    assert len({l["latitude"] for l in states[2]["city_locations"] if l["city_id"] == "fr_paris"}) == 2


def test_insert_only_tables_never_rewrite_existing_rows(scenario):
    states = scenario["states"]
    for previous, current in zip(states, states[1:]):
        for name in INSERT_ONLY:
            assert set(previous[name]) <= set(current[name]), name
            assert len(current[name]) >= len(previous[name]), name
    for batch in scenario["metrics"]:
        for name, commits in batch.items():
            for operation, values in commits:
                assert operation == "MERGE", (name, operation)
                assert int(values.get("numTargetRowsUpdated", 0)) == 0, name
                assert int(values.get("numTargetRowsDeleted", 0)) == 0, name
                assert int(values.get("numTargetFilesRemoved", 0)) == 0, name


def test_incremental_batch_without_new_ingestion_writes_nothing(scenario):
    replay = scenario["replay"]
    assert replay["changed"] is False and replay["new_sources"] == 0 and replay["load_mode"] == "none"
    assert scenario["replay_after"] == scenario["replay_before"]


def test_weekly_full_rebuild_equals_the_incremental_state(scenario):
    weekly = scenario["weekly"]
    assert weekly["changed"] is True
    assert (weekly["load_mode"], weekly["load_reason"]) == ("full", "weekly_full_rebuild")
    assert scenario["weekly_state"] == scenario["states"][-1] == scenario["reference"]


def test_registry_change_rewriting_city_history_falls_back_to_full(scenario):
    fallback = scenario["fallback"]
    assert (fallback["load_mode"], fallback["load_reason"]) == ("full", "city_history_changed")
    assert fallback["new_sources"] == 1
    state = {name: [json.loads(r) for r in rows] for name, rows in scenario["fallback_state"].items()}
    paris = sorted((c for c in state["dim_city"] if c["city_id"] == "fr_paris"), key=lambda c: c["valid_from_utc"])
    revised = str(REVISED_AT.replace(tzinfo=None))
    # Origin, then the registry change at the first collection at or after it (C_3).
    # The late collection elsewhere (C_5 + 30 min) creates no version; the modal
    # pair stays the original one (16 against 13) on both versions.
    assert [(c["valid_from_utc"], c["city_name"], c["is_current"]) for c in paris] == [
        (str(gold.GOLD_CITY_VALID_FROM_ORIGIN.replace(tzinfo=None)), "Paris", False), (revised, REVISED_NAME, True)]
    assert {(c["latitude"], c["longitude"]) for c in paris} == {(PARIS_LATITUDE, paris[0]["longitude"])}
    assert len(state["dim_city"]) == 4
    issued = {f["issued_at_utc"]: f["city_sk"] for f in state["fact_forecast_hourly"] if f["city_id"] == "fr_paris"}
    assert {sk for at, sk in issued.items() if at >= revised} == {paris[1]["city_sk"]}
    assert {sk for at, sk in issued.items() if at < revised} == {paris[0]["city_sk"]}
