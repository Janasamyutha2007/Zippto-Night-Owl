"""Small, dependency-free helpers for documented dashboard calculations."""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import date
from typing import Dict, Iterable, Mapping, Tuple


LAUNCH_DATE = date(2026, 9, 28)
NIGHT_START_HOUR = 0
NIGHT_END_HOUR = 4  # Night is [00:00, 04:00) IST.
GROSS_MARGIN_ON_GOODS = 0.22
PACKAGING_COST_PER_ORDER = 7.0
NIGHT_STORE_COST_PER_STORE_NIGHT = 2300.0


def is_night_hour(hour: int) -> bool:
    """Return True for the official night hours 00, 01, 02, and 03."""
    return NIGHT_START_HOUR <= int(hour) < NIGHT_END_HOUR


def week_number(order_date: date, first_date: date) -> int:
    """Return a one-based seven-day data week from the first observed date."""
    return (order_date - first_date).days // 7 + 1


def refund_lookup(refund_rows: Iterable[Mapping[str, str]]) -> Tuple[Dict[str, float], int]:
    """Sum eligible refunds by original order, once per refund transaction ID.

    Raw refund copies remain in the source ledger; only the validated Stage 2
    flag controls whether a transaction contributes to this lookup.
    """
    amounts: Dict[str, float] = defaultdict(float)
    seen_ids = set()
    eligible_count = 0
    for row in refund_rows:
        eligible = str(row.get("refund_counting_eligible", "")).strip().casefold() == "true"
        if not eligible:
            continue
        transaction_id = row["refund_transaction_id"]
        original_id = row["original_order_id"]
        if transaction_id in seen_ids:
            raise ValueError("Duplicate eligible refund transaction: " + transaction_id)
        if not transaction_id.endswith("-R") or transaction_id[:-2] != original_id:
            raise ValueError("Refund ID does not match the documented -R link: " + transaction_id)
        if row["refund_link_status"] not in {
            "linked_unique_raw_original", "linked_after_duplicate_reconciliation"
        }:
            raise ValueError("Eligible refund has an invalid link status: " + transaction_id)
        amount = float(row["refund_amount"])
        if amount < 0 or not math.isfinite(amount):
            raise ValueError("Refund amount must be a finite positive magnitude")
        amounts[original_id] += amount
        seen_ids.add(transaction_id)
        eligible_count += 1
    return dict(amounts), eligible_count


def order_contribution_margin(
    gmv: float,
    discount: float,
    delivery_fee: float,
    refund_amount: float,
    rider_cost: float,
    gross_margin: float = GROSS_MARGIN_ON_GOODS,
    packaging_cost: float = PACKAGING_COST_PER_ORDER,
) -> Tuple[float, float]:
    """Return (primary, full-principal-refund) pre-store contribution margin.

    The primary case applies the cost-sheet gross-margin rate to refunded
    goods. The alternative reverses the entire refunded principal. Store-night
    costs are allocated separately because they are fixed by store and date.
    """
    sales_revenue = gross_margin * (gmv - discount) + delivery_fee
    primary = sales_revenue - gross_margin * refund_amount - rider_cost - packaging_cost
    full_refund = sales_revenue - refund_amount - rider_cost - packaging_cost
    return primary, full_refund


def fixed_store_cost_pool(
    enabled_store_count: int,
    calendar_nights: int,
    cost_per_store_night: float = NIGHT_STORE_COST_PER_STORE_NIGHT,
) -> float:
    """Charge every enabled store-night, including store-nights with no orders."""
    if enabled_store_count < 0 or calendar_nights < 0:
        raise ValueError("Store and night counts cannot be negative")
    return enabled_store_count * calendar_nights * cost_per_store_night


def lift_and_delta_ci(
    free_mean: float,
    free_variance: float,
    free_users: int,
    control_mean: float,
    control_variance: float,
    control_users: int,
    z_value: float = 1.959963984540054,
) -> Tuple[float, float, float, float]:
    """Return rate lift, log-delta 95% CI endpoints, and two-sided normal p.

    Variances are sample variances of user-level order counts. The caller must
    include assigned users with zero orders in the vectors used to calculate
    these moments.
    """
    if min(free_users, control_users) <= 0 or min(free_mean, control_mean) <= 0:
        raise ValueError("Both groups need assigned users and positive order rates")
    lift = free_mean / control_mean - 1.0
    log_se = math.sqrt(
        free_variance / (free_users * free_mean * free_mean)
        + control_variance / (control_users * control_mean * control_mean)
    )
    log_ratio = math.log(free_mean / control_mean)
    low = math.exp(log_ratio - z_value * log_se) - 1.0
    high = math.exp(log_ratio + z_value * log_se) - 1.0
    p_value = math.erfc(abs(log_ratio / log_se) / math.sqrt(2.0)) if log_se else 0.0
    return lift, low, high, p_value
