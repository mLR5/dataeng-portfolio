"""Read-only state check: prints states, dates and counts only."""
import json, os, sys
from collections import Counter
from datetime import datetime, timezone

def ts(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M") if ms else "-"

def runs(path):
    data = json.load(open(path))
    data = data.get("runs", data) if isinstance(data, dict) else data
    print(f"runs listed: {len(data)}")
    per_state = Counter()
    for run in sorted(data, key=lambda r: r.get("start_time", 0)):
        state = run.get("state", {})
        result = state.get("result_state") or state.get("life_cycle_state")
        per_state[result] += 1
        tasks = {t["task_key"]: (t.get("state", {}).get("result_state") or t.get("state", {}).get("life_cycle_state"),
                                 round((t.get("end_time", 0) - t.get("start_time", 0)) / 60000, 1) if t.get("end_time") else None)
                 for t in run.get("tasks", [])}
        print(ts(run.get("start_time")), run.get("trigger", "-"), result,
              f"{round(run.get('run_duration', 0) / 60000, 1)} min",
              " ".join(f"{k}={v[0]}/{v[1]}m" for k, v in sorted(tasks.items())))
    print("by result:", dict(per_state))

def data():
    from deltalake import DeltaTable
    from azure.storage.blob import BlobServiceClient
    account, key = os.environ["ACCOUNT"], os.environ["STORAGE_KEY"]
    opts = {"account_name": account, "account_key": key}
    base = f"abfss://datalake@{account}.dfs.core.windows.net"
    pubs = DeltaTable(f"{base}/silver/weatherapi_v2/_control/publications", storage_options=opts).to_pyarrow_table(
        columns=["collected_at_utc", "status", "published_at_utc"] if False else None).to_pylist()
    collected = [p["collected_at_utc"] for p in pubs if p.get("collected_at_utc")]
    print("silver publications:", len(pubs), "latest collected:", max(collected))
    by_day = Counter(c.strftime("%Y-%m-%d") for c in collected if c.strftime("%Y-%m-%d") >= "2026-11-14")
    missing = [d for d in sorted(by_day) if by_day[d] < 24]
    print("silver days since 2026-11-14:", len(by_day), "days with <24 collections:", {d: by_day[d] for d in missing})
    print("silver status since 2026-11-15:", dict(Counter(p["status"] for p in pubs if p.get("collected_at_utc") and p["collected_at_utc"].strftime("%Y-%m-%d") >= "2026-11-15")))
    for root in ("gold/weatherapi", "gold/weatherapi_v2"):
        try:
            builds = DeltaTable(f"{base}/{root}/_control/builds", storage_options=opts).to_pyarrow_table().to_pylist()
        except Exception as error:
            print(f"{root}: no builds ({type(error).__name__})"); continue
        builds.sort(key=lambda b: b["build_sequence"])
        print(f"{root}: builds={len(builds)}")
        for b in builds[-5:]:
            counts = json.loads(b["row_counts_json"])
            quality = json.loads(b["quality_json"])
            cov = {c.get("city_id"): c.get("coverage_pct") for c in quality.get("observation_coverage", [])} if isinstance(quality.get("observation_coverage"), list) else quality.get("observation_coverage")
            print(" ", b["build_sequence"], b["completed_at_utc"], "sources=", len(json.loads(b["source_ids_json"])),
                  "fact_forecast_hourly=", counts.get("fact_forecast_hourly"), "coverage=", cov)
    service = BlobServiceClient(f"https://{account}.blob.core.windows.net", credential=key)
    prefix = datetime.now(timezone.utc).strftime("weather/weatherapi/%Y/%m/%d/")
    today = [b.name for b in service.get_container_client("bronze").list_blobs(name_starts_with=prefix)]
    print("bronze blobs today (UTC):", len(today), "latest hour folder:", max((n.split("/")[5] for n in today), default="-"))

if __name__ == "__main__":
    runs(sys.argv[2]) if sys.argv[1] == "runs" else data()
