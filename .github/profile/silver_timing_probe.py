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

# Gold 2.2.0 candidate rule: the slot containing the observation, latest observation first.
print("\n######## T4. SLOT CONTAINING THE OBSERVATION (GOLD 2.2.0 CANDIDATE)")
show("current vs slot floor(observed) + k of the same response, by observed minute", " union all ".join(
    f"""select case when minute(o.observed_at_utc) = 45 then '45' when minute(o.observed_at_utc) = 0 then '00'
                    else 'other' end as observed_minute, {k} as shift_h, count(*) as n,
               avg(abs(f.temperature_c - o.temperature_c)) as mae,
               round(100.0 * avg((abs(f.temperature_c - o.temperature_c) < 0.05)::int), 1) as equal_pct
        from obs o join fc f on f.ingestion_id = o.ingestion_id and f.city_id = o.city_id
         and f.target_at_utc = date_trunc('hour', o.observed_at_utc) + interval ({k}) hour group by 1"""
    for k in (-1, 0, 1)) + " order by 1, 2")
show("observations per slot under each rule", """
    select 'nearest hour (2.1.0)' as rule, n_obs, count(*) as slots
    from (select city_id, canonical, count(*) as n_obs from obs group by 1, 2) group by 1, 2
    union all
    select 'containing slot (2.2.0)', n_obs, count(*)
    from (select city_id, date_trunc('hour', observed_at_utc) as s, count(*) as n_obs from obs group by 1, 2) group by 1, 2
    order by 1, 2""")
con.execute("""create table truth_old as select city_id, canonical as hour_utc,
    arg_min(temperature_c, abs(date_diff('second', canonical, observed_at_utc))) as t from obs group by 1, 2""")
con.execute("""create table truth_new as select city_id, date_trunc('hour', observed_at_utc) as hour_utc,
    arg_max(temperature_c, observed_at_utc) as t from obs group by 1, 2""")
con.execute("""create table truth_new_first as select city_id, date_trunc('hour', observed_at_utc) as hour_utc,
    arg_min(temperature_c, observed_at_utc) as t from obs group by 1, 2""")
for lo, hi in ((0, 6), (24, 48)):
    show(f"forecast MAE at {lo}-{hi} h lead by truth rule and shift", " union all ".join(
        f"""select '{rule}' as rule, {k} as shift_h, count(*) as n, avg(abs(f.temperature_c - x.t)) as mae,
                   avg(f.temperature_c - x.t) as bias
            from fc f join {table} x on x.city_id = f.city_id and x.hour_utc = f.target_at_utc + interval ({k}) hour
            where f.lead_time_hours > {lo} and f.lead_time_hours <= {hi}"""
        for rule, table in (("nearest", "truth_old"), ("slot_latest", "truth_new"), ("slot_earliest", "truth_new_first"))
        for k in (0, 1)) + " order by 1, 2")

print("\n######## T5. HOURLY AND DAILY COVERAGE UNDER EACH RULE")
con.execute("""create table cov as
    select 'nearest' as rule, city_id, hour_utc from truth_old
    union all select 'slot', city_id, hour_utc from truth_new""")
show("observed hours and minute-00 observations per month", """
    with m as (select strftime(observed_at_utc, '%Y-%m') as month, count(*) as obs,
                      sum((minute(observed_at_utc) = 0)::int) as minute_00 from obs group by 1),
         c as (select strftime(hour_utc, '%Y-%m') as month,
                      count(*) filter (where rule = 'nearest') as hours_nearest,
                      count(*) filter (where rule = 'slot') as hours_slot from cov group by 1)
    select month, obs, minute_00, hours_nearest, hours_slot from m join c using (month) order by 1""")
show("complete local days (Europe/Paris and Europe/London) per city and rule", """
    with d as (select rule, city_id,
                      (timezone(case when city_id = 'gb_london' then 'Europe/London' else 'Europe/Paris' end, hour_utc))::date as local_date,
                      count(*) as hours from cov group by 1, 2, 3)
    select rule, city_id, count(*) as days, sum((hours >= 23)::int) as days_23h_or_more,
           sum((hours = 24)::int) as days_24h from d group by 1, 2 order by 2, 1""")
show("Gold coverage gate (observed / expected hours over each city's span) per rule", """
    select rule, city_id, count(*) as observed_hours,
           round(100.0 * count(*) / (epoch(max(hour_utc) - min(hour_utc)) / 3600 + 1), 2) as coverage_pct,
           round(100.0 * count(*) filter (where hour_utc >= timestamptz '2026-06-01')
                 / (epoch(max(hour_utc) - greatest(min(hour_utc), timestamptz '2026-06-01')) / 3600 + 1), 2) as since_june_pct
    from cov group by 1, 2 order by 2, 1""")

print("\n######## T6. COVERAGE GATE ON THE LAST 30 DAYS (GOLD 2.2.0)")
con.execute("""create table rolling as
    with last as (select city_id, max(hour_utc) as h1, min(hour_utc) as h0 from truth_new group by 1),
         ends as (select l.city_id, l.h1 - to_days(d.d::int) as e, l.h0 from last l, range(0, 200) d(d)
                  where l.h1 - to_days(d.d::int) - interval 30 day > l.h0)
    select e.city_id, e.e, count(t.hour_utc) as n, 100.0 * count(t.hour_utc) / 720 as pct
    from ends e left join truth_new t on t.city_id = e.city_id
     and t.hour_utc > e.e - interval 30 day and t.hour_utc <= e.e group by 1, 2""")
show("30-day coverage: today, then the distribution of every daily gate of the last 200 days", """
    select city_id, round(arg_max(pct, e), 2) as today_pct, count(*) as gates, round(min(pct), 2) as min_pct,
           round(quantile_cont(pct, 0.05), 2) as p05_pct, sum((pct < 98)::int) as gates_below_98,
           strftime(max(e) filter (where pct < 98), '%Y-%m-%d') as last_below_98
    from rolling group by 1 order by 1""")
show("17 August incident, containing slot", """
    select city_id, strftime(hour_utc, '%m-%d %H') as slot_utc, t from truth_new
    where hour_utc between timestamptz '2026-08-17 02:00' and timestamptz '2026-08-17 18:00' order by 1, 2""")
show("responses of the incident whose nearest hourly slots are anomalous too", """
    select city_id, strftime(collected_at_utc, '%m-%d %H:%M') as collected, min(temperature_c) as t_min,
           max(temperature_c) as t_max from fc where lead_time_hours > 0 and lead_time_hours <= 6
     and collected_at_utc between timestamptz '2026-08-17 03:30' and timestamptz '2026-08-17 18:30' group by 1, 2 order by 1, 2""")
