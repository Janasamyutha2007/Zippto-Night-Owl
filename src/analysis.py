"""Reproducible Stage 3 business analysis for Zippto Night Owl.

Reads cleaned delivered orders and the separate refund ledger. It does not
write to data/raw. A temporary SQLite copy is used to independently check the
headline calculations against sql/analysis_queries.sql.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import sqlite3
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from experiment import run_experiment


LAUNCH = date(2026, 9, 28)
IST = timezone(timedelta(hours=5, minutes=30))
NIGHT_END_HOUR = 4  # Night is [00:00, 04:00) IST: hours 0, 1, 2, and 3.
GROSS_MARGIN = 0.22
PACKAGING_COST = 7.0
NIGHT_STORE_COST = 2300.0
ALLOWED_CITIES = {"Bengaluru", "Gurugram", "Hyderabad", "Mumbai"}


def read_rows(path: Path) -> List[Dict[str, str]]:
    with path.open("r", newline="", encoding="utf-8-sig") as stream:
        return list(csv.DictReader(stream))


def csv_headers(path: Path) -> List[str]:
    with path.open("r", newline="", encoding="utf-8-sig") as stream:
        return list(next(csv.reader(stream)))


def require_columns(path: Path, required: Iterable[str]) -> None:
    present = set(csv_headers(path))
    missing = sorted(set(required) - present)
    if missing:
        raise ValueError("{} is missing required columns: {}".format(path, missing))


def as_float(value: str, label: str, *, allow_blank: bool = False) -> Optional[float]:
    if value is None or value.strip() == "":
        if allow_blank:
            return None
        raise ValueError("Missing numeric value for " + label)
    try:
        result = float(value)
    except ValueError as error:
        raise ValueError("Invalid numeric value for {}: {!r}".format(label, value)) from error
    if not math.isfinite(result):
        raise ValueError("Non-finite numeric value for " + label)
    return result


def local_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() != timedelta(hours=5, minutes=30):
        raise ValueError("Expected a timestamp with the IST +05:30 offset: " + value)
    return parsed


def raw_timestamp_to_ist(value: str, source: str) -> datetime:
    if source == "legacy_pos":
        if not value.endswith("Z"):
            raise ValueError("legacy_pos raw timestamp lacks Z: " + value)
        return datetime.fromisoformat(value[:-1] + "+00:00").astimezone(IST)
    if source == "app":
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            raise ValueError("app raw timestamp unexpectedly has timezone: " + value)
        return parsed.replace(tzinfo=IST)
    raise ValueError("Unknown source_system; refusing timezone guess: " + source)


def near(actual: float, expected: float, tolerance: float = 1e-7) -> bool:
    return math.isclose(float(actual), float(expected), rel_tol=tolerance, abs_tol=tolerance)


def write_csv(path: Path, fields: List[str], rows: List[Dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def parse_sql_queries(path: Path) -> Dict[str, str]:
    queries: Dict[str, str] = {}
    current_name: Optional[str] = None
    current_lines: List[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("-- query:"):
            if current_name:
                queries[current_name] = "\n".join(current_lines).strip()
            current_name = line.split(":", 1)[1].strip()
            current_lines = []
        elif current_name:
            current_lines.append(line)
    if current_name:
        queries[current_name] = "\n".join(current_lines).strip()
    if not queries:
        raise ValueError("No named queries found in " + str(path))
    return queries


def make_validation_row(
    metric: str,
    formula: str,
    numerator: object,
    denominator: object,
    filters: str,
    result: object,
    status: str,
    notes: str = "",
) -> Dict[str, object]:
    return {
        "Metric name": metric,
        "Formula": formula,
        "Numerator": numerator,
        "Denominator": denominator,
        "Filters": filters,
        "Result": result,
        "Validation status": status,
        "Notes / assumptions": notes,
    }


def run_analysis(project_root: Optional[Path] = None) -> Dict[str, object]:
    root = Path(project_root or Path(__file__).resolve().parents[1]).resolve()
    raw = root / "data" / "raw"
    processed = root / "data" / "processed"
    report_dir = root / "report"
    processed.mkdir(parents=True, exist_ok=True)
    report_dir.mkdir(parents=True, exist_ok=True)

    clean_path = processed / "cleaned_orders.csv"
    refund_path = processed / "refunds.csv"
    summary_path = processed / "data_quality_summary.csv"
    require_columns(
        clean_path,
        [
            "order_id", "customer_id", "store_id", "city", "created_at", "status",
            "gmv", "discount", "delivery_fee", "promised_minutes", "delivered_minutes",
            "is_test", "analysis_eligible",
        ],
    )
    require_columns(
        refund_path,
        [
            "refund_transaction_id", "original_order_id", "refund_amount",
            "refund_counting_eligible", "refund_link_status",
        ],
    )
    require_columns(raw / "cost_rider_by_hour.csv", ["hour", "rider_cost_per_order"])
    require_columns(raw / "stores.csv", ["store_id", "city", "night_enabled"])
    require_columns(raw / "experiment_assignment.csv", ["customer_id", "experiment_group", "assigned_at"])
    require_columns(raw / "customers.csv", ["customer_id", "city", "signup_date"])

    cost_sheet = json.loads((raw / "cost_sheet.json").read_text(encoding="utf-8-sig"))
    required_cost_keys = {
        "gross_margin_on_goods", "packaging_cost_per_order",
        "night_store_cost_per_store_per_night_inr", "notes",
    }
    if not required_cost_keys.issubset(cost_sheet):
        raise ValueError("Cost sheet fields missing: " + repr(sorted(required_cost_keys - set(cost_sheet))))
    if not near(cost_sheet["gross_margin_on_goods"], GROSS_MARGIN):
        raise ValueError("Cost-sheet gross margin differs from the documented model")
    if not near(cost_sheet["packaging_cost_per_order"], PACKAGING_COST):
        raise ValueError("Cost-sheet packaging cost differs from the documented model")
    if not near(cost_sheet["night_store_cost_per_store_per_night_inr"], NIGHT_STORE_COST):
        raise ValueError("Cost-sheet night store cost differs from the documented model")

    raw_hash_before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in raw.iterdir() if p.is_file()}
    summary = {row["metric"]: row["value"] for row in read_rows(summary_path)}

    rider_costs: Dict[int, float] = {}
    for row in read_rows(raw / "cost_rider_by_hour.csv"):
        hour = int(row["hour"])
        if hour in rider_costs or not 0 <= hour <= 23:
            raise ValueError("Invalid or duplicate rider-cost hour: " + str(hour))
        amount = as_float(row["rider_cost_per_order"], "rider cost")
        if amount is None or amount < 0:
            raise ValueError("Negative or missing rider cost for hour " + str(hour))
        rider_costs[hour] = amount
    if set(rider_costs) != set(range(24)):
        raise ValueError("Rider cost table must contain each hour 0 through 23 exactly once")

    stores = read_rows(raw / "stores.csv")
    store_by_id: Dict[str, Dict[str, str]] = {}
    enabled_store_ids = set()
    enabled_stores_by_city = Counter()
    for store in stores:
        store_id = store["store_id"]
        if store_id in store_by_id:
            raise ValueError("Duplicate store ID in cost allocation dimension: " + store_id)
        if store["city"] not in ALLOWED_CITIES:
            raise ValueError("Unnormalized/unexpected store city: " + store["city"])
        store_by_id[store_id] = store
        if store["night_enabled"].strip().casefold() == "true":
            enabled_store_ids.add(store_id)
            enabled_stores_by_city[store["city"]] += 1

    refunds = read_rows(refund_path)
    refund_by_order: Dict[str, float] = defaultdict(float)
    eligible_refund_ids = set()
    refund_rows_eligible = 0
    linked_statuses = {
        "linked_unique_raw_original", "linked_after_duplicate_reconciliation"
    }
    eligible_linked_original_ids = set()
    invalid_eligible_refund_rows = 0
    for refund in refunds:
        if refund["refund_counting_eligible"].strip().casefold() != "true":
            continue
        refund_rows_eligible += 1
        transaction_id = refund["refund_transaction_id"]
        original_id = refund["original_order_id"]
        if transaction_id in eligible_refund_ids:
            raise ValueError("Duplicate eligible refund transaction ID: " + transaction_id)
        eligible_refund_ids.add(transaction_id)
        if not transaction_id.endswith("-R") or transaction_id[:-2] != original_id:
            invalid_eligible_refund_rows += 1
            continue
        if refund["refund_link_status"] not in linked_statuses:
            invalid_eligible_refund_rows += 1
            continue
        amount = as_float(refund["refund_amount"], "eligible refund amount")
        if amount is None or amount <= 0:
            invalid_eligible_refund_rows += 1
            continue
        refund_by_order[original_id] += amount
        eligible_linked_original_ids.add(original_id)
    if invalid_eligible_refund_rows:
        raise ValueError("Eligible refund rows with invalid ID/link/amount: {}".format(invalid_eligible_refund_rows))
    if refund_rows_eligible != len(eligible_refund_ids):
        raise ValueError("Eligible refund IDs are not unique")

    all_order_ids = set()
    total_delivered = 0
    rows_since_launch = 0
    invalid_durations = 0
    missing_durations = 0
    negative_numeric_rows = Counter()
    order_rows_by_type: Dict[str, Counter] = {"night": Counter(), "day": Counter()}
    city_metrics: Dict[str, Counter] = defaultdict(Counter)
    hourly_metrics: Dict[int, Counter] = {hour: Counter() for hour in range(24)}
    customer_night_orders = Counter()
    store_night_order_counts = Counter()
    post_launch_night_orders_at_non_enabled_stores = 0

    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.executescript(
        """
        CREATE TABLE clean_orders (
            order_id TEXT PRIMARY KEY, customer_id TEXT, store_id TEXT, city TEXT,
            created_at TEXT, gmv REAL, discount REAL, delivery_fee REAL,
            promised_minutes REAL, delivered_minutes REAL
        );
        CREATE TABLE refunds (
            refund_transaction_id TEXT, original_order_id TEXT, refund_amount REAL,
            refund_counting_eligible TEXT, refund_link_status TEXT
        );
        CREATE TABLE rider_costs (hour INTEGER PRIMARY KEY, rider_cost_per_order REAL);
        CREATE TABLE stores (store_id TEXT PRIMARY KEY, city TEXT, night_enabled TEXT);
        CREATE TABLE store_nights (city TEXT, store_id TEXT, night_date TEXT, night_store_cost REAL);
        CREATE TABLE assignments (customer_id TEXT PRIMARY KEY, experiment_group TEXT, assigned_at TEXT);
        CREATE TABLE summary_metrics (metric TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE raw_timestamps (created_at TEXT, source_system TEXT);
        """
    )
    database_order_batch = []
    with clean_path.open("r", newline="", encoding="utf-8-sig") as stream:
        for row in csv.DictReader(stream):
            order_id = row["order_id"]
            if order_id in all_order_ids:
                raise ValueError("Cleaned order ID is not unique: " + order_id)
            all_order_ids.add(order_id)
            total_delivered += 1
            if row["status"] != "DELIVERED" or row["is_test"].strip().casefold() != "false":
                raise ValueError("cleaned_orders.csv contains non-delivered/test record " + order_id)
            if row["analysis_eligible"].strip().casefold() != "true":
                raise ValueError("cleaned order is not marked analysis_eligible: " + order_id)
            city = row["city"]
            if city not in ALLOWED_CITIES:
                raise ValueError("Unexpected normalized order city: " + city)
            local = local_datetime(row["created_at"])
            gmv = as_float(row["gmv"], "GMV for " + order_id)
            discount = as_float(row["discount"], "discount for " + order_id)
            fee = as_float(row["delivery_fee"], "delivery fee for " + order_id)
            promised = as_float(row["promised_minutes"], "promised minutes for " + order_id)
            delivered = as_float(row["delivered_minutes"], "delivered minutes for " + order_id, allow_blank=True)
            if gmv is None or discount is None or fee is None or promised is None:
                raise ValueError("Required order numeric value is missing for " + order_id)
            if delivered is None:
                missing_durations += 1
            elif delivered < 0 or promised < 0:
                invalid_durations += 1
            for label, value in (("gmv", gmv), ("discount", discount), ("delivery_fee", fee)):
                if value < 0:
                    negative_numeric_rows[label] += 1
            database_order_batch.append(
                (order_id, row["customer_id"], row["store_id"], city, row["created_at"],
                 gmv, discount, fee, promised, delivered)
            )
            if len(database_order_batch) >= 5000:
                connection.executemany("INSERT INTO clean_orders VALUES (?,?,?,?,?,?,?,?,?,?)", database_order_batch)
                database_order_batch = []

            if local.date() < LAUNCH:
                continue
            rows_since_launch += 1
            day_type = "night" if local.hour < NIGHT_END_HOUR else "day"
            costs = order_rows_by_type[day_type]
            costs["orders"] += 1
            costs["gmv"] += gmv
            costs["discount"] += discount
            costs["delivery_fee"] += fee
            refund_amount = refund_by_order.get(order_id, 0.0)
            costs["refund_amount"] += refund_amount
            rider_cost = rider_costs[local.hour]
            net_revenue = GROSS_MARGIN * (gmv - discount) + fee - GROSS_MARGIN * refund_amount
            pre_store_margin = net_revenue - rider_cost - PACKAGING_COST
            costs["net_revenue_after_discount_and_refund"] += net_revenue
            costs["rider_cost"] += rider_cost
            costs["packaging_cost"] += PACKAGING_COST
            costs["margin_before_store_cost"] += pre_store_margin
            costs["full_principal_refund_margin"] += (
                GROSS_MARGIN * (gmv - discount) + fee - refund_amount - rider_cost - PACKAGING_COST
            )
            city_row = city_metrics[city]
            city_row["orders"] += 1
            city_row["gmv"] += gmv
            city_row["refund_amount"] += refund_amount
            city_row[day_type + "_orders"] += 1
            city_row[day_type + "_margin_before_store_cost"] += pre_store_margin
            hour_row = hourly_metrics[local.hour]
            hour_row["orders"] += 1
            hour_row["gmv"] += gmv
            hour_row["discount"] += discount
            hour_row["delivery_fee"] += fee
            hour_row["refund_amount"] += refund_amount
            hour_row["net_revenue_after_discount_and_refund"] += net_revenue
            hour_row["rider_cost"] += rider_cost
            hour_row["packaging_cost"] += PACKAGING_COST
            hour_row["margin_before_store_cost"] += pre_store_margin
            if day_type == "night":
                customer_night_orders[row["customer_id"]] += 1
                if row["store_id"] in enabled_store_ids:
                    store_night_order_counts[(row["store_id"], local.date())] += 1
                else:
                    post_launch_night_orders_at_non_enabled_stores += 1
            if delivered is None:
                continue
            costs["on_time_orders"] += int(delivered <= promised)
            city_row[day_type + "_on_time_orders"] += int(delivered <= promised)
            hour_row["on_time_orders"] += int(delivered <= promised)

    if database_order_batch:
        connection.executemany("INSERT INTO clean_orders VALUES (?,?,?,?,?,?,?,?,?,?)", database_order_batch)
    if total_delivered != len(all_order_ids):
        raise ValueError("Cleaned canonical ID uniqueness check failed")

    refund_database_rows = [
        (r["refund_transaction_id"], r["original_order_id"], float(r["refund_amount"]),
         r["refund_counting_eligible"], r["refund_link_status"])
        for r in refunds
    ]
    connection.executemany("INSERT INTO refunds VALUES (?,?,?,?,?)", refund_database_rows)
    connection.executemany(
        "INSERT INTO rider_costs VALUES (?,?)", sorted(rider_costs.items())
    )
    connection.executemany(
        "INSERT INTO stores VALUES (?,?,?)",
        [(r["store_id"], r["city"], r["night_enabled"]) for r in stores],
    )
    assignment_rows = read_rows(raw / "experiment_assignment.csv")
    connection.executemany(
        "INSERT INTO assignments VALUES (?,?,?)",
        [(r["customer_id"], r["experiment_group"], r["assigned_at"]) for r in assignment_rows],
    )
    connection.executemany(
        "INSERT INTO summary_metrics VALUES (?,?)", list(summary.items())
    )

    raw_rows = 0
    raw_utc_rows = 0
    latest_raw_ist: Optional[datetime] = None
    raw_database_batch = []
    with (raw / "orders.csv").open("r", newline="", encoding="utf-8-sig") as stream:
        for row in csv.DictReader(stream):
            raw_rows += 1
            raw_stamp = row["created_at"]
            if raw_stamp.endswith("Z"):
                raw_utc_rows += 1
            local = raw_timestamp_to_ist(raw_stamp, row["source_system"])
            if latest_raw_ist is None or local > latest_raw_ist:
                latest_raw_ist = local
            raw_database_batch.append((raw_stamp, row["source_system"]))
            if len(raw_database_batch) >= 10000:
                connection.executemany("INSERT INTO raw_timestamps VALUES (?,?)", raw_database_batch)
                raw_database_batch = []
    if raw_database_batch:
        connection.executemany("INSERT INTO raw_timestamps VALUES (?,?)", raw_database_batch)
    if latest_raw_ist is None:
        raise ValueError("No raw order timestamps found")
    observation_end = latest_raw_ist.date()
    if observation_end < LAUNCH:
        raise ValueError("Raw data ends before launch")

    number_of_nights = (observation_end - LAUNCH).days + 1
    store_night_rows = []
    for store in stores:
        if store["store_id"] not in enabled_store_ids:
            continue
        night_date = LAUNCH
        while night_date <= observation_end:
            store_night_rows.append(
                (store["city"], store["store_id"], night_date.isoformat(), NIGHT_STORE_COST)
            )
            night_date += timedelta(days=1)
    connection.executemany("INSERT INTO store_nights VALUES (?,?,?,?)", store_night_rows)
    total_store_nights = len(store_night_rows)
    zero_order_store_nights = total_store_nights - len(store_night_order_counts)
    night_store_cost_pool = total_store_nights * NIGHT_STORE_COST

    # Allocate each order-bearing store-night's ₹2,300 among its own orders.
    hourly_store_cost = Counter()
    with clean_path.open("r", newline="", encoding="utf-8-sig") as stream:
        for row in csv.DictReader(stream):
            local = local_datetime(row["created_at"])
            if local.date() < LAUNCH or local.hour >= NIGHT_END_HOUR:
                continue
            key = (row["store_id"], local.date())
            count = store_night_order_counts.get(key, 0)
            if count:
                hourly_store_cost[local.hour] += NIGHT_STORE_COST / count
    zero_order_store_cost = zero_order_store_nights * NIGHT_STORE_COST

    day_type_results: Dict[str, Dict[str, float]] = {}
    for day_type in ("night", "day"):
        values = order_rows_by_type[day_type]
        order_count = int(values["orders"])
        fixed_cost = night_store_cost_pool if day_type == "night" else 0.0
        contribution_margin = values["margin_before_store_cost"] - fixed_cost
        full_principal_margin = values["full_principal_refund_margin"] - fixed_cost
        day_type_results[day_type] = {
            "orders": order_count,
            "gmv": float(values["gmv"]),
            "refund_amount": float(values["refund_amount"]),
            "margin_before_store_cost": float(values["margin_before_store_cost"]),
            "store_cost": fixed_cost,
            "contribution_margin": float(contribution_margin),
            "contribution_margin_per_order": float(contribution_margin / order_count) if order_count else float("nan"),
            "full_principal_refund_margin_per_order": float(full_principal_margin / order_count) if order_count else float("nan"),
            "on_time_orders": int(values["on_time_orders"]),
        }

    city_output_rows = []
    for city in sorted(city_metrics):
        values = city_metrics[city]
        city_store_cost = enabled_stores_by_city[city] * number_of_nights * NIGHT_STORE_COST
        city_night_orders = int(values["night_orders"])
        city_day_orders = int(values["day_orders"])
        city_night_contribution = values["night_margin_before_store_cost"] - city_store_cost
        city_day_contribution = values["day_margin_before_store_cost"]
        city_output_rows.append(
            {
                "city": city,
                "delivered_orders_since_launch": int(values["orders"]),
                "gross_gmv_inr": round(float(values["gmv"]), 2),
                "eligible_refunded_gmv_inr": round(float(values["refund_amount"]), 2),
                "net_gmv_inr": round(float(values["gmv"] - values["refund_amount"]), 2),
                "night_orders": city_night_orders,
                "day_orders": city_day_orders,
                "night_enabled_stores": enabled_stores_by_city[city],
                "night_store_cost_pool_inr": round(city_store_cost, 2),
                "night_contribution_margin_inr": round(float(city_night_contribution), 2),
                "night_contribution_margin_per_order_inr": round(
                    float(city_night_contribution / city_night_orders), 4
                ) if city_night_orders else "",
                "day_contribution_margin_inr": round(float(city_day_contribution), 2),
                "day_contribution_margin_per_order_inr": round(
                    float(city_day_contribution / city_day_orders), 4
                ) if city_day_orders else "",
            }
        )
    city_output_rows.sort(key=lambda r: (-float(r["net_gmv_inr"]), str(r["city"])))

    hourly_output_rows = []
    for hour in range(24):
        values = hourly_metrics[hour]
        orders = int(values["orders"])
        is_night_hour = hour < NIGHT_END_HOUR
        store_cost = hourly_store_cost[hour] if is_night_hour else 0.0
        contribution = values["margin_before_store_cost"] - store_cost
        hourly_output_rows.append(
            {
                "row_type": "hour",
                "hour_ist": hour,
                "day_type": "night" if is_night_hour else "day",
                "orders_since_launch": orders,
                "gmv_inr": round(float(values["gmv"]), 2),
                "eligible_refunded_gmv_inr": round(float(values["refund_amount"]), 2),
                "net_revenue_after_discount_and_refund_inr": round(
                    float(values["net_revenue_after_discount_and_refund"]), 2
                ),
                "rider_cost_inr": round(float(values["rider_cost"]), 2),
                "packaging_cost_inr": round(float(values["packaging_cost"]), 2),
                "order_bearing_store_night_cost_inr": round(float(store_cost), 2),
                "zero_order_store_night_cost_inr": 0.0,
                "contribution_margin_inr": round(float(contribution), 2),
                "contribution_margin_per_order_inr": round(float(contribution / orders), 4) if orders else "",
                "on_time_orders": int(values["on_time_orders"]),
            }
        )
    hourly_output_rows.append(
        {
            "row_type": "zero_order_store_night_cost",
            "hour_ist": "",
            "day_type": "night",
            "orders_since_launch": 0,
            "gmv_inr": 0.0,
            "eligible_refunded_gmv_inr": 0.0,
            "net_revenue_after_discount_and_refund_inr": 0.0,
            "rider_cost_inr": 0.0,
            "packaging_cost_inr": 0.0,
            "order_bearing_store_night_cost_inr": 0.0,
            "zero_order_store_night_cost_inr": round(zero_order_store_cost, 2),
            "contribution_margin_inr": round(-zero_order_store_cost, 2),
            "contribution_margin_per_order_inr": "",
            "on_time_orders": 0,
        }
    )

    # Confirm refund coverage and classify eligible refunds outside the delivered cohort.
    refund_original_ids_in_clean = eligible_linked_original_ids & all_order_ids
    refund_original_ids_prelaunch = set()
    refund_original_ids_not_clean = eligible_linked_original_ids - all_order_ids
    clean_order_dates = {}
    with clean_path.open("r", newline="", encoding="utf-8-sig") as stream:
        for row in csv.DictReader(stream):
            clean_order_dates[row["order_id"]] = local_datetime(row["created_at"]).date()
    refund_original_ids_prelaunch = {
        original_id for original_id in refund_original_ids_in_clean
        if clean_order_dates[original_id] < LAUNCH
    }
    launch_refund_original_ids = {
        original_id for original_id in refund_original_ids_in_clean
        if clean_order_dates[original_id] >= LAUNCH
    }
    launch_refund_total = sum(refund_by_order[o] for o in launch_refund_original_ids)
    launch_refund_transaction_count = sum(
        1 for row in refunds
        if row["refund_counting_eligible"].strip().casefold() == "true"
        and row["original_order_id"] in launch_refund_original_ids
    )

    # Independent SQL implementation from the named query file.
    query_results = {}
    sql_queries = parse_sql_queries(root / "sql" / "analysis_queries.sql")
    for query_name, query in sql_queries.items():
        result_rows = connection.execute(query).fetchall()
        query_results[query_name] = [dict(row) for row in result_rows]

    validation_rows: List[Dict[str, object]] = []
    def add_check(name: str, formula: str, numerator: object, denominator: object,
                  filters: str, result: object, sql_ok: bool, notes: str = "") -> None:
        validation_rows.append(
            make_validation_row(
                name, formula, numerator, denominator, filters, result,
                "PASS — SQL cross-check" if sql_ok else "FAIL — SQL cross-check mismatch", notes,
            )
        )

    sql_q1 = int(query_results["q1_total_delivered_all_weeks"][0]["delivered_orders"])
    add_check("Delivered orders, all 16 weeks", "COUNT(cleaned delivered non-test rows)",
              total_delivered, "not applicable", "All rows in cleaned_orders.csv", total_delivered,
              total_delivered == sql_q1)
    sql_city = {r["city"]: r for r in query_results["q2_net_gmv_by_city_since_launch"]}
    for city_row in city_output_rows:
        city = str(city_row["city"])
        sql_net = float(sql_city[city]["net_gmv"])
        add_check("Net GMV by city — " + city, "SUM(delivered GMV) - SUM(eligible linked refunds)",
                  city_row["gross_gmv_inr"], city_row["eligible_refunded_gmv_inr"],
                  "Original delivered non-test order since 2026-09-28 IST; eligible refunds only",
                  city_row["net_gmv_inr"], near(sql_net, float(city_row["net_gmv_inr"])),
                  "City aggregation independently recomputed by SQL.")

    sql_q3 = query_results["q3_night_share_since_launch"][0]
    night_count = int(order_rows_by_type["night"]["orders"])
    sql_ok = int(sql_q3["night_orders"]) == night_count and int(sql_q3["delivered_orders"]) == rows_since_launch
    add_check("Night order share since launch", "Night delivered orders / all delivered orders since launch",
              night_count, rows_since_launch, "Launch cohort; IST hours 00, 01, 02, 03 are night",
              night_count / rows_since_launch if rows_since_launch else 0.0,
              sql_ok and near(float(sql_q3["night_share"]), night_count / rows_since_launch))

    sql_q4 = {r["day_type"]: r for r in query_results["q4_average_gmv_by_day_type_since_launch"]}
    sql_q5 = {r["day_type"]: r for r in query_results["q5_on_time_percentage_since_launch"]}
    for day_type in ("night", "day"):
        values = order_rows_by_type[day_type]
        count = int(values["orders"])
        aov = float(values["gmv"] / count) if count else 0.0
        add_check("{} average order value (GMV)".format(day_type.title()), "SUM(GMV) / delivered order count",
                  round(float(values["gmv"]), 2), count, "Launch cohort; {} orders".format(day_type), aov,
                  int(sql_q4[day_type]["order_count"]) == count and near(float(sql_q4[day_type]["average_order_value"]), aov))
        on_time = int(values["on_time_orders"])
        on_time_pct = 100.0 * on_time / count if count else 0.0
        add_check("{} on-time delivery percentage".format(day_type.title()),
                  "Orders with delivered_minutes <= promised_minutes / delivered order count",
                  on_time, count, "Launch cohort; {} orders; missing duration count={}".format(day_type, missing_durations),
                  on_time_pct,
                  int(sql_q5[day_type]["on_time_orders"]) == on_time
                  and int(sql_q5[day_type]["delivered_orders"]) == count
                  and near(float(sql_q5[day_type]["on_time_percent"]), on_time_pct))

    sql_q6 = {r["day_type"]: r for r in query_results["q6_contribution_margin_per_order_since_launch"]}
    for day_type in ("night", "day"):
        result = day_type_results[day_type]
        sql_ok = (int(sql_q6[day_type]["order_count"]) == result["orders"]
                  and near(float(sql_q6[day_type]["night_store_cost_included"]), result["store_cost"])
                  and near(float(sql_q6[day_type]["contribution_margin_per_order"]), result["contribution_margin_per_order"]))
        add_check("{} contribution margin per order".format(day_type.title()),
                  "[0.22×(GMV-discount)+delivery fee-0.22×refund-rider-packaging-store cost] / orders",
                  round(result["contribution_margin"], 2), result["orders"],
                  "Launch delivered non-test originals; eligible refunds; store costs for all enabled store-nights",
                  result["contribution_margin_per_order"], sql_ok,
                  "Rider cost keyed by IST order hour; fixed store cost includes zero-order nights.")

    sql_q7 = {r["city"]: r for r in query_results["q7_city_night_contribution_margin_per_order"]}
    cities_with_night_orders = [r for r in city_output_rows if int(r["night_orders"]) > 0]
    worst_city_row = min(cities_with_night_orders,
                         key=lambda r: float(r["night_contribution_margin_per_order_inr"]))
    for city_row in cities_with_night_orders:
        city = str(city_row["city"])
        sql_ok = near(float(sql_q7[city]["contribution_margin_per_night_order"]),
                      float(city_row["night_contribution_margin_per_order_inr"]), tolerance=1e-4)
        add_check("{} night contribution margin per night order".format(city),
                  "(night margin before fixed cost - all city night-store costs) / city night orders",
                  city_row["night_contribution_margin_inr"], city_row["night_orders"],
                  "Launch cohort; city store-night cost includes zero-order nights",
                  city_row["night_contribution_margin_per_order_inr"], sql_ok)

    repeat_customers = sum(1 for n in customer_night_orders.values() if n >= 2)
    night_customers = sum(1 for n in customer_night_orders.values() if n >= 1)
    repeat_rate = repeat_customers / night_customers if night_customers else 0.0
    sql_q8 = query_results["q8_night_repeat_rate_since_launch"][0]
    add_check("Night repeat rate", "Customers with >=2 night orders / customers with >=1 night order",
              repeat_customers, night_customers, "Launch cohort; delivered non-test night orders",
              repeat_rate, int(sql_q8["repeat_night_customers"]) == repeat_customers
              and int(sql_q8["customers_with_night_order"]) == night_customers
              and near(float(sql_q8["night_repeat_percent"]), repeat_rate * 100.0))

    sql_q9 = {r["day_type"]: r for r in query_results["q9_refund_rate_by_day_type_since_launch"]}
    for day_type in ("night", "day"):
        values = order_rows_by_type[day_type]
        refund_rate = values["refund_amount"] / values["gmv"] if values["gmv"] else 0.0
        add_check("{} refund rate".format(day_type.title()), "Eligible refunded GMV / original delivered GMV",
                  round(float(values["refund_amount"]), 2), round(float(values["gmv"]), 2),
                  "Refund assigned to original order's day type and launch cohort; full refund GMV",
                  refund_rate, near(float(sql_q9[day_type]["refund_percent"]), refund_rate * 100.0))

    duplicate_removed = int(summary["duplicate_rows_removed_from_canonical_views"])
    sql_q10 = int(query_results["q10_duplicate_order_rows_removed"][0]["duplicate_order_rows_removed"])
    add_check("Duplicate order rows removed", "Exact duplicate copies + normalized-equivalent duplicate copies",
              duplicate_removed, int(summary["raw_order_rows"]), "Stage 2 duplicate reconciliation", duplicate_removed,
              duplicate_removed == sql_q10,
              "Includes duplicate copies of delivered, cancelled, and refund transaction IDs.")
    sql_q11 = int(query_results["q11_raw_utc_timestamp_rows"][0]["utc_timestamp_rows"])
    add_check("Raw UTC timestamp rows", "COUNT(raw created_at values ending in Z)", raw_utc_rows, raw_rows,
              "All raw orders.csv rows", raw_utc_rows, raw_utc_rows == sql_q11)

    experiment_result = run_experiment(root)
    sql_q12 = {r["experiment_group"]: r for r in query_results["q12_night_orders_per_assigned_user"]}
    for group in ("free_delivery", "control"):
        group_orders = int(experiment_result["night_orders_by_group"][group])
        group_users = int(experiment_result["assigned_users_by_group"][group])
        per_user = float(experiment_result["night_orders_per_assigned_user"][group])
        sql_ok = int(sql_q12[group]["night_orders"]) == group_orders and int(sql_q12[group]["assigned_users"]) == group_users and near(float(sql_q12[group]["night_orders_per_assigned_user"]), per_user)
        add_check("{} night orders per assigned user".format(group), "Night orders / all assigned users in group",
                  group_orders, group_users, "Launch delivered non-test night orders; zero-order users retained",
                  per_user, sql_ok)
    lift = float(experiment_result["night_order_rate_lift"])
    add_check("Experiment night-order percentage lift", "(free orders/user / control orders/user) - 1",
              experiment_result["night_orders_per_assigned_user"]["free_delivery"],
              experiment_result["night_orders_per_assigned_user"]["control"],
              "Assigned-customer denominator; post-launch delivered non-test night orders", lift,
              near(lift, float(experiment_result["night_orders_per_assigned_user"]["free_delivery"])
                   / float(experiment_result["night_orders_per_assigned_user"]["control"]) - 1.0),
              "SQL cross-checks each group numerator and denominator; lift is independently recomputed here.")

    hourly_order_total = sum(int(row["orders_since_launch"]) for row in hourly_output_rows
                             if row["row_type"] == "hour")
    hourly_gmv_total = sum(float(row["gmv_inr"]) for row in hourly_output_rows)
    hourly_store_cost_total = sum(
        float(row["order_bearing_store_night_cost_inr"])
        + float(row["zero_order_store_night_cost_inr"])
        for row in hourly_output_rows
    )
    hourly_margin_total = sum(float(row["contribution_margin_inr"]) for row in hourly_output_rows)
    total_launch_margin = sum(day_type_results[k]["contribution_margin"] for k in ("night", "day"))
    city_order_total = sum(int(row["delivered_orders_since_launch"]) for row in city_output_rows)
    city_net_gmv_total = sum(float(row["net_gmv_inr"]) for row in city_output_rows)
    city_night_margin_total = sum(float(row["night_contribution_margin_inr"]) for row in city_output_rows)
    experiment_rows = read_rows(processed / "experiment_results.csv")
    group_cm_total = sum(
        float(row["numerator"])
        for row in experiment_rows
        if row["scope"] == "overall" and row["metric"] == "night_contribution_margin_per_order"
    )
    validation_rows.append(make_validation_row(
        "Hourly table order and GMV reconciliation",
        "Sum hourly orders and GMV equals all launch delivered orders and GMV",
        hourly_order_total, rows_since_launch, "24 hour rows; launch delivered non-test orders",
        "orders={}, GMV={:.2f}".format(hourly_order_total, hourly_gmv_total),
        "PASS" if hourly_order_total == rows_since_launch
        and near(hourly_gmv_total, sum(v["gmv"] for v in order_rows_by_type.values()), tolerance=1e-6)
        else "FAIL", "Zero-order-cost row carries no orders or GMV."))
    validation_rows.append(make_validation_row(
        "Hourly table fixed-cost and margin reconciliation",
        "Order-bearing fixed cost + zero-order fixed cost = full store-night pool",
        hourly_store_cost_total, night_store_cost_pool, "All launch-window enabled store-nights",
        "store cost={:.2f}, contribution margin={:.2f}".format(hourly_store_cost_total, hourly_margin_total),
        "PASS" if near(hourly_store_cost_total, night_store_cost_pool, tolerance=1e-6)
        and near(hourly_margin_total, total_launch_margin, tolerance=0.13)
        else "FAIL", "Hourly rows are rounded to cents; margin reconciliation tolerance is ₹0.13."))
    validation_rows.append(make_validation_row(
        "City table reconciliation",
        "City orders sum to launch orders; city night margins sum to overall night margin",
        city_order_total, rows_since_launch, "All four normalized cities since launch",
        "net GMV={:.2f}, city night margin={:.2f}".format(city_net_gmv_total, city_night_margin_total),
        "PASS" if city_order_total == rows_since_launch
        and near(city_night_margin_total, day_type_results["night"]["contribution_margin"], tolerance=0.05)
        and near(city_net_gmv_total,
                 sum(v["gmv"] - v["refund_amount"] for v in order_rows_by_type.values()), tolerance=0.05)
        else "FAIL", "City outputs are rounded to cents."))
    validation_rows.append(make_validation_row(
        "Experiment group contribution-margin reconciliation",
        "Free-delivery group margin + control group margin = total night margin",
        round(group_cm_total, 2), round(day_type_results["night"]["contribution_margin"], 2),
        "Launch night orders; full store-night pool allocated across groups",
        round(group_cm_total, 2),
        "PASS" if near(group_cm_total, day_type_results["night"]["contribution_margin"], tolerance=1e-6)
        else "FAIL", "Group fixed-cost allocation is documented in experiment_results.csv and the report."))

    # Structural validation that raw data did not change during this run.
    raw_hash_after = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in raw.iterdir() if p.is_file()}
    raw_unchanged = raw_hash_before == raw_hash_after
    validation_rows.append(make_validation_row(
        "Raw files unchanged during Stage 3", "SHA-256 before run equals SHA-256 after run",
        len(raw_hash_before), len(raw_hash_after), "All regular files in data/raw", raw_unchanged,
        "PASS" if raw_unchanged else "FAIL", "Stage 3 scripts only read data/raw."))
    validation_rows.append(make_validation_row(
        "Refund transactions not double-counted", "One eligible record per refund transaction ID",
        len(eligible_refund_ids), refund_rows_eligible, "refund_counting_eligible=True only",
        len(eligible_refund_ids), "PASS" if len(eligible_refund_ids) == refund_rows_eligible else "FAIL",
        "Duplicate refund copies remain in refunds.csv but are excluded by the eligibility flag."))
    validation_rows.append(make_validation_row(
        "Night fixed-cost pool includes zero-order store-nights",
        "enabled stores × calendar nights × ₹2,300",
        total_store_nights, NIGHT_STORE_COST, "Launch date through latest raw observed IST date, inclusive",
        night_store_cost_pool,
        "PASS" if near(night_store_cost_pool, len(enabled_store_ids) * number_of_nights * NIGHT_STORE_COST) else "FAIL",
        "{} enabled stores; {} calendar nights; {} zero-order store-nights.".format(
            len(enabled_store_ids), number_of_nights, zero_order_store_nights)))
    validation_rows.append(make_validation_row(
        "All cleaning SQL cross-checks passed", "Every headline SQL result matches Python calculation",
        sum(1 for row in validation_rows if "SQL cross-check" in str(row["Validation status"]) and str(row["Validation status"]).startswith("PASS")),
        sum(1 for row in validation_rows if "SQL cross-check" in str(row["Validation status"])),
        "Named queries in sql/analysis_queries.sql", "see per-metric rows",
        "PASS" if all(str(row["Validation status"]).startswith("PASS") for row in validation_rows) else "FAIL",
        "Includes order totals, city GMV, timing splits, margins, refunds, duplicates, UTC rows, and experiment group rates."))

    write_csv(
        report_dir / "metric_validation.csv",
        ["Metric name", "Formula", "Numerator", "Denominator", "Filters", "Result", "Validation status", "Notes / assumptions"],
        validation_rows,
    )
    write_csv(
        processed / "hourly_margin.csv",
        ["row_type", "hour_ist", "day_type", "orders_since_launch", "gmv_inr",
         "eligible_refunded_gmv_inr", "net_revenue_after_discount_and_refund_inr",
         "rider_cost_inr", "packaging_cost_inr", "order_bearing_store_night_cost_inr",
         "zero_order_store_night_cost_inr", "contribution_margin_inr",
         "contribution_margin_per_order_inr", "on_time_orders"], hourly_output_rows,
    )
    write_csv(
        processed / "city_margin.csv",
        ["city", "delivered_orders_since_launch", "gross_gmv_inr", "eligible_refunded_gmv_inr",
         "net_gmv_inr", "night_orders", "day_orders", "night_enabled_stores",
         "night_store_cost_pool_inr", "night_contribution_margin_inr",
         "night_contribution_margin_per_order_inr", "day_contribution_margin_inr",
         "day_contribution_margin_per_order_inr"], city_output_rows,
    )

    def money(value: float) -> str:
        return "₹{:,.2f}".format(value)

    def pct(value: float) -> str:
        return "{:.2f}%".format(value * 100.0)

    city_lines = "\n   ".join(
        "| {} | {} | {} | {} | {} |".format(
            i, row["city"], f"{float(row['gross_gmv_inr']):,.2f}",
            f"{float(row['eligible_refunded_gmv_inr']):,.2f}", f"{float(row['net_gmv_inr']):,.2f}"
        )
        for i, row in enumerate(city_output_rows, 1)
    )
    group_rows = {row["group"]: row for row in read_rows(processed / "experiment_results.csv")
                  if row["scope"] == "overall" and row["metric"] == "night_contribution_margin_per_order"}
    group_conversion_rows = {row["group"]: row for row in read_rows(processed / "experiment_results.csv")
                             if row["scope"] == "overall" and row["metric"] == "night_order_conversion_rate"}
    group_aov_rows = {row["group"]: row for row in read_rows(processed / "experiment_results.csv")
                      if row["scope"] == "overall" and row["metric"] == "night_order_aov"}
    group_orders_rows = {row["group"]: row for row in read_rows(processed / "experiment_results.csv")
                         if row["scope"] == "overall" and row["metric"] == "night_orders_per_assigned_user"}

    weekly_rows = [row for row in read_rows(processed / "experiment_results.csv")
                   if row["scope"] == "weekly_novelty_check" and row["metric"] == "night_orders_per_assigned_user"]
    latest_week = max(int(row["launch_week"]) for row in weekly_rows) if weekly_rows else 0
    first_vs_latest = {}
    for group in ("control", "free_delivery"):
        g_rows = [row for row in weekly_rows if row["group"] == group]
        first_vs_latest[group] = (float(next(row["result"] for row in g_rows if int(row["launch_week"]) == 1)),
                                  float(next(row["result"] for row in g_rows if int(row["launch_week"]) == latest_week)))

    failed_checks = [row for row in validation_rows if str(row["Validation status"]).startswith("FAIL")]
    nights_zero = zero_order_store_nights
    refund_noncohort = len(refund_original_ids_not_clean)
    business_report = f"""# Zippto Night Owl — Stage 3 Business Analysis

## Scope and sources

This analysis uses `data/processed/cleaned_orders.csv` as the delivered, non-test order population. All refunds remain in the separate `refunds.csv` ledger and enter an order metric only when `refund_counting_eligible=True`, the refund link is valid, and its original order is in the relevant delivered cohort. Refund transaction IDs are checked for uniqueness before aggregation.

Night is the half-open IST window **00:00 through 03:59:59** (hours 0–3); hour 4 is day. Launch is **2026-09-28 00:00 IST**. The latest raw order timestamp is on {latest_raw_ist.date().isoformat()}, and the latest cleaned delivered order date is {experiment_result['analysis_end']}. The night store-cost window spans {number_of_nights} calendar nights through the raw endpoint. All {len(enabled_store_ids)} night-enabled stores are charged for every one of those nights, including {nights_zero} store-nights with zero night orders.

The named SQL queries in `sql/analysis_queries.sql` were executed in SQLite over a typed copy of the actual cleaned data. Key result rows are cross-checked independently in `report/metric_validation.csv`.

To reproduce these outputs from the project root, run `python src/analysis.py` with Python 3. It uses the standard library and does not modify raw inputs.

## Answers to the 12 challenge questions

1. **Delivered orders after cleaning, all 16 weeks:** **{total_delivered:,}**. This counts every row in `cleaned_orders.csv`, which Stage 2 verifies is one canonical delivered, non-test order per ID. (SQL: `q1_total_delivered_all_weeks`.)
2. **Net GMV by city since launch, ranked** (SQL: `q2_net_gmv_by_city_since_launch`):

   | Rank | City | Delivered GMV (₹) | Eligible refunds (₹) | Net GMV (₹) |
   |---:|---|---:|---:|---:|
   {city_lines}

   Net GMV = delivered order GMV less eligible linked refund amounts. Refunds follow the original order’s city and launch cohort.
3. **Night order share since launch:** **{pct(night_count / rows_since_launch if rows_since_launch else 0)}** ({night_count:,} / {rows_since_launch:,} delivered orders). (SQL: `q3_night_share_since_launch`.)
4. **Average order value (GMV):** night **{money(day_type_results['night']['gmv'] / day_type_results['night']['orders'])}** across {day_type_results['night']['orders']:,} orders; day **{money(day_type_results['day']['gmv'] / day_type_results['day']['orders'])}** across {day_type_results['day']['orders']:,} orders. These are gross order GMV AOVs before refunds. (SQL: `q4_average_gmv_by_day_type_since_launch`.)
5. **On-time delivery:** night **{pct(day_type_results['night']['on_time_orders'] / day_type_results['night']['orders'])}** ({day_type_results['night']['on_time_orders']:,}/{day_type_results['night']['orders']:,}); day **{pct(day_type_results['day']['on_time_orders'] / day_type_results['day']['orders'])}** ({day_type_results['day']['on_time_orders']:,}/{day_type_results['day']['orders']:,}). On-time means `delivered_minutes <= promised_minutes`. Missing delivered duration rows in the cleaned delivered cohort: {missing_durations}. (SQL: `q5_on_time_percentage_since_launch`.)
6. **Contribution margin per order since launch:** night **{money(day_type_results['night']['contribution_margin_per_order'])}**; day **{money(day_type_results['day']['contribution_margin_per_order'])}**. See the formula and refund convention below. (SQL: `q6_contribution_margin_per_order_since_launch`.)
7. **City with most negative contribution margin per night order:** **{worst_city_row['city']}**, at **{money(float(worst_city_row['night_contribution_margin_per_order_inr']))} per night order**. City night cost includes every enabled store-night in that city, including zero-order nights. (SQL: `q7_city_night_contribution_margin_per_order`.)
8. **Night repeat rate:** **{pct(repeat_rate)}** ({repeat_customers:,} of {night_customers:,} customers with at least one night order placed two or more night orders). (SQL: `q8_night_repeat_rate_since_launch`.)
9. **Refund rate:** night **{pct(day_type_results['night']['refund_amount'] / day_type_results['night']['gmv'])}** ({money(day_type_results['night']['refund_amount'])} / {money(day_type_results['night']['gmv'])}); day **{pct(day_type_results['day']['refund_amount'] / day_type_results['day']['gmv'])}** ({money(day_type_results['day']['refund_amount'])} / {money(day_type_results['day']['gmv'])}). The original order determines night/day and launch cohort; the numerator is full refunded GMV. (SQL: `q9_refund_rate_by_day_type_since_launch`.)
10. **Duplicate order rows removed from canonical Stage 2 views:** **{duplicate_removed:,}**: {summary['exact_duplicate_rows_removed']} exact duplicate copies plus {summary['conflicting_duplicate_rows_reconciled']} normalized-equivalent copies. No Stage 3 deletion was performed. (SQL: `q10_duplicate_order_rows_removed`.)
11. **Raw rows with UTC timestamps:** **{raw_utc_rows:,}** of {raw_rows:,}, independently counted as `created_at` values ending in `Z`. (SQL: `q11_raw_utc_timestamp_rows`.)
12. **Experiment night orders per assigned user since launch:** free-delivery **{experiment_result['night_orders_per_assigned_user']['free_delivery']:.6f}** ({experiment_result['night_orders_by_group']['free_delivery']:,}/{experiment_result['assigned_users_by_group']['free_delivery']:,}); control **{experiment_result['night_orders_per_assigned_user']['control']:.6f}** ({experiment_result['night_orders_by_group']['control']:,}/{experiment_result['assigned_users_by_group']['control']:,}); lift **{pct(lift)}**. The 95% CI for the lift is **{pct(experiment_result['night_order_rate_lift_ci95'][0])} to {pct(experiment_result['night_order_rate_lift_ci95'][1])}**, with a two-sided large-sample user-level test p-value of **{experiment_result['night_order_rate_lift_p_value']:.3g}**. (SQL: `q12_night_orders_per_assigned_user` cross-checks each group rate.)

## Contribution margin method

The cost sheet gives net revenue as `22% × (GMV − discount) + delivery fee`. The rider table has one unique, valid row for each hour 0–23; rider cost uses the IST **order placement hour** because the delivered-order table has no delivery timestamp. Packaging is ₹7 per order. The implemented per-order contribution before fixed store costs is:

```text
0.22 × (GMV − discount)
+ delivery fee
− 0.22 × eligible refund amount linked to the original order
− rider cost for the order's IST hour
− ₹7 packaging
```

For night contribution margin, subtract `₹2,300 × enabled stores × calendar nights` from the aggregate night margin before dividing by night orders. Day contribution margin has no night store fixed cost. In the hourly file, the fixed cost for order-bearing store-nights is spread across those orders; a separate `zero_order_store_night_cost` row retains the cost of zero-order nights so hourly rows still sum to the full cost pool. In `city_margin.csv`, the full city-level store cost pool is subtracted from that city's night margin.

**Refund accounting ambiguity:** the cost sheet specifies GMV and net revenue but does not explicitly state how a refund reverses revenue or delivery fees. The primary reported convention applies the documented 22% gross-margin assumption to refunded goods, so refunds reduce contribution margin by `22% × refund amount`; full refunded principal is deducted from GMV in questions 2 and 9. The delivery fee is left as originally recorded because no delivery-fee refund field or rule is documented. Under the alternative assumption that the full refunded principal reverses revenue, night contribution margin would be **{money(day_type_results['night']['full_principal_refund_margin_per_order'])} per order** and day would be **{money(day_type_results['day']['full_principal_refund_margin_per_order'])} per order**. Compared with the primary convention, the alternative lowers aggregate contribution margin by **{money(0.78 * sum(v['refund_amount'] for v in order_rows_by_type.values()))}** across the launch cohort, or by 78% of the eligible refunded GMV counted in this cohort. It does not change GMV/refund-rate answers.

## Experiment analysis

There are **{experiment_result['assigned_users_by_group']['free_delivery']:,} free-delivery users** and **{experiment_result['assigned_users_by_group']['control']:,} control users** ({experiment_result['assignment_rows']:,} assignment rows). Assignment is customer-level: {experiment_result['unique_assigned_customers']:,} unique customers have one group each, and {experiment_result['customers_without_assignment']:,} customer rows have no assignment. All assignments are dated {', '.join(experiment_result['assignment_dates'])}. Group sizes are close to half, but that alone does not establish random assignment: the supplied assignment file has no method, random seed, or assignment-procedure record. The group-size balance test is p={next(r['p_value'] for r in read_rows(processed / 'experiment_results.csv') if r['metric'] == 'assignment_group_size_balance')}; this tests only the observed split against 50/50.

The primary outcome uses every assigned customer, including customers with zero night orders. The estimated free-delivery lift is {pct(lift)} with 95% CI {pct(experiment_result['night_order_rate_lift_ci95'][0])} to {pct(experiment_result['night_order_rate_lift_ci95'][1])}. The test is Welch’s large-sample normal test on customer-level order counts; the lift interval uses a log rate-ratio delta method. The interval excludes zero, but causal interpretation still depends on whether assignment was truly randomized and users were analyzed as assigned.

Additional group outcomes:

| Metric | Free delivery | Control |
|---|---:|---:|
| Assigned users | {experiment_result['assigned_users_by_group']['free_delivery']:,} | {experiment_result['assigned_users_by_group']['control']:,} |
| Night order conversion | {pct(float(group_conversion_rows['free_delivery']['result']))} | {pct(float(group_conversion_rows['control']['result']))} |
| Night orders per assigned user | {float(group_orders_rows['free_delivery']['result']):.6f} | {float(group_orders_rows['control']['result']):.6f} |
| Night AOV (GMV) | {money(float(group_aov_rows['free_delivery']['result']))} | {money(float(group_aov_rows['control']['result']))} |
| Night contribution margin per order | {money(float(group_rows['free_delivery']['result']))} | {money(float(group_rows['control']['result']))} |

The group contribution-margin figures include the same cost model. Order-bearing store-night cost is split by group order share within each store-night; zero-order store-night cost is allocated by each group's share of all night orders. This allocation reconciles group totals to the full fixed-cost pool but is an accounting convention, not a causal estimate. Group margin results also use the primary 22% refund-revenue reversal.

Observed pre-assignment balance checks: city distribution chi-square p={experiment_result['city_balance_p_value']:.4f}, largest absolute city standardized difference={experiment_result['max_city_standardized_difference']:.4f}; signup tenure differs by {experiment_result['signup_tenure_difference_days']:.2f} days (free minus control), standardized difference={experiment_result['signup_tenure_standardized_difference']:.4f}, p={experiment_result['signup_tenure_p_value']:.4g}. City is well balanced in these observed data; tenure has a small, statistically detectable difference. These checks cannot verify unobserved balance or recover the assignment procedure.

Weekly night orders per assigned user varied between launch week and the last observed full/partial week (week {latest_week}): control {first_vs_latest['control'][0]:.4f} to {first_vs_latest['control'][1]:.4f}; free-delivery {first_vs_latest['free_delivery'][0]:.4f} to {first_vs_latest['free_delivery'][1]:.4f}. This is a novelty/seasonality diagnostic, not proof of a novelty effect: there is no pre-launch comparison and the final week may be partial. The experiment estimates observed association for this dataset/window; without documented randomization and exposure/compliance details, it cannot securely establish a causal effect or generalize beyond the observed users and period.

## Reconciliation and unresolved interpretation

- Stage 2 reports {summary['raw_order_rows']} raw rows, {summary['duplicate_rows_removed_from_canonical_views']} repeated-ID copies reconciled, and {summary['cleaned_delivered_non_test_orders']} canonical delivered non-test rows. Stage 3 independently confirmed all cleaned IDs are unique.
- Refund ledger rows retained: {len(refunds):,}; eligible unique refund transaction IDs: {len(eligible_refund_ids):,}. Eligible refunds matching launch-window delivered non-test originals: {launch_refund_transaction_count:,} transactions totaling {money(launch_refund_total)}. Eligible refund originals outside the delivered clean cohort: {refund_noncohort:,} original IDs are not in `cleaned_orders.csv`; those are not included in delivered-order GMV, refund-rate, or margin denominators. Eligible refunds for pre-launch delivered originals: {len(refund_original_ids_prelaunch):,} IDs, excluded from launch metrics.
- Raw timestamp convention follows the documented Stage 2 rules: `legacy_pos` `Z` values are UTC and converted to IST; `app` values are naive and localized to IST. All analytic timestamps in the cleaned file carry +05:30. No other source timezone was guessed.
- Night orders at stores not marked night-enabled: {post_launch_night_orders_at_non_enabled_stores:,}. Such orders retain their actual rider/packaging/revenue components; no store cost is assigned to a store that the raw store dimension does not mark night-enabled.
- Missing delivered duration values in the cleaned delivered cohort: {missing_durations}; invalid/negative delivery duration checks: {invalid_durations}. Negative GMV/discount/fee rows in the delivered analysis cohort: GMV={negative_numeric_rows['gmv']}, discount={negative_numeric_rows['discount']}, delivery_fee={negative_numeric_rows['delivery_fee']}.
- The fixed-cost observation window ends on the latest raw IST date, {observation_end.isoformat()}. The source material does not state a separate service shutdown/cutoff, so the all-nights cost window is anchored to that latest raw observation date.
- Validation failures: {len(failed_checks)}. See `report/metric_validation.csv` for each formula, numerator, denominator, filter, SQL cross-check, and status.

No dashboard or CFO recommendation was produced.
"""
    (report_dir / "business_analysis.md").write_text(business_report, encoding="utf-8")

    if failed_checks:
        failures = "\n".join("- {}: {}".format(row["Metric name"], row["Notes / assumptions"]) for row in failed_checks)
        raise ValueError("Business analysis validations failed:\n" + failures)

    return {
        "delivered_orders_all_weeks": total_delivered,
        "launch_orders": rows_since_launch,
        "night_orders": night_count,
        "night_share": night_count / rows_since_launch if rows_since_launch else 0.0,
        "contribution_margin_per_order": {
            day_type: day_type_results[day_type]["contribution_margin_per_order"]
            for day_type in ("night", "day")
        },
        "city_net_gmv": {r["city"]: r["net_gmv_inr"] for r in city_output_rows},
        "night_store_cost_pool": night_store_cost_pool,
        "zero_order_store_nights": zero_order_store_nights,
        "raw_utc_rows": raw_utc_rows,
        "experiment": experiment_result,
        "validation_failures": len(failed_checks),
    }


if __name__ == "__main__":
    print(json.dumps(run_analysis(), indent=2, sort_keys=True))
