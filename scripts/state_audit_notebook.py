# Databricks notebook source
# MAGIC %md
# MAGIC # État des lieux Silver / Gold et consommation (lecture seule)
# MAGIC Aucune table n'est créée ni modifiée. Les prix catalogue USD sont une
# MAGIC valorisation estimée, distincte de la facture Azure.

# COMMAND ----------
import json
import re
from datetime import date, datetime, timezone

for name in ("workspace_id", "catalog", "silver_root", "silver_v1_root", "gold_root", "period_start", "period_end"):
    dbutils.widgets.text(name, "")
args = {name: dbutils.widgets.get(name) for name in
        ("workspace_id", "catalog", "silver_root", "silver_v1_root", "gold_root", "period_start", "period_end")}
if not args["workspace_id"].isdigit() or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", args["catalog"]):
    raise ValueError("Invalid workspace or catalog")
for key in ("silver_root", "silver_v1_root", "gold_root"):
    if not re.fullmatch(r"abfss://[A-Za-z0-9@._/-]+", args[key]):
        raise ValueError("Invalid root " + key)
date.fromisoformat(args["period_start"]), date.fromisoformat(args["period_end"])
spark.conf.set("spark.sql.session.timeZone", "UTC")
report = {"collected_at_utc": datetime.now(timezone.utc).isoformat(), "read_only": True, "sections": {}}


def scrub(text):
    return re.sub(r"(?:https?|abfss)://[^\s\"'<>`]+", "<location>", str(text))[:1500]


def rows(name, sql, limit=3000):
    try:
        found = spark.sql(sql).limit(limit + 1).collect()
        item = {"available": True, "truncated": len(found) > limit,
                "rows": [r.asDict(recursive=True) for r in found[:limit]]}
    except Exception as error:  # report the limit explicitly, keep going
        item = {"available": False, "error_type": type(error).__name__, "error": scrub(error)}
    report["sections"][name] = item
    return item


def delta(path):
    return f"delta.`{path}`"


S, V1, G = args["silver_root"], args["silver_v1_root"], args["gold_root"]
PUB, QUAR = f"{S}/_control/publications", f"{S}/_control/quarantine"

# --- Silver v2: publication registry -------------------------------------------------
rows("silver_publications_total", f"""
SELECT COUNT(*) AS publications, COUNT_IF(complete) AS complete, COUNT_IF(NOT complete) AS incomplete,
       MIN(collected_at_utc) AS first_collected, MAX(collected_at_utc) AS last_collected,
       MIN(published_at_utc) AS first_published, MAX(published_at_utc) AS last_published,
       SUM(observation_row_count) AS observations, SUM(forecast_row_count) AS forecasts_hourly,
       SUM(forecast_daily_row_count) AS forecasts_daily, SUM(quarantine_count) AS quarantine,
       SUM(nulled_metrics) AS nulled_metrics, SUM(unknown_path_count) AS unknown_paths
FROM {delta(PUB)}""")
rows("silver_publications_by_status", f"""
SELECT status, bronze_format, COUNT(*) AS n FROM {delta(PUB)} GROUP BY ALL ORDER BY ALL""")
rows("silver_publications_by_collected_day", f"""
SELECT to_date(collected_at_utc) AS collected_day, COUNT(*) AS publications,
       COUNT_IF(status = 'success') AS success, COUNT_IF(status = 'partial') AS partial,
       COUNT_IF(status = 'rejected') AS rejected, COUNT_IF(status = 'empty') AS empty,
       SUM(observation_row_count) AS observations, SUM(forecast_row_count) AS forecasts_hourly,
       SUM(forecast_daily_row_count) AS forecasts_daily
FROM {delta(PUB)} GROUP BY ALL ORDER BY collected_day""")
# Each nightly run publishes a batch: grouping by publication day shows which run did what.
rows("silver_publications_by_published_day", f"""
SELECT to_date(published_at_utc) AS published_day, COUNT(*) AS publications,
       MIN(published_at_utc) AS first_published, MAX(published_at_utc) AS last_published,
       MIN(collected_at_utc) AS oldest_collected, MAX(collected_at_utc) AS newest_collected
FROM {delta(PUB)} GROUP BY ALL ORDER BY published_day""")
rows("silver_publication_delay_hours", f"""
SELECT percentile_approx((unix_timestamp(published_at_utc) - unix_timestamp(collected_at_utc)) / 3600.0,
                         array(0.5, 0.9, 1.0)) AS p50_p90_max
FROM {delta(PUB)} WHERE published_at_utc >= TIMESTAMP '2026-11-16'""")
rows("silver_quarantine_by_code", f"""
SELECT table_name, scope, code, COUNT(*) AS n FROM {delta(QUAR)} GROUP BY ALL ORDER BY n DESC""", limit=200)

# --- Silver v2 data tables -------------------------------------------------------------
for table in ("observation_snapshots", "forecast_hourly_snapshots", "forecast_daily_snapshots"):
    rows(f"silver_{table}_by_day", f"""
    SELECT ingestion_date, city_id, COUNT(*) AS n FROM {delta(S + '/' + table)} GROUP BY ALL ORDER BY ALL""",
         limit=1000)
for name, path in (("observation_snapshots", f"{S}/observation_snapshots"),
                   ("forecast_hourly_snapshots", f"{S}/forecast_hourly_snapshots"),
                   ("forecast_daily_snapshots", f"{S}/forecast_daily_snapshots"),
                   ("publications", PUB), ("quarantine", QUAR),
                   ("v1_observation_snapshots", f"{V1}/observation_snapshots"),
                   ("v1_forecast_hourly_snapshots", f"{V1}/forecast_hourly_snapshots"),
                   ("v1_publications", f"{V1}/_control/publications")):
    rows(f"detail_silver_{name}", f"""
    SELECT numFiles, sizeInBytes, createdAt, lastModified FROM (DESCRIBE DETAIL {delta(path)})""")
    rows(f"history_silver_{name}", f"""
    SELECT version, timestamp, operation, operationMetrics.numOutputRows AS output_rows,
           operationMetrics.numTargetRowsInserted AS inserted
    FROM (DESCRIBE HISTORY {delta(path)}) WHERE timestamp >= TIMESTAMP '2026-11-10' ORDER BY version""",
         limit=400)
rows("silver_v1_publications_total", f"""
SELECT COUNT(*) AS publications, MAX(collected_at_utc) AS last_collected, MAX(published_at_utc) AS last_published
FROM {delta(V1 + '/_control/publications')}""")

# --- Gold -------------------------------------------------------------------------------
rows("gold_builds", f"""
SELECT build_sequence, gold_version, completed_at_utc, size(from_json(source_ids_json, 'array<string>')) AS sources,
       row_counts_json, get_json_object(quality_json, '$.observation_coverage') AS observation_coverage,
       get_json_object(quality_json, '$.daily_temperature_order_alerts') AS daily_order_alerts
FROM {delta(G + '/_control/builds')} ORDER BY build_sequence""", limit=200)
gold_tables = ("dim_city", "dim_date", "dim_condition", "dim_collection", "fact_collection_city",
               "fact_observation_hourly", "fact_forecast_hourly", "fact_forecast_hourly_error",
               "fact_forecast_daily", "fact_forecast_daily_error")
for table in gold_tables:
    qualified = f"`{args['catalog']}`.`gold`.`{table}`"
    rows(f"gold_{table}_count", f"SELECT COUNT(*) AS n FROM {qualified}")
    rows(f"detail_gold_{table}", f"SELECT numFiles, sizeInBytes, lastModified FROM (DESCRIBE DETAIL {qualified})")
    rows(f"history_gold_{table}", f"""
    SELECT version, timestamp, operation FROM (DESCRIBE HISTORY {qualified})
    WHERE timestamp >= TIMESTAMP '2026-11-10' ORDER BY version""", limit=200)
rows("gold_last_observation", f"""
SELECT city_id, MIN(hour_utc) AS first_hour, MAX(hour_utc) AS last_hour, COUNT(*) AS hours
FROM `{args['catalog']}`.`gold`.`fact_observation_hourly` GROUP BY city_id""")
rows("uc_tables", f"""
SELECT table_schema, table_name, table_type FROM `{args['catalog']}`.information_schema.tables
WHERE table_schema IN ('silver', 'gold') ORDER BY ALL""")

# --- Databricks consumption (system tables) ---------------------------------------------
period = (f"u.workspace_id = '{args['workspace_id']}' AND u.usage_date >= DATE '{args['period_start']}' "
          f"AND u.usage_date < DATE '{args['period_end']}'")
price = """u.sku_name = p.sku_name AND u.cloud = p.cloud AND u.usage_unit = p.usage_unit
 AND p.currency_code = 'USD' AND u.usage_start_time >= p.price_start_time
 AND (p.price_end_time IS NULL OR u.usage_start_time < p.price_end_time)"""
list_price = "CAST(COALESCE(p.pricing.effective_list.default, p.pricing.default) AS DOUBLE)"
rows("billing_daily", f"""
SELECT u.usage_date, u.sku_name, u.billing_origin_product AS product, u.usage_unit,
       SUM(u.usage_quantity) AS quantity, SUM(u.usage_quantity * {list_price}) AS list_usd,
       COUNT_IF(p.sku_name IS NULL) AS unpriced
FROM system.billing.usage u LEFT JOIN system.billing.list_prices p ON {price}
WHERE {period} GROUP BY ALL ORDER BY ALL""", limit=2000)
rows("billing_by_job_run", f"""
SELECT CAST(u.usage_metadata.job_id AS STRING) AS job_id, CAST(u.usage_metadata.job_run_id AS STRING) AS job_run_id,
       MIN(u.usage_start_time) AS first_usage, MAX(u.usage_end_time) AS last_usage,
       u.billing_origin_product AS product, SUM(u.usage_quantity) AS dbu,
       SUM(u.usage_quantity * {list_price}) AS list_usd
FROM system.billing.usage u LEFT JOIN system.billing.list_prices p ON {price}
WHERE {period} GROUP BY ALL ORDER BY first_usage""", limit=1000)
rows("billing_freshness", f"""
SELECT MAX(u.usage_end_time) AS latest_usage, MAX(u.ingestion_date) AS latest_ingestion
FROM system.billing.usage u WHERE {period}""")

# COMMAND ----------
dbutils.notebook.exit(json.dumps(report, sort_keys=True, default=str))
