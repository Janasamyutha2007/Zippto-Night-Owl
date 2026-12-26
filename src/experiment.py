"""User-level experiment analysis for the Zippto Night Owl launch.

The assigned-customer population, including customers with no orders, is the
denominator for conversion and order-frequency metrics. Only cleaned delivered,
non-test orders since launch contribute to outcomes.
"""

from __future__ import annotations

import csv
import math
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple


LAUNCH = date(2026, 9, 28)
GROSS_MARGIN = 0.22
PACKAGING_COST = 7.0
NIGHT_STORE_COST = 2300.0
NIGHT_END_HOUR = 4  # Night is [00:00, 04:00); hour 4 uses the day rider rate.


def load_csv(path: Path) -> List[Dict[str, str]]:
    with path.open("r", newline="", encoding="utf-8-sig") as stream:
        return list(csv.DictReader(stream))


def is_night(iso_ist: str) -> bool:
    # The main created_at field is ISO-formatted with a +05:30 offset.
    hour = int(iso_ist[11:13])
    return 0 <= hour < NIGHT_END_HOUR


def wilson_interval(successes: int, total: int, z: float = 1.959963984540054) -> Tuple[float, float]:
    if total == 0:
        return float("nan"), float("nan")
    proportion = successes / total
    denominator = 1.0 + z * z / total
    center = (proportion + z * z / (2.0 * total)) / denominator
    half = z * math.sqrt(
        proportion * (1.0 - proportion) / total + z * z / (4.0 * total * total)
    ) / denominator
    return center - half, center + half


def normal_p_value(z: float) -> float:
    return math.erfc(abs(z) / math.sqrt(2.0))


def mean_and_sample_variance(values: List[float]) -> Tuple[float, float]:
    n = len(values)
    if not n:
        return float("nan"), float("nan")
    mean = sum(values) / n
    if n < 2:
        return mean, 0.0
    variance = sum((value - mean) ** 2 for value in values) / (n - 1)
    return mean, variance


def write_results(path: Path, rows: List[Dict[str, object]]) -> None:
    fields = [
        "scope",
        "metric",
        "group",
        "launch_week",
        "numerator",
        "denominator",
        "result",
        "unit",
        "ci95_low",
        "ci95_high",
        "p_value",
        "notes",
    ]
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def run_experiment(project_root: Optional[Path] = None) -> Dict[str, object]:
    root = Path(project_root or Path(__file__).resolve().parents[1]).resolve()
    raw = root / "data" / "raw"
    processed = root / "data" / "processed"
    processed.mkdir(parents=True, exist_ok=True)

    assignments = load_csv(raw / "experiment_assignment.csv")
    customers = load_csv(raw / "customers.csv")
    rider_costs = {
        int(row["hour"]): float(row["rider_cost_per_order"])
        for row in load_csv(raw / "cost_rider_by_hour.csv")
    }
    stores = load_csv(raw / "stores.csv")
    night_store_ids = {
        row["store_id"]
        for row in stores
        if row["night_enabled"].strip().casefold() == "true"
    }

    assignment_by_user: Dict[str, str] = {}
    assignment_date_by_user: Dict[str, str] = {}
    assignment_dates = Counter()
    for row in assignments:
        user_id = row["customer_id"]
        if user_id in assignment_by_user:
            raise ValueError("Duplicate experiment assignment for " + user_id)
        assignment_by_user[user_id] = row["experiment_group"]
        assignment_date_by_user[user_id] = row["assigned_at"]
        assignment_dates[row["assigned_at"]] += 1
    groups = sorted(set(assignment_by_user.values()))
    if set(groups) != {"control", "free_delivery"}:
        raise ValueError("Unexpected experiment groups: {!r}".format(groups))

    customer_by_id = {row["customer_id"]: row for row in customers}
    if len(customer_by_id) != len(customers):
        raise ValueError("Duplicate customer IDs in customers.csv")
    missing_customer_rows = set(assignment_by_user) - set(customer_by_id)
    if missing_customer_rows:
        raise ValueError("Experiment assignments reference missing customers")
    group_users: Dict[str, List[str]] = {
        group: [user for user, assigned_group in assignment_by_user.items() if assigned_group == group]
        for group in groups
    }
    group_counts = {group: len(users) for group, users in group_users.items()}

    # Use only eligible refund rows and retain their link to the original order.
    refund_by_order = defaultdict(float)
    refund_ids = set()
    unlinked_refund_ids = set()
    with (processed / "refunds.csv").open("r", newline="", encoding="utf-8-sig") as stream:
        for row in csv.DictReader(stream):
            if row["refund_counting_eligible"].strip().casefold() != "true":
                continue
            refund_id = row["refund_transaction_id"]
            if refund_id in refund_ids:
                raise ValueError("More than one eligible refund row for " + refund_id)
            refund_ids.add(refund_id)
            if row["refund_link_status"] not in (
                "linked_unique_raw_original",
                "linked_after_duplicate_reconciliation",
            ):
                unlinked_refund_ids.add(refund_id)
                continue
            refund_by_order[row["original_order_id"]] += float(row["refund_amount"])

    counts_by_user = Counter()
    orders_by_user = Counter()
    gmv_by_user = Counter()
    margin_by_user = Counter()
    active_users_by_week = defaultdict(set)
    orders_by_week = Counter()
    orders_by_store_night = Counter()
    night_order_rows = []
    analysis_end = None

    # First pass builds night order records and store-night denominators.
    with (processed / "cleaned_orders.csv").open("r", newline="", encoding="utf-8-sig") as stream:
        for row in csv.DictReader(stream):
            local_time = datetime.fromisoformat(row["created_at"])
            local_date = local_time.date()
            if local_date < LAUNCH:
                continue
            if analysis_end is None or local_date > analysis_end:
                analysis_end = local_date
            if not is_night(row["created_at"]):
                continue
            user_id = row["customer_id"]
            if user_id not in assignment_by_user:
                raise ValueError("Clean order customer has no assignment: " + user_id)
            week = (local_date - LAUNCH).days // 7 + 1
            counts_by_user[user_id] += 1
            orders_by_user[user_id] += 1
            gmv_by_user[user_id] += float(row["gmv"])
            active_users_by_week[(assignment_by_user[user_id], week)].add(user_id)
            orders_by_week[(assignment_by_user[user_id], week)] += 1
            if row["store_id"] in night_store_ids:
                orders_by_store_night[(row["store_id"], local_date)] += 1
            night_order_rows.append(
                {
                    "customer_id": user_id,
                    "group": assignment_by_user[user_id],
                    "order_id": row["order_id"],
                    "store_id": row["store_id"],
                    "city": row["city"],
                    "date": local_date,
                    "week": week,
                    "gmv": float(row["gmv"]),
                    "discount": float(row["discount"]),
                    "delivery_fee": float(row["delivery_fee"]),
                    "hour": local_time.hour,
                }
            )

    if analysis_end is None:
        raise ValueError("No eligible clean orders exist since launch")

    orders_by_group = Counter()
    converted_by_group = Counter()
    gmv_by_group = Counter()
    refunds_by_group = Counter()
    contribution_before_store_by_group = Counter()
    order_bearing_store_cost_by_group = Counter()
    contribution_by_group = Counter()
    for order in night_order_rows:
        group = order["group"]
        orders_by_group[group] += 1
        gmv_by_group[group] += order["gmv"]
        refunds_by_group[group] += refund_by_order.get(order["order_id"], 0.0)
        gross_margin = GROSS_MARGIN * (order["gmv"] - order["discount"])
        revenue_after_discount = gross_margin + order["delivery_fee"]
        refund_margin_reversal = GROSS_MARGIN * refund_by_order.get(order["order_id"], 0.0)
        rider_cost = rider_costs[order["hour"]]
        margin_before_store = (
            revenue_after_discount - refund_margin_reversal - rider_cost - PACKAGING_COST
        )
        store_night_count = orders_by_store_night.get((order["store_id"], order["date"]), 0)
        contribution_before_store_by_group[group] += margin_before_store
        if store_night_count:
            order_bearing_store_cost_by_group[group] += NIGHT_STORE_COST / store_night_count

    # Charge every enabled store-night from launch through the latest raw
    # observed IST date, including nights with no orders. Zero-order costs
    # cannot be tied to an experiment arm, so allocate them by each arm's share
    # of night orders over the full experiment window. This is an accounting
    # allocation, not a randomized treatment effect.
    raw_latest_date = None
    for row in load_csv(raw / "orders.csv"):
        stamp = row["created_at"]
        source = row["source_system"]
        if source == "legacy_pos" and stamp.endswith("Z"):
            local = datetime.fromisoformat(stamp[:-1] + "+00:00").astimezone(
                timezone(timedelta(hours=5, minutes=30))
            )
        elif source == "app":
            local = datetime.fromisoformat(stamp).replace(
                tzinfo=timezone(timedelta(hours=5, minutes=30))
            )
        else:
            raise ValueError("Unknown source/timezone while determining experiment window")
        if raw_latest_date is None or local.date() > raw_latest_date:
            raw_latest_date = local.date()
    if raw_latest_date is None or raw_latest_date < LAUNCH:
        raise ValueError("Raw observations do not cover the launch window")
    window_nights = (raw_latest_date - LAUNCH).days + 1
    fixed_store_cost = NIGHT_STORE_COST * len(night_store_ids) * window_nights
    total_night_orders = sum(orders_by_group.values())
    zero_order_store_nights = len(night_store_ids) * window_nights - len(orders_by_store_night)
    zero_order_store_cost = zero_order_store_nights * NIGHT_STORE_COST
    for group in groups:
        group_share = (
            orders_by_group[group] / total_night_orders if total_night_orders else 0.0
        )
        group_fixed_cost = (
            order_bearing_store_cost_by_group[group]
            + zero_order_store_cost * group_share
        )
        contribution_by_group[group] = (
            contribution_before_store_by_group[group] - group_fixed_cost
        )

    for group in groups:
        converted_by_group[group] = sum(
            1 for user in group_users[group] if counts_by_user[user] > 0
        )

    results: List[Dict[str, object]] = []

    def add_result(
        scope: str,
        metric: str,
        group: str,
        numerator: object,
        denominator: object,
        result: object,
        unit: str,
        low: object = "",
        high: object = "",
        p_value: object = "",
        notes: str = "",
        week: object = "",
    ) -> None:
        results.append(
            {
                "scope": scope,
                "metric": metric,
                "group": group,
                "launch_week": week,
                "numerator": numerator,
                "denominator": denominator,
                "result": result,
                "unit": unit,
                "ci95_low": low,
                "ci95_high": high,
                "p_value": p_value,
                "notes": notes,
            }
        )

    group_user_counts = {}
    group_user_variances = {}
    group_means = {}
    conversion_rates = {}
    conversion_intervals = {}
    for group in groups:
        users = group_users[group]
        n_users = len(users)
        per_user_counts = [float(counts_by_user[user]) for user in users]
        count_mean, count_variance = mean_and_sample_variance(per_user_counts)
        group_user_counts[group] = n_users
        group_user_variances[group] = count_variance
        group_means[group] = count_mean
        conversion = converted_by_group[group] / n_users if n_users else 0.0
        conversion_rates[group] = conversion
        conversion_intervals[group] = wilson_interval(converted_by_group[group], n_users)
        order_count = orders_by_group[group]
        gmv = gmv_by_group[group]
        refund_total = refunds_by_group[group]
        cm = contribution_by_group[group]
        add_result("overall", "assigned_users", group, n_users, "", n_users, "users")
        add_result(
            "overall",
            "night_order_conversion_rate",
            group,
            converted_by_group[group],
            n_users,
            conversion,
            "proportion",
            conversion_intervals[group][0],
            conversion_intervals[group][1],
            notes="All assigned users remain in the denominator.",
        )
        add_result(
            "overall",
            "night_orders_per_assigned_user",
            group,
            order_count,
            n_users,
            count_mean,
            "orders/user",
        )
        add_result(
            "overall",
            "night_orders_per_converting_user",
            group,
            order_count,
            converted_by_group[group],
            order_count / converted_by_group[group] if converted_by_group[group] else 0.0,
            "orders/converting user",
        )
        add_result(
            "overall",
            "night_order_aov",
            group,
            gmv,
            order_count,
            gmv / order_count if order_count else 0.0,
            "INR/order",
        )
        add_result(
            "overall",
            "night_refund_rate",
            group,
            refund_total,
            gmv,
            refund_total / gmv if gmv else 0.0,
            "proportion",
            notes="Refunds linked to original night orders; one eligible row per refund ID.",
        )
        add_result(
            "overall",
            "night_contribution_margin_per_order",
            group,
            cm,
            order_count,
            cm / order_count if order_count else 0.0,
            "INR/order",
            notes=(
                "Includes order-bearing store-night allocation plus zero-order store-night "
                "cost allocated by each group's share of all night orders."
            ),
        )
        add_result(
            "overall",
            "night_contribution_margin_per_assigned_user",
            group,
            cm,
            n_users,
            cm / n_users if n_users else 0.0,
            "INR/assigned user",
            notes=(
                "Includes all fixed store cost using the allocation described for "
                "night_contribution_margin_per_order."
            ),
        )

    free = "free_delivery"
    control = "control"
    n_free = group_user_counts[free]
    n_control = group_user_counts[control]
    free_mean = group_means[free]
    control_mean = group_means[control]
    free_var = group_user_variances[free]
    control_var = group_user_variances[control]
    diff = free_mean - control_mean
    diff_se = math.sqrt(free_var / n_free + control_var / n_control)
    diff_z = diff / diff_se if diff_se else 0.0
    diff_ci = (diff - 1.959963984540054 * diff_se, diff + 1.959963984540054 * diff_se)
    p_value = normal_p_value(diff_z)
    lift = free_mean / control_mean - 1.0 if control_mean else float("nan")
    log_ratio_se = math.sqrt(
        free_var / (n_free * free_mean * free_mean)
        + control_var / (n_control * control_mean * control_mean)
    ) if free_mean and control_mean else float("nan")
    if math.isfinite(log_ratio_se):
        log_ratio = math.log(free_mean / control_mean)
        lift_ci = (
            math.exp(log_ratio - 1.959963984540054 * log_ratio_se) - 1.0,
            math.exp(log_ratio + 1.959963984540054 * log_ratio_se) - 1.0,
        )
        lift_p = normal_p_value(log_ratio / log_ratio_se)
    else:
        lift_ci = (float("nan"), float("nan"))
        lift_p = float("nan")
    add_result(
        "effect",
        "night_orders_per_assigned_user_difference",
        "free_delivery - control",
        orders_by_group[free] - orders_by_group[control],
        "assigned users in each group",
        diff,
        "orders/user",
        diff_ci[0],
        diff_ci[1],
        p_value,
        "Welch large-sample normal test on user-level order counts; robust to unequal variances.",
    )
    add_result(
        "effect",
        "night_orders_per_assigned_user_lift",
        "free_delivery vs control",
        free_mean - control_mean,
        control_mean,
        lift,
        "proportion",
        lift_ci[0],
        lift_ci[1],
        lift_p,
        "95% CI and p-value use a user-level variance estimate and log rate-ratio delta method.",
    )

    conversion_diff = conversion_rates[free] - conversion_rates[control]
    conversion_se = math.sqrt(
        conversion_rates[free] * (1.0 - conversion_rates[free]) / n_free
        + conversion_rates[control] * (1.0 - conversion_rates[control]) / n_control
    )
    conversion_ci = (
        conversion_diff - 1.959963984540054 * conversion_se,
        conversion_diff + 1.959963984540054 * conversion_se,
    )
    conversion_p = normal_p_value(conversion_diff / conversion_se) if conversion_se else 1.0
    add_result(
        "effect",
        "night_conversion_rate_difference",
        "free_delivery - control",
        converted_by_group[free] - converted_by_group[control],
        "assigned users in each group",
        conversion_diff,
        "proportion",
        conversion_ci[0],
        conversion_ci[1],
        conversion_p,
        "Two-proportion large-sample normal test; descriptive unless randomization is verified.",
    )

    # Group size and observed baseline balance checks.
    total_assigned = len(assignments)
    expected_half = total_assigned / 2.0
    size_se = math.sqrt(total_assigned * 0.25)
    size_z = (n_free - expected_half) / size_se if size_se else 0.0
    add_result(
        "balance",
        "assignment_group_size_balance",
        "free_delivery vs 50%",
        n_free,
        total_assigned,
        n_free / total_assigned,
        "proportion",
        p_value=normal_p_value(size_z),
        notes="Normal approximation to a 50/50 binomial split; size balance does not prove randomization.",
    )

    city_counts = {group: Counter() for group in groups}
    for customer_id, group in assignment_by_user.items():
        customer = customer_by_id.get(customer_id)
        if customer is None:
            raise ValueError("Assignment has no customer dimension row: " + customer_id)
        city_counts[group][customer["city"]] += 1
    city_names = sorted({row["city"] for row in customers})
    chi_square = 0.0
    max_city_smd = 0.0
    for city in city_names:
        free_city = city_counts[free][city]
        control_city = city_counts[control][city]
        p_free = free_city / n_free
        p_control = control_city / n_control
        pooled = (free_city + control_city) / total_assigned
        denom = math.sqrt(pooled * (1.0 - pooled)) if 0 < pooled < 1 else 1.0
        smd = (p_free - p_control) / denom
        max_city_smd = max(max_city_smd, abs(smd))
        expected_free = (free_city + control_city) * n_free / total_assigned
        expected_control = (free_city + control_city) * n_control / total_assigned
        if expected_free:
            chi_square += (free_city - expected_free) ** 2 / expected_free
        if expected_control:
            chi_square += (control_city - expected_control) ** 2 / expected_control
        add_result(
            "balance",
            "assigned_users_by_city",
            city,
            free_city,
            control_city,
            p_free - p_control,
            "share difference",
            notes="Free-delivery share minus control share; dimension city is pre-assignment covariate.",
        )
    # Chi-square survival function for 3 degrees of freedom.
    chi_square_p = 1.0 - (
        math.erf(math.sqrt(chi_square / 2.0))
        - math.sqrt(2.0 * chi_square / math.pi) * math.exp(-chi_square / 2.0)
    )
    add_result(
        "balance",
        "customer_city_balance_chi_square",
        "all groups",
        chi_square,
        "3 degrees of freedom",
        chi_square,
        "chi-square",
        p_value=max(0.0, chi_square_p),
        notes="Also report per-city share differences above; largest absolute binary SMD={:.6f}.".format(
            max_city_smd
        ),
    )

    tenure_by_group = {group: [] for group in groups}
    invalid_tenure = 0
    for customer_id, group in assignment_by_user.items():
        customer = customer_by_id[customer_id]
        try:
            signup = datetime.strptime(customer["signup_date"], "%Y-%m-%d").date()
            assigned = datetime.strptime(assignment_date_by_user[customer_id], "%Y-%m-%d").date()
            tenure_by_group[group].append(float((assigned - signup).days))
        except (ValueError, StopIteration):
            invalid_tenure += 1
    free_tenure_mean, free_tenure_var = mean_and_sample_variance(tenure_by_group[free])
    control_tenure_mean, control_tenure_var = mean_and_sample_variance(tenure_by_group[control])
    tenure_diff = free_tenure_mean - control_tenure_mean
    pooled_sd = math.sqrt((free_tenure_var + control_tenure_var) / 2.0)
    tenure_smd = tenure_diff / pooled_sd if pooled_sd else 0.0
    tenure_se = math.sqrt(free_tenure_var / n_free + control_tenure_var / n_control)
    tenure_p = normal_p_value(tenure_diff / tenure_se) if tenure_se else 1.0
    add_result(
        "balance",
        "signup_tenure_days_difference",
        "free_delivery - control",
        free_tenure_mean,
        control_tenure_mean,
        tenure_diff,
        "days",
        p_value=tenure_p,
        notes="Pre-assignment tenure; SMD={:.6f}; invalid tenure rows={}.".format(
            tenure_smd, invalid_tenure
        ),
    )

    # Customer-ID-order run diagnostic; customer ID order is not asserted to be
    # assignment order, so this is a pattern check rather than randomization proof.
    sorted_labels = [assignment_by_user[user] for user in sorted(assignment_by_user)]
    runs = 0
    longest_run = 0
    current_run = 0
    last_label = None
    for label in sorted_labels:
        if label != last_label:
            runs += 1
            current_run = 1
            last_label = label
        else:
            current_run += 1
        longest_run = max(longest_run, current_run)
    add_result(
        "balance",
        "customer_id_order_assignment_runs",
        "all groups",
        runs,
        total_assigned,
        longest_run,
        "longest consecutive run",
        notes="Diagnostic only: customer_id ordering is not documented as assignment ordering.",
    )

    max_week = max((analysis_end - LAUNCH).days // 7 + 1, 1)
    for week in range(1, max_week + 1):
        for group in groups:
            order_count = orders_by_week[(group, week)]
            converting_users = len(active_users_by_week[(group, week)])
            n_users = group_counts[group]
            add_result(
                "weekly_novelty_check",
                "night_orders_per_assigned_user",
                group,
                order_count,
                n_users,
                order_count / n_users if n_users else 0.0,
                "orders/user/week",
                notes="Launch-week trend is descriptive; assignment denominator stays fixed.",
                week=week,
            )
            add_result(
                "weekly_novelty_check",
                "night_order_conversion_rate",
                group,
                converting_users,
                n_users,
                converting_users / n_users if n_users else 0.0,
                "proportion",
                notes="Users with at least one night order in this calendar week.",
                week=week,
            )

    output_path = processed / "experiment_results.csv"
    write_results(output_path, results)

    return {
        "assignment_rows": len(assignments),
        "assignment_unit": "customer_id",
        "unique_assigned_customers": len(assignment_by_user),
        "customers_without_assignment": len(set(customer_by_id) - set(assignment_by_user)),
        "assigned_users_by_group": group_counts,
        "assignment_dates": dict(assignment_dates),
        "night_orders_by_group": dict(orders_by_group),
        "converted_users_by_group": dict(converted_by_group),
        "night_orders_per_assigned_user": dict(group_means),
        "night_order_rate_lift": lift,
        "night_order_rate_lift_ci95": lift_ci,
        "night_order_rate_lift_p_value": lift_p,
        "conversion_rate_by_group": conversion_rates,
        "city_chi_square": chi_square,
        "city_balance_p_value": max(0.0, chi_square_p),
        "max_city_standardized_difference": max_city_smd,
        "signup_tenure_difference_days": tenure_diff,
        "signup_tenure_standardized_difference": tenure_smd,
        "signup_tenure_p_value": tenure_p,
        "customer_id_order_runs": runs,
        "customer_id_order_longest_run": longest_run,
        "analysis_end": analysis_end.isoformat(),
        "store_night_cost_attribution": (
            "Order-bearing store-night cost is split by each group's order share within that "
            "store-night. Zero-order store-night cost is split by each group's share of all "
            "night orders in the experiment window. This allocation makes group cost totals "
            "reconcile to the full fixed-cost pool but is not a treatment effect."
        ),
        "raw_observation_end": raw_latest_date.isoformat(),
        "night_enabled_stores": len(night_store_ids),
        "night_store_cost_pool": fixed_store_cost,
        "zero_order_store_nights": zero_order_store_nights,
        "unlinked_eligible_refund_ids": len(unlinked_refund_ids),
        "results_file": str(output_path),
    }


if __name__ == "__main__":
    import json

    print(json.dumps(run_experiment(), indent=2, sort_keys=True))
