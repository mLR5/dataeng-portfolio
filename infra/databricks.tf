# Silver and Gold on Databricks serverless (ADR 0001): part of this infrastructure,
# applied by the same Deploy Infrastructure workflow as the rest.
# Disabled by default: nothing below exists until the GitHub variable
# DATABRICKS_ENABLED is true. The Function App only ingests Bronze.

variable "databricks_enabled" {
  description = "Create the serverless workspace, Unity Catalog access, Silver/Gold notebooks and job."
  type        = bool
  default     = false
}

variable "databricks_silver_path" {
  description = "Silver root inside the datalake container: silver/weatherapi_v2 in production (set by the workflows); the v1 root silver/weatherapi stays on storage for the comparison."
  type        = string
  default     = "silver/_validation/spark"

  validation {
    condition     = can(regex("^silver/[A-Za-z0-9_./=-]+$", var.databricks_silver_path)) && !strcontains(var.databricks_silver_path, "..")
    error_message = "Expected a relative path under silver/."
  }
}

variable "databricks_schedule_paused" {
  description = "Pause the daily 02:00 UTC schedule (the workflows run it unpaused in production)."
  type        = bool
  default     = true
}

variable "databricks_alert_emails" {
  description = "Addresses notified when a Silver or Gold task fails."
  type        = list(string)
  default     = []
}

variable "databricks_reader_principals" {
  description = "Databricks users or groups allowed to read the catalog, for Power BI (GitHub variable DATABRICKS_READER_PRINCIPALS)."
  type        = list(string)
  default     = []
}

# Deployment service principal, also the owner of the job and its Unity Catalog grants.
variable "databricks_client_id" {
  type      = string
  default   = ""
  sensitive = true
}

variable "databricks_client_secret" {
  type      = string
  default   = ""
  sensitive = true
}

variable "databricks_tenant_id" {
  type      = string
  default   = ""
  sensitive = true
}

# gold_root: each GOLD_VERSION needs its own root; the contract forbids mixing versions.
# 2.2.0 (observations in the hourly slot containing them) writes gold/weatherapi_v2_2;
# gold/weatherapi (1.0.0), gold/weatherapi_v2 (2.0.0) and gold/weatherapi_v2_1 (2.1.0)
# stay on storage.
locals {
  databricks_count = var.databricks_enabled ? 1 : 0
  # Metastore-level names are shared by every workspace of the region.
  databricks_prefix = "${var.project_name}-${var.environment}"
  # Unity Catalog catalog: same per-project/environment scoping as the names above (a
  # plain "weather" would collide between two environments in one region). Hyphens are
  # not valid in unquoted identifiers, hence the sanitising.
  databricks_catalog  = replace(lower("${var.project_name}_${var.environment}"), "/[^a-z0-9_]/", "_")
  datalake_root       = "abfss://datalake@${module.storage.name}.dfs.core.windows.net"
  catalog_root        = "${local.datalake_root}/uc"
  databricks_url      = var.databricks_enabled ? "https://${azapi_resource.databricks_workspace[0].output.properties.workspaceUrl}" : null
  bronze_root         = "abfss://bronze@${module.storage.name}.dfs.core.windows.net"
  silver_root         = "${local.datalake_root}/${var.databricks_silver_path}"
  gold_root           = "${local.datalake_root}/gold/weatherapi_v2_2"
  silver_notebook_dir = "/Shared/weather-silver"
  silver_notebooks = var.databricks_enabled ? toset([
    "silver_rules", "silver_bronze_contract", "silver_contract", "silver_cities", "silver_quality",
    "silver_bronze_legacy", "silver_registry", "silver_daily", "silver_transform", "silver_checks",
    "silver_pipeline", "silver_publish", "silver_freshness", "silver_explore",
  ]) : toset([])
  # Shared folder: Gold loads the deployed Silver reader with a relative %run.
  gold_notebooks = var.databricks_enabled ? toset([
    "gold_contract", "gold_dimensions", "gold_forecasts", "gold_pipeline", "gold_dashboard",
    "gold_build",
  ]) : toset([])
}

# --- Azure ------------------------------------------------------------------

# True serverless workspace: no managed VNet, NAT or managed resource group.
# azurerm does not expose computeMode, hence azapi on the ARM API validated by
# the probe/databricks-serverless branch (2026-01-01, francecentral).
resource "azapi_resource" "databricks_workspace" {
  count     = local.databricks_count
  type      = "Microsoft.Databricks/workspaces@2026-01-01"
  name      = "dbw-${var.project_name}-${var.environment}"
  parent_id = azurerm_resource_group.main.id
  location  = azurerm_resource_group.main.location
  tags      = var.tags

  # The embedded azapi schemas may predate this API version.
  schema_validation_enabled = false

  body = {
    sku = { name = "premium" }
    properties = {
      computeMode = "Serverless"
    }
  }

  response_export_values = ["properties.workspaceUrl", "properties.workspaceId"]
}

# Managed identity used by Unity Catalog to reach ADLS: no account key in Databricks.
resource "azurerm_databricks_access_connector" "silver" {
  count               = local.databricks_count
  name                = "dbac-${var.project_name}-${var.environment}"
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
  tags                = var.tags

  identity {
    type = "SystemAssigned"
  }
}

# Least privilege per container: Bronze is read-only, Silver tables are written in datalake.
resource "azurerm_role_assignment" "databricks_bronze_reader" {
  count                = local.databricks_count
  scope                = "${module.storage.id}/blobServices/default/containers/bronze"
  role_definition_name = "Storage Blob Data Reader"
  principal_id         = azurerm_databricks_access_connector.silver[0].identity[0].principal_id
}

resource "azurerm_role_assignment" "databricks_datalake_contributor" {
  count                = local.databricks_count
  scope                = "${module.storage.id}/blobServices/default/containers/datalake"
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = azurerm_databricks_access_connector.silver[0].identity[0].principal_id
}

# Unity Catalog reaches ADLS with user delegation SAS. Generating the delegation key
# is a storage-account action that container-scoped data roles do not grant; this
# role allows only that, no data access (the first job run failed without it).
resource "azurerm_role_assignment" "databricks_blob_delegator" {
  count                = local.databricks_count
  scope                = module.storage.id
  role_definition_name = "Storage Blob Delegator"
  principal_id         = azurerm_databricks_access_connector.silver[0].identity[0].principal_id
}

# --- Unity Catalog ----------------------------------------------------------

resource "databricks_storage_credential" "adls" {
  count   = local.databricks_count
  name    = "${local.databricks_prefix}-adls"
  comment = "Access Connector identity: Bronze read-only, datalake read/write (Azure RBAC)"

  azure_managed_identity {
    access_connector_id = azurerm_databricks_access_connector.silver[0].id
  }
}

# Validation is skipped because new role assignments take minutes to propagate;
# the first job run proves the access instead.
resource "databricks_external_location" "bronze" {
  count           = local.databricks_count
  name            = "${local.databricks_prefix}-bronze"
  url             = "${local.bronze_root}/weather/weatherapi"
  credential_name = databricks_storage_credential.adls[0].name
  read_only       = true
  skip_validation = true
  comment         = "Bronze WeatherAPI archives written by the Function App"
  depends_on      = [azurerm_role_assignment.databricks_bronze_reader, azurerm_role_assignment.databricks_blob_delegator]
}

resource "databricks_external_location" "silver" {
  count           = local.databricks_count
  name            = "${local.databricks_prefix}-silver"
  url             = "${local.datalake_root}/silver"
  credential_name = databricks_storage_credential.adls[0].name
  skip_validation = true
  comment         = "Silver Delta tables and their _control tables, validation roots included"
  depends_on      = [azurerm_role_assignment.databricks_datalake_contributor, azurerm_role_assignment.databricks_blob_delegator]
}

resource "databricks_grants" "bronze" {
  count             = local.databricks_count
  external_location = databricks_external_location.bronze[0].id
  grant {
    principal  = var.databricks_client_id
    privileges = ["READ_FILES"]
  }
}

# CREATE_EXTERNAL_TABLE: the publication registers the Silver tables in Unity Catalog.
resource "databricks_grants" "silver" {
  count             = local.databricks_count
  external_location = databricks_external_location.silver[0].id
  grant {
    principal  = var.databricks_client_id
    privileges = ["CREATE_EXTERNAL_TABLE", "READ_FILES", "WRITE_FILES"]
  }
}

# Gold tables, written beside Silver in the same container (Contributor role above).
# Sibling paths: Unity Catalog refuses overlapping external locations.
resource "databricks_external_location" "gold" {
  count           = local.databricks_count
  name            = "${local.databricks_prefix}-gold"
  url             = "${local.datalake_root}/gold"
  credential_name = databricks_storage_credential.adls[0].name
  skip_validation = true
  comment         = "Gold Delta tables"
  depends_on      = [azurerm_role_assignment.databricks_datalake_contributor, azurerm_role_assignment.databricks_blob_delegator]
}

resource "databricks_grants" "gold" {
  count             = local.databricks_count
  external_location = databricks_external_location.gold[0].id
  grant {
    principal  = var.databricks_client_id
    privileges = ["CREATE_EXTERNAL_TABLE", "READ_FILES", "WRITE_FILES"]
  }
}

# Managed storage of the catalog: the regional metastore created automatically has no
# metastore-level storage, so a catalog must name one. Only Unity Catalog metadata of
# managed objects lives here; Silver and Gold tables are external (their files stay in
# silver/ and gold/, never deleted by a DROP TABLE).
resource "databricks_external_location" "catalog" {
  count           = local.databricks_count
  name            = "${local.databricks_prefix}-catalog"
  url             = local.catalog_root
  credential_name = databricks_storage_credential.adls[0].name
  skip_validation = true
  comment         = "Managed storage of the ${local.databricks_catalog} catalog"
  depends_on      = [azurerm_role_assignment.databricks_datalake_contributor, azurerm_role_assignment.databricks_blob_delegator]
}

resource "databricks_grants" "catalog_storage" {
  count             = local.databricks_count
  external_location = databricks_external_location.catalog[0].id
  grant {
    principal  = var.databricks_client_id
    privileges = ["CREATE_MANAGED_STORAGE"]
  }
}

# Stable names for readers: <catalog>.silver.<table> instead of abfss paths.
# force_destroy stays false: a catalog or schema that still holds tables is never
# dropped by Terraform (DATABRICKS_ENABLED=false then fails visibly instead).
# Changing storage_root replaces the catalog: a constant, not a server-normalised URL.
resource "databricks_catalog" "weather" {
  count         = local.databricks_count
  name          = local.databricks_catalog
  storage_root  = local.catalog_root
  comment       = "Weather pipeline: Silver and Gold tables (external Delta tables)"
  force_destroy = false
  depends_on    = [databricks_grants.catalog_storage]
}

resource "databricks_schema" "silver" {
  count         = local.databricks_count
  catalog_name  = databricks_catalog.weather[0].name
  name          = "silver"
  comment       = "Silver WeatherAPI tables, registered by the silver-weatherapi job"
  force_destroy = false
}

resource "databricks_schema" "gold" {
  count         = local.databricks_count
  catalog_name  = databricks_catalog.weather[0].name
  name          = "gold"
  comment       = "Gold tables built from published Silver ingestions"
  force_destroy = false
}

# Granted once on the catalog, inherited by both schemas and their tables.
resource "databricks_grants" "catalog" {
  count   = local.databricks_count
  catalog = databricks_catalog.weather[0].name
  grant {
    principal  = var.databricks_client_id
    privileges = ["CREATE_TABLE", "MODIFY", "SELECT", "USE_CATALOG", "USE_SCHEMA"]
  }
  # Read-only access of the report authors: tables and views, never the storage.
  dynamic "grant" {
    for_each = toset(var.databricks_reader_principals)
    content {
      principal  = grant.value
      privileges = ["SELECT", "USE_CATALOG", "USE_SCHEMA"]
    }
  }
}

# --- Notebooks and job --------------------------------------------------------

resource "databricks_notebook" "silver" {
  for_each = local.silver_notebooks
  source   = "${path.module}/../databricks/notebooks/${each.key}.py"
  path     = "${local.silver_notebook_dir}/${each.key}"
}

resource "databricks_notebook" "gold" {
  for_each = local.gold_notebooks
  source   = "${path.module}/../databricks/notebooks/${each.key}.py"
  path     = "${local.silver_notebook_dir}/${each.key}"
}

resource "databricks_job" "silver" {
  count       = local.databricks_count
  name        = "silver-weatherapi"
  description = "Publish Bronze into Silver, then check freshness and build Gold dimensions and facts."
  # Replaces the Blob lease: never two writers at once.
  max_concurrent_runs = 1
  # The first production run replays the whole Bronze history (47 min in
  # validation); daily runs take a few minutes.
  timeout_seconds = 7200

  schedule {
    quartz_cron_expression = "0 0 2 * * ?"
    timezone_id            = "UTC"
    pause_status           = var.databricks_schedule_paused ? "PAUSED" : "UNPAUSED"
  }

  dynamic "email_notifications" {
    for_each = length(var.databricks_alert_emails) > 0 ? [1] : []
    content {
      on_failure = var.databricks_alert_emails
    }
  }

  # No cluster block: notebook tasks run on serverless compute.
  # Tasks are declared in task_key order, as the Jobs API returns them, otherwise
  # every plan shows tasks swapping. Execution order comes from depends_on.
  task {
    task_key = "freshness"
    depends_on {
      task_key = "publish"
    }

    notebook_task {
      notebook_path = databricks_notebook.silver["silver_freshness"].path
      base_parameters = {
        silver_root = local.silver_root
      }
    }
  }

  task {
    task_key = "gold_build"
    depends_on {
      task_key = "publish"
    }
    max_retries               = 2
    min_retry_interval_millis = 300000

    notebook_task {
      notebook_path = databricks_notebook.gold["gold_build"].path
      base_parameters = {
        silver_root = local.silver_root
        gold_root   = local.gold_root
        # Incremental MERGE every night; full rebuild (reference) on Sundays UTC.
        full_rebuild_weekday = "6"
        # Names still on the v1 root are relocated (external definitions only).
        uc_schema = "${databricks_catalog.weather[0].name}.${databricks_schema.gold[0].name}"
      }
    }
  }

  task {
    task_key = "publish"
    # A failed run is safe to replay: publications make it idempotent.
    max_retries               = 2
    min_retry_interval_millis = 300000

    notebook_task {
      notebook_path = databricks_notebook.silver["silver_publish"].path
      base_parameters = {
        bronze_root = local.bronze_root
        silver_root = local.silver_root
        # Nightly listing limited to the last 3 UTC days; whole Bronze on Sundays.
        lookback_days     = "3"
        full_scan_weekday = "6"
        # Registers the tables as external tables of this schema after publication.
        uc_schema = "${databricks_catalog.weather[0].name}.${databricks_schema.silver[0].name}"
      }
    }
  }

  # Every grant exists before the first run: a missing privilege fails the task visibly.
  depends_on = [
    databricks_grants.bronze, databricks_grants.silver, databricks_grants.gold,
    databricks_grants.catalog, databricks_schema.silver, databricks_schema.gold,
    databricks_notebook.silver, databricks_notebook.gold,
  ]
}

output "databricks_workspace_url" {
  description = "Serverless workspace URL (null while Databricks is disabled)"
  value       = local.databricks_url
}

output "databricks_silver_job_id" {
  description = "ID of the silver-weatherapi job, to start a run by hand"
  value       = var.databricks_enabled ? databricks_job.silver[0].id : null
}

output "databricks_silver_root" {
  value = var.databricks_enabled ? local.silver_root : null
}

output "databricks_silver_schema" {
  description = "Unity Catalog schema of the Silver tables (<catalog>.silver)"
  value       = var.databricks_enabled ? "${databricks_catalog.weather[0].name}.${databricks_schema.silver[0].name}" : null
}
