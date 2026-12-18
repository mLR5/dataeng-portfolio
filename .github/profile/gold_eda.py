"""Read-only exploratory analysis of the published Gold WeatherAPI build.

Reads the latest complete Gold build (versions pinned by its manifest) with
delta-rs and DuckDB, then prints aggregated tables only: no storage path, key,
blob name, ingestion identifier or source hash. The repository is public, so
the workflow log is public too.

The results feed the dashboard design: volumes and coverage, weather profiles,
forecast skill and data quality. A JSON copy of every result is written to
``EDA_OUTPUT`` (default ``gold-eda.json``) and printed between markers.

Gold 2.1.0 writes gold/weatherapi_v2_1. Until its first build exists the script
falls back to gold/weatherapi_v2 (2.0.0): weather facts are identical, only the
dim_city versions differ, so every join below uses ``city_id``, never ``city_sk``.
"""
import json
import os
import sys
import tempfile
from datetime import date, datetime
from decimal import Decimal

import duckdb
from deltalake import DeltaTable

ACCOUNT = os.environ.get("ACCOUNT", "")
KEY = os.environ.get("STORAGE_KEY", "")
DATALAKE = f"abfss://datalake@{ACCOUNT}.dfs.core.windows.net"
OPTIONS = {"account_name": ACCOUNT, "account_key": KEY} if ACCOUNT else {}
# Local override only for testing the script on synthetic tables.
ROOTS = ([os.environ["GOLD_ROOT"]] if os.environ.get("GOLD_ROOT")
         else [f"{DATALAKE}/gold/weatherapi_v2_1", f"{DATALAKE}/gold/weatherapi_v2"])
OUTPUT = os.environ.get("EDA_OUTPUT", "gold-eda.json")

TABLES = (
    "dim_city", "dim_date", "dim_condition", "dim_collection", "fact_collection_city",
    "fact_observation_hourly", "fact_forecast_hourly", "fact_forecast_hourly_error",
    "fact_forecast_daily", "fact_forecast_daily_error",
)
# Never loaded into the report: identifiers of sources and storage.
DROP_COLUMNS = {"source_blob", "source_sha256"}

OBS_METRICS = (
    "temperature_c", "feels_like_c", "humidity_pct", "pressure_mb", "wind_kph",
    "wind_gust_kph", "wind_degree", "precipitation_mm", "cloud_pct", "uv_index",
    "visibility_km", "dew_point_c", "heat_index_c", "wind_chill_c", "snowfall_cm",
    "wet_bulb_c",
)
LEAD_BUCKET = """case when lead_time_hours <= 6 then '01. 0-6 h'
                      when lead_time_hours <= 12 then '02. 6-12 h'
                      when lead_time_hours <= 24 then '03. 12-24 h'
                      when lead_time_hours <= 48 then '04. 24-48 h'
                      else '05. 48-72 h' end"""

results = {}
workdir = tempfile.mkdtemp(prefix="gold-eda-")
con = duckdb.connect(os.path.join(workdir, "eda.duckdb"))
con.execute("set TimeZone = 'UTC'")


def plain(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, float):
        return round(value, 4)
    return value


def section(title):
    print(f"\n######## {title}", flush=True)


def scalar(sql):
    return con.execute(sql).fetchall()[0][0]


def show(name, sql):
    """Run, print as a pipe table and keep the result for the JSON copy."""
    try:
        res = con.execute(sql)
    except duckdb.Error as error:
        print(f"-- {name}\nERROR {type(error).__name__}: {str(error).splitlines()[0][:300]}")
        results[name] = {"error": type(error).__name__}
        return
    cols = [d[0] for d in res.description]
    rows = [[plain(v) for v in row] for row in res.fetchall()]
    results[name] = {"columns": cols, "rows": rows}
    print(f"-- {name}")
    print(" | ".join(cols))
    for row in rows:
        print(" | ".join("" if v is None else str(v) for v in row))


# ---------------- Load: latest complete build, versions pinned ----------------
section("LOAD")
root = build = None
for candidate in ROOTS:
    try:
        builds = DeltaTable(f"{candidate}/_control/builds", storage_options=OPTIONS)
    except Exception as error:  # noqa: BLE001 - only the type is printed (no path)
        print(f"INFO Gold root candidate {ROOTS.index(candidate)} not readable ({type(error).__name__})")
        continue
    con.register("builds_src", builds.to_pyarrow_table())
    row = con.execute("""select build_sequence, gold_version, completed_at_utc, load_mode,
                                table_versions_json, row_counts_json
                         from builds_src order by build_sequence desc limit 1""").fetchone()
    build_count = scalar("select count(*) from builds_src")
    con.unregister("builds_src")
    if row:
        root, build = candidate, row
        break
if build is None:
    print("FAIL no complete Gold build found")
    sys.exit(1)

sequence, gold_version, completed_at, load_mode, versions_json, counts_json = build
versions = json.loads(versions_json)
results["build"] = {"gold_version": gold_version, "build_sequence": sequence,
                    "build_count": build_count, "completed_at_utc": plain(completed_at),
                    "load_mode": load_mode, "root_index": ROOTS.index(root)}
print(f"INFO Gold {gold_version}, build {sequence} of {build_count}, "
      f"completed {completed_at}, mode {load_mode}, root candidate {ROOTS.index(root)}")

for name in TABLES:
    table = DeltaTable(f"{root}/{name}", version=versions[name], storage_options=OPTIONS)
    keep = [f.name for f in table.schema().fields if f.name not in DROP_COLUMNS]
    con.register("src", table.to_pyarrow_dataset())
    con.execute(f"create table {name} as select {', '.join(keep)} from src")
    con.unregister("src")
    print(f"INFO load {name}: {scalar(f'select count(*) from {name}')} rows")

# deltalake >= 1.6 is required: Databricks sets the v2Checkpoint reader feature.
# City labels from the current registry version; joins use city_id only.
con.execute("""create table city as select city_id, city_name, country_name, timezone
               from dim_city where is_current""")
con.execute("""create table obs as select o.*, c.city_name from fact_observation_hourly o
               join city c using (city_id)""")

# ---------------- A. Inventory ----------------
section("A. INVENTORY")
show("A1 dim_city (current versions, all versions)", """
    select city_name, country_name, timezone, hemisphere,
           count(*) over (partition by city_id) as versions,
           first_collected_at_utc, is_active
    from dim_city qualify is_current order by city_name""")
show("A2 time span per fact", """
    select 'collections' as fact, min(collected_at_utc)::varchar as first, max(collected_at_utc)::varchar as last,
           count(*) as rows from dim_collection
    union all select 'observations', min(hour_utc)::varchar, max(hour_utc)::varchar, count(*) from fact_observation_hourly
    union all select 'forecast_hourly (target)', min(target_hour_utc)::varchar, max(target_hour_utc)::varchar, count(*) from fact_forecast_hourly
    union all select 'forecast_hourly_error (target)', min(target_hour_utc)::varchar, max(target_hour_utc)::varchar, count(*) from fact_forecast_hourly_error
    union all select 'forecast_daily (target)', min(target_local_date)::varchar, max(target_local_date)::varchar, count(*) from fact_forecast_daily
    union all select 'forecast_daily_error (target)', min(target_local_date)::varchar, max(target_local_date)::varchar, count(*) from fact_forecast_daily_error
    union all select 'dim_date', min(date)::varchar, max(date)::varchar, count(*) from dim_date""")

# ---------------- B. Collections ----------------
section("B. COLLECTIONS")
show("B1 collections per month and publication status", """
    select strftime(collected_at_utc, '%Y-%m') as month, publication_status, bronze_format,
           count(*) as collections, sum(cities_successful) as city_successes,
           sum(cities_requested) as city_requests
    from dim_collection group by all order by all""")
show("B2 collections without instant", "select count(*) as n from dim_collection where collected_at_utc is null")
show("B3 interval between consecutive collections (minutes)", """
    with t as (select collected_at_utc, date_diff('second', lag(collected_at_utc) over (order by collected_at_utc),
                      collected_at_utc) / 60.0 as gap_min
               from dim_collection where collected_at_utc is not null)
    select count(gap_min) as intervals, min(gap_min) as min, quantile_cont(gap_min, 0.05) as p05,
           median(gap_min) as p50, quantile_cont(gap_min, 0.95) as p95, max(gap_min) as max,
           count(*) filter (where gap_min > 180) as gaps_over_3h,
           count(*) filter (where gap_min > 1440) as gaps_over_24h
    from t""")
show("B4 ten longest collection gaps", """
    with t as (select lag(collected_at_utc) over (order by collected_at_utc) as previous,
                      collected_at_utc as next from dim_collection where collected_at_utc is not null)
    select previous, next, round(date_diff('minute', previous, next) / 60.0, 1) as gap_hours
    from t where previous is not null order by gap_hours desc limit 10""")
show("B5 collections per UTC day (distribution)", """
    with d as (select collected_date, count(*) as n from dim_collection
               where collected_date is not null group by 1)
    select count(*) as days, min(n) as min, median(n) as p50, avg(n) as mean, max(n) as max,
           count(*) filter (where n < 12) as days_under_12 from d""")
show("B6 collections per UTC hour of day", """
    select hour(collected_at_utc) as utc_hour, count(*) as collections
    from dim_collection where collected_at_utc is not null group by 1 order by 1""")
show("B7 city status per month", """
    select strftime(d.collected_at_utc, '%Y-%m') as month, c.city_name, f.collection_status, count(*) as n
    from fact_collection_city f join dim_collection d using (ingestion_id) join city c using (city_id)
    group by all order by all""")
show("B8 city completeness of collected responses", """
    select c.city_name, count(*) as collected,
           sum(observation_valid) as observation_rows, sum(forecast_hourly_valid) as fc_hourly_rows,
           sum(forecast_hourly_expected) as fc_hourly_expected,
           round(100.0 * sum(forecast_hourly_valid) / nullif(sum(forecast_hourly_expected), 0), 2) as fc_hourly_pct,
           sum(forecast_daily_valid) as fc_daily_rows, sum(rejected_rows) as rejected_rows,
           sum(nulled_metrics) as nulled_metrics,
           count(*) filter (where observation_valid = 0) as responses_without_observation
    from fact_collection_city f join city c using (city_id)
    where collection_status = 'collected' group by all order by 1""")
show("B9 quality counters per month", """
    with f as (select strftime(d.collected_at_utc, '%Y-%m') as month, sum(f.rejected_rows) as rejected_rows,
                      sum(f.nulled_metrics) as nulled_metrics
               from fact_collection_city f join dim_collection d using (ingestion_id) group by 1),
         u as (select strftime(collected_at_utc, '%Y-%m') as month, sum(unknown_path_count) as unknown_paths
               from dim_collection group by 1)
    select * from f full join u using (month) order by month""")

# ---------------- C. Observation coverage ----------------
section("C. OBSERVATION COVERAGE")
show("C1 coverage per city over its own span", """
    select city_name, count(*) as hours, min(hour_utc) as first, max(hour_utc) as last,
           date_diff('hour', min(hour_utc), max(hour_utc)) + 1 as span_hours,
           round(100.0 * count(*) / (date_diff('hour', min(hour_utc), max(hour_utc)) + 1), 2) as coverage_pct
    from obs group by 1 order by 1""")
show("C2 coverage per city and month (local dates)", """
    select city_name, strftime(local_date, '%Y-%m') as month, count(*) as hours,
           count(distinct local_date) as days,
           count(distinct local_date) filter (where n >= 23) as complete_days
    from (select *, count(*) over (partition by city_id, local_date) as n from obs)
    group by all order by all""")
show("C3 longest observation gaps per city (top 5)", """
    with t as (select city_name, lag(hour_utc) over (partition by city_id order by hour_utc) as previous,
                      hour_utc as next from obs)
    select city_name, previous, next, date_diff('hour', previous, next) - 1 as missing_hours
    from t where date_diff('hour', previous, next) > 1
    qualify row_number() over (partition by city_name order by missing_hours desc) <= 5
    order by city_name, missing_hours desc""")
show("C4 distance between observation and its canonical hour (minutes)", """
    select city_name, quantile_cont(distance_to_hour_min, 0.5) as p50,
           quantile_cont(distance_to_hour_min, 0.9) as p90, max(distance_to_hour_min) as max,
           count(*) filter (where distance_to_hour_min > 15) as over_15
    from obs group by 1 order by 1""")
show("C5 observation lag behind collection (minutes)", """
    select city_name, median(date_diff('second', observed_at_utc, collected_at_utc) / 60.0) as p50,
           quantile_cont(date_diff('second', observed_at_utc, collected_at_utc) / 60.0, 0.95) as p95
    from obs group by 1 order by 1""")

# ---------------- D. Observed weather ----------------
section("D. OBSERVED WEATHER")
profile = " union all ".join(
    f"""select city_name, '{m}' as metric, count({m}) as n,
               round(100.0 * (count(*) - count({m})) / count(*), 2) as null_pct,
               min({m}) as min, quantile_cont({m}, 0.05) as p05, median({m}) as p50,
               avg({m}) as mean, quantile_cont({m}, 0.95) as p95, max({m}) as max,
               count(distinct {m}) as distinct_values
        from obs group by city_name"""
    for m in OBS_METRICS)
show("D1 metric profile per city", f"select * from ({profile}) order by metric, city_name")
show("D2 monthly climate per city (local month)", """
    select city_name, strftime(local_date, '%Y-%m') as month, count(*) as hours,
           avg(temperature_c) as temp_mean, min(temperature_c) as temp_min, max(temperature_c) as temp_max,
           avg(feels_like_c) as feels_like_mean, avg(humidity_pct) as humidity_mean,
           avg(wind_kph) as wind_mean, max(wind_gust_kph) as gust_max, avg(pressure_mb) as pressure_mean,
           avg(cloud_pct) as cloud_mean, sum(precipitation_mm) as precip_sum_sampled,
           round(100.0 * count(*) filter (where precipitation_mm > 0) / count(*), 1) as wet_hours_pct,
           max(uv_index) as uv_max
    from obs group by all order by all""")
show("D3 daily temperature cycle per city (local hour)", """
    select city_name, local_hour, count(*) as n, avg(temperature_c) as temp_mean,
           avg(humidity_pct) as humidity_mean, avg(wind_kph) as wind_mean,
           round(100.0 * count(*) filter (where is_day) / count(*), 1) as day_pct
    from obs group by all order by all""")
show("D4 condition categories per city", """
    select o.city_name, coalesce(d.category, 'missing') as category, count(*) as hours,
           round(100.0 * count(*) / sum(count(*)) over (partition by o.city_name), 2) as pct
    from obs o left join dim_condition d using (condition_code, is_day) group by 1, 2 order by 1, 3 desc""")
show("D5 top condition labels overall", """
    select coalesce(d.label_fr, '(sans libellé)') as label, d.category, count(*) as hours
    from obs o left join dim_condition d using (condition_code, is_day) group by all order by 3 desc limit 15""")
show("D6 daily temperature extremes per city (complete days)", """
    with d as (select city_name, local_date, count(*) as n, min(temperature_c) as tmin,
                      max(temperature_c) as tmax, avg(temperature_c) as tavg,
                      sum(precipitation_mm) as precip
               from obs group by 1, 2 having count(*) >= 23)
    select city_name, count(*) as complete_days, min(tmin) as coldest, arg_min(local_date, tmin) as coldest_day,
           max(tmax) as warmest, arg_max(local_date, tmax) as warmest_day,
           avg(tmax - tmin) as daily_range_mean, max(tmax - tmin) as daily_range_max,
           count(*) filter (where precip > 0) as wet_days
    from d group by 1 order by 1""")
show("D8 pairwise temperature correlation on common hours", """
    select a.city_name as city_a, b.city_name as city_b, count(*) as common_hours,
           corr(a.temperature_c, b.temperature_c) as temp_corr,
           avg(a.temperature_c - b.temperature_c) as mean_diff_c
    from obs a join obs b on a.hour_utc = b.hour_utc and a.city_name < b.city_name
    group by all order by all""")
show("D9 wind direction sectors per city", """
    select city_name, (['N','NE','E','SE','S','SO','O','NO'])[floor(((wind_degree + 22.5) % 360) / 45)::int + 1] as sector,
           count(*) as hours, avg(wind_kph) as wind_mean
    from obs where wind_degree is not null group by all order by 1, 3 desc""")
show("D10 physical consistency alerts", """
    select city_name,
           count(*) filter (where humidity_pct not between 0 and 100) as humidity_out,
           count(*) filter (where cloud_pct not between 0 and 100) as cloud_out,
           count(*) filter (where wind_gust_kph < wind_kph) as gust_below_wind,
           count(*) filter (where dew_point_c > temperature_c + 0.5) as dew_above_temp,
           count(*) filter (where pressure_mb not between 940 and 1060) as pressure_out,
           count(*) filter (where temperature_c not between -30 and 45) as temp_out
    from obs group by 1 order by 1""")

# ---------------- E. Hourly forecasts ----------------
section("E. HOURLY FORECASTS")
show("E1 lead time distribution", f"""
    select {LEAD_BUCKET} as lead_bucket, count(*) as forecasts, min(lead_time_hours) as min,
           max(lead_time_hours) as max from fact_forecast_hourly group by 1 order by 1""")
show("E2 emissions per target hour", """
    with t as (select city_id, target_hour_utc, count(*) as n from fact_forecast_hourly group by 1, 2)
    select min(n) as min, median(n) as p50, avg(n) as mean, max(n) as max, count(*) as targets from t""")
show("E3 error coverage of past targets", """
    with last_obs as (select max(hour_utc) as h from fact_observation_hourly)
    select count(*) as past_forecasts,
           count(e.city_id) as with_error,
           round(100.0 * count(e.city_id) / count(*), 2) as pct
    from fact_forecast_hourly f
    left join fact_forecast_hourly_error e using (city_id, target_hour_utc, issued_at_utc)
    where f.target_hour_utc <= (select h from last_obs)""")
show("E4 temperature error by lead time", f"""
    select {LEAD_BUCKET} as lead_bucket, count(*) as n, avg(e.temperature_error_c) as bias,
           avg(e.absolute_temperature_error_c) as mae, sqrt(avg(e.squared_temperature_error_c)) as rmse,
           quantile_cont(e.absolute_temperature_error_c, 0.9) as p90_abs,
           round(100.0 * count(*) filter (where e.absolute_temperature_error_c <= 1) / count(*), 1) as within_1c_pct,
           round(100.0 * count(*) filter (where e.absolute_temperature_error_c <= 2) / count(*), 1) as within_2c_pct
    from fact_forecast_hourly_error e join fact_forecast_hourly f using (city_id, target_hour_utc, issued_at_utc)
    group by 1 order by 1""")
show("E5 temperature error by city and lead time", f"""
    select c.city_name, {LEAD_BUCKET} as lead_bucket, count(*) as n, avg(e.temperature_error_c) as bias,
           avg(e.absolute_temperature_error_c) as mae, sqrt(avg(e.squared_temperature_error_c)) as rmse
    from fact_forecast_hourly_error e join fact_forecast_hourly f using (city_id, target_hour_utc, issued_at_utc)
    join city c using (city_id) group by all order by all""")
show("E6 temperature error by month (lead 12-24 h)", """
    select c.city_name, strftime(f.target_local_date, '%Y-%m') as month, count(*) as n,
           avg(e.temperature_error_c) as bias, avg(e.absolute_temperature_error_c) as mae
    from fact_forecast_hourly_error e join fact_forecast_hourly f using (city_id, target_hour_utc, issued_at_utc)
    join city c using (city_id) where f.lead_time_hours > 12 and f.lead_time_hours <= 24
    group by all order by all""")
show("E7 temperature error by local hour of target (all leads)", """
    select f.local_hour, count(*) as n, avg(e.temperature_error_c) as bias,
           avg(e.absolute_temperature_error_c) as mae
    from fact_forecast_hourly_error e join fact_forecast_hourly f using (city_id, target_hour_utc, issued_at_utc)
    group by 1 order by 1""")
show("E8 MAE by exact lead hour (1-72)", """
    select ceil(f.lead_time_hours)::int as lead_h, count(*) as n, avg(e.absolute_temperature_error_c) as mae,
           avg(e.temperature_error_c) as bias
    from fact_forecast_hourly_error e join fact_forecast_hourly f using (city_id, target_hour_utc, issued_at_utc)
    group by 1 order by 1""")
show("E9 largest absolute errors", """
    select c.city_name, e.target_hour_utc, round(f.lead_time_hours, 1) as lead_h,
           e.forecast_temperature_c, e.observed_temperature_c, e.temperature_error_c
    from fact_forecast_hourly_error e join fact_forecast_hourly f using (city_id, target_hour_utc, issued_at_utc)
    join city c using (city_id) order by e.absolute_temperature_error_c desc limit 10""")

# Rain skill: probability of rain vs measured precipitation at the target hour.
con.execute(f"""create table rain as
    select f.city_id, {LEAD_BUCKET} as lead_bucket, f.chance_of_rain_pct as p,
           f.precipitation_mm as fc_mm, (o.precipitation_mm > 0)::int as rained, o.precipitation_mm as obs_mm
    from fact_forecast_hourly f join fact_observation_hourly o
      on o.city_id = f.city_id and o.hour_utc = f.target_hour_utc
    where f.chance_of_rain_pct is not null and o.precipitation_mm is not null""")
show("E10 rain probability calibration", """
    select case when p = 0 then '000' when p < 20 then '001-19' when p < 40 then '020-39'
                when p < 60 then '040-59' when p < 80 then '060-79' else '080-100' end as p_bin,
           count(*) as n, avg(p) as forecast_pct, round(100.0 * avg(rained), 1) as observed_pct
    from rain group by 1 order by 1""")
show("E11 rain Brier score by lead time", """
    select lead_bucket, count(*) as n, avg(power(p / 100.0 - rained, 2)) as brier,
           round(100.0 * avg(rained), 1) as base_rate_pct,
           avg(power(p / 100.0 - rained, 2)) / nullif(avg(rained) * (1 - avg(rained)), 0) as brier_vs_climatology
    from rain group by 1 order by 1""")
show("E12 precipitation amount forecast vs measured", """
    select lead_bucket, count(*) as n, avg(fc_mm) as forecast_mm_mean, avg(obs_mm) as observed_mm_mean,
           avg(abs(fc_mm - obs_mm)) as mae_mm,
           count(*) filter (where fc_mm > 0 and obs_mm > 0) as hit,
           count(*) filter (where fc_mm = 0 and obs_mm > 0) as miss,
           count(*) filter (where fc_mm > 0 and obs_mm = 0) as false_alarm
    from rain where fc_mm is not null group by 1 order by 1""")

# ---------------- F. Daily forecasts ----------------
section("F. DAILY FORECASTS")
show("F1 daily forecasts by lead days", """
    select lead_days, count(*) as n, count(distinct (city_id, target_local_date)) as targets
    from fact_forecast_daily group by 1 order by 1""")
show("F2 min/avg/max consistency of daily forecasts", """
    select count(*) as n,
           count(*) filter (where not (temperature_min_c <= temperature_avg_c
                                       and temperature_avg_c <= temperature_max_c)) as inconsistent
    from fact_forecast_daily""")
show("F3 daily error by lead days", """
    select lead_days, count(*) as n, avg(temperature_min_error_c) as min_bias,
           avg(abs(temperature_min_error_c)) as min_mae, avg(temperature_max_error_c) as max_bias,
           avg(abs(temperature_max_error_c)) as max_mae, avg(temperature_avg_error_c) as avg_bias,
           avg(abs(temperature_avg_error_c)) as avg_mae
    from fact_forecast_daily_error e join fact_forecast_daily f using (city_id, target_local_date, issued_at_utc)
    group by 1 order by 1""")
show("F4 daily error by city (lead 1 day)", """
    select c.city_name, count(*) as n, avg(temperature_min_error_c) as min_bias,
           avg(abs(temperature_min_error_c)) as min_mae, avg(temperature_max_error_c) as max_bias,
           avg(abs(temperature_max_error_c)) as max_mae
    from fact_forecast_daily_error e join fact_forecast_daily f using (city_id, target_local_date, issued_at_utc)
    join city c using (city_id) where f.lead_days = 1 group by 1 order by 1""")
show("F5 daily error publication rate on past dates", """
    with last_day as (select city_id, max(local_date) as d from fact_observation_hourly group by 1)
    select count(*) as eligible, count(e.city_id) as with_error,
           round(100.0 * count(e.city_id) / count(*), 2) as pct
    from fact_forecast_daily f join last_day l using (city_id)
    left join fact_forecast_daily_error e using (city_id, target_local_date, issued_at_utc)
    where f.lead_days >= 0 and f.target_local_date < l.d""")
show("F6 rain/snow flags vs measured wet day (lead 1 day)", """
    with d as (select city_id, local_date, sum(precipitation_mm) as mm, count(*) as n
               from fact_observation_hourly group by 1, 2 having count(*) >= 23)
    select f.will_it_rain, count(*) as days, round(100.0 * avg((d.mm > 0)::int), 1) as wet_pct,
           avg(f.chance_of_rain_pct) as chance_mean, avg(f.precipitation_total_mm) as fc_mm_mean,
           avg(d.mm) as sampled_mm_mean
    from fact_forecast_daily f join d on d.city_id = f.city_id and d.local_date = f.target_local_date
    where f.lead_days = 1 group by 1 order by 1""")
show("F7 sunrise/sunset availability", """
    select count(*) as n, count(sunrise_utc) as sunrise, count(sunset_utc) as sunset,
           count(condition_code) as condition from fact_forecast_daily""")

# ---------------- G. Dimensions ----------------
section("G. DIMENSIONS")
show("G1 dim_condition categories", """
    select category, is_day, count(*) as codes, count(label_fr) as labelled,
           count(*) filter (where is_precipitation) as precipitation
    from dim_condition group by all order by all""")
show("G2 dim_date span and weekend share", """
    select min(date) as first, max(date) as last, count(*) as days,
           count(*) filter (where is_weekend) as weekend_days from dim_date""")

# ---------------- Output ----------------
with open(OUTPUT, "w", encoding="utf-8") as handle:
    json.dump(results, handle, ensure_ascii=False)
print("\nEDA_JSON_BEGIN")
print(json.dumps(results, ensure_ascii=False, separators=(",", ":")))
print("EDA_JSON_END")
errors = [name for name, value in results.items() if isinstance(value, dict) and "error" in value]
print(f"\nINFO {len(results)} results, {len(errors)} query errors: {', '.join(errors) or '-'}")
