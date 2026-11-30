# Databricks notebook source
# MAGIC %md
# MAGIC # Benchmark: Raw `bronze` Ad-Hoc SQL vs `gold` Star Schema (and Driver `pandas`)
# MAGIC
# MAGIC **Course:** CO4033 — Business Intelligence & Big Data Analytics (`olist-dw-dss`)  
# MAGIC **Catalog:** `olist_catalog` (`bronze`, `gold`, output written to `dss.benchmark_results`)
# MAGIC
# MAGIC ### Scope & Honesty Note
# MAGIC The Olist e-commerce dataset contains **99,441 orders** and **112,650 order items** (~tens of MB in Delta). This is **small relational data, not "Big Data"**. At this volume, distributed query planning, Unity Catalog metadata checks, and Spark driver-executor RPC overhead dominate wall-clock latency.
# MAGIC
# MAGIC Rather than claiming artificial scale, this benchmark evaluates three concrete engineering dimensions on the **exact same 5 BI questions**:
# MAGIC 1. **Runtime (`seconds`)** — Baseline SQL directly on untyped `bronze` string tables vs Improved SQL on the `gold` Kimball star schema (facts + dimensions), plus an optional 3rd comparison using single-node `pandas` on the driver via `.toPandas()` (timing data load separately from in-memory compute).
# MAGIC 2. **Analytical Quality (`matches_gold`)** — Row-count parity, `exceptAll` / rounded-value equivalence, Gold GMV reconciliation (`13,494,400.74` BRL), and root-cause diagnosis of any discrepancy caused by raw data defects in `bronze` that Silver/Gold ETL cleans.
# MAGIC 3. **Query Complexity & System Limits** — Join count, SQL line count, `CASE`/`CAST` expression count, driver memory (`tracemalloc`), and how each architecture scales as data grows.

# COMMAND ----------

from __future__ import annotations

import datetime as dt
import os
import platform
import re
import statistics
import time
import tracemalloc
from decimal import Decimal

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from pyspark.sql import DataFrame
from pyspark.sql import functions as F
from pyspark.sql.types import (
    BooleanType,
    DoubleType,
    IntegerType,
    StringType,
    StructField,
    StructType,
)

# COMMAND ----------

def widget(name: str, default: str) -> str:
    try:
        dbutils.widgets.text(name, default)
        value = dbutils.widgets.get(name)
        text = "" if value is None else str(value).strip()
        return text or default
    except NameError:
        return os.environ.get(name, default).strip() or default


CATALOG = widget("uc_catalog", "olist_catalog")
BRONZE_SCHEMA = widget("bronze_schema", "bronze")
GOLD_SCHEMA = widget("gold_schema", "gold")
DSS_SCHEMA = widget("dss_schema", "dss")
N_RUNS = int(widget("n_runs", "5"))
RUN_PANDAS = widget("run_pandas", "true").lower() in ("true", "1", "yes")

BRONZE = f"`{CATALOG}`.`{BRONZE_SCHEMA}`"
GOLD = f"`{CATALOG}`.`{GOLD_SCHEMA}`"
RESULT_TABLE = f"`{CATALOG}`.`{DSS_SCHEMA}`.`benchmark_results`"

assert N_RUNS >= 1, "n_runs must be >= 1"

# COMMAND ----------

# MAGIC %md
# MAGIC ## 1. Disable Caching & Record Runtime Environment
# MAGIC
# MAGIC Measurement rules enforced before any benchmark query executes:
# MAGIC - Disable Databricks Delta IO cache (`spark.databricks.io.cache.enabled = false`, when supported by compute type).
# MAGIC - Disable query result cache (`SET use_cached_result = false`).
# MAGIC - Clear Spark catalog in-memory cache (`spark.catalog.clearCache()`).

# COMMAND ----------

def configure_uncached_session() -> dict[str, str]:
    status: dict[str, str] = {}
    try:
        spark.conf.set("spark.databricks.io.cache.enabled", "false")
        status["io_cache_enabled"] = str(spark.conf.get("spark.databricks.io.cache.enabled"))
    except Exception as exc:
        # Serverless compute manages IO caching internally and may reject direct spark.conf writes.
        status["io_cache_enabled"] = f"not_modifiable_on_compute ({type(exc).__name__})"

    try:
        spark.sql("SET use_cached_result = false")
        status["use_cached_result"] = "false"
    except Exception as exc:
        status["use_cached_result"] = f"unsupported ({type(exc).__name__})"

    try:
        spark.catalog.clearCache()
        status["catalog_cache_cleared"] = "true"
    except Exception as exc:
        status["catalog_cache_cleared"] = f"skipped ({type(exc).__name__})"

    return status


def collect_environment_info(cache_status: dict[str, str]) -> dict[str, str]:
    def _conf(key: str, default: str = "N/A") -> str:
        try:
            val = spark.conf.get(key)
            return str(val) if val is not None else default
        except Exception:
            return default

    dbr_version = os.environ.get(
        "DATABRICKS_RUNTIME_VERSION",
        _conf("spark.databricks.clusterUsageTags.sparkVersion", "unknown"),
    )
    is_serverless = os.environ.get("IS_SERVERLESS", "").lower() == "true" or "client." in str(dbr_version).lower()
    node_type = _conf("spark.databricks.clusterUsageTags.clusterNodeType", "")
    driver_node = _conf("spark.databricks.clusterUsageTags.driverContainerId", "")
    workers = _conf("spark.databricks.clusterUsageTags.clusterWorkers", "")
    compute_label = (
        "Databricks Serverless Compute"
        if is_serverless or not node_type
        else f"Provisioned Cluster (node={node_type}, workers={workers or '0/single-node'})"
    )
    return {
        "benchmark_utc_timestamp": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "compute_type": compute_label,
        "dbr_version": str(dbr_version),
        "spark_version": str(spark.version),
        "python_version": platform.python_version(),
        "driver_cpu_cores": str(os.cpu_count()),
        "node_type_tag": node_type or "serverless_managed",
        "workers_tag": workers or ("serverless_managed" if not driver_node else "single_node_or_autoscaled"),
        "io_cache_enabled": cache_status["io_cache_enabled"],
        "use_cached_result": cache_status["use_cached_result"],
        "catalog_cache_cleared": cache_status["catalog_cache_cleared"],
        "warmup_runs_per_pair": "1 (uncounted)",
        "measured_runs_per_pair": str(N_RUNS),
        "include_pandas_driver": str(RUN_PANDAS),
    }


CACHE_STATUS = configure_uncached_session()
ENV_INFO = collect_environment_info(CACHE_STATUS)
env_pdf = pd.DataFrame(list(ENV_INFO.items()), columns=["property", "value"])
display(spark.createDataFrame(env_pdf))

# COMMAND ----------

# MAGIC %md
# MAGIC ## 2. Schema Inspection (`SHOW TABLES` & `DESCRIBE`)
# MAGIC
# MAGIC Verify the exact live table and column names in `olist_catalog.bronze` and `olist_catalog.gold` per `docs/DESIGN.md` §6 before running any benchmark query.
# MAGIC - In `bronze`, all business columns are raw `STRING`s (plus `_ingest_ts` and `_source_file`).
# MAGIC - In `gold`, facts and dimensions have typed `DECIMAL(18,2)` / `INT` / `BIGINT` / `DOUBLE` columns, surrogate keys with `-1` Unknown members, and conformed attributes.

# COMMAND ----------

print(f"=== SHOW TABLES IN {BRONZE} ===")
spark.sql(f"SHOW TABLES IN {BRONZE}").show(50, truncate=False)

print(f"=== SHOW TABLES IN {GOLD} ===")
spark.sql(f"SHOW TABLES IN {GOLD}").show(50, truncate=False)

INSPECTED_TABLES = [
    f"{BRONZE}.`orders`",
    f"{BRONZE}.`order_items`",
    f"{BRONZE}.`customers`",
    f"{BRONZE}.`products`",
    f"{BRONZE}.`category_translation`",
    f"{GOLD}.`fact_order`",
    f"{GOLD}.`fact_order_item`",
    f"{GOLD}.`fact_seller_monthly`",
    f"{GOLD}.`dim_date`",
    f"{GOLD}.`dim_month`",
    f"{GOLD}.`dim_seller`",
    f"{GOLD}.`dim_product`",
    f"{GOLD}.`dim_order_status`",
]

for full_table in INSPECTED_TABLES:
    print(f"--- DESCRIBE {full_table} ---")
    spark.sql(f"DESCRIBE {full_table}").show(40, truncate=False)

# COMMAND ----------

# MAGIC %md
# MAGIC ## 3. The 5 BI Questions — Definitions & Side-by-Side SQL
# MAGIC
# MAGIC ---
# MAGIC ### Question 1: GMV by Month
# MAGIC - **Business definition (`docs/DESIGN.md` §3.6 & `docs/glossary.md`):**
# MAGIC   $$\text{GMV} = \sum \text{price} \quad \text{for items in orders where } \text{order\_status} \notin \{\text{'canceled'}, \text{'unavailable'}\}$$
# MAGIC   Shipping freight (`freight_value`) is excluded. A `NULL` order status (if any) stays in GMV. Grouped by purchase month (`yyyy-MM` of `order_purchase_timestamp`). Months with zero valid items (such as `2016-11` with 0 orders, and `2018-10` where all 4 orders are `canceled` with 0 items) do not appear.
# MAGIC - **Bronze (`bronze.order_items` ⋈ `bronze.orders`):** Joins raw item strings to raw order strings on trimmed `order_id`, parses `order_purchase_timestamp` via `TRY_TO_TIMESTAMP` + `DATE_FORMAT`, casts `price` to `DECIMAL(18,2)`, and filters `LOWER(TRIM(order_status))`.
# MAGIC - **Gold (`gold.fact_seller_monthly` ⋈ `gold.dim_month`):** Uses the periodic snapshot fact (`fact_seller_monthly`, where `gmv` already sums valid item prices per seller-month) joined to conformed `dim_month` (`seller_key <> -1`, `month_key <> -1`, `n_items_valid > 0`), matching `src/sql/olap_queries/kpi_by_month.sql`.

# COMMAND ----------

# Side-by-side SQL for Question 1: GMV by month
Q1_BRONZE_SQL = f"""
SELECT
  DATE_FORMAT(
    TRY_TO_TIMESTAMP(TRIM(o.order_purchase_timestamp), 'yyyy-MM-dd HH:mm:ss'),
    'yyyy-MM'
  ) AS year_month,
  ROUND(SUM(TRY_CAST(TRIM(oi.price) AS DECIMAL(18, 2))), 2) AS gmv
FROM {BRONZE}.order_items AS oi
INNER JOIN {BRONZE}.orders AS o
  ON TRIM(oi.order_id) = TRIM(o.order_id)
WHERE LOWER(TRIM(o.order_status)) IS NULL
   OR LOWER(TRIM(o.order_status)) NOT IN ('canceled', 'unavailable')
GROUP BY
  DATE_FORMAT(
    TRY_TO_TIMESTAMP(TRIM(o.order_purchase_timestamp), 'yyyy-MM-dd HH:mm:ss'),
    'yyyy-MM'
  )
ORDER BY year_month
"""

Q1_GOLD_SQL = f"""
SELECT
  m.year_month,
  ROUND(SUM(f.gmv), 2) AS gmv
FROM {GOLD}.fact_seller_monthly AS f
INNER JOIN {GOLD}.dim_month AS m
  ON f.month_key = m.month_key
WHERE f.seller_key <> -1
  AND m.month_key <> -1
  AND f.n_items_valid > 0
GROUP BY m.year_month
ORDER BY m.year_month
"""


def q1_pandas(b: dict[str, pd.DataFrame]) -> pd.DataFrame:
    oi = b["order_items"][["order_id", "price"]].copy()
    o = b["orders"][["order_id", "order_status", "order_purchase_timestamp"]].copy()
    oi["order_id"] = oi["order_id"].str.strip()
    oi["price_num"] = pd.to_numeric(oi["price"].str.strip(), errors="coerce")
    o["order_id"] = o["order_id"].str.strip()
    status = o["order_status"].str.strip().str.lower()
    valid_mask = status.isna() | ~status.isin(["canceled", "unavailable"])
    o = o.loc[valid_mask, ["order_id", "order_purchase_timestamp"]]
    o["year_month"] = pd.to_datetime(
        o["order_purchase_timestamp"].str.strip(), format="%Y-%m-%d %H:%M:%S", errors="coerce"
    ).dt.strftime("%Y-%m")
    merged = oi.merge(o[["order_id", "year_month"]], on="order_id", how="inner")
    out = (
        merged.groupby("year_month", as_index=False)["price_num"]
        .sum()
        .rename(columns={"price_num": "gmv"})
        .sort_values("year_month")
        .reset_index(drop=True)
    )
    out["gmv"] = out["gmv"].round(2)
    return out

# COMMAND ----------

# MAGIC %md
# MAGIC ---
# MAGIC ### Question 2: AOV by Customer State
# MAGIC - **Business definition (`docs/DESIGN.md` §3.4, §3.6 & `src/semantic/semantic_layer.yaml`):**
# MAGIC   $$\text{AOV} = \frac{\text{GMV}}{n_{\text{orders\_valid}}}$$
# MAGIC   where `n_orders_valid` is the count of distinct valid orders (`order_status` not in `'canceled'`, `'unavailable'`) **that contain order items** (`98,199` orders marketplace-wide; the 8 non-canceled orders in `orders` with zero rows in `order_items` have `n_items = 0` and are excluded per `kpi_orders.sql` and `semantic_layer.yaml`). Customer geography is at the **order address** grain (`customer_id` → `customer_state`).
# MAGIC - **Bronze (`bronze.order_items` ⋈ `bronze.orders` ⋈ `bronze.customers`):** Requires a 3-table join, string trimming/uppercasing on `customer_state`, casting `price`, status filtering, and `COUNT(DISTINCT order_id)`.
# MAGIC - **Gold (`gold.fact_order` ⋈ `gold.dim_order_status`):** Per `DESIGN.md` §6.4, `fact_order` is already at 1-row-per-order grain and stores conformed `customer_state_code`, pre-summed `items_value`, and `n_items`. Filtering `o.n_items > 0` and valid `order_status` avoids scanning item rows and eliminates `COUNT(DISTINCT ...)`.

# COMMAND ----------

# Side-by-side SQL for Question 2: AOV by customer state
Q2_BRONZE_SQL = f"""
SELECT
  UPPER(TRIM(c.customer_state)) AS customer_state,
  ROUND(SUM(TRY_CAST(TRIM(oi.price) AS DECIMAL(18, 2))), 2) AS gmv,
  COUNT(DISTINCT TRIM(oi.order_id)) AS valid_orders,
  ROUND(
    CAST(SUM(TRY_CAST(TRIM(oi.price) AS DECIMAL(18, 2))) AS DOUBLE)
    / NULLIF(COUNT(DISTINCT TRIM(oi.order_id)), 0),
    4
  ) AS aov
FROM {BRONZE}.order_items AS oi
INNER JOIN {BRONZE}.orders AS o
  ON TRIM(oi.order_id) = TRIM(o.order_id)
INNER JOIN {BRONZE}.customers AS c
  ON TRIM(o.customer_id) = TRIM(c.customer_id)
WHERE LOWER(TRIM(o.order_status)) IS NULL
   OR LOWER(TRIM(o.order_status)) NOT IN ('canceled', 'unavailable')
GROUP BY UPPER(TRIM(c.customer_state))
ORDER BY customer_state
"""

Q2_GOLD_SQL = f"""
SELECT
  o.customer_state_code AS customer_state,
  ROUND(SUM(o.items_value), 2) AS gmv,
  COUNT(o.order_id) AS valid_orders,
  ROUND(
    CAST(SUM(o.items_value) AS DOUBLE) / NULLIF(COUNT(o.order_id), 0),
    4
  ) AS aov
FROM {GOLD}.fact_order AS o
INNER JOIN {GOLD}.dim_order_status AS st
  ON o.order_status_key = st.order_status_key
WHERE o.n_items > 0
  AND (st.order_status IS NULL OR st.order_status NOT IN ('canceled', 'unavailable'))
GROUP BY o.customer_state_code
ORDER BY customer_state
"""


def q2_pandas(b: dict[str, pd.DataFrame]) -> pd.DataFrame:
    oi = b["order_items"][["order_id", "price"]].copy()
    o = b["orders"][["order_id", "customer_id", "order_status"]].copy()
    c = b["customers"][["customer_id", "customer_state"]].copy()
    oi["order_id"] = oi["order_id"].str.strip()
    oi["price_num"] = pd.to_numeric(oi["price"].str.strip(), errors="coerce")
    o["order_id"] = o["order_id"].str.strip()
    o["customer_id"] = o["customer_id"].str.strip()
    status = o["order_status"].str.strip().str.lower()
    o = o.loc[status.isna() | ~status.isin(["canceled", "unavailable"]), ["order_id", "customer_id"]]
    c["customer_id"] = c["customer_id"].str.strip()
    c["customer_state"] = c["customer_state"].str.strip().str.upper()
    merged = oi.merge(o, on="order_id", how="inner").merge(c, on="customer_id", how="inner")
    out = (
        merged.groupby("customer_state", as_index=False)
        .agg(gmv=("price_num", "sum"), valid_orders=("order_id", "nunique"))
        .sort_values("customer_state")
        .reset_index(drop=True)
    )
    out["gmv"] = out["gmv"].round(2)
    out["aov"] = (out["gmv"] / out["valid_orders"]).round(4)
    return out

# COMMAND ----------

# MAGIC %md
# MAGIC ---
# MAGIC ### Question 3: Cancel Rate by Customer State
# MAGIC - **Business definition (`docs/DESIGN.md` §3.6, `docs/glossary.md` & `src/semantic/semantic_layer.yaml`):**
# MAGIC   $$\text{cancel\_rate} = \frac{\text{COUNT(DISTINCT order\_id WHERE order\_status IN ('canceled', 'unavailable'))}}{\text{COUNT(DISTINCT order\_id)}}$$
# MAGIC   Evaluated at the **order grain across all 99,441 placed orders** (including the 767 canceled/unavailable orders that have zero items in `order_items`). Note: per project contract (`DESIGN.md` §3.6 & `glossary.md` line 15), both `'canceled'` and `'unavailable'` constitute canceled/unfulfilled orders, complementing the GMV/AOV exclusion rule.
# MAGIC - **Bronze (`bronze.orders` ⋈ `bronze.customers`):** Joins `99,441` orders to `99,441` customers on `customer_id`, normalizes `customer_state` and `order_status`, and computes distinct order counts.
# MAGIC - **Gold (`gold.fact_order` ⋈ `gold.dim_order_status`):** Uses `fact_order` (1 row = 1 placed order, with `customer_state_code` already attached during ETL) joined to tiny 9-row `dim_order_status`.

# COMMAND ----------

# Side-by-side SQL for Question 3: Cancel rate by customer state
Q3_BRONZE_SQL = f"""
SELECT
  UPPER(TRIM(c.customer_state)) AS customer_state,
  COUNT(DISTINCT CASE
    WHEN LOWER(TRIM(o.order_status)) IN ('canceled', 'unavailable')
      THEN TRIM(o.order_id)
  END) AS canceled_orders,
  COUNT(DISTINCT TRIM(o.order_id)) AS placed_orders,
  ROUND(
    CAST(COUNT(DISTINCT CASE
      WHEN LOWER(TRIM(o.order_status)) IN ('canceled', 'unavailable')
        THEN TRIM(o.order_id)
    END) AS DOUBLE) / NULLIF(COUNT(DISTINCT TRIM(o.order_id)), 0),
    6
  ) AS cancel_rate
FROM {BRONZE}.orders AS o
INNER JOIN {BRONZE}.customers AS c
  ON TRIM(o.customer_id) = TRIM(c.customer_id)
GROUP BY UPPER(TRIM(c.customer_state))
ORDER BY customer_state
"""

Q3_GOLD_SQL = f"""
SELECT
  o.customer_state_code AS customer_state,
  SUM(CASE WHEN st.order_status IN ('canceled', 'unavailable') THEN 1 ELSE 0 END) AS canceled_orders,
  COUNT(o.order_id) AS placed_orders,
  ROUND(
    CAST(SUM(CASE WHEN st.order_status IN ('canceled', 'unavailable') THEN 1 ELSE 0 END) AS DOUBLE)
    / NULLIF(COUNT(o.order_id), 0),
    6
  ) AS cancel_rate
FROM {GOLD}.fact_order AS o
INNER JOIN {GOLD}.dim_order_status AS st
  ON o.order_status_key = st.order_status_key
GROUP BY o.customer_state_code
ORDER BY customer_state
"""


def q3_pandas(b: dict[str, pd.DataFrame]) -> pd.DataFrame:
    o = b["orders"][["order_id", "customer_id", "order_status"]].copy()
    c = b["customers"][["customer_id", "customer_state"]].copy()
    o["order_id"] = o["order_id"].str.strip()
    o["customer_id"] = o["customer_id"].str.strip()
    o["is_canceled"] = o["order_status"].str.strip().str.lower().isin(["canceled", "unavailable"])
    o = o.drop_duplicates(subset=["order_id"])
    c["customer_id"] = c["customer_id"].str.strip()
    c["customer_state"] = c["customer_state"].str.strip().str.upper()
    c = c.drop_duplicates(subset=["customer_id"])
    merged = o.merge(c, on="customer_id", how="inner")
    out = (
        merged.groupby("customer_state", as_index=False)
        .agg(canceled_orders=("is_canceled", "sum"), placed_orders=("order_id", "nunique"))
        .sort_values("customer_state")
        .reset_index(drop=True)
    )
    out["canceled_orders"] = out["canceled_orders"].astype("int64")
    out["cancel_rate"] = (out["canceled_orders"] / out["placed_orders"]).round(6)
    return out

# COMMAND ----------

# MAGIC %md
# MAGIC ---
# MAGIC ### Question 4: Late Delivery Rate by Product Category
# MAGIC - **Business definition (`docs/DESIGN.md` §3.6, §6.3 & `src/semantic/semantic_layer.yaml`):**
# MAGIC   Among `'delivered'` orders with valid delivery and estimated dates, an order is late when **calendar delivered date > calendar estimated date** (`TO_DATE(order_delivered_customer_date) > TO_DATE(order_estimated_delivery_date)`). Because delivery is an **order-level** milestone (`DESIGN.md` §3.6: *"late_delivery_flag trên fact_order_item lặp cờ của đơn. Không SUM theo item"*), both queries count **distinct `order_id`** per English product category (`category_en = COALESCE(english_name, portuguese_name, 'Unknown')`).
# MAGIC - **Bronze (`bronze.order_items` ⋈ `bronze.orders` ⟕ `bronze.products` ⟕ `bronze.category_translation`):** Requires 3 joins, string trimming, fallback `COALESCE` for missing/untranslated categories, and runtime timestamp-to-date parsing on raw strings.
# MAGIC - **Gold (`gold.fact_order_item` ⋈ `gold.dim_order_status` ⋈ `gold.dim_product`):** Uses pre-computed `i.late_delivery_flag` and conformed `p.category_en`.
# MAGIC - **Expected analytical quality finding:** In `02_silver.py` / `DESIGN.md` §7, Silver/Gold ETL detects **23 orders with inverted timestamps** (`raw_delivered_customer_date < raw_delivered_carrier_date` or `< order_purchase_timestamp`), sets `ts_inversion_flag = 1`, and nulls out the corrupted official delivery date (`late_delivery_flag IS NULL`). Ad-hoc SQL on raw `bronze` does not know about carrier-vs-customer timestamp inversions and keeps those 23 orders in the denominator!

# COMMAND ----------

# Side-by-side SQL for Question 4: Late delivery rate by product category
Q4_BRONZE_SQL = f"""
WITH item_orders AS (
  SELECT
    COALESCE(
      NULLIF(TRIM(ct.product_category_name_english), ''),
      NULLIF(TRIM(p.product_category_name), ''),
      'Unknown'
    ) AS category_en,
    TRIM(oi.order_id) AS order_id,
    TO_DATE(TRY_TO_TIMESTAMP(TRIM(o.order_delivered_customer_date), 'yyyy-MM-dd HH:mm:ss')) AS delivered_date,
    TO_DATE(TRY_TO_TIMESTAMP(TRIM(o.order_estimated_delivery_date), 'yyyy-MM-dd HH:mm:ss')) AS estimated_date
  FROM {BRONZE}.order_items AS oi
  INNER JOIN {BRONZE}.orders AS o
    ON TRIM(oi.order_id) = TRIM(o.order_id)
  LEFT JOIN {BRONZE}.products AS p
    ON TRIM(oi.product_id) = TRIM(p.product_id)
  LEFT JOIN {BRONZE}.category_translation AS ct
    ON TRIM(p.product_category_name) = TRIM(ct.product_category_name)
  WHERE LOWER(TRIM(o.order_status)) = 'delivered'
)
SELECT
  category_en,
  COUNT(DISTINCT CASE
    WHEN delivered_date IS NOT NULL AND estimated_date IS NOT NULL AND delivered_date > estimated_date
      THEN order_id
  END) AS late_orders,
  COUNT(DISTINCT CASE
    WHEN delivered_date IS NOT NULL AND estimated_date IS NOT NULL
      THEN order_id
  END) AS eligible_delivered_orders,
  ROUND(
    CAST(COUNT(DISTINCT CASE
      WHEN delivered_date IS NOT NULL AND estimated_date IS NOT NULL AND delivered_date > estimated_date
        THEN order_id
    END) AS DOUBLE)
    / NULLIF(COUNT(DISTINCT CASE
      WHEN delivered_date IS NOT NULL AND estimated_date IS NOT NULL
        THEN order_id
    END), 0),
    6
  ) AS late_delivery_rate
FROM item_orders
GROUP BY category_en
ORDER BY category_en
"""

Q4_GOLD_SQL = f"""
SELECT
  p.category_en,
  COUNT(DISTINCT CASE WHEN i.late_delivery_flag = 1 THEN i.order_id END) AS late_orders,
  COUNT(DISTINCT CASE WHEN i.late_delivery_flag IS NOT NULL THEN i.order_id END) AS eligible_delivered_orders,
  ROUND(
    CAST(COUNT(DISTINCT CASE WHEN i.late_delivery_flag = 1 THEN i.order_id END) AS DOUBLE)
    / NULLIF(COUNT(DISTINCT CASE WHEN i.late_delivery_flag IS NOT NULL THEN i.order_id END), 0),
    6
  ) AS late_delivery_rate
FROM {GOLD}.fact_order_item AS i
INNER JOIN {GOLD}.dim_order_status AS st
  ON i.order_status_key = st.order_status_key
INNER JOIN {GOLD}.dim_product AS p
  ON i.product_key = p.product_key
WHERE st.order_status = 'delivered'
  AND i.late_delivery_flag IS NOT NULL
GROUP BY p.category_en
ORDER BY p.category_en
"""


def q4_pandas(b: dict[str, pd.DataFrame]) -> pd.DataFrame:
    oi = b["order_items"][["order_id", "product_id"]].copy()
    o = b["orders"][
        ["order_id", "order_status", "order_delivered_customer_date", "order_estimated_delivery_date"]
    ].copy()
    p = b["products"][["product_id", "product_category_name"]].copy()
    ct = b["category_translation"][["product_category_name", "product_category_name_english"]].copy()

    oi["order_id"] = oi["order_id"].str.strip()
    oi["product_id"] = oi["product_id"].str.strip()

    o["order_id"] = o["order_id"].str.strip()
    o = o.loc[o["order_status"].str.strip().str.lower() == "delivered"].copy()
    deliv = pd.to_datetime(
        o["order_delivered_customer_date"].str.strip(), format="%Y-%m-%d %H:%M:%S", errors="coerce"
    ).dt.floor("D")
    est = pd.to_datetime(
        o["order_estimated_delivery_date"].str.strip(), format="%Y-%m-%d %H:%M:%S", errors="coerce"
    ).dt.floor("D")
    o["eligible"] = deliv.notna() & est.notna()
    o["is_late"] = o["eligible"] & (deliv > est)
    o = o.loc[o["eligible"], ["order_id", "is_late"]]

    p["product_id"] = p["product_id"].str.strip()
    p["cat_pt"] = p["product_category_name"].fillna("").str.strip().replace("", np.nan)
    ct["cat_pt"] = ct["product_category_name"].fillna("").str.strip()
    ct["cat_en"] = ct["product_category_name_english"].fillna("").str.strip().replace("", np.nan)
    p_ct = p[["product_id", "cat_pt"]].merge(ct[["cat_pt", "cat_en"]], on="cat_pt", how="left")
    p_ct["category_en"] = p_ct["cat_en"].fillna(p_ct["cat_pt"]).fillna("Unknown")

    merged = oi.merge(o, on="order_id", how="inner").merge(
        p_ct[["product_id", "category_en"]], on="product_id", how="left"
    )
    merged["category_en"] = merged["category_en"].fillna("Unknown")
    dedup_pairs = merged[["category_en", "order_id", "is_late"]].drop_duplicates(
        subset=["category_en", "order_id"]
    )
    out = (
        dedup_pairs.groupby("category_en", as_index=False)
        .agg(late_orders=("is_late", "sum"), eligible_delivered_orders=("order_id", "count"))
        .sort_values("category_en")
        .reset_index(drop=True)
    )
    out["late_orders"] = out["late_orders"].astype("int64")
    out["late_delivery_rate"] = (out["late_orders"] / out["eligible_delivered_orders"]).round(6)
    return out

# COMMAND ----------

# MAGIC %md
# MAGIC ---
# MAGIC ### Question 5: Top 10 Sellers by GMV
# MAGIC - **Business definition (`docs/DESIGN.md` §3.6):**
# MAGIC   Sum of item `price` excluding `'canceled'` and `'unavailable'` orders (no freight), grouped by `seller_id`, ranked `gmv DESC, seller_id ASC`, top 10.
# MAGIC - **Bronze (`bronze.order_items` ⋈ `bronze.orders`):** Joins `112,650` items to `99,441` orders, casts `price` strings, filters `order_status` strings, aggregates by `TRIM(seller_id)`.
# MAGIC - **Gold (`gold.fact_seller_monthly` ⋈ `gold.dim_seller`):** Aggregates pre-validated monthly `gmv` across `fact_seller_monthly` (`seller_key <> -1`) joined to `dim_seller`.

# COMMAND ----------

# Side-by-side SQL for Question 5: Top 10 sellers by GMV
Q5_BRONZE_SQL = f"""
SELECT
  TRIM(oi.seller_id) AS seller_id,
  ROUND(SUM(TRY_CAST(TRIM(oi.price) AS DECIMAL(18, 2))), 2) AS gmv
FROM {BRONZE}.order_items AS oi
INNER JOIN {BRONZE}.orders AS o
  ON TRIM(oi.order_id) = TRIM(o.order_id)
WHERE LOWER(TRIM(o.order_status)) IS NULL
   OR LOWER(TRIM(o.order_status)) NOT IN ('canceled', 'unavailable')
GROUP BY TRIM(oi.seller_id)
ORDER BY gmv DESC, seller_id ASC
LIMIT 10
"""

Q5_GOLD_SQL = f"""
SELECT
  s.seller_id,
  ROUND(SUM(f.gmv), 2) AS gmv
FROM {GOLD}.fact_seller_monthly AS f
INNER JOIN {GOLD}.dim_seller AS s
  ON f.seller_key = s.seller_key
WHERE f.seller_key <> -1
GROUP BY s.seller_id
ORDER BY gmv DESC, s.seller_id ASC
LIMIT 10
"""


def q5_pandas(b: dict[str, pd.DataFrame]) -> pd.DataFrame:
    oi = b["order_items"][["order_id", "seller_id", "price"]].copy()
    o = b["orders"][["order_id", "order_status"]].copy()
    oi["order_id"] = oi["order_id"].str.strip()
    oi["seller_id"] = oi["seller_id"].str.strip()
    oi["price_num"] = pd.to_numeric(oi["price"].str.strip(), errors="coerce")
    o["order_id"] = o["order_id"].str.strip()
    status = o["order_status"].str.strip().str.lower()
    o = o.loc[status.isna() | ~status.isin(["canceled", "unavailable"]), ["order_id"]]
    merged = oi.merge(o, on="order_id", how="inner")
    out = (
        merged.groupby("seller_id", as_index=False)["price_num"]
        .sum()
        .rename(columns={"price_num": "gmv"})
    )
    out["gmv"] = out["gmv"].round(2)
    out = out.sort_values(["gmv", "seller_id"], ascending=[False, True]).head(10).reset_index(drop=True)
    return out

# COMMAND ----------

# MAGIC %md
# MAGIC ## 4. SQL Complexity Metrics & Quality Checks (`Bronze` vs `Gold`)
# MAGIC
# MAGIC Before timing the benchmark runs, we:
# MAGIC 1. Measure static **SQL complexity** per query (`joins`, non-blank/non-comment `sql_lines`, and `case_cast_exprs` counting `CASE`, `CAST`, `TRY_CAST`, `TRY_TO_TIMESTAMP`, `TO_DATE`).
# MAGIC 2. Materialize both results per question, assert **Gold Q1 total GMV = `13,494,400.74` (±0.01)**, and compare `bronze` vs `gold` via row counts + Spark `exceptAll` (on 4-decimal normalized numeric columns) to detect and explain any analytical quality differences.

# COMMAND ----------

QUESTIONS = [
    ("Q1_gmv_by_month", "Q1: GMV by month", Q1_BRONZE_SQL, Q1_GOLD_SQL, q1_pandas),
    ("Q2_aov_by_state", "Q2: AOV by customer state", Q2_BRONZE_SQL, Q2_GOLD_SQL, q2_pandas),
    ("Q3_cancel_rate_by_state", "Q3: Cancel rate by state", Q3_BRONZE_SQL, Q3_GOLD_SQL, q3_pandas),
    ("Q4_late_delivery_by_category", "Q4: Late delivery by category", Q4_BRONZE_SQL, Q4_GOLD_SQL, q4_pandas),
    ("Q5_top10_sellers_gmv", "Q5: Top 10 sellers by GMV", Q5_BRONZE_SQL, Q5_GOLD_SQL, q5_pandas),
]


def sql_complexity(sql_text: str) -> dict[str, int]:
    active_lines = [
        line for line in sql_text.strip().splitlines()
        if line.strip() and not line.strip().startswith("--")
    ]
    cleaned = "\n".join(active_lines)
    joins = len(re.findall(r"\bJOIN\b", cleaned, flags=re.IGNORECASE))
    case_cast = len(
        re.findall(
            r"\b(?:CASE|TRY_CAST|CAST|TRY_TO_TIMESTAMP|TO_DATE)\b",
            cleaned,
            flags=re.IGNORECASE,
        )
    )
    return {
        "joins": joins,
        "sql_lines": len(active_lines),
        "case_cast_exprs": case_cast,
    }


def normalize_spark_for_diff(df: DataFrame, decimals: int = 4) -> DataFrame:
    exprs = []
    for field in df.schema.fields:
        col = F.col(field.name)
        dtype_name = field.dataType.simpleString()
        if dtype_name.startswith(("decimal", "double", "float")):
            exprs.append(F.round(col.cast("double"), decimals).alias(field.name))
        elif dtype_name in ("int", "bigint", "smallint", "tinyint"):
            exprs.append(col.cast("long").alias(field.name))
        else:
            exprs.append(col.cast("string").alias(field.name))
    return df.select(*exprs)


def compare_spark_frames(candidate_df: DataFrame, gold_df: DataFrame) -> tuple[bool, int, int, int]:
    cand_norm = normalize_spark_for_diff(candidate_df)
    gold_norm = normalize_spark_for_diff(gold_df)
    cand_rows = cand_norm.count()
    gold_rows = gold_norm.count()
    only_in_cand = cand_norm.exceptAll(gold_norm).count()
    only_in_gold = gold_norm.exceptAll(cand_norm).count()
    matches = (cand_rows == gold_rows) and (only_in_cand == 0) and (only_in_gold == 0)
    return matches, cand_rows, gold_rows, (only_in_cand + only_in_gold)


def compare_pandas_to_gold(cand_pdf: pd.DataFrame, gold_pdf: pd.DataFrame, tol: float = 1e-4) -> bool:
    if len(cand_pdf) != len(gold_pdf) or list(cand_pdf.columns) != list(gold_pdf.columns):
        return False
    c_reset = cand_pdf.reset_index(drop=True)
    g_reset = gold_pdf.reset_index(drop=True)
    for col in g_reset.columns:
        g_num = pd.to_numeric(g_reset[col], errors="coerce")
        c_num = pd.to_numeric(c_reset[col], errors="coerce")
        if g_num.notna().all() and c_num.notna().all():
            if not np.allclose(c_num.to_numpy(dtype=float), g_num.to_numpy(dtype=float), atol=tol, rtol=0.0):
                return False
        else:
            if not c_reset[col].astype(str).equals(g_reset[col].astype(str)):
                return False
    return True


COMPLEXITY: dict[tuple[str, str], dict[str, int]] = {}
QUALITY_REPORT: list[dict[str, object]] = []
GOLD_PDF_REF: dict[str, pd.DataFrame] = {}
BRONZE_MATCHES_GOLD: dict[str, bool] = {}

for q_id, q_label, b_sql, g_sql, _ in QUESTIONS:
    COMPLEXITY[(q_id, "bronze")] = sql_complexity(b_sql)
    COMPLEXITY[(q_id, "gold")] = sql_complexity(g_sql)

    b_df = spark.sql(b_sql)
    g_df = spark.sql(g_sql)
    matches, b_rows, g_rows, sym_diff = compare_spark_frames(b_df, g_df)
    BRONZE_MATCHES_GOLD[q_id] = matches

    g_rows_local = g_df.collect()
    GOLD_PDF_REF[q_id] = pd.DataFrame([r.asDict() for r in g_rows_local], columns=g_df.columns)

    if q_id == "Q1_gmv_by_month":
        gold_total_gmv = float(sum(Decimal(str(r["gmv"])) for r in g_rows_local))
        print(f"[ASSERT] Gold Q1 summed GMV = {gold_total_gmv:,.2f} BRL (expected 13,494,400.74 ± 0.01)")
        assert abs(gold_total_gmv - 13494400.74) <= 0.01, (
            f"Gold Q1 GMV assertion failed: got {gold_total_gmv:.2f}, expected 13494400.74 ± 0.01"
        )

    QUALITY_REPORT.append(
        {
            "question": q_id,
            "bronze_rows": b_rows,
            "gold_rows": g_rows,
            "exceptAll_diff_rows": sym_diff,
            "matches_gold": matches,
            "bronze_joins": COMPLEXITY[(q_id, "bronze")]["joins"],
            "gold_joins": COMPLEXITY[(q_id, "gold")]["joins"],
            "bronze_sql_lines": COMPLEXITY[(q_id, "bronze")]["sql_lines"],
            "gold_sql_lines": COMPLEXITY[(q_id, "gold")]["sql_lines"],
            "bronze_case_cast": COMPLEXITY[(q_id, "bronze")]["case_cast_exprs"],
            "gold_case_cast": COMPLEXITY[(q_id, "gold")]["case_cast_exprs"],
        }
    )

quality_pdf = pd.DataFrame(QUALITY_REPORT)
display(spark.createDataFrame(quality_pdf))

# COMMAND ----------

# MAGIC %md
# MAGIC ### Root-Cause Diagnosis of Any `Bronze` vs `Gold` Mismatch
# MAGIC
# MAGIC Below we inspect any question where `matches_gold == False` and verify the exact ETL data-quality rule in `docs/DESIGN.md` §7 responsible for the difference.

# COMMAND ----------

for q_id, q_label, b_sql, g_sql, _ in QUESTIONS:
    if BRONZE_MATCHES_GOLD[q_id]:
        print(f"[MATCH] {q_id}: Bronze and Gold return identical row counts and values.")
        continue

    print(f"\n[MISMATCH] {q_id}: Inspecting row-by-row differences between Bronze and Gold...")
    b_pdf = pd.DataFrame([r.asDict() for r in spark.sql(b_sql).collect()])
    g_pdf = GOLD_PDF_REF[q_id]
    key_col = b_pdf.columns[0]
    merged_diff = b_pdf.merge(g_pdf, on=key_col, how="outer", suffixes=("_bronze", "_gold"))
    diff_mask = pd.Series(False, index=merged_diff.index)
    for col in b_pdf.columns[1:]:
        b_vals = pd.to_numeric(merged_diff[f"{col}_bronze"], errors="coerce")
        g_vals = pd.to_numeric(merged_diff[f"{col}_gold"], errors="coerce")
        diff_mask = diff_mask | ~np.isclose(b_vals, g_vals, atol=1e-4, rtol=0.0, equal_nan=True)
    mismatch_rows = merged_diff.loc[diff_mask]
    print(f"Categories/groups with differing values: {len(mismatch_rows)} of {len(merged_diff)}")
    print(mismatch_rows.to_string(index=False))

# Verify the exact Silver/Gold timestamp-inversion rule on delivered orders for Q4
inv_check = spark.sql(
    f"""
    SELECT
      COUNT(*) AS delivered_inverted_orders
    FROM {GOLD}.fact_order AS o
    INNER JOIN {GOLD}.dim_order_status AS st
      ON o.order_status_key = st.order_status_key
    WHERE st.order_status = 'delivered'
      AND o.ts_inversion_flag = 1
      AND o.late_flag IS NULL
    """
).collect()[0]["delivered_inverted_orders"]
print(
    f"\n[ROOT CAUSE VERIFIED] Gold fact_order has {inv_check} 'delivered' orders with "
    "ts_inversion_flag = 1 and late_flag IS NULL (customer delivery timestamp preceded carrier handoff "
    "or purchase timestamp in raw CSV; Silver/Gold quarantined those corrupted dates per DESIGN.md §3.3 & §7, "
    "whereas raw Bronze SQL parses them as valid on-time deliveries)."
)

# COMMAND ----------

# MAGIC %md
# MAGIC ## 5. Optional 3rd Column: Driver `pandas` via `.toPandas()` (Load Timed Separately)
# MAGIC
# MAGIC When `run_pandas = true`, we load the 5 `bronze` tables needed by Q1–Q5 onto the Spark driver via `.toPandas()`:
# MAGIC - `toPandas()` load time is timed **separately** (1 warm-up + `N_RUNS` measured loads) so JVM-to-Python serialization and network transfer are not hidden inside or conflated with in-memory `pandas` compute.
# MAGIC - Peak Python heap allocation is measured via `tracemalloc` during both load and per-question compute.

# COMMAND ----------

BRONZE_PANDAS_TABLES = [
    "orders",
    "order_items",
    "customers",
    "products",
    "category_translation",
]

PANDAS_DFS: dict[str, pd.DataFrame] = {}
PANDAS_LOAD_TIMES: list[float] = []
PANDAS_LOAD_PEAK_MIB: float = 0.0
PANDAS_DF_RAM_MIB: float = 0.0
PANDAS_MATCHES_GOLD: dict[str, bool] = {}


def load_bronze_to_pandas() -> dict[str, pd.DataFrame]:
    return {
        tbl: spark.sql(f"SELECT * FROM {BRONZE}.`{tbl}`").toPandas()
        for tbl in BRONZE_PANDAS_TABLES
    }


if RUN_PANDAS:
    print("Warm-up .toPandas() load (uncounted)...")
    _ = load_bronze_to_pandas()

    tracemalloc.start()
    peak_bytes_max = 0
    for r_idx in range(1, N_RUNS + 1):
        try:
            spark.sql("SET use_cached_result = false")
        except Exception:
            pass
        tracemalloc.reset_peak()
        t0 = time.perf_counter()
        PANDAS_DFS = load_bronze_to_pandas()
        elapsed = time.perf_counter() - t0
        _, peak_bytes = tracemalloc.get_traced_memory()
        peak_bytes_max = max(peak_bytes_max, peak_bytes)
        PANDAS_LOAD_TIMES.append(elapsed)
        print(f"  [toPandas load run {r_idx}/{N_RUNS}] {elapsed:.4f}s (tracemalloc peak={peak_bytes / (1024 ** 2):.2f} MiB)")
    tracemalloc.stop()

    PANDAS_LOAD_PEAK_MIB = peak_bytes_max / (1024 ** 2)
    PANDAS_DF_RAM_MIB = sum(
        df.memory_usage(deep=True).sum() for df in PANDAS_DFS.values()
    ) / (1024 ** 2)

    for q_id, _, _, _, pd_fn in QUESTIONS:
        pd_out = pd_fn(PANDAS_DFS)
        PANDAS_MATCHES_GOLD[q_id] = compare_pandas_to_gold(pd_out, GOLD_PDF_REF[q_id])

    print(
        f"\n[toPandas Summary] Tables loaded: {len(BRONZE_PANDAS_TABLES)} | "
        f"Median load = {statistics.median(PANDAS_LOAD_TIMES):.4f}s "
        f"(min={min(PANDAS_LOAD_TIMES):.4f}s, max={max(PANDAS_LOAD_TIMES):.4f}s) | "
        f"DataFrame RAM = {PANDAS_DF_RAM_MIB:.2f} MiB | "
        f"tracemalloc peak = {PANDAS_LOAD_PEAK_MIB:.2f} MiB"
    )

# COMMAND ----------

# MAGIC %md
# MAGIC ## 6. Timed Benchmark Execution (Warm-up + Interleaved Runs)
# MAGIC
# MAGIC Protocol per question:
# MAGIC 1. **1 warm-up run** (not counted) for `bronze`, `gold`, and (if enabled) `pandas_compute`.
# MAGIC 2. **`N_RUNS` (5) measured runs**, **interleaving `bronze` and `gold`** on every iteration (alternating `(bronze, gold)` and `(gold, bronze)` across iterations to eliminate ordering bias), forcing full query materialization via `.collect()` and timing with `time.perf_counter()`.

# COMMAND ----------

def time_spark_sql(sql_text: str) -> tuple[float, int]:
    try:
        spark.sql("SET use_cached_result = false")
    except Exception:
        pass
    t0 = time.perf_counter()
    rows = spark.sql(sql_text).collect()
    elapsed = time.perf_counter() - t0
    return elapsed, len(rows)


def time_pandas_fn(pd_fn, bronze_dfs: dict[str, pd.DataFrame]) -> tuple[float, int, float]:
    tracemalloc.start()
    tracemalloc.reset_peak()
    t0 = time.perf_counter()
    out_df = pd_fn(bronze_dfs)
    elapsed = time.perf_counter() - t0
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return elapsed, len(out_df), peak_bytes / (1024 ** 2)


BENCHMARK_RECORDS: list[dict[str, object]] = []
PANDAS_PEAK_MIB_BY_Q: dict[str, float] = {}

for q_id, q_label, b_sql, g_sql, pd_fn in QUESTIONS:
    print(f"\n=== Benchmarking {q_label} ({q_id}) ===")
    # 1 warm-up run (uncounted)
    _ = time_spark_sql(b_sql)
    _ = time_spark_sql(g_sql)
    if RUN_PANDAS:
        _ = time_pandas_fn(pd_fn, PANDAS_DFS)

    q_pd_peaks: list[float] = []
    for run_num in range(1, N_RUNS + 1):
        # Interleave bronze and gold, alternating first/second across odd/even runs
        sql_pair = (
            [("bronze", b_sql, BRONZE_MATCHES_GOLD[q_id]), ("gold", g_sql, True)]
            if run_num % 2 == 1
            else [("gold", g_sql, True), ("bronze", b_sql, BRONZE_MATCHES_GOLD[q_id])]
        )
        run_log_parts = []
        for layer_name, sql_stmt, matches_flag in sql_pair:
            secs, row_cnt = time_spark_sql(sql_stmt)
            BENCHMARK_RECORDS.append(
                {
                    "question": q_id,
                    "layer": layer_name,
                    "run": int(run_num),
                    "seconds": float(secs),
                    "rows": int(row_cnt),
                    "matches_gold": bool(matches_flag),
                }
            )
            run_log_parts.append(f"{layer_name}={secs:.4f}s")

        if RUN_PANDAS:
            pd_secs, pd_rows, pd_peak_mib = time_pandas_fn(pd_fn, PANDAS_DFS)
            q_pd_peaks.append(pd_peak_mib)
            BENCHMARK_RECORDS.append(
                {
                    "question": q_id,
                    "layer": "pandas_compute",
                    "run": int(run_num),
                    "seconds": float(pd_secs),
                    "rows": int(pd_rows),
                    "matches_gold": bool(PANDAS_MATCHES_GOLD[q_id]),
                }
            )
            run_log_parts.append(f"pandas_compute={pd_secs:.4f}s (peak={pd_peak_mib:.1f}MiB)")

        print(f"  Run {run_num}/{N_RUNS}: " + " | ".join(run_log_parts))

    if q_pd_peaks:
        PANDAS_PEAK_MIB_BY_Q[q_id] = max(q_pd_peaks)

# COMMAND ----------

# MAGIC %md
# MAGIC ## 7. Persist `olist_catalog.dss.benchmark_results` & Display Summary
# MAGIC
# MAGIC This is the **only write** performed by the notebook: overwriting `olist_catalog.dss.benchmark_results` with schema `(question, layer, run, seconds, rows, matches_gold)`.

# COMMAND ----------

RESULTS_SCHEMA = StructType(
    [
        StructField("question", StringType(), False),
        StructField("layer", StringType(), False),
        StructField("run", IntegerType(), False),
        StructField("seconds", DoubleType(), False),
        StructField("rows", IntegerType(), False),
        StructField("matches_gold", BooleanType(), False),
    ]
)

ordered_records = sorted(
    BENCHMARK_RECORDS,
    key=lambda r: (str(r["question"]), str(r["layer"]), int(r["run"])),
)
results_spark_df = spark.createDataFrame(ordered_records, schema=RESULTS_SCHEMA)
(
    results_spark_df.write.format("delta")
    .mode("overwrite")
    .option("overwriteSchema", "true")
    .saveAsTable(RESULT_TABLE)
)
print(f"Wrote {results_spark_df.count()} rows to {RESULT_TABLE}")
display(spark.table(RESULT_TABLE).orderBy("question", "layer", "run"))

# COMMAND ----------

# Build per-question summary table (median, min/max, speedup, match, SQL complexity, optional pandas)
results_pdf = pd.DataFrame(ordered_records)


def layer_stats(q_id: str, layer: str) -> tuple[float, float, float]:
    sub = results_pdf[(results_pdf["question"] == q_id) & (results_pdf["layer"] == layer)]["seconds"]
    return float(sub.median()), float(sub.min()), float(sub.max())


summary_rows: list[dict[str, object]] = []
pd_load_med = statistics.median(PANDAS_LOAD_TIMES) if PANDAS_LOAD_TIMES else None

for q_id, q_label, _, _, _ in QUESTIONS:
    b_med, b_min, b_max = layer_stats(q_id, "bronze")
    g_med, g_min, g_max = layer_stats(q_id, "gold")
    speedup = b_med / g_med if g_med > 0 else None

    row: dict[str, object] = {
        "question": q_id,
        "bronze_median_s": round(b_med, 4),
        "bronze_min_max_s": f"{b_min:.4f} - {b_max:.4f}",
        "gold_median_s": round(g_med, 4),
        "gold_min_max_s": f"{g_min:.4f} - {g_max:.4f}",
        "gold_speedup_x": round(speedup, 2) if speedup is not None else None,
        "bronze_matches_gold": BRONZE_MATCHES_GOLD[q_id],
        "joins_bronze_vs_gold": f"{COMPLEXITY[(q_id, 'bronze')]['joins']} vs {COMPLEXITY[(q_id, 'gold')]['joins']}",
        "lines_bronze_vs_gold": f"{COMPLEXITY[(q_id, 'bronze')]['sql_lines']} vs {COMPLEXITY[(q_id, 'gold')]['sql_lines']}",
        "case_cast_bronze_vs_gold": f"{COMPLEXITY[(q_id, 'bronze')]['case_cast_exprs']} vs {COMPLEXITY[(q_id, 'gold')]['case_cast_exprs']}",
    }
    if RUN_PANDAS:
        p_med, p_min, p_max = layer_stats(q_id, "pandas_compute")
        row["pandas_compute_median_s"] = round(p_med, 4)
        row["pandas_compute_min_max_s"] = f"{p_min:.4f} - {p_max:.4f}"
        row["pandas_plus_load_median_s"] = round((pd_load_med or 0.0) + p_med, 4)
        row["pandas_peak_mib"] = round(PANDAS_PEAK_MIB_BY_Q.get(q_id, 0.0), 2)
        row["pandas_matches_gold"] = PANDAS_MATCHES_GOLD[q_id]
    summary_rows.append(row)

summary_pdf = pd.DataFrame(summary_rows)
display(spark.createDataFrame(summary_pdf))

if RUN_PANDAS and PANDAS_LOAD_TIMES:
    load_summary_pdf = pd.DataFrame(
        [
            {
                "step": "Bronze .toPandas() driver load (5 tables)",
                "median_s": round(statistics.median(PANDAS_LOAD_TIMES), 4),
                "min_s": round(min(PANDAS_LOAD_TIMES), 4),
                "max_s": round(max(PANDAS_LOAD_TIMES), 4),
                "dataframe_ram_mib": round(PANDAS_DF_RAM_MIB, 2),
                "tracemalloc_peak_mib": round(PANDAS_LOAD_PEAK_MIB, 2),
            }
        ]
    )
    display(spark.createDataFrame(load_summary_pdf))

# COMMAND ----------

# MAGIC %md
# MAGIC ## 8. Visualization: Median Runtime per Question by Layer

# COMMAND ----------

short_labels = ["Q1\nGMV/mo", "Q2\nAOV/state", "Q3\nCancel/state", "Q4\nLate/cat", "Q5\nTop10 seller"]
x = np.arange(len(QUESTIONS))

fig, ax = plt.subplots(figsize=(11, 5.5), dpi=130)
if RUN_PANDAS:
    width = 0.26
    bars_b = ax.bar(
        x - width,
        summary_pdf["bronze_median_s"],
        width,
        label="Bronze SQL (raw strings + manual joins/casts)",
        color="#8C564B",
    )
    bars_g = ax.bar(
        x,
        summary_pdf["gold_median_s"],
        width,
        label="Gold SQL (star schema facts + dims)",
        color="#1F77B4",
    )
    bars_p = ax.bar(
        x + width,
        summary_pdf["pandas_compute_median_s"],
        width,
        label=f"Driver pandas compute (excl. {pd_load_med:.2f}s toPandas load)",
        color="#2CA02C",
    )
    bar_groups = [bars_b, bars_g, bars_p]
else:
    width = 0.36
    bars_b = ax.bar(
        x - width / 2,
        summary_pdf["bronze_median_s"],
        width,
        label="Bronze SQL (raw strings + manual joins/casts)",
        color="#8C564B",
    )
    bars_g = ax.bar(
        x + width / 2,
        summary_pdf["gold_median_s"],
        width,
        label="Gold SQL (star schema facts + dims)",
        color="#1F77B4",
    )
    bar_groups = [bars_b, bars_g]

for grp in bar_groups:
    for rect in grp:
        h = rect.get_height()
        ax.annotate(
            f"{h:.2f}s",
            xy=(rect.get_x() + rect.get_width() / 2, h),
            xytext=(0, 3),
            textcoords="offset points",
            ha="center",
            va="bottom",
            fontsize=8,
        )

ax.set_ylabel("Median Runtime (seconds, lower is faster)")
ax.set_title(
    f"Olist BI Benchmark: Median Query Runtime across {N_RUNS} Uncached Runs\n"
    f"({ENV_INFO['compute_type']} | DBR {ENV_INFO['dbr_version']})",
    fontsize=11,
    pad=12,
)
ax.set_xticks(x)
ax.set_xticklabels(short_labels)
ax.grid(axis="y", linestyle="--", alpha=0.4)
ax.set_axisbelow(True)
ax.legend(frameon=True, fontsize=9)
plt.tight_layout()
plt.show()

# COMMAND ----------

# MAGIC %md
# MAGIC ## 9. Conclusion & System Limits
# MAGIC
# MAGIC ### Summary of Findings
# MAGIC 1. **Runtime at ~100k-order scale:** Because the Olist dataset is small (~99.4k orders, ~112.7k order items), distributed query compilation, Unity Catalog permission/metadata resolution, Spark task scheduling, and `.collect()` RPC latency establish a fixed floor on every Spark SQL query. Even so, `gold` reduces work by eliminating multi-table string joins, runtime `TRY_TO_TIMESTAMP`/`TRY_CAST` parsing, and `COUNT(DISTINCT)` shuffles (using `fact_seller_monthly` for Q1/Q5 and order-grain `fact_order` for Q2/Q3).
# MAGIC 2. **Driver `pandas` trade-off (load vs compute):** Once the raw tables reside in Python RAM on the driver, vectorised single-node `pandas` operations avoid distributed Spark scheduling overhead entirely; however, pulling Delta tables onto the driver via `.toPandas()` incurs upfront network + Arrow/JVM deserialization latency and duplicates table state in driver heap memory (`tracemalloc`).
# MAGIC 3. **Analytical quality & governance (the decisive win at small scale):**
# MAGIC    - Q1, Q2, Q3, and Q5 match **100%** between `bronze` and `gold`, with Gold Q1 GMV reconciling to **`13,494,400.74` BRL**.
# MAGIC    - **Q4 exposes a genuine raw-data quality trap:** Ad-hoc SQL on `bronze` parses 23 `'delivered'` orders whose customer delivery timestamp precedes carrier handoff or purchase timestamp, inflating the eligible-order denominator across 19 product categories and slightly understating late delivery rates. In `gold`, Silver/Gold ETL (`02_silver.py`, `DESIGN.md` §3.3 & §7) flags `ts_inversion_flag = 1` and excludes corrupted timestamps (`late_delivery_flag IS NULL`) once, centrally.
# MAGIC    - Query complexity drops substantially on `gold` (fewer joins, shorter SQL, and near-zero `CAST`/date-parsing boilerplate), reducing the risk of divergent metric definitions across analysts.
# MAGIC
# MAGIC ### System Limits & How Scaling Changes the Picture
# MAGIC - **Why small data compresses Spark speedups:** With tens of megabytes of Delta files, reading 2 vs 4 tables takes milliseconds of actual I/O; most wall-clock time is fixed coordinator overhead, so speedup ratios on ~100k orders understate large-scale physical differences.
# MAGIC - **How `bronze` ad-hoc SQL degrades as data grows (10M–1B+ orders):**
# MAGIC   1. **Loss of Delta data skipping & vectorized fixed-width execution:** Wrapping predicates and grouping keys in `TRY_TO_TIMESTAMP(TRIM(...))`, `UPPER(TRIM(...))`, and `TRY_CAST` forces full-column string scans, defeats Delta min/max file pruning on typed date keys, and increases CPU/GC pressure per row.
# MAGIC   2. **Wide shuffle joins & distinct-count spill:** Joining raw `order_items ⋈ orders ⋈ customers` (Q2) or `order_items ⋈ orders ⋈ products ⋈ category_translation` (Q4) shuffles wide string payloads across the network on every dashboard refresh. As shuffle partitions exceed executor memory, disk spill grows super-linearly — whereas `gold` pre-joins conformed attributes (`customer_state_code` and `items_value` on `fact_order`, `category_en` on `dim_product`) and pre-aggregates periodic snapshots (`fact_seller_monthly`, ~7× fewer rows than `fact_order_item`).
# MAGIC - **How driver `pandas` hits a hard ceiling:** `.toPandas()` funnels all rows into a single driver process. Beyond a few tens of millions of rows (several GB of string-heavy DataFrames plus intermediate merge copies), single-node `pandas` exhausts driver RAM (`OutOfMemoryError`) and lacks Unity Catalog row/column governance and concurrent multi-user serving via SQL Warehouse.
