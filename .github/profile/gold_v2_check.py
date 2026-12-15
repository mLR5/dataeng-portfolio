"""Gold 2.0.0 first-run validation: prints states, counts and durations only."""
import json, os, sys
from collections import Counter
from datetime import datetime, timezone

def ts(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if ms else "-"

def suffix(path):
    return path.split(".net/", 1)[1] if isinstance(path, str) and ".net/" in path else path

def params(path):
    job = json.load(open(path))
    settings = job.get("settings", job)
    print("schedule:", settings.get("schedule", {}).get("quartz_cron_expression"),
          settings.get("schedule", {}).get("timezone_id"), settings.get("schedule", {}).get("pause_status"))
    print("max_concurrent_runs:", settings.get("max_concurrent_runs"), "timeout_seconds:", settings.get("timeout_seconds"))
    for task in settings.get("tasks", []):
        deps = [d["task_key"] for d in task.get("depends_on", [])]
        print(f"task {task['task_key']} depends_on={deps} max_retries={task.get('max_retries')}")
        if task["task_key"] == "gold_build":
            p = task.get("notebook_task", {}).get("base_parameters", {})
            print("  gold_root suffix:", suffix(p.get("gold_root")))
            print("  silver_root suffix:", suffix(p.get("silver_root")))
            print("  uc_schema:", p.get("uc_schema"))
            print("  full_rebuild_weekday:", repr(p.get("full_rebuild_weekday")))
            print("  other params:", sorted(k for k in p if k not in ("gold_root", "silver_root", "uc_schema", "full_rebuild_weekday")))

def run(path, label):
    r = json.load(open(path))
    state = r.get("state", {})
    print(f"== {label}: run state={state.get('life_cycle_state')}/{state.get('result_state')}",
          f"start={ts(r.get('start_time'))} end={ts(r.get('end_time'))}",
          f"run_duration={round((r.get('run_duration') or 0) / 60000, 2)} min")
    for t in sorted(r.get("tasks", []), key=lambda t: (t.get("start_time") or 0)):
        s = t.get("state", {})
        dur = round((t["end_time"] - t["start_time"]) / 60000, 2) if t.get("end_time") and t.get("start_time") else None
        print(f"  {t['task_key']}: {s.get('life_cycle_state')}/{s.get('result_state')} attempt={t.get('attempt_number', 0)}",
              f"duration={dur} min execution={round((t.get('execution_duration') or 0) / 60000, 2)} min",
              f"setup={round((t.get('setup_duration') or 0) / 1000)} s")
    failed = [t for t in r.get("tasks", []) if t.get("state", {}).get("result_state") not in ("SUCCESS", None)]
    with open(path + ".failed", "w") as f:
        f.write("\n".join(f"{t['run_id']} {t['task_key']}" for t in failed))

def data():
    from deltalake import DeltaTable
    account, key = os.environ["ACCOUNT"], os.environ["STORAGE_KEY"]
    opts = {"account_name": account, "account_key": key}
    base = f"abfss://datalake@{account}.dfs.core.windows.net"
    def load(rel):
        return DeltaTable(f"{base}/{rel}", storage_options=opts).to_pyarrow_table().to_pylist()
    latest = {}
    for root in ("gold/weatherapi_v2", "gold/weatherapi"):
        try:
            builds = sorted(load(f"{root}/_control/builds"), key=lambda b: b["build_sequence"])
        except Exception as error:
            print(f"{root}: no builds ({type(error).__name__})"); continue
        print(f"== {root}: builds={len(builds)}")
        shown = builds if root.endswith("_v2") else builds[-1:]
        for b in shown:
            counts = json.loads(b["row_counts_json"])
            quality = json.loads(b["quality_json"])
            cov = quality.get("observation_coverage")
            cov = {c.get("city_id"): round(c.get("coverage_pct"), 2) for c in cov} if isinstance(cov, list) else cov
            extra = {k: b[k] for k in b if any(w in k for w in ("mode", "strategy", "reason"))}
            print(f"  build_sequence={b['build_sequence']} completed_at_utc={b['completed_at_utc']} gold_version={b['gold_version']}",
                  extra, f"sources={len(json.loads(b['source_ids_json']))}")
            print("   row_counts:", json.dumps(counts, sort_keys=True))
            print("   coverage_pct:", cov, "daily_temperature_order_alerts:", quality.get("daily_temperature_order_alerts"))
        latest[root] = builds[-1]
    if len(latest) == 2:
        new = json.loads(latest["gold/weatherapi_v2"]["row_counts_json"])
        old = json.loads(latest["gold/weatherapi"]["row_counts_json"])
        print("== row counts v2 (latest) vs v1 (latest)")
        for name in sorted(set(new) | set(old)):
            a, b = new.get(name), old.get(name)
            flag = "OK" if a == b else ("only v2" if b is None else "only v1" if a is None else f"DIFF {a - b:+d}")
            print(f"  {name}: v2={a} v1={b} {flag}")
        print("  v1 sources:", len(json.loads(latest["gold/weatherapi"]["source_ids_json"])),
              "v2 sources:", len(json.loads(latest["gold/weatherapi_v2"]["source_ids_json"])))
    root = "gold/weatherapi_v2"
    try:
        rows = load(f"{root}/dim_city")
        cond, labels = load(f"{root}/dim_condition"), load(f"{root}/_control/condition_label_counts")
        dims(rows, cond, labels)
    except Exception as error:
        message = str(error).replace(account, "<account>")
        print(f"{root} dims unreadable with deltalake: {type(error).__name__}: {message[:400]}")
        print("falling back to local Spark + delta-spark (read-only)")
        dims(*dims_spark(f"{base}/{root}", account, key))

def dims_spark(root, account, key):
    from pyspark.sql import SparkSession
    from delta import configure_spark_with_delta_pip
    builder = (SparkSession.builder.master("local[2]").appName("gold-v2-check")
               .config("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension")
               .config("spark.sql.catalog.spark_catalog", "org.apache.spark.sql.delta.catalog.DeltaCatalog")
               .config(f"spark.hadoop.fs.azure.account.key.{account}.dfs.core.windows.net", key)
               .config("spark.ui.enabled", "false")
               .config("spark.sql.session.timeZone", "UTC"))
    spark = configure_spark_with_delta_pip(builder, extra_packages=["org.apache.hadoop:hadoop-azure:3.3.4"]).getOrCreate()
    spark.sparkContext.setLogLevel("ERROR")
    for name in ("dim_city", "dim_condition", "_control/condition_label_counts"):
        d = spark.sql(f"DESCRIBE DETAIL delta.`{root}/{name}`").collect()[0].asDict()
        props = {k: v for k, v in (d.get("properties") or {}).items() if "deletion" in k.lower() or "feature" in k.lower() or "columnMapping" in k}
        print(f"  {name}: minReader={d.get('minReaderVersion')} minWriter={d.get('minWriterVersion')} features={d.get('tableFeatures')} files={d.get('numFiles')} props={props}")
    load = lambda name: [r.asDict() for r in spark.read.format("delta").load(f"{root}/{name}").collect()]
    return load("dim_city"), load("dim_condition"), load("_control/condition_label_counts")

def dims(rows, cond, labels):
    rows = sorted(rows, key=lambda r: (r["city_id"], r["valid_from_utc"]))
    print(f"== dim_city rows={len(rows)} current={sum(1 for r in rows if r['is_current'])}")
    tracked = [c for c in ("city_name", "country_name", "latitude", "longitude", "timezone", "hemisphere", "is_active") if rows and c in rows[0]]
    by_city = {}
    for r in rows:
        by_city.setdefault(r["city_id"], []).append(r)
    for city, versions in sorted(by_city.items()):
        changed, max_delta = Counter(), 0.0
        gaps = 0
        for a, b in zip(versions, versions[1:]):
            gaps += a["valid_to_utc"] != b["valid_from_utc"]
            for c in tracked:
                if a[c] != b[c]:
                    changed[c] += 1
                    if c in ("latitude", "longitude") and a[c] is not None and b[c] is not None:
                        max_delta = max(max_delta, abs(a[c] - b[c]))
        current = [v for v in versions if v["is_current"]]
        print(f"  {city}: versions={len(versions)} current_rows={len(current)} contiguity_gaps={gaps}",
              f"changed_attributes={dict(changed)} max_coord_step_deg={round(max_delta, 4)}")
        shown = versions if len(versions) <= 8 else versions[:4] + versions[-3:]
        for i, v in enumerate(shown):
            if len(versions) > 8 and i == 4:
                print(f"    ... {len(versions) - 7} versions not shown ...")
            print(f"    valid_from={v['valid_from_utc']} valid_to={v['valid_to_utc']} is_current={v['is_current']}")
    days = Counter(str(r["valid_from_utc"])[:7] for r in rows)
    print("  versions by valid_from month:", dict(sorted(days.items())))
    print("== dim_condition rows:", len(cond), "distinct (code,is_day):", len({(r["condition_code"], r["is_day"]) for r in cond}))
    print("== condition_label_counts rows:", len(labels), "distinct (code,is_day):",
          len({(r["condition_code"], r["is_day"]) for r in labels}), "sum n:", sum(r["n"] for r in labels))

def uc(path):
    tables = json.load(open(path))
    print(f"== UC gold tables: {len(tables)}")
    bad = []
    for t in sorted(tables, key=lambda t: t["name"]):
        loc = t.get("loc") or ""
        ok = loc.rstrip("/").startswith("gold/weatherapi_v2/") or loc.rstrip("/") == "gold/weatherapi_v2"
        bad += [] if ok else [t["name"]]
        print(f"  {t['name']} {t.get('table_type')} {loc} {'OK' if ok else 'NOT UNDER gold/weatherapi_v2'}")
    print("all under gold/weatherapi_v2:", not bad, "outside:", bad)

if __name__ == "__main__":
    {"params": lambda: params(sys.argv[2]), "run": lambda: run(sys.argv[2], sys.argv[3]),
     "data": data, "uc": lambda: uc(sys.argv[2])}[sys.argv[1]]()
