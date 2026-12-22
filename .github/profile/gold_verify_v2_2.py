"""Read-only verification of the Gold 2.2.0 builds (gold/weatherapi_v2_2).

Checks the builds and their manifest, dim_city, city_sk, keys and relations, then
compares with the frozen 2.1.0 root (gold/weatherapi_v2_1) on the ingestions both
consumed. Collections and forecasts must be identical; the observation and error
facts change by contract, so their own rules are checked instead: hourly slot,
incident flags, errors recomputed from the observation. Finally the dashboard
aggregates are recomputed from the facts. Prints PASS/FAIL/WARN/INFO lines with
counts, instants and city identifiers only: no key, path, blob or ingestion
identifier. Exits 1 if any check FAILs.
"""
import hashlib
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

import duckdb
from deltalake import DeltaTable

ACCOUNT = os.environ.get("ACCOUNT", "")
KEY = os.environ.get("STORAGE_KEY", "")
DATALAKE = f"abfss://datalake@{ACCOUNT}.dfs.core.windows.net"
OPTIONS = {"account_name": ACCOUNT, "account_key": KEY} if ACCOUNT else {}
# Local overrides only for testing the script on synthetic tables.
ROOTS = {
    "new": os.environ.get("GOLD_NEW_ROOT") or f"{DATALAKE}/gold/weatherapi_v2_2",
    "old": os.environ.get("GOLD_OLD_ROOT") or f"{DATALAKE}/gold/weatherapi_v2_1",
}
EXPECTED_VERSION = "2.2.0"
TABLES = (
    "dim_city", "dim_date", "dim_condition", "dim_collection", "fact_collection_city",
    "fact_observation_hourly", "fact_forecast_hourly", "fact_forecast_hourly_error",
    "fact_forecast_daily", "fact_forecast_daily_error",
)
KEYS = {
    "dim_city": ("city_sk",), "dim_date": ("date",), "dim_condition": ("condition_code", "is_day"),
    "dim_collection": ("ingestion_id",), "fact_collection_city": ("ingestion_id", "city_id"),
    "fact_observation_hourly": ("city_id", "hour_utc"),
    "fact_forecast_hourly": ("city_id", "target_hour_utc", "issued_at_utc"),
    "fact_forecast_hourly_error": ("city_id", "target_hour_utc", "issued_at_utc"),
    "fact_forecast_daily": ("city_id", "target_local_date", "issued_at_utc"),
    "fact_forecast_daily_error": ("city_id", "target_local_date", "issued_at_utc"),
}
# Copied from gold_contract.py (GOLD_CITY_REFERENCE_COORDINATES, origin, city_sk).
REFERENCE = {"fr_paris": (48.8566, 2.3522), "gb_london": (51.5074, -0.1278),
             "be_brussels": (50.8503, 4.3517)}
ORIGIN = datetime(1970, 1, 1, tzinfo=timezone.utc)
FACTS = [t for t in TABLES if t.startswith("fact_")]
# Facts selected by consumed ingestion (insert only) or by time (windowed upserts).
BY_INGESTION = ("fact_collection_city", "fact_forecast_hourly", "fact_forecast_daily")
BY_TIME = {"fact_observation_hourly": "hour_utc", "fact_forecast_hourly_error": "target_hour_utc",
           "fact_forecast_daily_error": "target_local_date"}

failures = []
workdir = tempfile.mkdtemp(prefix="gold-verify-")
con = duckdb.connect(os.path.join(workdir, "verify.duckdb"))
con.execute("set TimeZone = 'UTC'")


def report(level, name, detail=""):
    if level == "FAIL":
        failures.append(name)
    print(f"{level} {name}{': ' + detail if detail else ''}", flush=True)


def check(name, ok, detail=""):
    report("PASS" if ok else "FAIL", name, detail)


def section(title):
    print(f"\n######## {title}", flush=True)


def scalar(sql):
    return con.execute(sql).fetchall()[0][0]


def show(title, sql):
    res = con.execute(sql)
    print(f"-- {title}")
    print(" | ".join(d[0] for d in res.description))
    for row in res.fetchall():
        print(" | ".join("" if v is None else str(v) for v in row))


def city_sk(city_id, instant):
    return hashlib.sha256(f"{city_id}|{instant.strftime('%Y-%m-%dT%H:%M:%S.%fZ')}".encode()).hexdigest()[:16]


def columns(table):
    return [r[0] for r in con.execute(
        "select column_name from information_schema.columns where table_name = ? order by ordinal_position",
        [table]).fetchall()]


# ---------------- A. Builds ----------------
section("A. BUILDS")
latest = {}
for side, root in ROOTS.items():
    try:
        builds = DeltaTable(f"{root}/_control/builds", storage_options=OPTIONS)
    except Exception as error:  # noqa: BLE001 - only the type is printed (no path)
        check(f"{side} root has a build registry", False, type(error).__name__)
        continue
    con.register("b", builds.to_pyarrow_table())
    con.execute(f"""create table builds_{side} as select build_sequence, gold_version, completed_at_utc,
                    load_mode, table_versions_json, control_versions_json, row_counts_json from b""")
    con.unregister("b")
    latest[side] = con.execute(f"select * from builds_{side} order by build_sequence desc limit 1").fetchall()[0]
if "new" not in latest:
    report("FAIL", "no Gold 2.2.0 build to verify")
    sys.exit(1)
show("2.2.0 builds", """select build_sequence, gold_version, completed_at_utc, load_mode,
                               json_extract(row_counts_json, '$.fact_observation_hourly') as observations
                        from builds_new order by build_sequence""")
check("every 2.2.0 build declares GOLD_VERSION 2.2.0",
      scalar(f"select count(*) from builds_new where gold_version <> '{EXPECTED_VERSION}'") == 0)
check("first 2.2.0 build is a full load",
      scalar("select load_mode from builds_new order by build_sequence limit 1") == "full")
check("build sequence is contiguous",
      scalar("select max(build_sequence) - min(build_sequence) + 1 = count(*) from builds_new"))
age_h = (datetime.now(timezone.utc) - latest["new"][2].astimezone(timezone.utc)).total_seconds() / 3600
check("latest 2.2.0 build is under 26 h old", age_h < 26, f"{age_h:.1f} h")
if "old" in latest:
    report("INFO", "frozen 2.1.0 root", f"build {latest['old'][0]} completed {latest['old'][2]}")

# ---------------- Load pinned versions ----------------
section("LOAD")
for side in latest:
    _, _, _, _, versions_json, controls_json, counts_json = latest[side]
    versions = json.loads(versions_json)
    for name in TABLES:
        table = DeltaTable(f"{ROOTS[side]}/{name}", version=versions[name], storage_options=OPTIONS)
        keep = [f.name for f in table.schema().fields if f.name not in ("source_blob", "source_sha256")]
        con.register("src", table.to_pyarrow_dataset())
        con.execute(f"create table {side}_{name} as select {', '.join(keep)} from src")
        con.unregister("src")
    if side == "new":
        counts = json.loads(counts_json)
        bad = {n: (counts.get(n), scalar(f"select count(*) from new_{n}")) for n in TABLES
               if counts.get(n) != scalar(f"select count(*) from new_{n}")}
        check("manifest row counts match the pinned tables", not bad, json.dumps(bad) if bad else "")
        controls = json.loads(controls_json)
        if "city_locations" in controls:
            table = DeltaTable(f"{ROOTS[side]}/_control/city_locations", version=controls["city_locations"],
                               storage_options=OPTIONS)
            con.register("src", table.to_pyarrow_dataset())
            con.execute("create table new_city_locations as select * from src")
            con.unregister("src")
    report("INFO", f"{side} loaded", ", ".join(f"{n}={scalar(f'select count(*) from {side}_{n}')}" for n in TABLES))

# ---------------- B. dim_city ----------------
section("B. DIM_CITY")
show("dim_city", """select city_id, city_name, country_name, timezone, latitude, longitude, is_active,
                           valid_from_utc, valid_to_utc, is_current, first_collected_at_utc from new_dim_city
                    order by city_id""")
rows = con.execute("select city_id, city_sk, latitude, longitude, valid_from_utc, valid_to_utc, is_current from new_dim_city").fetchall()
check("dim_city has one row per registry city", sorted(r[0] for r in rows) == sorted(REFERENCE), f"{len(rows)} rows")
for cid, sk, lat, lon, vfrom, vto, current in rows:
    if cid not in REFERENCE:
        check(f"{cid} is a registry city", False)
        continue
    check(f"{cid} reference coordinates", (lat, lon) == REFERENCE[cid], f"{lat}, {lon}")
    check(f"{cid} single current version from 1970", vfrom == ORIGIN and vto is None and current)
    check(f"{cid} city_sk follows its formula", sk == city_sk(cid, ORIGIN))

# ---------------- C. city_sk in facts ----------------
section("C. CITY_SK IN FACTS")
for fact in FACTS:
    wrong = scalar(f"""select count(*) from new_{fact} f left join new_dim_city d using (city_id)
                       where f.city_sk is distinct from d.city_sk""")
    nulls = scalar(f"select count(*) from new_{fact} where city_sk is null")
    if fact == "fact_collection_city":
        # NULL allowed only when the collection instant is unknown.
        unknown = scalar("""select count(*) from new_fact_collection_city f join new_dim_collection c using (ingestion_id)
                            where c.collected_at_utc is null""")
        check(f"{fact} city_sk of its city", wrong == nulls == unknown, f"{wrong} differ, {nulls} null, {unknown} unknown instants")
    else:
        check(f"{fact} city_sk of its city", wrong == 0, f"{wrong} rows differ")
all_sk = " union ".join(f"select city_sk from new_{f} where city_sk is not null" for f in FACTS)
check("facts use exactly the 3 dim_city keys", scalar(f"select count(*) from ({all_sk})") == 3)

# ---------------- D. Keys and relations ----------------
section("D. KEYS AND RELATIONS")
for name, key in KEYS.items():
    cols = ", ".join(key)
    dup = scalar(f"select count(*) from (select {cols} from new_{name} group by all having count(*) > 1)")
    nul = scalar(f"select count(*) from new_{name} where " + " or ".join(f"{c} is null" for c in key))
    check(f"{name} key unique and not null", dup == 0 and nul == 0, f"{dup} duplicated, {nul} null")
RELATIONS = [
    ("fact_collection_city", "ingestion_id", "dim_collection", "ingestion_id"),
    ("fact_observation_hourly", "local_date", "dim_date", "date"),
    ("fact_forecast_hourly", "target_local_date", "dim_date", "date"),
    ("fact_forecast_daily", "target_local_date", "dim_date", "date"),
    ("dim_collection", "collected_date", "dim_date", "date"),
    ("fact_observation_hourly", "ingestion_id", "dim_collection", "ingestion_id"),
    ("fact_forecast_hourly", "ingestion_id", "dim_collection", "ingestion_id"),
]
for child, ccol, parent, pcol in RELATIONS:
    orphans = scalar(f"""select count(*) from new_{child} c where c.{ccol} is not null
                         and not exists (select 1 from new_{parent} p where p.{pcol} = c.{ccol})""")
    check(f"{child}.{ccol} -> {parent}", orphans == 0, f"{orphans} orphans")
for fact in ("fact_observation_hourly", "fact_forecast_hourly", "fact_forecast_daily"):
    orphans = scalar(f"""select count(*) from new_{fact} c where c.condition_code is not null and c.is_day is not null
                         and not exists (select 1 from new_dim_condition d
                                         where d.condition_code = c.condition_code and d.is_day = c.is_day)""")
    check(f"{fact} condition -> dim_condition", orphans == 0, f"{orphans} orphans")
orphans = scalar("""select count(*) from new_fact_forecast_hourly_error e
                    where not exists (select 1 from new_fact_observation_hourly o
                                      where o.city_id = e.city_id and o.hour_utc = e.target_hour_utc)""")
check("hourly errors have their canonical observation", orphans == 0, f"{orphans} orphans")

# ---------------- E. Comparison with the frozen 2.1.0 root ----------------
if "old" in latest:
    section("E. SAME CONTENT AS 2.1.0 ON COMMON INGESTIONS (city_sk excluded)")
    con.execute("create table common_ids as select ingestion_id from old_dim_collection")
    con.execute("""create table new_only as select * from new_dim_collection
                   where ingestion_id not in (select ingestion_id from common_ids)""")
    check("every 2.1.0 collection is in 2.2.0",
          scalar("select count(*) from common_ids where ingestion_id not in (select ingestion_id from new_dim_collection)") == 0)
    show("collections consumed only by 2.2.0, per UTC day", """
        select collected_date, count(*) as collections, min(collected_at_utc) as first, max(collected_at_utc) as last
        from new_only group by 1 order by 1""")
    def compare(name, where):
        cols = [c for c in columns(f"old_{name}") if c != "city_sk"]
        if set(cols) - set(columns(f"new_{name}")):
            check(f"{name} same columns", False)
            return
        sel = ", ".join(cols)
        only_old = scalar(f"select count(*) from (select {sel} from old_{name} where {where} except all select {sel} from new_{name} where {where})")
        only_new = scalar(f"select count(*) from (select {sel} from new_{name} where {where} except all select {sel} from old_{name} where {where})")
        total = scalar(f"select count(*) from old_{name} where {where}")
        check(f"{name} identical", only_old == 0 and only_new == 0, f"{total} rows compared, {only_old} only in 2.1.0, {only_new} only in 2.2.0")

    compare("dim_collection", "ingestion_id in (select ingestion_id from common_ids)")
    for name in BY_INGESTION:
        compare(name, "ingestion_id in (select ingestion_id from common_ids)")
    show("rows of the facts changed by contract", " union all ".join(
        f"select '{name}' as fact, (select count(*) from old_{name}) as v2_1, (select count(*) from new_{name}) as v2_2"
        for name in BY_TIME))
    moved = scalar("""select count(*) from old_dim_condition o join new_dim_condition n using (condition_code, is_day)
                      where o.category <> n.category and o.condition_code <> 1036""")
    check("only code 1036 changed category", moved == 0, f"{moved} others")

# ---------------- E2. Rules of 2.2.0 ----------------
section("E2. RULES OF 2.2.0")
bad = scalar("""select count(*) from new_fact_observation_hourly where hour_utc <> date_trunc('hour', observed_at_utc)
                or distance_to_hour_min < 0 or distance_to_hour_min >= 60""")
check("each observation is in the slot containing it", bad == 0, f"{bad} rows")
fog = con.execute("select distinct category from new_dim_condition where condition_code = 1036").fetchall()
check("code 1036 is fog", fog in ([], [("fog",)]), str(fog))
INCIDENT = """city_id in ('fr_paris', 'be_brussels') and {0} >= timestamptz '2026-08-17 05:30:00+00'
              and {0} < timestamptz '2026-08-17 16:30:00+00'"""
bad = scalar(f"select count(*) from new_fact_observation_hourly where is_anomaly <> ({INCIDENT.format('collected_at_utc')})")
check("observations flagged exactly in the reviewed incident", bad == 0, f"{bad} rows")
show("flagged observations", """select city_id, count(*) as hours, min(hour_utc) as first, max(hour_utc) as last,
     min(temperature_c) as t_min, max(temperature_c) as t_max from new_fact_observation_hourly where is_anomaly group by 1 order by 1""")
bad = scalar(f"""select count(*) from new_fact_forecast_hourly_error e
    join new_fact_observation_hourly o on o.city_id = e.city_id and o.hour_utc = e.target_hour_utc
    where e.observed_temperature_c <> o.temperature_c
       or abs(e.temperature_error_c - (e.forecast_temperature_c - o.temperature_c)) > 1e-9
       or e.is_anomaly <> (o.is_anomaly or ({INCIDENT.format('e.issued_at_utc').replace('city_id', 'e.city_id')}))""")
check("hourly errors follow the canonical observation and the incident", bad == 0, f"{bad} rows")
show("temperature MAE per lead, without incident", """select case when h <= 6 then 'a 0-6 h' when h <= 12 then 'b 6-12 h'
     when h <= 24 then 'c 12-24 h' when h <= 48 then 'd 24-48 h' else 'e 48-72 h' end as lead, count(*) as n,
     round(avg(absolute_temperature_error_c), 3) as mae, round(avg(temperature_error_c), 3) as bias
     from (select *, date_diff('minute', issued_at_utc, target_hour_utc) / 60.0 as h
           from new_fact_forecast_hourly_error where not is_anomaly) group by 1 order by 1""")

# ---------------- E3. Dashboard aggregates ----------------
section("E3. DASHBOARD LAYER")
try:
    registry = DeltaTable(f"{ROOTS['new']}/_control/dashboard_builds", storage_options=OPTIONS).to_pyarrow_table()
except Exception as error:  # noqa: BLE001
    check("dashboard registry exists", False, type(error).__name__)
else:
    con.register("db", registry)
    aggregates, sources = con.execute("""select aggregate_versions_json, source_table_versions_json from db
                                         order by build_sequence desc limit 1""").fetchall()[0]
    check("dashboards published from the latest Gold build", json.loads(sources) == json.loads(latest["new"][4]))
    for name, version in json.loads(aggregates).items():
        con.register("src", DeltaTable(f"{ROOTS['new']}/{name}", version=version, storage_options=OPTIONS).to_pyarrow_dataset())
        con.execute(f"create table {name} as select * from src")
        con.unregister("src")
    a = con.execute("""select sum(n), sum(n_anomaly), sum(sum_absolute_error_c), sum(sum_squared_error_c2) from agg_forecast_skill""").fetchall()[0]
    e = con.execute("""select count(*) filter (not is_anomaly), count(*) filter (is_anomaly),
        sum(absolute_temperature_error_c) filter (not is_anomaly), sum(squared_temperature_error_c) filter (not is_anomaly)
        from new_fact_forecast_hourly_error""").fetchall()[0]
    check("agg_forecast_skill sums to the hourly errors", a[:2] == e[:2] and abs(a[2] - e[2]) < 1 and abs(a[3] - e[3]) < 1, f"n={a[0]}, anomalies={a[1]}")
    day = con.execute("select sum(observed_hours), sum(anomaly_hours) from agg_city_daily").fetchall()[0]
    obs = con.execute("select count(*), count(*) filter (is_anomaly) from new_fact_observation_hourly").fetchall()[0]
    check("agg_city_daily sums to the observations", day == obs, f"{day} vs {obs}")
    n_rain = scalar(f"""select count(*) from new_fact_forecast_hourly f join new_fact_observation_hourly o
        on o.city_id = f.city_id and o.hour_utc = f.target_hour_utc
        where f.chance_of_rain_pct is not null and o.precipitation_mm is not null and not o.is_anomaly
        and not ({INCIDENT.format('f.issued_at_utc').replace('city_id', 'f.city_id')})""")
    check("agg_rain_skill counts every scored forecast", scalar("select sum(n) from agg_rain_skill") == n_rain, f"n={n_rain}")
    show("rain calibration", """select probability_bin_pct, sum(n) as n, round(100 * sum(sum_probability) / sum(n), 1) as announced_pct,
        round(100.0 * sum(n_rain) / sum(n), 1) as observed_pct from agg_rain_skill group by 1 order by 1""")
    show("climate per city", """select city_id, count(*) as days, round(100.0 * sum(observed_hours) / sum(expected_hours), 2) as slots_pct,
        min(temperature_min_c) as t_min, max(temperature_max_c) as t_max, count(*) filter (temperature_max_c >= 30) as days_30,
        count(*) filter (temperature_min_c < 0) as frost_days, count(*) filter (wind_gust_max_kph >= 60) as gust_days
        from agg_city_daily group by 1 order by 1""")

# ---------------- F. Freshness of the new ingestions ----------------
section("F. FRESHNESS")
show("latest data per city", """
    select c.city_name, max(o.hour_utc) as last_observed_hour, max(f.target_hour_utc) as last_forecast_target
    from new_dim_city c left join new_fact_observation_hourly o using (city_id)
    left join new_fact_forecast_hourly f using (city_id) group by 1 order by 1""")
show("collections per UTC day, last 4 days", """
    select collected_date, count(*) as collections from new_dim_collection
    where collected_date >= (select max(collected_date) from new_dim_collection) - 3 group by 1 order by 1""")
if "new_city_locations" in [r[0] for r in con.execute("show tables").fetchall()]:
    show("provider coordinates per city in the location ledger (kept out of dim_city)", """
        select city_id, count(*) as collections, count(distinct (latitude, longitude)) as distinct_points
        from new_city_locations group by 1 order by 1""")

print(f"\nRESULT {'FAIL' if failures else 'PASS'}: {len(failures)} failed checks{': ' + '; '.join(failures) if failures else ''}")
sys.exit(1 if failures else 0)
