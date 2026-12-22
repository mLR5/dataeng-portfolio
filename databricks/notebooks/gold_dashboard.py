# Databricks notebook source
# MAGIC %md
# MAGIC # Gold WeatherAPI : couche de lecture des tableaux de bord
# MAGIC
# MAGIC Trois agrégats (`agg_city_daily`, `agg_forecast_skill`, `agg_rain_skill`) et trois
# MAGIC vues, dérivés d'un build Gold achevé. Ni les dix tables Gold ni leur registre ne
# MAGIC sont modifiés ici ; la publication a son propre registre `_control/dashboard_builds`.

# COMMAND ----------

# MAGIC %run ./gold_pipeline

# COMMAND ----------

from collections.abc import Mapping

DASHBOARD_BUILD_SCHEMA = T.StructType([
    T.StructField("build_id", T.StringType(), False),
    T.StructField("build_sequence", T.LongType(), False),
    T.StructField("dashboard_version", T.StringType(), False),
    T.StructField("source_gold_build_id", T.StringType(), False),
    T.StructField("source_table_versions_json", T.StringType(), False),
    T.StructField("aggregate_versions_json", T.StringType(), False),
    T.StructField("row_counts_json", T.StringType(), False),
    T.StructField("uc_schema", T.StringType(), False),
    T.StructField("view_signature", T.StringType(), False),
    T.StructField("completed_at_utc", T.TimestampType(), False),
])


def _dashboard_round(column):
    """Floating sums depend on the partition order: keep 6 decimals so that an
    unchanged group is identical from one build to the next (no needless MERGE)."""
    return F.round(column, 6)


def _dashboard_project(frame, name):
    return frame.select(*(F.col(field.name).cast(field.dataType).alias(field.name)
                          for field in DASHBOARD_SCHEMAS[name]))


# COMMAND ----------

def build_gold_daily_aggregate(spark, tables):
    """Derive one sampled-weather row per city/local day from a pinned Gold build.

    The calendar starts at the earlier of each city's first valid collected local
    date and its first canonical observed local date, and ends at its last observed
    local date. Thus an API observation from the preceding day is retained even
    when the first collection happens after midnight. If collection metadata is
    missing, actual observations establish the start. Missing intervening dates
    remain visible with zero observations and null weather; no date predates both
    the valid collection history and the observed history of a city.
    Every coverage denominator is a whole IANA local day, including incomplete
    boundary days. Repeated autumn clock hours are distinct canonical UTC hours.

    Temperature extrema are extrema of the available hourly samples, not station
    daily extrema. Precipitation is the sum of reported hourly sample values,
    with its count and completeness flag; incomplete totals are never silently
    presented as complete-day measurements. Nothing imputes a missing metric.

    Sunrise/sunset use the latest forecast containing a valid pair for the same
    local day. A newer incomplete pair falls back to an older complete pair;
    events from different predictions are never combined. No source pair means
    both events and daylight are null. This is a dashboard aggregate, not an
    as-of feature table for model training.

    Hours of a reviewed provider incident (is_anomaly) count as observed, in
    anomaly_hours, but no weather statistic uses them.
    """
    if spark.conf.get("spark.sql.session.timeZone") != "UTC":
        raise ValueError("Gold daily aggregates require the UTC Spark session timezone")
    observations = tables["fact_observation_hourly"]
    cities = tables["dim_city"].where("is_current").select("city_id", "timezone", "first_collected_at_utc")
    last_days = observations.groupBy("city_id").agg(
        F.min("local_date").alias("_first_observed_date"),
        F.max("local_date").alias("_last_date"))
    limits = (cities.join(last_days, "city_id", "inner")
              .withColumn("_first_date", F.least(F.col("_first_observed_date"),
                  F.to_date(F.from_utc_timestamp(F.col("first_collected_at_utc"), F.col("timezone")))))
              .where(F.col("_first_date").isNotNull() & (F.col("_first_date") <= F.col("_last_date"))))
    calendar = limits.select("city_id", "timezone",
        F.explode(F.sequence("_first_date", "_last_date")).alias("local_date"))
    midnight = F.to_utc_timestamp(F.col("local_date").cast("timestamp"), F.col("timezone"))
    next_midnight = F.to_utc_timestamp(F.date_add("local_date", 1).cast("timestamp"), F.col("timezone"))
    calendar = calendar.withColumn("expected_hours", (
        (F.unix_micros(next_midnight) - F.unix_micros(midnight)) / F.lit(3_600_000_000)).cast("long"))

    def valid(name):
        return F.when(~F.col("is_anomaly"), F.col(name))
    summary = observations.groupBy("city_id", "local_date").agg(
        F.countDistinct("hour_utc").alias("observed_hours"),
        F.sum(F.col("is_anomaly").cast("long")).alias("anomaly_hours"),
        F.count(valid("temperature_c")).alias("temperature_observed_hours"),
        F.min(valid("temperature_c")).alias("temperature_min_c"),
        F.max(valid("temperature_c")).alias("temperature_max_c"),
        _dashboard_round(F.avg(valid("temperature_c"))).alias("temperature_avg_c"),
        F.count(valid("humidity_pct")).alias("humidity_observed_hours"),
        _dashboard_round(F.avg(valid("humidity_pct"))).alias("humidity_avg_pct"),
        F.count(valid("wind_kph")).alias("wind_observed_hours"),
        _dashboard_round(F.avg(valid("wind_kph"))).alias("wind_avg_kph"),
        F.max(valid("wind_kph")).alias("wind_max_kph"),
        F.count(valid("wind_gust_kph")).alias("wind_gust_observed_hours"),
        F.max(valid("wind_gust_kph")).alias("wind_gust_max_kph"),
        F.count(valid("precipitation_mm")).alias("precipitation_observed_hours"),
        _dashboard_round(F.sum(valid("precipitation_mm"))).alias("precipitation_total_mm"))

    daily = tables["fact_forecast_daily"].join(cities.select("city_id", "timezone"), "city_id", "inner")
    valid_pair = (F.col("sunrise_utc").isNotNull() & F.col("sunset_utc").isNotNull()
                  & (F.col("sunset_utc") >= F.col("sunrise_utc"))
                  & (F.to_date(F.from_utc_timestamp(F.col("sunrise_utc"), F.col("timezone"))) == F.col("target_local_date"))
                  & (F.to_date(F.from_utc_timestamp(F.col("sunset_utc"), F.col("timezone"))) == F.col("target_local_date")))
    pair_order = Window.partitionBy("city_id", "target_local_date").orderBy(
        F.col("issued_at_utc").desc(), F.col("ingestion_id").asc(),
        F.col("sunrise_utc").asc(), F.col("sunset_utc").asc())
    solar = (daily.where(valid_pair).withColumn("_rank", F.row_number().over(pair_order)).where("_rank = 1")
              .select("city_id", F.col("target_local_date").alias("local_date"), "sunrise_utc", "sunset_utc"))
    result = calendar.join(summary, ["city_id", "local_date"], "left").join(solar, ["city_id", "local_date"], "left")
    counts = ["observed_hours", "anomaly_hours", "temperature_observed_hours", "humidity_observed_hours", "wind_observed_hours",
              "wind_gust_observed_hours", "precipitation_observed_hours"]
    result = (result.fillna(0, subset=counts)
              .withColumn("coverage_pct", F.col("observed_hours") * F.lit(100.0) / F.col("expected_hours"))
              .withColumn("is_complete", F.col("observed_hours") == F.col("expected_hours"))
              .withColumn("precipitation_is_complete", F.col("precipitation_observed_hours") == F.col("expected_hours"))
              .withColumn("daylight_hours", (F.unix_micros("sunset_utc") - F.unix_micros("sunrise_utc")) / F.lit(3_600_000_000.0)))
    return result.select(*(F.col(field.name).cast(field.dataType).alias(field.name) for field in DASHBOARD_SCHEMAS["agg_city_daily"]))


def _dashboard_lead_bucket(target, issued):
    """Upper bound of the 6-hour lead range: 6 is ]0, 6] h, 12 is ]6, 12] h..."""
    hours = (F.unix_micros(target) - F.unix_micros(issued)) / F.lit(3_600_000_000.0)
    return (F.ceil(hours / F.lit(DASHBOARD_LEAD_BUCKET_HOURS)) * F.lit(DASHBOARD_LEAD_BUCKET_HOURS)).cast("int")


def _dashboard_local_target(tables, frame):
    zones = F.broadcast(tables["dim_city"].where("is_current").select("city_id", "timezone"))
    local = F.from_utc_timestamp(F.col("target_hour_utc"), F.col("timezone"))
    return (frame.join(zones, "city_id").withColumn("target_local_date", F.to_date(local))
            .withColumn("local_hour", F.hour(local))
            .withColumn("lead_bucket_h", _dashboard_lead_bucket(F.col("target_hour_utc"), F.col("issued_at_utc"))))


def build_gold_forecast_skill(tables):
    """Additive temperature scores: MAE = sum_absolute_error / n, bias = sum_error / n,
    RMSE = sqrt(sum_squared_error / n), at any coarser grain. Incident scores
    (is_anomaly) are only counted, in n_anomaly."""
    scored = _dashboard_local_target(tables, tables["fact_forecast_hourly_error"])
    kept = ~F.col("is_anomaly")

    def total(name):
        return _dashboard_round(F.coalesce(F.sum(F.when(kept, F.col(name))), F.lit(0.0)))
    result = scored.groupBy(*DASHBOARD_TABLE_KEYS["agg_forecast_skill"]).agg(
        F.sum(kept.cast("long")).alias("n"), F.sum(F.col("is_anomaly").cast("long")).alias("n_anomaly"),
        total("temperature_error_c").alias("sum_error_c"),
        total("absolute_temperature_error_c").alias("sum_absolute_error_c"),
        total("squared_temperature_error_c").alias("sum_squared_error_c2"))
    return _dashboard_project(result, "agg_forecast_skill")


def build_gold_rain_skill(tables):
    """Additive rain scores per announced-probability decile. It rained when the
    observation of the target hour reports more than 0 mm. Brier score =
    sum_brier / n. Incident hours and issues are left out."""
    truth = tables["fact_observation_hourly"].where("NOT is_anomaly AND precipitation_mm IS NOT NULL").select(
        "city_id", F.col("hour_utc").alias("target_hour_utc"),
        (F.col("precipitation_mm") > 0).cast("double").alias("_rain"))
    forecasts = (tables["fact_forecast_hourly"].where("chance_of_rain_pct IS NOT NULL")
                 .where(~gold_is_anomaly(F.col("city_id"), F.col("issued_at_utc")))
                 .select("city_id", "target_hour_utc", "issued_at_utc",
                         (F.col("chance_of_rain_pct") / 100.0).alias("_probability")))
    scored = _dashboard_local_target(tables, forecasts.join(truth, ["city_id", "target_hour_utc"]))
    scored = scored.withColumn("probability_bin_pct",
        F.least(F.floor(F.round(F.col("_probability") * 100, 6) / 10) * 10, F.lit(90)).cast("int"))
    result = scored.groupBy(*DASHBOARD_TABLE_KEYS["agg_rain_skill"]).agg(
        F.count("*").alias("n"), F.sum("_rain").cast("long").alias("n_rain"),
        _dashboard_round(F.sum("_probability")).alias("sum_probability"),
        _dashboard_round(F.sum(F.pow(F.col("_probability") - F.col("_rain"), 2))).alias("sum_brier"))
    return _dashboard_project(result, "agg_rain_skill")


# COMMAND ----------

# MAGIC %md
# MAGIC ## Vues de lecture
# MAGIC
# MAGIC La météo courante est la dernière observation publiée, avec son âge explicite.
# MAGIC Les prévisions sont sélectionnées par cible, parmi les émissions disponibles.
# MAGIC Les versions des tables sont celles du build ; l'horloge est celle de la
# MAGIC consultation. Ces fonctions retournent du SQL et ne créent aucun objet.

# COMMAND ----------

_DASHBOARD_SOURCE_TABLES = (
    "dim_city", "dim_condition", "fact_observation_hourly", "fact_forecast_hourly", "fact_forecast_daily",
)
_DASHBOARD_SCHEMA_NAME = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]{0,254}\.[A-Za-z_][A-Za-z0-9_]{0,254}\Z")


def gold_dashboard_view_queries(source_uc_schema, *, source_versions=None, as_of=None):
    """Return the three SELECT bodies for stable, time-aware dashboard views.

    ``source_uc_schema`` is an unquoted catalog.schema identifier. A frozen Gold
    manifest may provide ``source_versions`` (every used table is required;
    other contract tables are accepted). Versions must be non-negative integers.
    ``as_of`` is an optional timezone-aware datetime for reproducible tests or
    historical inspection. Arbitrary SQL clock expressions are never accepted.

    UTC instants govern hourly targets and emissions; daily eligibility uses the
    current local date of each city. The 26h stale threshold reflects the daily
    Gold cadence. Current weather represents published observations, not a live
    WeatherAPI request. The caller owns CREATE/REPLACE VIEW and its permissions.
    Execute these bodies, or create the persistent views, with
    ``spark.sql.session.timeZone=UTC``: the local-date conversion assumes a UTC
    SQL session. Published views must capture that creation-time configuration.
    """
    if not isinstance(source_uc_schema, str) or not _DASHBOARD_SCHEMA_NAME.fullmatch(source_uc_schema):
        raise ValueError("source_uc_schema must be an unquoted catalog.schema identifier")
    catalog, schema = source_uc_schema.split(".")
    prefix = f"`{catalog}`.`{schema}`"
    if source_versions is not None:
        if not isinstance(source_versions, Mapping):
            raise ValueError("source_versions must be a mapping of Gold table names to versions")
        if set(source_versions) - set(GOLD_SCHEMAS):
            raise ValueError("source_versions contains an unknown Gold table")
        if set(_DASHBOARD_SOURCE_TABLES) - set(source_versions):
            raise ValueError("source_versions must contain all dashboard source tables")
        if any(type(version) is not int or version < 0 for version in source_versions.values()):
            raise ValueError("Gold source versions must be non-negative integers")
    if as_of is None:
        clock = "current_timestamp()"
    else:
        if not isinstance(as_of, datetime) or as_of.tzinfo is None or as_of.utcoffset() is None:
            raise ValueError("as_of must be a timezone-aware datetime")
        instant = as_of.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
        clock = f"TIMESTAMP '{instant}+00:00'"

    def table(name):
        reference = f"{prefix}.`{name}`"
        if source_versions is not None:
            reference += f" VERSION AS OF {source_versions[name]}"
        return reference

    def columns(name, alias):
        return ",\n       ".join(f"{alias}.`{field.name}`" for field in GOLD_SCHEMAS[name]
                                  if field.name != "city_id")

    city_fields = ", ".join(f"c.`{name}`" for name in
                            ("city_id", "city_name", "country_name", "latitude", "longitude", "timezone"))
    condition_fields = "k.`label_fr` AS `condition_label_fr`, k.`category` AS `condition_category`"
    condition_join = (f"LEFT JOIN {table('dim_condition')} AS k "
                      "ON k.condition_code = r.condition_code AND k.is_day = r.is_day")

    def local(column):
        return f"from_utc_timestamp(r.{column}, c.timezone)"

    current = f"""WITH dashboard_clock AS (SELECT {clock} AS as_of_utc),
ranked AS (
    SELECT o.*, row_number() OVER (
        PARTITION BY o.city_id
        ORDER BY o.observed_at_utc DESC, o.collected_at_utc DESC,
                 o.ingestion_id DESC, o.hour_utc DESC) AS dashboard_rank
    FROM {table('fact_observation_hourly')} AS o
    CROSS JOIN dashboard_clock AS n
    WHERE o.observed_at_utc <= n.as_of_utc AND o.collected_at_utc <= n.as_of_utc
)
SELECT {city_fields},
       {columns('fact_observation_hourly', 'r')},
       {condition_fields},
       {local('observed_at_utc')} AS observed_at_local,
       n.as_of_utc,
       CAST((unix_micros(n.as_of_utc) - unix_micros(r.observed_at_utc)) / 3600000000.0 AS DOUBLE) AS observation_age_hours,
       (r.observed_at_utc IS NULL OR
        r.observed_at_utc < n.as_of_utc - INTERVAL 26 HOURS) AS is_stale
FROM {table('dim_city')} AS c
JOIN ranked AS r ON c.city_id = r.city_id AND r.dashboard_rank = 1
CROSS JOIN dashboard_clock AS n
{condition_join}
WHERE c.is_current"""

    def forecast_view(name, target, daily=False):
        eligibility = ("f.target_local_date >= to_date(from_utc_timestamp(n.as_of_utc, c.timezone)) "
                       "AND f.lead_days >= 0" if daily else "f.target_hour_utc >= n.as_of_utc")
        local_target = "" if daily else f",\n       {local(target)} AS target_hour_local"
        return f"""WITH dashboard_clock AS (SELECT {clock} AS as_of_utc),
ranked AS (
    SELECT f.*, row_number() OVER (
        PARTITION BY f.city_id, f.{target}
        ORDER BY f.issued_at_utc DESC, f.ingestion_id DESC) AS dashboard_rank
    FROM {table(name)} AS f
    JOIN {table('dim_city')} AS c ON f.city_id = c.city_id AND c.is_current
    CROSS JOIN dashboard_clock AS n
    WHERE f.issued_at_utc <= n.as_of_utc AND {eligibility}
)
SELECT {city_fields},
       {columns(name, 'r')},
       {condition_fields},
       {local('issued_at_utc')} AS issued_at_local{local_target},
       n.as_of_utc,
       CAST((unix_micros(n.as_of_utc) - unix_micros(r.issued_at_utc)) / 3600000000.0 AS DOUBLE) AS forecast_age_hours
FROM ranked AS r
JOIN {table('dim_city')} AS c ON r.city_id = c.city_id AND c.is_current
CROSS JOIN dashboard_clock AS n
{condition_join}
WHERE r.dashboard_rank = 1"""

    return {
        "v_current_weather": current,
        "v_latest_forecast_hourly": forecast_view("fact_forecast_hourly", "target_hour_utc"),
        "v_latest_forecast_daily": forecast_view("fact_forecast_daily", "target_local_date", daily=True),
    }


# COMMAND ----------

# MAGIC %md
# MAGIC ## Publication
# MAGIC Les vues sont remplacées une par une : ce n'est pas une transaction couvrant
# MAGIC plusieurs objets. Le registre n'est écrit qu'après leur création.

# COMMAND ----------

def latest_gold_dashboard_build(spark, paths):
    if not DeltaTable.isDeltaTable(spark, paths.table("dashboard_builds")):
        return None
    rows = (spark.read.format("delta").load(paths.table("dashboard_builds"))
            .orderBy(F.desc("build_sequence")).limit(1).collect())
    return rows[0].asDict() if rows else None


def gold_dashboard_read_plan(spark, gold_root):
    """Pin the last completed aggregate and the exact core Gold inputs it used."""
    paths = GoldPaths(gold_root)
    build = latest_gold_dashboard_build(spark, paths)
    if build is None:
        raise ValueError("No complete Gold dashboard build")
    return {
        "build_id": build["build_id"], "source_gold_build_id": build["source_gold_build_id"],
        "dashboard_version": build["dashboard_version"],
        "aggregates": {name: {"path": paths.table(name), "version": version}
                       for name, version in json.loads(build["aggregate_versions_json"]).items()},
        "source_tables": {name: {"path": paths.table(name), "version": version}
                          for name, version in json.loads(build["source_table_versions_json"]).items()},
    }


def validate_gold_daily_aggregate(frame, observations=None):
    """Reject broken identities, coverage and missing-value semantics before publish."""
    schema = DASHBOARD_SCHEMAS["agg_city_daily"]
    if frame.schema.fieldNames() != schema.fieldNames() or any(
            frame.schema[f.name].dataType != f.dataType for f in schema):
        raise ValueError("Gold daily aggregate schema differs from contract")
    required = reduce(lambda a, b: a | b,
                      (F.col(f.name).isNull() for f in schema if not f.nullable), F.lit(False))
    if frame.where(required).limit(1).count():
        raise ValueError("Gold daily aggregate required value missing")
    if frame.groupBy(*DASHBOARD_TABLE_KEYS["agg_city_daily"]).count().where("count > 1").limit(1).count():
        raise ValueError("Gold daily aggregate duplicate key")
    invalid = (~F.col("expected_hours").isin(23, 24, 25)
               | (F.col("observed_hours") < 0)
               | (F.col("observed_hours") > F.col("expected_hours"))
               | (F.abs(F.col("coverage_pct") - F.col("observed_hours") * 100.0
                        / F.col("expected_hours")) > 1e-8)
               | (F.col("is_complete") != (F.col("observed_hours") == F.col("expected_hours"))))
    for metric in ("temperature", "humidity", "wind", "wind_gust", "precipitation"):
        count = F.col(f"{metric}_observed_hours")
        invalid = invalid | (count < 0) | (count > F.col("observed_hours"))
    for count, metrics in (
            ("temperature_observed_hours", ("temperature_min_c", "temperature_max_c", "temperature_avg_c")),
            ("humidity_observed_hours", ("humidity_avg_pct",)),
            ("wind_observed_hours", ("wind_avg_kph", "wind_max_kph")),
            ("wind_gust_observed_hours", ("wind_gust_max_kph",)),
            ("precipitation_observed_hours", ("precipitation_total_mm",))):
        for metric in metrics:
            invalid = invalid | ((F.col(count) == 0) != F.col(metric).isNull())
    invalid = (invalid
               | (F.col("precipitation_is_complete") != (
                   F.col("precipitation_observed_hours") == F.col("expected_hours")))
               | (F.col("sunrise_utc").isNull() != F.col("sunset_utc").isNull())
               | (F.col("sunrise_utc").isNull() != F.col("daylight_hours").isNull())
               | (F.col("sunset_utc") < F.col("sunrise_utc"))
               | (F.col("daylight_hours") < 0) | (F.col("daylight_hours") > 25))
    if frame.where(invalid).limit(1).count():
        raise ValueError("Gold daily aggregate invalid coverage or metric values")
    if observations is not None:
        expected = observations.groupBy("city_id", "local_date").agg(
            F.countDistinct("hour_utc").alias("_source_hours"))
        reconciled = frame.select("city_id", "local_date", "observed_hours").join(
            expected, ["city_id", "local_date"], "full")
        if reconciled.where(F.coalesce(F.col("observed_hours"), F.lit(0))
                            != F.coalesce(F.col("_source_hours"), F.lit(0))).limit(1).count():
            raise ValueError("Gold daily aggregate lost or added canonical observation hours")
    return frame.count()


def validate_gold_forecast_skill(frame, errors):
    """Every hourly score is counted once, as a sample or as an anomaly."""
    if frame.groupBy(*DASHBOARD_TABLE_KEYS["agg_forecast_skill"]).count().where("count > 1").limit(1).count():
        raise ValueError("Gold forecast skill duplicate key")
    totals = frame.agg(F.coalesce(F.sum("n"), F.lit(0)).alias("n"),
                       F.coalesce(F.sum("n_anomaly"), F.lit(0)).alias("a")).first()
    source = errors.agg(F.count("*").alias("n"),
                        F.coalesce(F.sum(F.col("is_anomaly").cast("long")), F.lit(0)).alias("a")).first()
    if (totals["n"] + totals["a"], totals["a"]) != (source["n"], source["a"]):
        raise ValueError("Gold forecast skill lost or added hourly scores")
    return frame.count()


def validate_gold_rain_skill(frame):
    if frame.groupBy(*DASHBOARD_TABLE_KEYS["agg_rain_skill"]).count().where("count > 1").limit(1).count():
        raise ValueError("Gold rain skill duplicate key")
    if frame.where("n <= 0 OR n_rain < 0 OR n_rain > n OR probability_bin_pct NOT BETWEEN 0 AND 90 "
                   "OR sum_probability < 0 OR sum_probability > n + 1e-6").limit(1).count():
        raise ValueError("Gold rain skill invalid counts")
    return frame.count()


def _write_gold_dashboard_table(spark, paths, name, frame):
    """First build: write and cluster. Then MERGE: only changed rows are written.

    The aggregate is always computed from the whole pinned build, so the MERGE
    result equals a full rebuild; an unchanged day costs no write.
    """
    schema, path = DASHBOARD_SCHEMAS[name], paths.table(name)
    if DeltaTable.isDeltaTable(spark, path):
        stored = spark.read.format("delta").load(path).schema
        if [(f.name, f.dataType) for f in stored] != [(f.name, f.dataType) for f in schema]:
            raise ValueError(f"Gold dashboard stored schema differs from contract: {name}")
        _gold_merge(spark, path, name, frame, GoldMerge("upsert", delete_condition="true"))
        return _version(spark, path)
    (frame.write.format("delta").mode("overwrite")
     .option("delta.enableDeletionVectors", "false").save(path))
    columns = ", ".join(f"`{column}`" for column in DASHBOARD_CLUSTER_COLUMNS)
    spark.sql(f"ALTER TABLE {_delta(path)} CLUSTER BY ({columns})")
    return _version(spark, path)


def _dashboard_qualified(uc_schema, name):
    catalog, schema = uc_schema.split(".")
    return f"`{catalog}`.`{schema}`.`{name}`"


def _check_dashboard_catalog(spark, paths, uc_schema, queries):
    """Preflight every name before writing data or replacing any view."""
    complete = True
    for name in (*GOLD_SCHEMAS, *DASHBOARD_SCHEMAS):
        qualified = _dashboard_qualified(uc_schema, name)
        if not spark.catalog.tableExists(qualified):
            if name in GOLD_SCHEMAS:
                raise CatalogConflict("Register the complete core Gold tables before dashboard views")
            complete = False
            continue
        if spark.catalog.getTable(qualified).tableType == "VIEW":
            raise CatalogConflict(f"Gold dashboard table name is already a view: {name}")
        location = spark.sql(f"DESCRIBE DETAIL {qualified}").first()["location"]
        if not _same_location(location, paths.table(name)):
            if name in GOLD_SCHEMAS:
                raise CatalogConflict(f"Gold dashboard name already points elsewhere: {name}")
            complete = False  # An earlier Gold root: relocated like the core tables.
    for name in queries:
        qualified = _dashboard_qualified(uc_schema, name)
        if spark.catalog.tableExists(qualified):
            if spark.catalog.getTable(qualified).tableType != "VIEW":
                raise CatalogConflict(f"Gold dashboard view name is already a table: {name}")
            properties = {row["key"]: row["value"] for row in spark.sql(
                f"SHOW TBLPROPERTIES {qualified}").collect()}
            if "weatherapi.dashboard" not in properties:
                raise CatalogConflict(f"Gold dashboard refuses to replace an unowned view: {name}")
        else:
            complete = False
    return complete


def _publish_gold_dashboard_views(spark, paths, uc_schema, queries):
    register_gold_tables(spark, paths, uc_schema, names=tuple(DASHBOARD_SCHEMAS))
    for name, query in queries.items():
        qualified = _dashboard_qualified(uc_schema, name)
        spark.sql(f"CREATE OR REPLACE VIEW {qualified} "
                  f"TBLPROPERTIES ('weatherapi.dashboard' = '{DASHBOARD_VERSION}') AS {query}")
        # Resolve the persisted definition before publishing the completion marker.
        spark.sql(f"SELECT * FROM {qualified} LIMIT 0").collect()


def run_gold_dashboard(spark, *, gold_root, uc_schema="", now=None, force=False):
    """Publish the aggregates + optional serving views from a committed core Gold build.

    Exactly one writer may publish to a Gold root. Core tables and their ledger
    are never modified here. A failed aggregate or DDL write leaves the previous
    completed dashboard read plan available; retry finishes the publication.
    View replacement is sequential, so clients needing cross-view consistency
    must coordinate with the ledger rather than assume a multi-view transaction.
    """
    if not isinstance(uc_schema, str) or (uc_schema and not _UC_SCHEMA.fullmatch(uc_schema)):
        raise ValueError("uc_schema must be catalogue.schema")
    if type(force) is not bool:
        raise ValueError("force must be a boolean")
    spark.conf.set("spark.sql.session.timeZone", "UTC")
    paths = GoldPaths(gold_root)
    source = gold_read_plan(spark, paths.root)
    if source["gold_version"] != GOLD_VERSION or set(source["tables"]) != set(GOLD_SCHEMAS):
        raise PublicationConflict("Gold dashboard requires a complete current core Gold contract")
    versions = {name: spec["version"] for name, spec in source["tables"].items()}
    queries = gold_dashboard_view_queries(uc_schema, source_versions=versions) if uc_schema else {}
    signature = hashlib.sha256(json.dumps(queries, sort_keys=True).encode()).hexdigest()
    previous = latest_gold_dashboard_build(spark, paths)
    if previous and previous["dashboard_version"] != DASHBOARD_VERSION:
        raise PublicationConflict("Dashboard version changed; use another Gold root")
    catalog_complete = not uc_schema or _check_dashboard_catalog(spark, paths, uc_schema, queries)
    published = json.loads(previous["aggregate_versions_json"]) if previous else {}
    aggregates_complete = set(published) == set(DASHBOARD_SCHEMAS) and all(
        DeltaTable.isDeltaTable(spark, paths.table(name)) and _version(spark, paths.table(name)) == version
        for name, version in published.items())
    if (previous and not force and previous["source_gold_build_id"] == source["build_id"]
            and previous["uc_schema"] == uc_schema and previous["view_signature"] == signature
            and catalog_complete and aggregates_complete):
        return {"changed": False, "build_id": previous["build_id"],
                "source_gold_build_id": source["build_id"],
                "row_counts": json.loads(previous["row_counts_json"]),
                "aggregate_versions": published, "views": list(queries)}
    tables = {name: read_gold(spark, source, name) for name in GOLD_SCHEMAS}
    frames = {
        "agg_city_daily": build_gold_daily_aggregate(spark, tables),
        "agg_forecast_skill": build_gold_forecast_skill(tables),
        "agg_rain_skill": build_gold_rain_skill(tables),
    }
    aggregate_versions = {name: _write_gold_dashboard_table(spark, paths, name, frame)
                          for name, frame in frames.items()}
    written = {name: _gold_pinned(spark, paths, name, version) for name, version in aggregate_versions.items()}
    counts = {
        "agg_city_daily": validate_gold_daily_aggregate(
            written["agg_city_daily"], observations=tables["fact_observation_hourly"]),
        "agg_forecast_skill": validate_gold_forecast_skill(
            written["agg_forecast_skill"], tables["fact_forecast_hourly_error"]),
        "agg_rain_skill": validate_gold_rain_skill(written["agg_rain_skill"]),
    }
    if uc_schema:
        _publish_gold_dashboard_views(spark, paths, uc_schema, queries)
    record = {
        "build_id": uuid.uuid4().hex,
        "build_sequence": previous["build_sequence"] + 1 if previous else 1,
        "dashboard_version": DASHBOARD_VERSION, "source_gold_build_id": source["build_id"],
        "source_table_versions_json": json.dumps(versions, sort_keys=True),
        "aggregate_versions_json": json.dumps(aggregate_versions, sort_keys=True),
        "row_counts_json": json.dumps(counts, sort_keys=True), "uc_schema": uc_schema,
        "view_signature": signature, "completed_at_utc": now or datetime.now(timezone.utc),
    }
    (spark.createDataFrame([record], DASHBOARD_BUILD_SCHEMA).write.format("delta").mode("append")
     .option("delta.enableDeletionVectors", "false").save(paths.table("dashboard_builds")))
    return {"changed": True, "build_id": record["build_id"], "source_gold_build_id": source["build_id"],
            "row_counts": counts, "aggregate_versions": aggregate_versions, "views": list(queries)}
