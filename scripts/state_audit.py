#!/usr/bin/env python3
"""Read-only state audit of the WeatherAPI pipeline: storage per layer, scheduled
runs (Function App timers, Databricks job), alerts and recorded costs.

Nothing is written to Azure or Databricks business data. One short serverless
notebook run reads Silver/Gold tables and system billing tables. The report is
written to a local file only; the workflow encrypts it before printing.
"""
from __future__ import annotations

import base64
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("gold_cloud_run", ROOT / "scripts/gold_cloud_run.py")
cloud = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cloud)

NOW = datetime.now(timezone.utc)
COST_START = "2026-09-01"
COST_END = (NOW + timedelta(days=1)).strftime("%Y-%m-%d")
BILLING_START = "2026-11-01"
OUT = Path(os.environ.get("STATE_AUDIT_OUT", "/tmp/state-audit.json"))
BRONZE_PATH = re.compile(r"^weather/weatherapi/(\d{4})/(\d{2})/(\d{2})/(\d{2})/[^/]+\.json$")


def log(step, status):
    # Progress only: never data, names or error text in the public log.
    print(f"[state-audit] {step}: {status}", flush=True)


def failure(error):
    return {"available": False, "error_type": type(error).__name__, "error": str(error)[:600],
            "where": traceback.extract_tb(error.__traceback__)[-1].name if error.__traceback__ else None}


def section(report, name, fn, *args):
    try:
        report[name] = fn(*args)
        log(name, "ok")
    except Exception as error:  # noqa: BLE001 - every section is best effort
        report[name] = failure(error)
        log(name, "failed " + type(error).__name__)
    OUT.write_text(json.dumps(report, default=str, sort_keys=True))


def az(*args):
    return cloud.az(*args)


def az_rest(method, url, body=None, resource=None):
    command = ["rest", "--method", method, "--url", url]
    if body is not None:
        command += ["--body", json.dumps(body), "--headers", "Content-Type=application/json"]
    if resource:
        command += ["--resource", resource]
    return az(*command)


# --- Azure resources --------------------------------------------------------------------
def resources(ctx):
    items = az("resource", "list", "--resource-group", ctx["group"])
    return {"count": len(items), "items": [{"type": i["type"], "name": i["name"], "location": i.get("location"),
                                            "sku": (i.get("sku") or {}).get("name")} for i in items]}


def function_app(ctx):
    name = f"func-{ctx['project']}-{ctx['environment']}"
    app = az("functionapp", "show", "--name", name, "--resource-group", ctx["group"])
    functions = az("functionapp", "function", "list", "--name", name, "--resource-group", ctx["group"])
    return {"state": app.get("state"), "kind": app.get("kind"),
            "functions": sorted(f.get("name", "").split("/")[-1] for f in functions),
            "disabled": sorted(f.get("name", "").split("/")[-1] for f in functions
                               if (f.get("isDisabled") or (f.get("config") or {}).get("disabled")))}


# --- Storage ----------------------------------------------------------------------------
def storage_settings(ctx):
    account = az("storage", "account", "show", "--name", ctx["account"], "--resource-group", ctx["group"])
    result = {"sku": (account.get("sku") or {}).get("name"), "kind": account.get("kind"),
              "access_tier": account.get("accessTier"), "hns": account.get("isHnsEnabled")}
    try:
        policy = az("storage", "account", "management-policy", "show", "--account-name", ctx["account"],
                    "--resource-group", ctx["group"])
        result["lifecycle_rules"] = [
            {"name": r.get("name"), "enabled": r.get("enabled"),
             "prefixes": ((r.get("definition") or {}).get("filters") or {}).get("prefixMatch"),
             "actions": (r.get("definition") or {}).get("actions")}
            for r in (policy.get("policy") or {}).get("rules", [])]
    except cloud.CloudError:
        result["lifecycle_rules"] = "none_or_unreadable"
    try:
        blob = az("storage", "account", "blob-service-properties", "show", "--account-name", ctx["account"],
                  "--resource-group", ctx["group"])
        result["blob_service"] = {"versioning": blob.get("isVersioningEnabled"),
                                  "delete_retention": blob.get("deleteRetentionPolicy"),
                                  "container_delete_retention": blob.get("containerDeleteRetentionPolicy")}
    except cloud.CloudError:
        result["blob_service"] = "unreadable"
    return result


def storage_key(ctx):
    keys = az("storage", "account", "keys", "list", "--account-name", ctx["account"], "--resource-group", ctx["group"])
    key = keys[0]["value"]
    cloud.mask(key)
    return key


def prefix_of(container, name):
    parts = name.split("/")
    if container == "datalake":
        if parts[0] in ("silver", "gold") and len(parts) > 2:
            depth = 3 if parts[1] not in ("_validation",) else 2
            return "/".join(parts[:depth])
        return "/".join(parts[:2])
    if container == "bronze":
        return "/".join(parts[:2])
    return parts[0] if len(parts) > 1 else "(root)"


def storage_inventory(ctx):
    from azure.storage.blob import BlobServiceClient
    url = f"https://{ctx['account']}.blob.core.windows.net"
    service = BlobServiceClient(url, credential=ctx["key"])
    containers = {}
    bronze_hours = Counter()
    bronze_sizes = []
    staging_ages = []
    for container in service.list_containers():
        name = container["name"]
        info = {"blobs": 0, "bytes": 0, "oldest": None, "newest": None, "prefixes": defaultdict(lambda: [0, 0])}
        for blob in service.get_container_client(name).list_blobs():
            size = blob.size or 0
            modified = blob.last_modified
            info["blobs"] += 1
            info["bytes"] += size
            info["oldest"] = min(filter(None, (info["oldest"], modified)))
            info["newest"] = max(filter(None, (info["newest"], modified)))
            bucket = info["prefixes"][prefix_of(name, blob.name)]
            bucket[0] += 1
            bucket[1] += size
            if name == "bronze":
                match = BRONZE_PATH.match(blob.name)
                if match:
                    bronze_hours["{}-{}-{}T{}".format(*match.groups())] += 1
                    bronze_sizes.append(size)
            if name == "staging":
                staging_ages.append((NOW - modified).total_seconds() / 3600 if modified else None)
        info["prefixes"] = {k: {"blobs": v[0], "bytes": v[1]} for k, v in sorted(info["prefixes"].items())}
        if name.startswith("azure-webjobs") or name.startswith("app-package") or name.startswith("scm"):
            info["prefixes"] = {"(collapsed)": {"blobs": info["blobs"], "bytes": info["bytes"]}}
        containers[name] = info

    # Bronze is expected once per UTC hour: report gaps and duplicates since the first hour.
    hours = sorted(bronze_hours)
    gaps, duplicates, per_day = [], [], Counter()
    if hours:
        first = datetime.strptime(hours[0], "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
        last_complete = NOW.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
        cursor = first
        while cursor <= last_complete:
            key = cursor.strftime("%Y-%m-%dT%H")
            if bronze_hours.get(key, 0) == 0:
                gaps.append(key)
            cursor += timedelta(hours=1)
        duplicates = [[h, n] for h, n in sorted(bronze_hours.items()) if n > 1]
        for h, n in bronze_hours.items():
            per_day[h[:10]] += n
    sizes = sorted(bronze_sizes)
    return {
        "containers": containers,
        "bronze": {"files": sum(bronze_hours.values()), "first_hour": hours[0] if hours else None,
                   "last_hour": hours[-1] if hours else None, "missing_hours": gaps,
                   "missing_hours_count": len(gaps), "duplicate_hours": duplicates,
                   "files_per_day": dict(sorted(per_day.items())),
                   "size_bytes": {"min": sizes[0], "median": sizes[len(sizes) // 2], "max": sizes[-1]} if sizes else None},
        "staging": {"files": len(staging_ages),
                    "older_than_2h": sum(1 for a in staging_ages if a is not None and a > 2),
                    "oldest_hours": max((a for a in staging_ages if a is not None), default=None)},
    }


def queues(ctx):
    from azure.storage.queue import QueueServiceClient
    service = QueueServiceClient(f"https://{ctx['account']}.queue.core.windows.net", credential=ctx["key"])
    result = {}
    for queue in service.list_queues():
        props = service.get_queue_client(queue["name"]).get_queue_properties()
        result[queue["name"]] = {"approximate_messages": props.approximate_message_count}
    return result


# --- Application Insights ----------------------------------------------------------------
KQL = {
    "requests_daily": """requests | where timestamp > ago(60d)
| summarize runs=count(), failed=countif(success == false), avg_ms=avg(duration), max_ms=max(duration)
  by name, day=bin(timestamp, 1d) | order by name asc, day asc""",
    "requests_hourly_ingestion": """requests | where timestamp > ago(60d) and name has 'ingestion'
| summarize runs=count(), failed=countif(success == false) by name, hour=bin(timestamp, 1h)""",
    "health_daily": """traces | where timestamp > ago(60d) and message startswith 'BRONZE_HEALTH '
| extend h=parse_json(substring(message, 14))
| summarize n=count() by day=bin(timestamp, 1d), freshness=tostring(h.freshness), poison=tolong(h.poison_messages)
| order by day asc""",
    "health_last": """traces | where message startswith 'BRONZE_HEALTH ' | top 1 by timestamp desc
| extend h=parse_json(substring(message, 14))
| project timestamp, freshness=tostring(h.freshness), latest_ingestion_at=tostring(h.latest_ingestion_at),
  latest_status=tostring(h.latest_status), poison=tolong(h.poison_messages)""",
    "collection_status_traces": """traces | where timestamp > ago(60d)
| where message has_any ('status=partial', 'status=failed', '"status": "partial"', '"status": "failed"', 'partial', 'Collecte')
| summarize n=count() by day=bin(timestamp, 1d), severityLevel | order by day asc""",
    "exceptions_daily": """exceptions | where timestamp > ago(60d)
| summarize n=count() by day=bin(timestamp, 1d), operation_Name, type | order by day asc""",
    "telemetry_volume_30d": """union withsource=table * | where timestamp > ago(30d)
| summarize items=count(), billed_bytes=sum(_BilledSize) by table, day=bin(timestamp, 1d) | order by day asc""",
}


def app_insights(ctx):
    components = az("resource", "list", "--resource-group", ctx["group"], "--resource-type", "Microsoft.Insights/components")
    if not components:
        return {"available": False, "error": "no_component"}
    component = az("resource", "show", "--ids", components[0]["id"])
    app_id = component["properties"]["AppId"]
    cloud.mask(app_id)
    result = {"retention_days": component["properties"].get("RetentionInDays"),
              "workspace_based": bool(component["properties"].get("WorkspaceResourceId")),
              "sampling_percentage": component["properties"].get("SamplingPercentage"), "queries": {}}
    for name, query in KQL.items():
        try:
            data = az_rest("post", f"https://api.applicationinsights.io/v1/apps/{app_id}/query",
                           {"query": query}, resource="https://api.applicationinsights.io")
            table = data["tables"][0]
            columns = [c["name"] for c in table["columns"]]
            result["queries"][name] = {"available": True, "rows": [dict(zip(columns, r)) for r in table["rows"]]}
        except Exception as error:  # noqa: BLE001
            result["queries"][name] = failure(error)
    return result


def alerts(ctx):
    base = f"https://management.azure.com/subscriptions/{ctx['subscription']}"
    fired = az_rest("get", base + "/providers/Microsoft.AlertsManagement/alerts?api-version=2019-05-05-preview"
                    f"&timeRange=30d&targetResourceGroup={ctx['group']}&pageCount=250")
    rules = az("resource", "list", "--resource-group", ctx["group"],
               "--resource-type", "Microsoft.Insights/scheduledQueryRules")
    rule_details = []
    for rule in rules:
        detail = az("resource", "show", "--ids", rule["id"])
        props = detail.get("properties", {})
        rule_details.append({"name": rule["name"], "enabled": props.get("enabled"),
                             "frequency": props.get("evaluationFrequency"),
                             "action_groups": len((props.get("actions") or {}).get("actionGroups") or [])})
    return {"rules": rule_details, "fired_30d": [
        {"rule": (a.get("properties", {}).get("essentials", {}).get("alertRule") or "").split("/")[-1],
         "severity": a["properties"]["essentials"].get("severity"),
         "condition": a["properties"]["essentials"].get("monitorCondition"),
         "state": a["properties"]["essentials"].get("alertState"),
         "start": a["properties"]["essentials"].get("startDateTime"),
         "resolved": a["properties"]["essentials"].get("monitorConditionResolvedDateTime")}
        for a in fired.get("value", [])]}


# --- Costs (Azure Cost Management, ActualCost) ---------------------------------------------
class Costs:
    def __init__(self, subscription):
        self.scope = "/subscriptions/" + subscription
        self.token = az("account", "get-access-token", "--resource", "https://management.azure.com/")["accessToken"]
        cloud.mask(self.token)

    def query(self, scope, dimensions, start=COST_START, end=COST_END):
        body = {"type": "ActualCost", "timeframe": "Custom",
                "timePeriod": {"from": start + "T00:00:00Z", "to": end + "T00:00:00Z"},
                "dataset": {"granularity": "Daily", "aggregation": {"cost": {"name": "Cost", "function": "Sum"}},
                            "grouping": [{"type": "Dimension", "name": d} for d in dimensions]}}
        url = "https://management.azure.com" + scope + "/providers/Microsoft.CostManagement/query?api-version=2023-11-01"
        out, pages = [], 0
        while url and pages < 100:
            for attempt in range(6):
                request = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers={
                    "Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(request, timeout=90) as response:
                        result = json.loads(response.read(), parse_float=Decimal)
                    break
                except urllib.error.HTTPError as error:
                    if error.code in (429, 500, 502, 503, 504) and attempt < 5:
                        retry = [error.headers.get(k) for k in ("Retry-After",
                                 "x-ms-ratelimit-microsoft.costmanagement-qpu-retry-after",
                                 "x-ms-ratelimit-microsoft.costmanagement-entity-retry-after")]
                        time.sleep(min(60, max([10 * (attempt + 1)] + [int(r) for r in retry if r and r.isdigit()])))
                        continue
                    try:
                        code = json.loads(error.read()).get("error", {}).get("code")
                    except ValueError:
                        code = None
                    raise RuntimeError(f"cost_api_http_{error.code}_{code}") from None
            props = result["properties"]
            columns = [c["name"] for c in props["columns"]]
            for values in props.get("rows", []):
                row = dict(zip(columns, values))
                day = str(row.pop("UsageDate"))
                row["date"] = f"{day[:4]}-{day[4:6]}-{day[6:8]}"
                row["Cost"] = str(row["Cost"])
                out.append(row)
            pages += 1
            url = props.get("nextLink")
        return out


def costs(ctx):
    client = Costs(ctx["subscription"])
    result = {"period": [COST_START, COST_END], "type": "ActualCost"}
    try:
        result["subscription_by_group_service"] = client.query(client.scope, ["ResourceGroupName", "ServiceName"])
    except Exception as error:  # noqa: BLE001
        result["subscription_by_group_service"] = failure(error)
    group_scope = client.scope + "/resourceGroups/" + ctx["group"]
    for name, dims in (("project_by_service_meter", ["ServiceName", "Meter"]),
                       ("project_by_resource_type", ["ResourceType", "MeterSubCategory"])):
        try:
            result[name] = client.query(group_scope, dims)
        except Exception as error:  # noqa: BLE001
            result[name] = failure(error)
    try:
        result["budgets"] = [{"name": b.get("name"), "amount": b.get("amount"), "time_grain": b.get("timeGrain"),
                              "current_spend": b.get("currentSpend")} for b in
                             az("consumption", "budget", "list")]
    except Exception as error:  # noqa: BLE001
        result["budgets"] = failure(error)
    return result


# --- Databricks ------------------------------------------------------------------------
def databricks_jobs(ctx):
    client = ctx["dbx"]
    jobs = client.request("GET", "/api/2.1/jobs/list?limit=100").get("jobs", [])
    result = {"jobs": []}
    since = int(datetime(2026, 11, 10, tzinfo=timezone.utc).timestamp() * 1000)
    for job in jobs:
        settings = client.request("GET", f"/api/2.1/jobs/get?job_id={job['job_id']}")["settings"]
        runs, offset = [], 0
        while offset < 1000:
            page = client.request("GET", f"/api/2.1/jobs/runs/list?job_id={job['job_id']}&limit=25&offset={offset}"
                                  f"&start_time_from={since}&expand_tasks=true")
            for run in page.get("runs", []):
                runs.append({
                    "run_id": run.get("run_id"), "trigger": run.get("trigger"), "run_type": run.get("run_type"),
                    "start_utc": ms(run.get("start_time")), "end_utc": ms(run.get("end_time")),
                    "duration_s": round((run.get("run_duration") or 0) / 1000),
                    "state": (run.get("state") or {}).get("result_state") or (run.get("state") or {}).get("life_cycle_state"),
                    "tasks": [{"task": t.get("task_key"), "attempt": t.get("attempt_number"),
                               "state": (t.get("state") or {}).get("result_state"),
                               "duration_s": round(((t.get("execution_duration") or 0) + (t.get("setup_duration") or 0)) / 1000)}
                              for t in run.get("tasks", [])]})
            if not page.get("has_more"):
                break
            offset += 25
        result["jobs"].append({"job_id": job["job_id"], "name": settings.get("name"),
                               "schedule": settings.get("schedule"), "max_concurrent_runs": settings.get("max_concurrent_runs"),
                               "notifications": bool(settings.get("email_notifications")),
                               "tasks": [t.get("task_key") for t in settings.get("tasks", [])], "runs": runs})
    # One-off submitted runs (validations, audits) also consume DBU.
    submitted, offset = [], 0
    while offset < 500:
        page = client.request("GET", f"/api/2.1/jobs/runs/list?run_type=SUBMIT_RUN&limit=25&offset={offset}"
                              f"&start_time_from={since}")
        for run in page.get("runs", []):
            submitted.append({"run_name": run.get("run_name"), "start_utc": ms(run.get("start_time")),
                              "duration_s": round((run.get("run_duration") or 0) / 1000),
                              "state": (run.get("state") or {}).get("result_state")})
        if not page.get("has_more"):
            break
        offset += 25
    result["submitted_runs"] = submitted
    return result


def ms(value):
    return datetime.fromtimestamp(value / 1000, timezone.utc).isoformat() if value else None


def databricks_notebook(ctx):
    client = ctx["dbx"]
    tag = os.environ.get("AUDIT_TAG", NOW.strftime("%Y%m%d%H%M%S"))
    folder = "/Shared/weather-state-audit-" + tag
    client.request("POST", "/api/2.0/workspace/mkdirs", {"path": folder})
    raw = (ROOT / "scripts/state_audit_notebook.py").read_bytes()
    client.request("POST", "/api/2.0/workspace/import", {"path": folder + "/state_audit", "format": "SOURCE",
                   "language": "PYTHON", "content": base64.b64encode(raw).decode(), "overwrite": True})
    workspace = az("resource", "show", "--ids", client.resource_id, "--api-version", "2026-01-01")
    lake = f"abfss://datalake@{ctx['account']}.dfs.core.windows.net"
    params = {"workspace_id": str(workspace["properties"]["workspaceId"]), "catalog": ctx["catalog"],
              "silver_root": lake + "/silver/weatherapi_v2", "silver_v1_root": lake + "/silver/weatherapi",
              "gold_root": lake + "/gold/weatherapi", "period_start": BILLING_START, "period_end": COST_END}
    submitted = client.request("POST", "/api/2.1/jobs/runs/submit", {
        "run_name": "weather-state-audit-" + tag, "timeout_seconds": 900,
        "idempotency_token": hashlib.sha256(("weather-state-audit:" + tag).encode()).hexdigest(),
        "tasks": [{"task_key": "state_audit", "timeout_seconds": 900,
                   "notebook_task": {"notebook_path": folder + "/state_audit", "base_parameters": params}}]})
    try:
        run = client.wait(submitted["run_id"], 960)
        task_id = run.get("tasks", [{}])[0].get("run_id", submitted["run_id"])
        output = client.request("GET", "/api/2.1/jobs/runs/get-output?run_id=" + str(task_id))
        if output.get("notebook_output", {}).get("truncated"):
            raise RuntimeError("notebook_output_truncated")
        result = json.loads(output["notebook_output"]["result"])
        result["audit_run"] = {"duration_s": round((run.get("run_duration") or 0) / 1000)}
        return result
    finally:
        # Remove only the folder this audit created.
        try:
            client.request("POST", "/api/2.0/workspace/delete", {"path": folder, "recursive": True})
        except Exception:  # noqa: BLE001
            pass


# --- Public retail prices (no authentication, no subscription data) ------------------------
PRICE_REGION = "francecentral"
STORAGE_METERS = [f"Hot {r} {op}" for r in ("LRS", "GRS", "RA-GRS") for op in (
    "Data Stored", "Read Operations", "Write Operations", "Iterative Read Operations",
    "Iterative Write Operations", "Other Operations")] + ["Geo-Replication v2 Data Transfer"]
PRICE_QUERIES = {
    "databricks": f"serviceName eq 'Azure Databricks' and armRegionName eq '{PRICE_REGION}'",
    "storage": f"serviceName eq 'Storage' and armRegionName eq '{PRICE_REGION}' and ("
               + " or ".join(f"meterName eq '{m}'" for m in STORAGE_METERS) + ")",
    "monitor_alerts": "serviceName eq 'Azure Monitor' and (contains(meterName, 'Alert') or "
                      "contains(meterName, 'Notification') or contains(meterName, 'Email') or "
                      "contains(meterName, 'SMS') or contains(meterName, 'Push'))",
    "log_analytics": f"serviceName eq 'Log Analytics' and armRegionName eq '{PRICE_REGION}'",
    "functions": f"serviceName eq 'Functions' and armRegionName eq '{PRICE_REGION}'",
}


def retail_prices(_ctx):
    result = {}
    for name, flt in PRICE_QUERIES.items():
        url = ("https://prices.azure.com/api/retail/prices?currencyCode=CAD&$filter="
               + urllib.parse.quote(flt, safe="',()"))
        items, pages = [], 0
        while url and pages < 15:
            with urllib.request.urlopen(url, timeout=60) as response:
                data = json.loads(response.read())
            items += [{k: i.get(k) for k in ("productName", "skuName", "meterName", "armRegionName", "unitPrice",
                                             "unitOfMeasure", "type", "tierMinimumUnits", "effectiveStartDate")}
                      for i in data.get("Items", []) if i.get("type") == "Consumption"]
            url, pages = data.get("NextPageLink"), pages + 1
        result[name] = {"items": items, "complete": url is None}
    return result


def main():
    project, environment, account = (os.environ.get(k, "") for k in ("PROJECT", "ENVIRONMENT", "ACCOUNT"))
    if not all(re.fullmatch(r"[A-Za-z0-9_-]+", v) for v in (project, environment, account)):
        raise SystemExit("missing configuration")
    subscription = az("account", "show")["id"]
    cloud.mask(subscription)
    ctx = {"project": project, "environment": environment, "account": account, "subscription": subscription,
           "group": f"rg-{project}-{environment}",
           "catalog": re.sub(r"[^a-z0-9_]", "_", f"{project}_{environment}".lower())}
    report = {"observed_at_utc": NOW.isoformat(), "read_only": True}
    section(report, "resources", resources, ctx)
    section(report, "function_app", function_app, ctx)
    section(report, "storage_settings", storage_settings, ctx)
    try:
        ctx["key"] = storage_key(ctx)
        section(report, "storage", storage_inventory, ctx)
        section(report, "queues", queues, ctx)
    except Exception as error:  # noqa: BLE001
        report["storage"] = failure(error)
    section(report, "app_insights", app_insights, ctx)
    section(report, "alerts", alerts, ctx)
    section(report, "costs", costs, ctx)
    section(report, "retail_prices", retail_prices, ctx)
    try:
        ctx["dbx"] = cloud.Databricks(project, environment)
        section(report, "databricks_jobs", databricks_jobs, ctx)
        # The notebook consumes serverless DBU; the API calls above do not.
        if os.environ.get("STATE_AUDIT_NOTEBOOK", "1") != "0":
            section(report, "databricks_tables_and_billing", databricks_notebook, ctx)
    except Exception as error:  # noqa: BLE001
        report["databricks"] = failure(error)
    OUT.write_text(json.dumps(report, default=str, sort_keys=True))
    log("report", f"{OUT.stat().st_size} bytes written")


if __name__ == "__main__":
    main()
