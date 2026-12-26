"""Interactive Streamlit dashboard for the validated Zippto Night Owl analysis."""

from __future__ import annotations

import json
import math
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

from metrics import (
    GROSS_MARGIN_ON_GOODS,
    LAUNCH_DATE,
    NIGHT_END_HOUR,
    PACKAGING_COST_PER_ORDER,
    fixed_store_cost_pool,
    lift_and_delta_ci,
    refund_lookup,
    week_number,
)


ROOT = Path(__file__).resolve().parents[1]
PROCESSED = ROOT / "data" / "processed"
DASHBOARD_INPUTS = PROCESSED / "dashboard_inputs"
REPORT = ROOT / "report"
NAVY = "#0B1220"
CARD = "#111B2E"
TEAL = "#2DD4BF"
GREEN = "#34D399"
CORAL = "#FB7185"
AMBER = "#FBBF24"
LIGHT = "#E5E7EB"
MUTED = "#9CA3AF"


def money(value: Optional[float]) -> str:
    if value is None or not math.isfinite(float(value)):
        return "—"
    return "₹{:,.2f}".format(float(value))


def percent(value: Optional[float]) -> str:
    if value is None or not math.isfinite(float(value)):
        return "—"
    return "{:.2f}%".format(100.0 * float(value))


def safe_ratio(numerator: float, denominator: float) -> float:
    return float(numerator) / float(denominator) if denominator else float("nan")


@st.cache_data(show_spinner="Loading the validated processed datasets…")
def load_dashboard_data() -> Dict[str, object]:
    """Load Stage 2/3 outputs and small Stage 4 processed lookup tables."""
    required = [
        DASHBOARD_INPUTS / "cleaned_orders.csv",
        DASHBOARD_INPUTS / "refunds.csv",
        DASHBOARD_INPUTS / "cleaned_stores.csv",
        DASHBOARD_INPUTS / "cleaned_customers.csv",
        PROCESSED / "dashboard_experiment_assignments.csv",
        PROCESSED / "dashboard_cost_config.json",
        PROCESSED / "hourly_margin.csv",
        PROCESSED / "city_margin.csv",
        PROCESSED / "experiment_results.csv",
        REPORT / "metric_validation.csv",
    ]
    missing = [str(path.relative_to(ROOT)) for path in required if not path.exists()]
    if missing:
        raise FileNotFoundError("Missing dashboard input(s): " + ", ".join(missing))

    orders = pd.read_csv(DASHBOARD_INPUTS / "cleaned_orders.csv", low_memory=False)
    refunds = pd.read_csv(DASHBOARD_INPUTS / "refunds.csv", low_memory=False)
    stores = pd.read_csv(DASHBOARD_INPUTS / "cleaned_stores.csv")
    customers = pd.read_csv(DASHBOARD_INPUTS / "cleaned_customers.csv")
    assignments = pd.read_csv(PROCESSED / "dashboard_experiment_assignments.csv")
    hourly_reference = pd.read_csv(PROCESSED / "hourly_margin.csv")
    city_reference = pd.read_csv(PROCESSED / "city_margin.csv")
    experiment_reference = pd.read_csv(PROCESSED / "experiment_results.csv")
    validation = pd.read_csv(REPORT / "metric_validation.csv")
    config = json.loads((PROCESSED / "dashboard_cost_config.json").read_text(encoding="utf-8"))
    if not np.isclose(float(config["gross_margin_on_goods"]), GROSS_MARGIN_ON_GOODS):
        raise ValueError("Dashboard gross-margin configuration differs from Stage 3")
    if not np.isclose(float(config["packaging_cost_per_order"]), PACKAGING_COST_PER_ORDER):
        raise ValueError("Dashboard packaging configuration differs from Stage 3")

    required_order_columns = {
        "order_id", "customer_id", "store_id", "city", "created_at", "status",
        "gmv", "discount", "delivery_fee", "promised_minutes", "delivered_minutes",
        "is_test", "analysis_eligible",
    }
    missing_columns = sorted(required_order_columns - set(orders.columns))
    if missing_columns:
        raise ValueError("cleaned_orders.csv schema is missing: " + ", ".join(missing_columns))
    if orders["order_id"].duplicated().any():
        raise ValueError("cleaned_orders.csv contains duplicate canonical order IDs")
    if not orders["status"].eq("DELIVERED").all():
        raise ValueError("cleaned_orders.csv contains a non-delivered order")
    if not orders["is_test"].astype(str).str.casefold().eq("false").all():
        raise ValueError("cleaned_orders.csv contains a test order")
    if not orders["analysis_eligible"].astype(str).str.casefold().eq("true").all():
        raise ValueError("cleaned_orders.csv contains an ineligible order")

    orders["created_at_ist"] = pd.to_datetime(orders["created_at"], utc=True, errors="coerce").dt.tz_convert("Asia/Kolkata")
    if orders["created_at_ist"].isna().any():
        raise ValueError("A processed order timestamp could not be parsed")
    orders["order_date"] = orders["created_at_ist"].dt.date
    orders["hour"] = orders["created_at_ist"].dt.hour.astype(int)
    orders["is_night"] = orders["hour"].to_numpy() < NIGHT_END_HOUR

    numeric_columns = ["gmv", "discount", "delivery_fee", "promised_minutes", "delivered_minutes"]
    for column in numeric_columns:
        orders[column] = pd.to_numeric(orders[column], errors="coerce")
        if orders[column].isna().any() or not np.isfinite(orders[column].to_numpy(dtype=float)).all():
            raise ValueError("A required cleaned numeric field is missing or invalid: " + column)
    orders["is_on_time"] = orders["delivered_minutes"] <= orders["promised_minutes"]

    refund_amounts, eligible_refund_count = refund_lookup(refunds.to_dict(orient="records"))
    if eligible_refund_count != int(refunds["refund_counting_eligible"].astype(str).str.casefold().eq("true").sum()):
        raise ValueError("Eligible refund count did not reconcile")
    missing_refund_originals = set(refund_amounts) - set(orders["order_id"].astype(str))
    if missing_refund_originals:
        raise ValueError("An eligible refund does not match a cleaned delivered order")
    orders["refunded_gmv"] = orders["order_id"].map(refund_amounts).fillna(0.0).astype(float)
    orders["net_gmv"] = orders["gmv"] - orders["refunded_gmv"]

    config_hours = config["rider_cost_by_hour"]
    rider_costs = {int(row["hour"]): float(row["rider_cost_per_order"]) for row in config_hours}
    if set(rider_costs) != set(range(24)) or len(rider_costs) != 24:
        raise ValueError("Processed cost configuration must define each rider hour once")
    orders["rider_cost"] = orders["hour"].map(rider_costs)
    orders["net_revenue_primary"] = (
        GROSS_MARGIN_ON_GOODS * (orders["gmv"] - orders["discount"])
        + orders["delivery_fee"]
        - GROSS_MARGIN_ON_GOODS * orders["refunded_gmv"]
    )
    orders["margin_before_store_cost"] = (
        orders["net_revenue_primary"] - orders["rider_cost"] - PACKAGING_COST_PER_ORDER
    )
    orders["margin_before_store_cost_full_refund"] = (
        GROSS_MARGIN_ON_GOODS * (orders["gmv"] - orders["discount"])
        + orders["delivery_fee"] - orders["refunded_gmv"]
        - orders["rider_cost"] - PACKAGING_COST_PER_ORDER
    )

    assignments["customer_id"] = assignments["customer_id"].astype(str)
    customers["customer_id"] = customers["customer_id"].astype(str)
    if assignments["customer_id"].duplicated().any():
        raise ValueError("Processed assignment dimension has duplicate customer IDs")
    if customers["customer_id"].duplicated().any():
        raise ValueError("Processed customer dimension has duplicate customer IDs")
    if set(assignments["customer_id"]) != set(customers["customer_id"]):
        raise ValueError("Processed experiment assignment/customer coverage does not reconcile")
    if not set(assignments["experiment_group"].unique()).issubset({"control", "free_delivery"}):
        raise ValueError("Unexpected experiment group in processed assignment table")
    orders["customer_id"] = orders["customer_id"].astype(str)
    orders = orders.merge(
        assignments[["customer_id", "experiment_group"]],
        on="customer_id", how="left", validate="many_to_one",
    )
    if orders["experiment_group"].isna().any():
        raise ValueError("A cleaned order customer has no experiment assignment")
    orders["week_number"] = (
        (orders["created_at_ist"].dt.tz_localize(None).dt.normalize()
         - orders["created_at_ist"].dt.tz_localize(None).dt.normalize().min()).dt.days // 7 + 1
    ).astype(int)

    stores["night_enabled_bool"] = stores["night_enabled"].astype(str).str.casefold().eq("true")
    if stores["store_id"].duplicated().any():
        raise ValueError("Processed stores dimension has duplicate store IDs")
    if not stores["city"].isin(orders["city"].unique()).all():
        raise ValueError("Store city is not present in the cleaned order city set")
    if not validation["Validation status"].astype(str).str.startswith("PASS").all():
        raise ValueError("Stage 3 metric_validation.csv contains a failed check")

    # Reconcile the pre-aggregated Stage 3 files before using the dashboard.
    launch_share_row = validation.loc[
        validation["Metric name"].eq("Night order share since launch")
    ].iloc[0]
    expected_launch_orders = int(float(launch_share_row["Denominator"]))
    hourly_orders = int(pd.to_numeric(
        hourly_reference.loc[hourly_reference["row_type"].eq("hour"), "orders_since_launch"],
        errors="raise",
    ).sum())
    if hourly_orders != expected_launch_orders:
        raise ValueError("Stage 3 hourly order totals do not match metric_validation.csv")
    if int(pd.to_numeric(city_reference["delivered_orders_since_launch"], errors="raise").sum()) != expected_launch_orders:
        raise ValueError("Stage 3 city order totals do not match metric_validation.csv")
    expected_city_net = sum(
        float(row["Result"])
        for _, row in validation.loc[validation["Metric name"].str.startswith("Net GMV by city")].iterrows()
    )
    actual_city_net = float(pd.to_numeric(city_reference["net_gmv_inr"], errors="raise").sum())
    if not np.isclose(actual_city_net, expected_city_net, atol=0.02, rtol=0):
        raise ValueError("Stage 3 city net GMV does not match metric_validation.csv")
    experiment_rates = experiment_reference.loc[
        experiment_reference["scope"].eq("overall")
        & experiment_reference["metric"].eq("night_orders_per_assigned_user")
    ]
    if set(experiment_rates["group"]) != {"control", "free_delivery"}:
        raise ValueError("Stage 3 experiment reference is missing an experiment group")
    reference_assigned = experiment_reference.loc[
        experiment_reference["scope"].eq("overall")
        & experiment_reference["metric"].eq("assigned_users")
    ]
    actual_assigned = assignments["experiment_group"].value_counts().to_dict()
    for _, reference_row in reference_assigned.iterrows():
        group = reference_row["group"]
        if int(actual_assigned.get(group, 0)) != int(float(reference_row["numerator"])):
            raise ValueError("Processed assignment group count differs from Stage 3")
    full_launch_night = orders.loc[
        orders["order_date"].ge(LAUNCH_DATE) & orders["is_night"]
    ]
    actual_night_orders_by_group = full_launch_night["experiment_group"].value_counts().to_dict()
    for _, reference_row in experiment_rates.iterrows():
        group = reference_row["group"]
        if int(actual_night_orders_by_group.get(group, 0)) != int(float(reference_row["numerator"])):
            raise ValueError("Processed night-order total differs from Stage 3 experiment output")

    first_order_date = min(orders["order_date"])
    last_order_date = max(orders["order_date"])
    observation_end = date.fromisoformat(config["observation_end_date"])
    if week_number(LAUNCH_DATE, first_order_date) != 9:
        raise ValueError("The processed date anchor no longer places launch in week 9")
    return {
        "orders": orders,
        "refunds": refunds,
        "stores": stores,
        "customers": customers,
        "assignments": assignments,
        "hourly_reference": hourly_reference,
        "city_reference": city_reference,
        "experiment_reference": experiment_reference,
        "validation": validation,
        "config": config,
        "first_order_date": first_order_date,
        "last_order_date": last_order_date,
        "observation_end": observation_end,
        "eligible_refund_count": eligible_refund_count,
    }


def filtered_orders(
    data: Dict[str, object],
    cities: Sequence[str],
    start_date: date,
    end_date: date,
    week_choice: Optional[int],
    group_choice: str,
) -> pd.DataFrame:
    """Apply shared city/date/week/group filters to already-cleaned orders."""
    orders = data["orders"]
    mask = orders["order_date"].between(start_date, end_date)
    if cities:
        mask &= orders["city"].isin(cities)
    if week_choice is not None:
        mask &= orders["week_number"].eq(week_choice)
    if group_choice != "Both":
        group_value = "free_delivery" if group_choice == "Free Delivery" else "control"
        mask &= orders["experiment_group"].eq(group_value)
    return orders.loc[mask]


def period_bounds(
    selected_start: date,
    selected_end: date,
    first_order_date: date,
    week_choice: Optional[int],
) -> Tuple[date, date]:
    """Return the date intersection used for orders and store-night costs."""
    start = max(selected_start, first_order_date)
    end = selected_end
    if week_choice is not None:
        week_start = first_order_date + timedelta(days=(week_choice - 1) * 7)
        start = max(start, week_start)
        end = min(end, week_start + timedelta(days=6))
    return start, end


def store_cost_allocation(
    all_group_orders: pd.DataFrame,
    selected_group_orders: pd.DataFrame,
    data: Dict[str, object],
    cities: Sequence[str],
    start_date: date,
    end_date: date,
    group_choice: str,
    include_night: bool,
) -> Dict[str, float]:
    """Allocate selected city/date store-night costs, including zero-order nights.

    For Both, the entire pool belongs to the selected cohort. For one treatment
    arm, order-bearing store-night costs are attributed by that arm's order
    share within the store-night, and zero-order-night costs by its overall
    night-order share. This matches the documented Stage 3 experiment allocation.
    """
    if not include_night or end_date < max(start_date, LAUNCH_DATE):
        return {"allocated_cost": 0.0, "full_pool": 0.0, "zero_order_cost": 0.0, "zero_order_nights": 0.0}
    cost_start = max(start_date, LAUNCH_DATE)
    cost_end = min(end_date, data["observation_end"])
    if cost_end < cost_start:
        return {"allocated_cost": 0.0, "full_pool": 0.0, "zero_order_cost": 0.0, "zero_order_nights": 0.0}

    chosen_cities = set(cities)
    stores = data["stores"]
    enabled = stores.loc[stores["night_enabled_bool"]]
    if chosen_cities:
        enabled = enabled.loc[enabled["city"].isin(chosen_cities)]
    enabled_ids = set(enabled["store_id"].astype(str))
    night_count = (cost_end - cost_start).days + 1
    full_pool = fixed_store_cost_pool(
        len(enabled_ids), night_count,
        float(data["config"]["night_store_cost_per_store_per_night_inr"]),
    )
    per_store_cost = float(data["config"]["night_store_cost_per_store_per_night_inr"])
    all_night = all_group_orders.loc[
        all_group_orders["order_date"].between(cost_start, cost_end)
        & all_group_orders["is_night"]
        & all_group_orders["store_id"].astype(str).isin(enabled_ids)
    ]
    selected_night = selected_group_orders.loc[
        selected_group_orders["order_date"].between(cost_start, cost_end)
        & selected_group_orders["is_night"]
        & selected_group_orders["store_id"].astype(str).isin(enabled_ids)
    ]
    occupied = all_night.groupby(["store_id", "order_date"], sort=False).size()
    zero_order_nights = max(0, len(enabled_ids) * night_count - len(occupied))
    zero_order_cost = zero_order_nights * per_store_cost

    if group_choice == "Both":
        return {
            "allocated_cost": full_pool,
            "full_pool": full_pool,
            "zero_order_cost": zero_order_cost,
            "zero_order_nights": float(zero_order_nights),
        }
    selected_counts = selected_night.groupby(["store_id", "order_date"], sort=False).size()
    order_bearing_allocation = 0.0
    for key, total_orders in occupied.items():
        group_orders = int(selected_counts.get(key, 0))
        if group_orders:
            order_bearing_allocation += per_store_cost * group_orders / int(total_orders)
    group_share = safe_ratio(len(selected_night), len(all_night))
    if not math.isfinite(group_share):
        group_share = 0.0
    allocated = order_bearing_allocation + zero_order_cost * group_share
    return {
        "allocated_cost": allocated,
        "full_pool": full_pool,
        "zero_order_cost": zero_order_cost,
        "zero_order_nights": float(zero_order_nights),
    }


def daypart_metrics(
    selected_orders: pd.DataFrame,
    all_group_orders: pd.DataFrame,
    data: Dict[str, object],
    cities: Sequence[str],
    start_date: date,
    end_date: date,
    group_choice: str,
    daypart: str,
) -> Dict[str, float]:
    if daypart == "Night":
        part = selected_orders.loc[selected_orders["is_night"]]
    elif daypart == "Day":
        part = selected_orders.loc[~selected_orders["is_night"]]
    else:
        part = selected_orders
    cost = store_cost_allocation(
        all_group_orders, part, data, cities, start_date, end_date, group_choice,
        include_night=daypart != "Day",
    )
    count = len(part)
    gross_gmv = float(part["gmv"].sum())
    refund = float(part["refunded_gmv"].sum())
    primary_before_cost = float(part["margin_before_store_cost"].sum())
    alternative_before_cost = float(part["margin_before_store_cost_full_refund"].sum())
    contribution = primary_before_cost - cost["allocated_cost"]
    alternative = alternative_before_cost - cost["allocated_cost"]
    on_time_count = int((part["delivered_minutes"] <= part["promised_minutes"]).sum())
    return {
        "orders": float(count),
        "gmv": gross_gmv,
        "refund": refund,
        "net_gmv": gross_gmv - refund,
        "aov_gmv": safe_ratio(gross_gmv, count),
        "refund_rate": safe_ratio(refund, gross_gmv),
        "on_time_count": float(on_time_count),
        "on_time_rate": safe_ratio(on_time_count, count),
        "rider_cost": float(part["rider_cost"].sum()),
        "packaging_cost": count * PACKAGING_COST_PER_ORDER,
        "margin_before_store_cost": primary_before_cost,
        "net_revenue_primary": float(part["net_revenue_primary"].sum()),
        "store_cost": cost["allocated_cost"],
        "store_cost_pool": cost["full_pool"],
        "zero_order_store_cost": cost["zero_order_cost"],
        "zero_order_store_nights": cost["zero_order_nights"],
        "contribution_margin": contribution,
        "contribution_margin_per_order": safe_ratio(contribution, count),
        "alternative_margin": alternative,
        "alternative_margin_per_order": safe_ratio(alternative, count),
    }


def experiment_summary(
    data: Dict[str, object],
    all_group_orders: pd.DataFrame,
    cities: Sequence[str],
    start_date: date,
    end_date: date,
    group_choice: str,
) -> Tuple[pd.DataFrame, Dict[str, float]]:
    """Calculate both experimental arms using assigned users, including zeros."""
    assignments = data["assignments"]
    if cities:
        assigned_scope = assignments.loc[assignments["customer_city"].isin(cities)]
    else:
        assigned_scope = assignments
    order_scope = all_group_orders.loc[
        all_group_orders["order_date"].between(max(start_date, LAUNCH_DATE), end_date)
        & all_group_orders["is_night"]
    ]
    group_rows = []
    moments = {}
    for group in ("free_delivery", "control"):
        users = assigned_scope.loc[assigned_scope["experiment_group"].eq(group), "customer_id"]
        orders = order_scope.loc[order_scope["experiment_group"].eq(group)]
        order_counts = orders.groupby("customer_id").size()
        user_vector = order_counts.reindex(users.tolist(), fill_value=0).to_numpy(dtype=float)
        n_users = len(user_vector)
        n_orders = int(user_vector.sum())
        converters = int((user_vector > 0).sum())
        mean = float(user_vector.mean()) if n_users else 0.0
        variance = float(np.var(user_vector, ddof=1)) if n_users > 1 else 0.0
        cost = store_cost_allocation(
            all_group_orders, orders, data, cities, start_date, end_date, group,
            include_night=True,
        )
        gmv = float(orders["gmv"].sum())
        refunds = float(orders["refunded_gmv"].sum())
        cm = float(orders["margin_before_store_cost"].sum()) - cost["allocated_cost"]
        group_rows.append({
            "Group": "Free Delivery" if group == "free_delivery" else "Control",
            "Assigned customers": n_users,
            "Night orders": n_orders,
            "Night orders / assigned user": mean,
            "Night converters": converters,
            "Night conversion": safe_ratio(converters, n_users),
            "Night order frequency / converter": safe_ratio(n_orders, converters),
            "Night AOV (GMV)": safe_ratio(gmv, n_orders),
            "Night refunded GMV": refunds,
            "Night refund rate": safe_ratio(refunds, gmv),
            "Night contribution margin": cm,
            "Night contribution margin / order": safe_ratio(cm, n_orders),
        })
        moments[group] = (mean, variance, n_users)

    free_mean, free_variance, free_users = moments["free_delivery"]
    control_mean, control_variance, control_users = moments["control"]
    if free_mean > 0 and control_mean > 0:
        lift, ci_low, ci_high, p_value = lift_and_delta_ci(
            free_mean, free_variance, free_users,
            control_mean, control_variance, control_users,
        )
    else:
        lift, ci_low, ci_high, p_value = float("nan"), float("nan"), float("nan"), float("nan")
    effects = {
        "lift": lift,
        "lift_ci_low": ci_low,
        "lift_ci_high": ci_high,
        "p_value": p_value,
        "free_mean": free_mean,
        "control_mean": control_mean,
        "free_users": float(free_users),
        "control_users": float(control_users),
    }
    return pd.DataFrame(group_rows), effects


def build_city_metrics(
    all_group_orders: pd.DataFrame,
    data: Dict[str, object],
    cities: Sequence[str],
    start_date: date,
    end_date: date,
    group_choice: str,
) -> pd.DataFrame:
    rows = []
    for city in cities:
        city_all_orders = all_group_orders.loc[all_group_orders["city"].eq(city)]
        if city_all_orders.empty:
            continue
        if group_choice == "Both":
            city_selected_orders = city_all_orders
        else:
            chosen_group = "free_delivery" if group_choice == "Free Delivery" else "control"
            city_selected_orders = city_all_orders.loc[city_all_orders["experiment_group"].eq(chosen_group)]
        night = daypart_metrics(
            city_selected_orders, city_all_orders, data, [city], start_date, end_date, group_choice, "Night"
        )
        day = daypart_metrics(
            city_selected_orders, city_all_orders, data, [city], start_date, end_date, group_choice, "Day"
        )
        all_parts = daypart_metrics(
            city_selected_orders, city_all_orders, data, [city], start_date, end_date, group_choice, "Both"
        )
        night_customers = city_selected_orders.loc[city_selected_orders["is_night"], "customer_id"].value_counts()
        rows.append({
            "City": city,
            "Delivered orders": int(len(city_selected_orders)),
            "Net GMV": all_parts["net_gmv"],
            "Night orders": int(night["orders"]),
            "Night order share": safe_ratio(night["orders"], len(city_selected_orders)),
            "Night contribution margin / order": night["contribution_margin_per_order"],
            "Day contribution margin / order": day["contribution_margin_per_order"],
            "Refund rate": all_parts["refund_rate"],
            "Night customers": int(len(night_customers)),
            "Repeat night customers": int((night_customers >= 2).sum()),
            "Night repeat rate": safe_ratio(int((night_customers >= 2).sum()), len(night_customers)),
        })
    return pd.DataFrame(rows)


def hourly_metrics(
    launch_orders_all_groups: pd.DataFrame,
    selected_orders: pd.DataFrame,
    data: Dict[str, object],
    cities: Sequence[str],
    start_date: date,
    end_date: date,
    group_choice: str,
) -> pd.DataFrame:
    rows = []
    all_enabled = data["stores"].loc[data["stores"]["night_enabled_bool"], "store_id"].astype(str)
    enabled_ids = set(all_enabled)
    selected_night = selected_orders.loc[
        selected_orders["is_night"] & selected_orders["store_id"].astype(str).isin(enabled_ids)
    ]
    all_night = launch_orders_all_groups.loc[
        launch_orders_all_groups["is_night"]
        & launch_orders_all_groups["store_id"].astype(str).isin(enabled_ids)
    ]
    all_counts = all_night.groupby(["store_id", "order_date"]).size()
    selected_hour_counts = selected_night.groupby(["store_id", "order_date", "hour"]).size()
    for hour in range(24):
        hour_orders = selected_orders.loc[selected_orders["hour"].eq(hour)]
        order_bearing_cost = 0.0
        if hour < NIGHT_END_HOUR:
            for key, count_at_hour in selected_hour_counts.items():
                if int(key[2]) == hour:
                    store_night = (key[0], key[1])
                    total_count = int(all_counts.get(store_night, count_at_hour))
                    order_bearing_cost += (
                        float(data["config"]["night_store_cost_per_store_per_night_inr"])
                        * int(count_at_hour) / total_count
                    )
        margin = float(hour_orders["margin_before_store_cost"].sum()) - order_bearing_cost
        rows.append({
            "hour": hour,
            "daypart": "Night" if hour < NIGHT_END_HOUR else "Day",
            "orders": int(len(hour_orders)),
            "GMV": float(hour_orders["gmv"].sum()),
            "Contribution margin": margin,
            "Contribution margin / order": safe_ratio(margin, len(hour_orders)),
            "Rider cost": float(hour_orders["rider_cost"].sum()),
            "Packaging cost": len(hour_orders) * PACKAGING_COST_PER_ORDER,
            "Order-bearing store cost": order_bearing_cost,
        })
    return pd.DataFrame(rows)


def styled_plot(fig: go.Figure, height: int = 360) -> go.Figure:
    fig.update_layout(
        template="plotly_dark",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color=LIGHT, family="Inter, Segoe UI, sans-serif"),
        margin=dict(l=18, r=16, t=45, b=18),
        height=height,
        legend_title_text="",
    )
    fig.update_xaxes(gridcolor="rgba(156,163,175,0.12)", zerolinecolor="rgba(156,163,175,0.18)")
    fig.update_yaxes(gridcolor="rgba(156,163,175,0.12)", zerolinecolor="rgba(156,163,175,0.18)")
    return fig


def night_shading(fig: go.Figure) -> go.Figure:
    fig.add_vrect(
        x0=-0.5, x1=NIGHT_END_HOUR - 0.5,
        fillcolor=TEAL, opacity=0.10, line_width=0,
        annotation_text="Official night • 00:00–04:00 IST",
        annotation_position="top left", annotation_font_color=TEAL,
    )
    return fig


def main() -> None:
    st.set_page_config(
        page_title="Zippto Night Owl | Business Dashboard",
        page_icon="🌙",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    st.markdown(
        """
        <style>
        [data-testid="stAppViewContainer"] { background: #0B1220; }
        [data-testid="stSidebar"] { background: #101A2B; border-right: 1px solid #243247; }
        [data-testid="stMetric"] { background: #111B2E; border: 1px solid #243247;
          border-radius: 12px; padding: 14px 16px; }
        [data-testid="stMetricLabel"] { color: #AAB5C5; }
        [data-testid="stMetricValue"] { color: #F8FAFC; }
        .hero-subtitle { color: #9CA3AF; font-size: 1rem; margin-top: -0.55rem; }
        .section-note { color: #9CA3AF; font-size: 0.9rem; }
        </style>
        """,
        unsafe_allow_html=True,
    )

    try:
        data = load_dashboard_data()
    except Exception as error:
        st.error("Dashboard data could not be loaded: " + str(error))
        st.info("Run `python dashboard/prepare_dashboard_data.py` after Stage 3, then restart Streamlit.")
        st.stop()

    orders = data["orders"]
    cities = sorted(orders["city"].dropna().unique().tolist())
    min_date = data["first_order_date"]
    max_date = data["observation_end"]
    first_week = int(orders["week_number"].min())
    last_week = int(orders["week_number"].max())
    week_labels = {None: "All weeks"}
    for week_id in range(first_week, last_week + 1):
        start = min_date + timedelta(days=(week_id - 1) * 7)
        end = min(start + timedelta(days=6), data["last_order_date"])
        week_labels[week_id] = "Week {:02d} · {} to {}".format(week_id, start.isoformat(), end.isoformat())
    label_to_week = {label: key for key, label in week_labels.items()}

    st.sidebar.markdown("## Filters")
    city_options = ["All cities"] + cities
    chosen_city_labels = st.sidebar.multiselect("City", city_options, default=["All cities"])
    if "All cities" in chosen_city_labels or not chosen_city_labels:
        selected_cities = cities
        if not chosen_city_labels:
            st.sidebar.caption("No city selected; using all cities.")
    else:
        selected_cities = chosen_city_labels

    time_mode = st.sidebar.radio("Time period", ["All available dates", "Custom date range"], index=0)
    if time_mode == "All available dates":
        selected_start, selected_end = min_date, max_date
        st.sidebar.caption("{} through {}".format(min_date, max_date))
    else:
        chosen_dates = st.sidebar.date_input(
            "Date range",
            value=(min_date, max_date),
            min_value=min_date,
            max_value=max_date,
            help="The last observation date includes a night-store cost even though no cleaned delivered order occurred that day.",
        )
        if isinstance(chosen_dates, (tuple, list)) and len(chosen_dates) == 2:
            selected_start, selected_end = chosen_dates
        elif isinstance(chosen_dates, (tuple, list)) and len(chosen_dates) == 1:
            selected_start = selected_end = chosen_dates[0]
        else:
            selected_start = selected_end = chosen_dates
        if selected_start > selected_end:
            st.sidebar.error("Start date must be on or before end date.")
            selected_start, selected_end = selected_end, selected_start

    daypart = st.sidebar.selectbox("Daypart", ["Both", "Night", "Day"], index=0)
    group_choice = st.sidebar.selectbox("Experiment group", ["Both", "Free Delivery", "Control"], index=0)
    week_label = st.sidebar.selectbox("Week", list(label_to_week.keys()), index=0)
    week_choice = label_to_week[week_label]
    active_start, active_end = period_bounds(
        selected_start, selected_end, min_date, week_choice
    )
    if active_end < active_start:
        st.warning("The selected date and week filters do not overlap. Metrics are empty for this selection.")

    all_filtered_no_group = filtered_orders(
        data, selected_cities, selected_start, selected_end, week_choice, "Both"
    )
    selected_history = filtered_orders(
        data, selected_cities, selected_start, selected_end, week_choice, group_choice
    )
    launch_all_no_group = all_filtered_no_group.loc[all_filtered_no_group["order_date"] >= LAUNCH_DATE]
    launch_selected = selected_history.loc[selected_history["order_date"] >= LAUNCH_DATE]
    if daypart == "Night":
        active_orders = launch_selected.loc[launch_selected["is_night"]]
    elif daypart == "Day":
        active_orders = launch_selected.loc[~launch_selected["is_night"]]
    else:
        active_orders = launch_selected

    st.title("Zippto Night Owl")
    st.markdown(
        '<div class="hero-subtitle">Night Operations &nbsp;|&nbsp; Profitability &nbsp;|&nbsp; Customer Habit &nbsp;|&nbsp; Free Delivery Experiment</div>',
        unsafe_allow_html=True,
    )
    st.caption(
        "Night = 00:00–04:00 IST. Launch = 28 September 2026. "
        "General launch KPIs and comparisons use delivered, non-test orders from launch onward. "
        "The delivered-orders card includes the full selected history."
    )
    st.caption(
        "Night share and night repeat keep their official both-daypart/night definitions. "
        "The Night-vs-Day section always shows both dayparts; the Daypart filter does not apply there or to the experiment."
    )

    active_metrics = daypart_metrics(
        active_orders, all_filtered_no_group.loc[all_filtered_no_group["order_date"] >= LAUNCH_DATE],
        data, selected_cities, active_start, active_end, group_choice, daypart,
    )
    all_launch_selected = launch_selected
    night_selected = all_launch_selected.loc[all_launch_selected["is_night"]]
    repeat_counts = night_selected.groupby("customer_id").size()
    repeat_customers = int((repeat_counts >= 2).sum())
    night_customer_count = int(len(repeat_counts))
    launch_total_for_share = len(all_launch_selected)
    night_share = safe_ratio(len(night_selected), launch_total_for_share)
    if daypart == "Night":
        history_order_count = int(selected_history["is_night"].sum())
    elif daypart == "Day":
        history_order_count = int((~selected_history["is_night"]).sum())
    else:
        history_order_count = len(selected_history)

    kpi_values = [
        ("Delivered orders", f"{history_order_count:,}", "Selected history, daypart, city, week, and group"),
        ("Net GMV", money(active_metrics["net_gmv"]), "Launch cohort · full-value refunds deducted"),
        ("Average order value", money(active_metrics["aov_gmv"]), "Gross GMV / selected delivered orders"),
        ("Contribution margin / order", money(active_metrics["contribution_margin_per_order"]), "Primary 22% refund-revenue model"),
        ("Total contribution margin", money(active_metrics["contribution_margin"]), "Includes allocated night store costs"),
        ("Night order share", percent(night_share), "Both dayparts · launch cohort"),
        ("Night repeat rate", percent(safe_ratio(repeat_customers, night_customer_count)), "2+ night orders / night customers"),
        ("On-time delivery", percent(active_metrics["on_time_rate"]), f"{int(active_metrics['on_time_count']):,} on time / {int(active_metrics['orders']):,}"),
        ("Refund rate", percent(active_metrics["refund_rate"]), "Eligible refund GMV / gross GMV"),
    ]
    for start in (0, 3, 6):
        cols = st.columns(3)
        for column, (label, value, caption) in zip(cols, kpi_values[start:start + 3]):
            column.metric(label, value)
            column.caption(caption)
    if active_metrics["contribution_margin_per_order"] < 0:
        st.warning("Contribution margin is negative for the current selection. The amount includes night store costs when Night is included.")

    comparison_orders = launch_selected
    night_values = daypart_metrics(
        comparison_orders, launch_all_no_group, data, selected_cities,
        active_start, active_end, group_choice, "Night",
    )
    day_values = daypart_metrics(
        comparison_orders, launch_all_no_group, data, selected_cities,
        active_start, active_end, group_choice, "Day",
    )
    comparison = pd.DataFrame([
        {"Metric": "Delivered orders", "Night": night_values["orders"], "Day": day_values["orders"], "Unit": "orders"},
        {"Metric": "GMV", "Night": night_values["gmv"], "Day": day_values["gmv"], "Unit": "₹"},
        {"Metric": "Average order value", "Night": night_values["aov_gmv"], "Day": day_values["aov_gmv"], "Unit": "₹ / order"},
        {"Metric": "On-time delivery", "Night": night_values["on_time_rate"], "Day": day_values["on_time_rate"], "Unit": "%"},
        {"Metric": "Refund rate", "Night": night_values["refund_rate"], "Day": day_values["refund_rate"], "Unit": "%"},
        {"Metric": "Contribution margin / order", "Night": night_values["contribution_margin_per_order"], "Day": day_values["contribution_margin_per_order"], "Unit": "₹ / order"},
    ])

    overview_tab, hourly_tab, city_tab, customer_tab, experiment_tab, cost_tab, method_tab = st.tabs([
        "Overview", "Hourly performance", "City profitability", "Customer habit",
        "Free delivery experiment", "Refunds & costs", "Methodology & data",
    ])

    with overview_tab:
        st.subheader("Night vs Day")
        st.caption("Always compares both dayparts within the selected city, date, week, and experiment-group filters; it is limited to the launch cohort.")
        display_comparison = comparison.copy()
        display_comparison["Night"] = display_comparison.apply(
            lambda row: percent(row["Night"]) if row["Unit"] == "%" else money(row["Night"])
            if row["Unit"] != "orders" else "{:,.0f}".format(row["Night"]), axis=1
        )
        display_comparison["Day"] = comparison.apply(
            lambda row: percent(row["Day"]) if row["Unit"] == "%" else money(row["Day"])
            if row["Unit"] != "orders" else "{:,.0f}".format(row["Day"]), axis=1
        )
        st.dataframe(display_comparison[["Metric", "Night", "Day"]], hide_index=True, width="stretch")
        c1, c2 = st.columns(2)
        volume_frame = pd.DataFrame([
            {"Daypart": "Night", "Orders": night_values["orders"], "GMV": night_values["gmv"]},
            {"Daypart": "Day", "Orders": day_values["orders"], "GMV": day_values["gmv"]},
        ])
        fig = px.bar(volume_frame, x="Daypart", y="Orders", color="Daypart",
                     color_discrete_map={"Night": TEAL, "Day": "#64748B"},
                     title="Delivered order volume", text_auto=",.0f")
        c1.plotly_chart(styled_plot(fig, 330), width="stretch")
        fig = px.bar(volume_frame, x="Daypart", y="GMV", color="Daypart",
                     color_discrete_map={"Night": TEAL, "Day": "#64748B"},
                     title="Gross GMV", text_auto=".3s")
        fig.update_yaxes(tickprefix="₹")
        c2.plotly_chart(styled_plot(fig, 330), width="stretch")
        st.caption("Contribution margin is shown under the primary refund convention. The alternative full-principal refund scenario is in Refunds & costs.")

    with hourly_tab:
        st.subheader("Hourly operating profile")
        st.caption("Hours use IST order placement time. Shaded hours 00:00–03:59 are the official night window. The hourly contribution chart spreads order-bearing store-night costs over those orders; zero-order store-night cost is displayed separately below.")
        hourly = hourly_metrics(
            launch_all_no_group, active_orders, data, selected_cities,
            active_start, active_end, group_choice,
        )
        hourly = hourly.loc[hourly["hour"].between(0, 23)]
        left, right = st.columns(2)
        fig = px.bar(hourly, x="hour", y="orders", title="Delivered orders by IST hour",
                     color="daypart", color_discrete_map={"Night": TEAL, "Day": "#64748B"},
                     hover_data={"hour": True, "orders": ":,", "GMV": ":,.2f"})
        night_shading(fig)
        fig.update_xaxes(tickmode="linear", dtick=1, tickformat="02d")
        left.plotly_chart(styled_plot(fig), width="stretch")
        fig = px.bar(hourly, x="hour", y="GMV", title="Gross GMV by IST hour",
                     color="daypart", color_discrete_map={"Night": TEAL, "Day": "#64748B"},
                     hover_data={"hour": True, "orders": ":,", "GMV": ":,.2f"})
        night_shading(fig)
        fig.update_xaxes(tickmode="linear", dtick=1, tickformat="02d")
        fig.update_yaxes(tickprefix="₹")
        right.plotly_chart(styled_plot(fig), width="stretch")
        left, right = st.columns(2)
        fig = px.bar(hourly, x="hour", y="Contribution margin", title="Contribution margin by IST hour",
                     color="Contribution margin", color_continuous_scale=[CORAL, "#64748B", TEAL],
                     hover_data={"orders": ":,", "Order-bearing store cost": ":,.2f"})
        night_shading(fig)
        fig.update_xaxes(tickmode="linear", dtick=1, tickformat="02d")
        fig.update_yaxes(tickprefix="₹")
        left.plotly_chart(styled_plot(fig), width="stretch")
        fig = px.bar(hourly, x="hour", y="Contribution margin / order",
                     title="Contribution margin per order by IST hour",
                     color="Contribution margin / order",
                     color_continuous_scale=[CORAL, "#64748B", TEAL],
                     hover_data={"orders": ":,", "Contribution margin": ":,.2f"})
        night_shading(fig)
        fig.update_xaxes(tickmode="linear", dtick=1, tickformat="02d")
        fig.update_yaxes(tickprefix="₹")
        right.plotly_chart(styled_plot(fig), width="stretch")
        selected_cost = store_cost_allocation(
            launch_all_no_group, active_orders, data, selected_cities,
            active_start, active_end, group_choice, include_night=daypart != "Day",
        )
        st.metric("Zero-order store-night cost in selected window", money(selected_cost["zero_order_cost"]),
                  help="The cost is included in total contribution margin but has no order hour to assign in the hourly chart.")

    with city_tab:
        st.subheader("City profitability")
        st.caption("Night and day measures use both dayparts, the launch cohort, and current city/date/week/group selections. Each city's store-night pool includes zero-order nights.")
        city_metrics = build_city_metrics(
            launch_all_no_group, data, selected_cities, active_start, active_end, group_choice,
        )
        if city_metrics.empty:
            st.info("No delivered orders match this selection.")
        else:
            plot = city_metrics.sort_values("Night contribution margin / order")
            plot["Margin sign"] = np.where(plot["Night contribution margin / order"] < 0, "Negative", "Positive")
            fig = px.bar(
                plot, x="Night contribution margin / order", y="City", orientation="h",
                color="Margin sign", color_discrete_map={"Negative": CORAL, "Positive": GREEN},
                title="Night contribution margin per order by city",
                hover_data={"Night orders": ":,", "Net GMV": ":,.2f", "Night repeat rate": ":.1%"},
            )
            fig.update_xaxes(tickprefix="₹", zeroline=True, zerolinecolor=LIGHT)
            st.plotly_chart(styled_plot(fig, 390), width="stretch")
            display_city = city_metrics.copy()
            for column in ["Night order share", "Refund rate", "Night repeat rate"]:
                display_city[column] = display_city[column].map(percent)
            for column in ["Net GMV", "Night contribution margin / order", "Day contribution margin / order"]:
                display_city[column] = display_city[column].map(money)
            st.dataframe(display_city, hide_index=True, width="stretch")

    with customer_tab:
        st.subheader("Night customer habit")
        st.caption("Repeat rate = customers with 2+ delivered night orders / customers with at least one delivered night order. This section always uses night orders, independent of the Daypart filter.")
        night_customers = night_selected.groupby("customer_id").size()
        night_customer_count = len(night_customers)
        repeat_customer_count = int((night_customers >= 2).sum())
        daytime_customers = set(
            launch_selected.loc[~launch_selected["is_night"], "customer_id"].unique()
        ) & set(night_customers.index)
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Night customers", f"{night_customer_count:,}")
        c2.metric("2+ night orders", f"{repeat_customer_count:,}")
        c3.metric("Night repeat rate", percent(safe_ratio(repeat_customer_count, night_customer_count)))
        c4.metric("Night orders / night customer", "{:.2f}".format(safe_ratio(len(night_selected), night_customer_count)))
        st.metric(
            "Night customers who also ordered by day",
            percent(safe_ratio(len(daytime_customers), night_customer_count)),
            help="Share of current night customers with at least one daytime order in the same selected city/date/week/group window.",
        )
        frequency = night_customers.value_counts().sort_index().rename_axis("Night orders").reset_index(name="Customers")
        fig = px.bar(frequency, x="Night orders", y="Customers", title="Night order frequency per night customer",
                     color_discrete_sequence=[TEAL], text_auto=",.0f")
        st.plotly_chart(styled_plot(fig, 350), width="stretch")

    with experiment_tab:
        st.subheader("Free delivery experiment")
        st.caption("Official experiment outcome is night orders since assignment. Daypart selection is intentionally ignored. City filters apply to assigned customers using their normalized customer city; time/week filters affect outcomes, while every assigned user in the selected city remains in the denominator. The group filter selects the detail row and weekly line; the lift and confidence interval always compare both arms using each arm's full assigned-user denominator.")
        exp_table_all, effects = experiment_summary(
            data, all_filtered_no_group, selected_cities, active_start, active_end, "Both",
        )
        if effects["free_users"] == 0 or effects["control_users"] == 0:
            st.warning("At least one experiment group has no assigned customers in the selected city filter.")
        else:
            c1, c2, c3, c4 = st.columns(4)
            c1.metric("Night orders / assigned user · Free", "{:.4f}".format(effects["free_mean"]))
            c2.metric("Night orders / assigned user · Control", "{:.4f}".format(effects["control_mean"]))
            c3.metric("Percentage lift", percent(effects["lift"]))
            c4.metric("95% CI for lift", "{} to {}".format(percent(effects["lift_ci_low"]), percent(effects["lift_ci_high"])))
            st.caption("Two-sided user-level large-sample test p-value: {:.4g}. Includes zero-order assigned users; variance and confidence interval are calculated at customer level.".format(effects["p_value"]))

            left, right = st.columns(2)
            if group_choice == "Both":
                exp_table = exp_table_all
            else:
                requested_group = "Free Delivery" if group_choice == "Free Delivery" else "Control"
                exp_table = exp_table_all.loc[exp_table_all["Group"].eq(requested_group)]
            fig = px.bar(exp_table, x="Group", y="Night orders / assigned user", color="Group",
                         color_discrete_map={"Free Delivery": TEAL, "Control": "#64748B"},
                         title="Night orders per assigned user", text_auto=".3f")
            left.plotly_chart(styled_plot(fig, 340), width="stretch")
            fig = px.bar(exp_table, x="Group", y="Night conversion", color="Group",
                         color_discrete_map={"Free Delivery": TEAL, "Control": "#64748B"},
                         title="Night order conversion", text_auto=".1%")
            fig.update_yaxes(tickformat=".1%")
            right.plotly_chart(styled_plot(fig, 340), width="stretch")
            display_exp = exp_table.copy()
            for col in ["Night conversion", "Night refund rate"]:
                display_exp[col] = display_exp[col].map(percent)
            for col in ["Night AOV (GMV)", "Night refunded GMV", "Night contribution margin", "Night contribution margin / order"]:
                display_exp[col] = display_exp[col].map(money)
            for col in ["Night orders / assigned user", "Night order frequency / converter"]:
                display_exp[col] = display_exp[col].map(lambda value: "{:.4f}".format(value) if math.isfinite(value) else "—")
            st.dataframe(display_exp, hide_index=True, width="stretch")
            with st.expander("Stage 3 validated all-city, full-launch-window experiment reference"):
                official = data["experiment_reference"].loc[
                    data["experiment_reference"]["scope"].isin(["overall", "effect"])
                    & data["experiment_reference"]["metric"].isin([
                        "assigned_users", "night_order_conversion_rate",
                        "night_orders_per_assigned_user", "night_order_aov",
                        "night_contribution_margin_per_order",
                        "night_orders_per_assigned_user_lift",
                    ])
                ][["metric", "group", "numerator", "denominator", "result", "unit", "ci95_low", "ci95_high", "p_value"]]
                st.dataframe(official, hide_index=True, width="stretch")
                st.caption("This reference always shows the original Stage 3 all-city launch cohort. The main experiment table above responds to the current filters.")

            if active_end >= max(active_start, LAUNCH_DATE):
                first_visible_week = week_number(max(active_start, LAUNCH_DATE), data["first_order_date"])
                last_visible_week = week_number(min(active_end, data["last_order_date"]), data["first_order_date"])
                weeks_to_show = [week_choice] if week_choice is not None else list(
                    range(first_visible_week, last_visible_week + 1)
                )
            else:
                weeks_to_show = []
            weekly_rows = []
            assignment_scope = data["assignments"]
            if selected_cities:
                assignment_scope = assignment_scope.loc[assignment_scope["customer_city"].isin(selected_cities)]
            groups_to_show = ["free_delivery", "control"]
            if group_choice != "Both":
                groups_to_show = ["free_delivery" if group_choice == "Free Delivery" else "control"]
            for visible_week in weeks_to_show:
                weekly_orders = all_filtered_no_group.loc[
                    all_filtered_no_group["week_number"].eq(visible_week)
                    & all_filtered_no_group["order_date"].ge(LAUNCH_DATE)
                    & all_filtered_no_group["is_night"]
                ]
                for group in groups_to_show:
                    assigned_users = int((assignment_scope["experiment_group"] == group).sum())
                    order_count = int((weekly_orders["experiment_group"] == group).sum())
                    weekly_rows.append({
                        "launch_week": visible_week - week_number(LAUNCH_DATE, min_date) + 1,
                        "group": group,
                        "night_orders_per_assigned_user": safe_ratio(order_count, assigned_users),
                        "night_orders": order_count,
                        "assigned_users": assigned_users,
                    })
            weekly = pd.DataFrame(weekly_rows)
            if not weekly.empty:
                fig = px.line(weekly, x="launch_week", y="night_orders_per_assigned_user", color="group", markers=True,
                          title="Weekly night orders per assigned user",
                          color_discrete_map={"free_delivery": TEAL, "control": "#94A3B8"},
                          hover_data={"night_orders": ":,", "assigned_users": ":,"})
            else:
                fig = px.line(title="No post-launch experiment week in this selection")
            fig.update_xaxes(title="Week since launch", dtick=1)
            fig.update_yaxes(title="Night orders / assigned user")
            st.plotly_chart(styled_plot(fig, 350), width="stretch")
            st.info(
                "Assignment group sizes are 21,098 Free Delivery and 20,902 Control. "
                "The assignment file does not document the randomization procedure. "
                "Observed balance checks do not establish randomization, and statistical significance alone does not prove causality."
            )
            st.caption("Weekly outcomes follow the selected city, date, and week. Assigned-user denominators remain the full matching group in the selected customer cities. The line is descriptive and may reflect seasonality or exposure differences.")

    with cost_tab:
        st.subheader("Refund and cost analysis")
        st.caption("Refunds are linked to original delivered orders and counted only when Stage 2 marks the transaction eligible. Refund rate uses full refunded GMV; primary contribution margin applies the 22% goods margin to refunds.")
        c1, c2 = st.columns(2)
        refund_frame = pd.DataFrame([
            {"Daypart": "Night", "GMV": night_values["gmv"], "Refunded GMV": night_values["refund"], "Refund rate": night_values["refund_rate"]},
            {"Daypart": "Day", "GMV": day_values["gmv"], "Refunded GMV": day_values["refund"], "Refund rate": day_values["refund_rate"]},
        ])
        fig = px.bar(refund_frame, x="Daypart", y="Refunded GMV", color="Daypart",
                     color_discrete_map={"Night": TEAL, "Day": "#64748B"},
                     title="Eligible refunded GMV by original order daypart", text_auto=".3s")
        fig.update_yaxes(tickprefix="₹")
        c1.plotly_chart(styled_plot(fig, 330), width="stretch")
        fig = px.bar(refund_frame, x="Daypart", y="Refund rate", color="Daypart",
                     color_discrete_map={"Night": TEAL, "Day": "#64748B"},
                     title="Refund rate by original order daypart", text_auto=".2%")
        fig.update_yaxes(tickformat=".1%")
        c2.plotly_chart(styled_plot(fig, 330), width="stretch")
        selected_cost = store_cost_allocation(
            launch_all_no_group, active_orders, data, selected_cities,
            active_start, active_end, group_choice, include_night=daypart != "Day",
        )
        cost_rows = pd.DataFrame([
            {"Cost/revenue item": "Net revenue after discounts and primary refund impact", "Amount": active_metrics["net_revenue_primary"]},
            {"Cost/revenue item": "Rider costs by order hour", "Amount": -active_metrics["rider_cost"]},
            {"Cost/revenue item": "Packaging", "Amount": -active_metrics["packaging_cost"]},
            {"Cost/revenue item": "Order-bearing store-night cost", "Amount": -(active_metrics["store_cost"] - selected_cost["zero_order_cost"])},
            {"Cost/revenue item": "Zero-order store-night cost", "Amount": -selected_cost["zero_order_cost"]},
            {"Cost/revenue item": "Primary contribution margin", "Amount": active_metrics["contribution_margin"]},
        ])
        cost_rows["Amount"] = cost_rows["Amount"].map(money)
        st.dataframe(cost_rows, hide_index=True, width="stretch")
        alternative_rows = pd.DataFrame([
            {"Daypart": "Night", "Primary CM / order": night_values["contribution_margin_per_order"], "Full-principal refund CM / order": night_values["alternative_margin_per_order"], "Full-principal CM total": night_values["alternative_margin"]},
            {"Daypart": "Day", "Primary CM / order": day_values["contribution_margin_per_order"], "Full-principal refund CM / order": day_values["alternative_margin_per_order"], "Full-principal CM total": day_values["alternative_margin"]},
        ])
        for col in ["Primary CM / order", "Full-principal refund CM / order", "Full-principal CM total"]:
            alternative_rows[col] = alternative_rows[col].map(money)
        st.markdown("#### Refund accounting scenario")
        st.dataframe(alternative_rows, hide_index=True, width="stretch")
        st.caption("Alternative scenario reverses the full refund principal from revenue. The cost sheet does not specify whether refunded delivery fees are also reversed; the dashboard leaves recorded delivery fees unchanged in both scenarios.")

    with method_tab:
        st.subheader("Definitions, sources, and validation")
        st.markdown(
            """
            **Cleaning rules.** Dashboard order metrics use the Stage 2 canonical delivered, non-test file. Repeated order IDs were reconciled upstream; the dashboard does not make new cleaning decisions. Refund records remain separate and only `refund_counting_eligible=True` rows enter calculations.

            **Night and launch.** Night is 00:00–03:59 IST; hour 4 is day. Launch is 28 September 2026 at 00:00 IST. Launch-related comparisons, refunds, customer habit, and experiment outcomes use original delivered orders on or after launch.

            **Primary contribution margin.** `0.22 × (GMV − discount) + delivery fee − 0.22 × eligible refund amount − rider cost for the IST order hour − ₹7 packaging − allocated night store cost`. The full fixed pool charges every night-enabled store for each night in the selected post-launch date window, including nights with no orders.

            **Experiment.** Assigned customers, including those with no order, are the denominator. City filters select assigned users by normalized customer city. Date/week filters select outcome events but do not shrink the assigned-user denominator. The supplied assignment file does not describe the randomization procedure; balance and significance do not prove causal assignment.
            """
        )
        validation = data["validation"].copy()
        st.metric("Stage 3 validation checks", f"{len(validation):,}", "All passed" if validation["Validation status"].astype(str).str.startswith("PASS").all() else "Review failures")
        st.dataframe(validation, hide_index=True, width="stretch")
        st.download_button(
            "Download Stage 3 metric validation CSV",
            validation.to_csv(index=False).encode("utf-8"),
            file_name="stage3_metric_validation.csv",
            mime="text/csv",
        )

    st.divider()
    st.caption(
        "Filtered aggregate detail contains no customer, rider, store, or order identifiers. "
        "For contribution-margin per order, empty selections are shown as — rather than inventing a value."
    )
    with st.expander("Filtered aggregate detail and CSV download"):
        detail = active_orders.groupby(["city", "order_date", "hour", "is_night"], as_index=False).agg(
            delivered_orders=("order_id", "size"),
            gross_gmv=("gmv", "sum"),
            eligible_refunded_gmv=("refunded_gmv", "sum"),
            net_gmv=("net_gmv", "sum"),
            on_time_orders=("is_on_time", "sum"),
        )
        detail = detail.rename(columns={"order_date": "date", "hour": "hour_ist", "is_night": "official_night"})
        st.dataframe(detail, hide_index=True, width="stretch")
        st.download_button(
            "Download filtered aggregate CSV",
            detail.to_csv(index=False).encode("utf-8"),
            file_name="zippto_filtered_aggregate.csv",
            mime="text/csv",
        )


if __name__ == "__main__":
    main()
