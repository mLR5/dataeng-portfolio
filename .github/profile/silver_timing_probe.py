"""Read-only probe of the WeatherAPI time axis in Silver v2 (silver/weatherapi_v2).

The Gold analysis found that a forecast for hour H matches the observation of
hour H+1 better than that of hour H. This probe locates the shift:

  T1. current conditions vs the hourly slots of the SAME response;
  T2. forecasts issued 1-6 h and 24-48 h earlier vs the last value known for the
      slot (latest response issued before the slot starts);
  T3. that last value vs the observation of the slot.

Silver keeps the slots already past at collection, which Gold drops (lead > 0).
Prints counts and errors per city and shift only: no key, path or identifier.
"""
import os
import tempfile

import duckdb
from deltalake import DeltaTable

ACCOUNT = os.environ.get("ACCOUNT", "")
KEY = os.environ.get("STORAGE_KEY", "")
ROOT = os.environ.get("SILVER_ROOT") or f"abfss://datalake@{ACCOUNT}.dfs.core.windows.net/silver/weatherapi_v2"
OPTIONS = {"account_name": ACCOUNT, "account_key": KEY} if ACCOUNT else {}
SHIFTS = (-2, -1, 0, 1, 2)

con = duckdb.connect(os.path.join(tempfile.mkdtemp(prefix="silver-probe-"), "probe.duckdb"))
con.execute("set TimeZone = 'UTC'")


def show(title, sql):
    res = con.execute(sql)
    print(f"-- {title}")
    print(" | ".join(d[0] for d in res.description))
    for row in res.fetchall():
        print(" | ".join("" if v is None else str(round(v, 4) if isinstance(v, float) else v) for v in row))


def load(name, table, cols):
    dt = DeltaTable(f"{ROOT}/{table}", storage_options=OPTIONS)
    con.register("src", dt.to_pyarrow_dataset())
    con.execute(f"create table {name} as select {', '.join(cols)} from src")
    con.unregister("src")
    print(f"INFO {table}: delta version {dt.version()}, {con.execute(f'select count(*) from {name}').fetchall()[0][0]} rows")


print("######## LOAD")
load("obs", "observation_snapshots", ["ingestion_id", "city_id", "collected_at_utc", "observed_at_utc", "temperature_c"])
load("fc", "forecast_hourly_snapshots", ["ingestion_id", "city_id", "collected_at_utc", "target_at_utc",
                                         "lead_time_hours", "temperature_c"])
con.execute("alter table obs add column canonical timestamptz")
con.execute("update obs set canonical = date_trunc('hour', observed_at_utc + interval 30 minute)")

print("\n######## T0. INSTANTS")
show("observed minute and lag behind collection", """
    select minute(observed_at_utc) as observed_minute, count(*) as n,
           median(date_diff('second', observed_at_utc, collected_at_utc) / 60.0) as lag_min_p50
    from obs group by 1 order by 2 desc limit 6""")
show("slot spacing of the forecast axis (minutes between consecutive targets of a response)", """
    with t as (select date_diff('minute', lag(target_at_utc) over (partition by ingestion_id, city_id order by target_at_utc),
                                target_at_utc) as step from fc)
    select step, count(*) as n from t where step is not null group by 1 order by 2 desc limit 4""")

print("\n######## T1. CURRENT VS SLOTS OF THE SAME RESPONSE")
show("by shift of the slot relative to the canonical hour", " union all ".join(
    f"""select {k} as shift_h, count(*) as n, avg(abs(f.temperature_c - o.temperature_c)) as mae,
               round(100.0 * avg((abs(f.temperature_c - o.temperature_c) < 0.05)::int), 1) as equal_pct
        from obs o join fc f on f.ingestion_id = o.ingestion_id and f.city_id = o.city_id
         and f.target_at_utc = o.canonical + interval ({k}) hour"""
    for k in SHIFTS) + " order by 1")
show("same, per city at shifts 0 and +1", " union all ".join(
    f"""select o.city_id, {k} as shift_h, count(*) as n, avg(abs(f.temperature_c - o.temperature_c)) as mae,
               round(100.0 * avg((abs(f.temperature_c - o.temperature_c) < 0.05)::int), 1) as equal_pct
        from obs o join fc f on f.ingestion_id = o.ingestion_id and f.city_id = o.city_id
         and f.target_at_utc = o.canonical + interval ({k}) hour group by 1"""
    for k in (0, 1)) + " order by 1, 2")

# Last value known for each slot: latest response collected before the slot starts.
con.execute("""create table final as
    select city_id, target_at_utc, arg_max(temperature_c, collected_at_utc) as t_final,
           min(target_at_utc - collected_at_utc) as margin
    from fc where collected_at_utc <= target_at_utc group by 1, 2""")

print("\n######## T2. EARLIER FORECASTS VS LAST VALUE OF THE SLOT")
for lo, hi in ((1, 6), (24, 48)):
    show(f"forecasts issued {lo}-{hi} h ahead vs last value at slot + k", " union all ".join(
        f"""select {k} as shift_h, count(*) as n, avg(abs(f.temperature_c - x.t_final)) as mae
            from fc f join final x on x.city_id = f.city_id and x.target_at_utc = f.target_at_utc + interval ({k}) hour
            where f.lead_time_hours > {lo} and f.lead_time_hours <= {hi}"""
        for k in SHIFTS) + " order by 1")

print("\n######## T3. LAST VALUE OF THE SLOT VS OBSERVATION")
show("last value at slot H vs canonical observation at H + k", " union all ".join(
    f"""select {k} as shift_h, count(*) as n, avg(abs(x.t_final - o.temperature_c)) as mae
        from final x join (select city_id, canonical, arg_min(temperature_c, abs(date_diff('second', canonical, observed_at_utc))) as temperature_c
                           from obs group by 1, 2) o
          on o.city_id = x.city_id and o.canonical = x.target_at_utc + interval ({k}) hour"""
    for k in SHIFTS) + " order by 1")
show("margin between the last response and its slot (minutes)", """
    select median(epoch(margin) / 60) as p50, quantile_cont(epoch(margin) / 60, 0.9) as p90 from final""")
