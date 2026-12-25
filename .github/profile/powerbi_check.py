"""Read-only check of the Power BI pages against the production Gold.

Reads powerbi/ to know what each visual shows, recomputes its data in SQL from the
last Gold and dashboard builds (one hand-written SQL expression per DAX measure) and
reports visuals that would be empty or hold blanks. The DAX text itself is not run:
only Power BI can. Prints weather aggregates and counts, never a key, path or
ingestion identifier. The last line, PREVIEW, feeds a local drawing of the pages.
"""
import json
import os
import sys
import tempfile
from pathlib import Path

import duckdb
from deltalake import DeltaTable

ACCOUNT, KEY = os.environ.get("ACCOUNT", ""), os.environ.get("STORAGE_KEY", "")
ROOT = os.environ.get("GOLD_NEW_ROOT") or f"abfss://datalake@{ACCOUNT}.dfs.core.windows.net/gold/weatherapi_v2_2"
OPTIONS = {"account_name": ACCOUNT, "account_key": KEY} if ACCOUNT else {}
PAGES = Path(__file__).resolve().parents[2] / "powerbi" / "WeatherAPI.Report" / "definition" / "pages"
con = duckdb.connect(os.path.join(tempfile.mkdtemp(), "check.duckdb"))
con.execute("set TimeZone = 'UTC'")


def latest(name, *columns):
    con.register("b", DeltaTable(f"{ROOT}/_control/{name}", storage_options=OPTIONS).to_pyarrow_dataset())
    row = con.execute(f"select {', '.join(columns)} from b order by build_sequence desc limit 1").fetchall()[0]
    con.unregister("b")
    return [json.loads(value) for value in row]


versions = {**latest("builds", "table_versions_json")[0], **latest("dashboard_builds", "aggregate_versions_json")[0]}
COLUMNS = {
    "dim_city": "city_id, city_name, country_name, timezone, is_current", "dim_date": "date, month",
    "dim_condition": "condition_code, is_day, label_fr, category",
    "dim_collection": "ingestion_id, collected_at_utc, collected_date, unknown_path_count",
    "fact_collection_city": "ingestion_id, city_id, collection_status, observation_valid, rejected_rows, nulled_metrics",
    "fact_observation_hourly": "*", "agg_city_daily": "*", "agg_forecast_skill": "*", "agg_rain_skill": "*",
    "fact_forecast_hourly": "city_id, target_hour_utc, issued_at_utc, temperature_c, chance_of_rain_pct",
    "fact_forecast_daily": "city_id, target_local_date, issued_at_utc, lead_days, condition_code, is_day, temperature_min_c, "
                           "temperature_max_c, chance_of_rain_pct, sunrise_local, sunset_local"}
for table, columns in COLUMNS.items():
    source = DeltaTable(f"{ROOT}/{table}", version=versions[table], storage_options=OPTIONS)
    con.register("src", source.to_pyarrow_dataset())
    recent = " where target_hour_utc >= now()" if table == "fact_forecast_hourly" else \
        " where target_local_date >= current_date - 1" if table == "fact_forecast_daily" else ""
    con.execute(f"create table {table} as select {columns} from src{recent}")
    con.unregister("src")

LEAD = "cast(f.lead_bucket_h - 6 as varchar) || '–' || cast(f.lead_bucket_h as varchar) || ' h'"
LABELS = {"clear": "Dégagé", "cloud": "Nuageux", "fog": "Brouillard", "rain": "Pluie", "snow": "Neige",
          "sleet": "Neige fondue", "thunder": "Orage", "unknown": "Non classé"}
CATEGORY = "case k.category " + " ".join(f"when '{k}' then '{v}'" for k, v in LABELS.items()) + " else k.category end"
con.execute("""
create view v_now as select o.*, k.label_fr, timezone(c.timezone, o.observed_at_utc) as observed_local from fact_observation_hourly o
  join dim_city c on c.city_id = o.city_id and c.is_current
  left join dim_condition k on k.condition_code = o.condition_code and k.is_day = o.is_day
  qualify row_number() over (partition by o.city_id order by o.observed_at_utc desc, o.collected_at_utc desc) = 1;
create view v_hour as select f.*, timezone(c.timezone, f.target_hour_utc) as target_local from fact_forecast_hourly f
  join dim_city c on c.city_id = f.city_id and c.is_current
  qualify row_number() over (partition by f.city_id, f.target_hour_utc order by f.issued_at_utc desc) = 1;
create view v_day as select f.*, k.label_fr from fact_forecast_daily f join dim_city c on c.city_id = f.city_id and c.is_current
  left join dim_condition k on k.condition_code = f.condition_code and k.is_day = f.is_day
  where f.lead_days >= 0 and f.target_local_date >= cast(timezone(c.timezone, now()) as date)
  qualify row_number() over (partition by f.city_id, f.target_local_date order by f.issued_at_utc desc) = 1;
create view collection_city as select f.*, c.collected_date from fact_collection_city f join dim_collection c using (ingestion_id)""")
FACT = {"now": ("v_now", None), "hour": ("v_hour", None), "day": ("v_day", None), "clim": ("agg_city_daily", "local_date"),
        "obs": ("fact_observation_hourly", "local_date"), "err": ("agg_forecast_skill", "target_local_date"),
        "rain": ("agg_rain_skill", "target_local_date"), "coll": ("dim_collection", "collected_date"), "cc": ("collection_city", "collected_date")}
MAE = "sum(f.sum_absolute_error_c) / nullif(sum(f.n), 0)"
AGE = "date_diff('minute', min(f.observed_at_utc), now()) / 60.0"
MEASURES = {
    "Température actuelle": ("now", "max(f.temperature_c)"), "Température ressentie": ("now", "max(f.feels_like_c)"),
    "Humidité actuelle": ("now", "max(f.humidity_pct)"), "Vent actuel": ("now", "max(f.wind_kph)"),
    "Rafales actuelles": ("now", "max(f.wind_gust_kph)"), "Indice UV": ("now", "max(f.uv_index)"), "Âge de l'observation (h)": ("now", AGE),
    "État des données": ("now", f"case when {AGE} > 26 then 'En retard : ' else 'À jour : ' end || cast(round({AGE}) as integer) || ' h'"),
    "Température prévue": ("hour", "avg(f.temperature_c)"), "Pluie prévue (probabilité)": ("hour", "avg(f.chance_of_rain_pct)"),
    "Minimum prévu": ("day", "min(f.temperature_min_c)"), "Maximum prévu": ("day", "max(f.temperature_max_c)"),
    "Risque de pluie du jour": ("day", "max(f.chance_of_rain_pct)"),
    "Température moyenne": ("clim", "sum(f.temperature_avg_c * f.temperature_observed_hours) / nullif(sum(f.temperature_observed_hours), 0)"),
    "Température minimale": ("clim", "min(f.temperature_min_c)"), "Température maximale": ("clim", "max(f.temperature_max_c)"),
    "Jours de 30 °C et plus": ("clim", "count(*) filter (f.temperature_max_c >= 30)"), "Jours de gel": ("clim", "count(*) filter (f.temperature_min_c < 0)"),
    "Jours de rafales de 60 km/h et plus": ("clim", "count(*) filter (f.wind_gust_max_kph >= 60)"),
    "Pluie échantillonnée": ("clim", "sum(f.precipitation_total_mm)"), "Couverture des créneaux": ("clim", "sum(f.observed_hours) / sum(f.expected_hours)"),
    "Heures en anomalie (total)": ("clim", "sum(f.anomaly_hours)"),
    "Température observée (°C)": ("obs", "avg(f.temperature_c) filter (not f.is_anomaly)"), "Part des heures": ("obs", "count(*) / sum(count(*)) over ()"),
    "Erreur absolue moyenne": ("err", MAE), "Biais": ("err", "sum(f.sum_error_c) / nullif(sum(f.n), 0)"),
    "RMSE": ("err", "sqrt(sum(f.sum_squared_error_c2) / nullif(sum(f.n), 0))"), "Prévisions notées": ("err", "sum(f.n)"),
    "Erreur absolue, période commune": ("err", MAE + " "), "Pluie observée (fréquence)": ("rain", "sum(f.n_rain) / sum(f.n)"),
    "Pluie annoncée (moyenne)": ("rain", "sum(f.sum_probability) / sum(f.n)"), "Score de Brier": ("rain", "sum(f.sum_brier) / sum(f.n)"),
    "Collectes": ("coll", "count(*)"), "Collectes attendues": ("coll", "24 * count(distinct f.collected_date)"),
    "Dernière collecte (UTC)": ("coll", "strftime(max(f.collected_at_utc), '%d/%m %H:%M')"),
    "Collectes sur 30 jours": ("coll", "least(1, count(*) filter (f.collected_at_utc > (select max(collected_at_utc) - interval 30 day from dim_collection)) / 720)"),
    "Chemins inconnus (total)": ("coll", "coalesce(sum(f.unknown_path_count), 0)"),
    "Collectes en échec": ("cc", "count(*) filter (f.collection_status = 'collection_failed')"),
    "Mauvaise ville renvoyée": ("cc", "count(*) filter (f.collection_status = 'location_rejected')"),
    "Réponses valides": ("cc", "count(*) filter (f.observation_valid > 0)"), "Lignes rejetées": ("cc", "coalesce(sum(f.rejected_rows), 0)"),
    "Métriques annulées": ("cc", "coalesce(sum(f.nulled_metrics), 0)"),
}
GROUPS = {("Ville", "Ville"): "v.city_name", ("Calendrier", "Début du mois"): "cast(date_trunc('month', d.date) as varchar)", ("Calendrier", "Date"): "cast(d.date as varchar)",
          ("Calendrier", "Mois"): "d.month", ("Condition", "Catégorie"): CATEGORY, ("Échéance", "Échéance"): LEAD, ("Erreur de température", "Heure locale"): "f.local_hour",
          ("Observation horaire", "Heure locale"): "f.local_hour", ("Calibration de la pluie", "Probabilité annoncée (dizaine)"): "f.probability_bin_pct",
          ("Météo actuelle", "Condition actuelle"): "f.label_fr", ("Météo actuelle", "Observée à (heure locale)"): "strftime(f.observed_local, '%d/%m %H:%M')",
          ("Prévision horaire", "Heure visée (locale)"): "strftime(f.target_local, '%Y-%m-%d %H:%M')", ("Prévision quotidienne", "Jour"): "cast(f.target_local_date as varchar)",
          ("Prévision quotidienne", "Condition prévue"): "f.label_fr", ("Prévision quotidienne", "Lever du soleil"): "strftime(strptime(f.sunrise_local, '%I:%M %p'), '%H:%M')", ("Prévision quotidienne", "Coucher du soleil"): "strftime(strptime(f.sunset_local, '%I:%M %p'), '%H:%M')"}


def measure(name, groups):
    fact, expression = MEASURES[name]
    table, date = FACT[fact]
    joins = f" left join dim_date d on d.date = f.{date}" if date else ""
    if fact != "coll":
        joins += " join dim_city v on v.city_id = f.city_id and v.is_current"
    if fact == "obs":
        joins += " left join dim_condition k on k.condition_code = f.condition_code and k.is_day = f.is_day"
    where = """ where f.target_local_date >= (select max(first) from (select min(target_local_date) as first
               from agg_forecast_skill group by city_id))""" if name == "Erreur absolue, période commune" else ""
    keys = [GROUPS[g] for g in groups]
    by = f" group by {', '.join(str(i + 1) for i in range(len(keys)))}" if keys else ""
    rows = con.execute(f"select {', '.join(keys + [expression])} from {table} f{joins}{where}{by}").fetchall()
    return {tuple(r[:-1]): r[-1] for r in rows}


problems, preview = [], []
print("page | visual | rows | blanks | min | max")
for page in json.loads((PAGES / "pages.json").read_text())["pageOrder"]:
    for path in sorted((PAGES / page / "visuals").glob("*/visual.json")):
        container = json.loads(path.read_text())
        visual, box = container["visual"], container["position"]
        title = visual.get("visualContainerObjects", {}).get("title", [{}])[0]["properties"].get("text", {})
        title = title["expr"]["Literal"]["Value"].strip("'").replace("''", "'") if title else ""
        entry = {"page": page, "type": visual["visualType"], "title": title, "box": [box[k] for k in ("x", "y", "width", "height")]}
        preview.append(entry)
        if "query" not in visual or visual["visualType"] == "slicer":
            continue
        groups, names = [], []
        for state in visual["query"]["queryState"].values():
            for projection in state["projections"]:
                kind, value = next(iter(projection["field"].items()))
                (groups if kind == "Column" else names).append(
                    (value["Expression"]["SourceRef"]["Entity"], value["Property"]) if kind == "Column" else value["Property"])
        results = [measure(name, groups) for name in names]
        keys = sorted({key for result in results for key in result}, key=lambda k: tuple((x is None, x) if not isinstance(x, str) else (False, x) for x in k))
        rows = [[*key, *(round(v, 4) if isinstance(v := result.get(key), float) else v for result in results)] for key in keys]
        blanks = sum(value is None for row in rows for value in row)
        numbers = [v for row in rows for v in row[len(groups):] if isinstance(v, (int, float))]
        print(f"{page} | {title} | {len(rows)} | {blanks} | {min(numbers, default='')} | {max(numbers, default='')}")
        if not rows:
            problems.append(f"{title}: empty")
        if blanks:
            problems.append(f"{title}: {blanks} blanks")
        entry.update(columns=[g[1] for g in groups] + names, groups=len(groups), rows=rows)
print("RESULT", f"{len(problems)} to review" if problems else "PASS", *problems, sep="\n  ")
print("PREVIEW " + json.dumps(preview, ensure_ascii=False, default=str))
