"""Prepare small Stage 4 dashboard inputs without changing raw or Stage 1–3 files.

Order and refund transactions remain the existing Stage 2 processed files.
This script joins the already-audited customer-level assignment table to the
normalized customer dimension and copies the documented cost configuration
into data/processed for the dashboard to consume without reading raw files.
"""

from __future__ import annotations

import csv
import json
import re
from collections import Counter
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
PROCESSED = ROOT / "data" / "processed"
DASHBOARD_INPUTS = PROCESSED / "dashboard_inputs"
ALLOWED_CITIES = {"Bengaluru", "Gurugram", "Hyderabad", "Mumbai"}


def read_csv(path: Path):
    with path.open("r", newline="", encoding="utf-8-sig") as stream:
        return list(csv.DictReader(stream))


def main() -> None:
    customers = read_csv(DASHBOARD_INPUTS / "cleaned_customers.csv")
    customer_by_id = {row["customer_id"]: row for row in customers}
    if len(customer_by_id) != len(customers):
        raise ValueError("cleaned_customers.csv contains duplicate customer IDs")

    assignments = read_csv(RAW / "experiment_assignment.csv")
    assignment_ids = [row["customer_id"] for row in assignments]
    if len(assignment_ids) != len(set(assignment_ids)):
        raise ValueError("Raw experiment assignments contain duplicate customer IDs")
    missing_customers = sorted(set(assignment_ids) - set(customer_by_id))
    if missing_customers:
        raise ValueError("Experiment assignments reference missing cleaned customers")

    output_path = PROCESSED / "dashboard_experiment_assignments.csv"
    with output_path.open("w", newline="", encoding="utf-8") as stream:
        fields = ["customer_id", "experiment_group", "assigned_at", "customer_city", "signup_date"]
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for assignment in assignments:
            customer = customer_by_id[assignment["customer_id"]]
            if customer["city"] not in ALLOWED_CITIES:
                raise ValueError("Unnormalized customer city: " + customer["city"])
            if assignment["experiment_group"] not in {"free_delivery", "control"}:
                raise ValueError("Unexpected experiment group")
            writer.writerow({
                "customer_id": assignment["customer_id"],
                "experiment_group": assignment["experiment_group"],
                "assigned_at": assignment["assigned_at"],
                "customer_city": customer["city"],
                "signup_date": customer["signup_date"],
            })

    raw_cost_sheet = json.loads((RAW / "cost_sheet.json").read_text(encoding="utf-8-sig"))
    rider_rows = read_csv(RAW / "cost_rider_by_hour.csv")
    rider_by_hour = {}
    for row in rider_rows:
        hour = int(row["hour"])
        if hour in rider_by_hour or not 0 <= hour <= 23:
            raise ValueError("Duplicate or invalid rider-cost hour")
        cost = float(row["rider_cost_per_order"])
        if cost < 0:
            raise ValueError("Rider cost cannot be negative")
        rider_by_hour[hour] = cost
    if set(rider_by_hour) != set(range(24)):
        raise ValueError("Rider schedule must contain each hour from 0 through 23")

    report_text = (ROOT / "report" / "business_analysis.md").read_text(encoding="utf-8")
    endpoint_match = re.search(r"latest raw order timestamp is on (\d{4}-\d{2}-\d{2})", report_text)
    if not endpoint_match:
        raise ValueError("Could not find the Stage 3 validated raw observation endpoint")
    cost_config = {
        "launch_date": "2026-09-28",
        "observation_end_date": endpoint_match.group(1),
        "observation_end_source": "Stage 3 report/business_analysis.md validated raw endpoint",
        "gross_margin_on_goods": float(raw_cost_sheet["gross_margin_on_goods"]),
        "packaging_cost_per_order": float(raw_cost_sheet["packaging_cost_per_order"]),
        "night_store_cost_per_store_per_night_inr": float(
            raw_cost_sheet["night_store_cost_per_store_per_night_inr"]
        ),
        "rider_cost_by_hour": [
            {"hour": hour, "rider_cost_per_order": rider_by_hour[hour]}
            for hour in range(24)
        ],
        "source_files": ["data/raw/cost_sheet.json", "data/raw/cost_rider_by_hour.csv"],
    }
    config_path = PROCESSED / "dashboard_cost_config.json"
    config_path.write_text(json.dumps(cost_config, indent=2) + "\n", encoding="utf-8")

    group_counts = Counter(row["experiment_group"] for row in assignments)
    print(json.dumps({
        "processed_assignments": len(assignments),
        "group_counts": dict(sorted(group_counts.items())),
        "assignment_date_counts": dict(sorted(Counter(row["assigned_at"] for row in assignments).items())),
        "cost_hours": len(rider_by_hour),
        "observation_end_date": cost_config["observation_end_date"],
        "outputs": [str(output_path), str(config_path)],
    }, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
