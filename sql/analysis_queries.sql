-- SQLite queries run by src/analysis.py against temporary, typed copies of the
-- processed files. Every time filter uses normalized IST local text. Night is
-- the half-open interval [00:00, 04:00), matching rider-cost hours 0 through 3.

-- query: q1_total_delivered_all_weeks
SELECT COUNT(*) AS delivered_orders
FROM clean_orders;

-- query: q2_net_gmv_by_city_since_launch
WITH refund_by_original AS (
    SELECT original_order_id, SUM(refund_amount) AS refund_amount
    FROM refunds
    WHERE refund_counting_eligible = 'True'
      AND refund_link_status IN (
          'linked_unique_raw_original',
          'linked_after_duplicate_reconciliation'
      )
    GROUP BY original_order_id
)
SELECT
    o.city,
    SUM(o.gmv) AS gross_gmv,
    SUM(COALESCE(r.refund_amount, 0)) AS refunded_gmv,
    SUM(o.gmv) - SUM(COALESCE(r.refund_amount, 0)) AS net_gmv
FROM clean_orders AS o
LEFT JOIN refund_by_original AS r ON r.original_order_id = o.order_id
WHERE o.created_at >= '2026-09-28T00:00:00+05:30'
GROUP BY o.city
ORDER BY net_gmv DESC, o.city;

-- query: q3_night_share_since_launch
SELECT
    SUM(CASE WHEN CAST(substr(created_at, 12, 2) AS INTEGER) < 4 THEN 1 ELSE 0 END) AS night_orders,
    COUNT(*) AS delivered_orders,
    1.0 * SUM(CASE WHEN CAST(substr(created_at, 12, 2) AS INTEGER) < 4 THEN 1 ELSE 0 END)
        / COUNT(*) AS night_share
FROM clean_orders
WHERE created_at >= '2026-09-28T00:00:00+05:30';

-- query: q4_average_gmv_by_day_type_since_launch
SELECT
    CASE WHEN CAST(substr(created_at, 12, 2) AS INTEGER) < 4 THEN 'night' ELSE 'day' END AS day_type,
    COUNT(*) AS order_count,
    SUM(gmv) AS gmv,
    AVG(gmv) AS average_order_value
FROM clean_orders
WHERE created_at >= '2026-09-28T00:00:00+05:30'
GROUP BY day_type
ORDER BY CASE day_type WHEN 'night' THEN 0 ELSE 1 END;

-- query: q5_on_time_percentage_since_launch
SELECT
    CASE WHEN CAST(substr(created_at, 12, 2) AS INTEGER) < 4 THEN 'night' ELSE 'day' END AS day_type,
    SUM(CASE WHEN delivered_minutes <= promised_minutes THEN 1 ELSE 0 END) AS on_time_orders,
    COUNT(*) AS delivered_orders,
    100.0 * SUM(CASE WHEN delivered_minutes <= promised_minutes THEN 1 ELSE 0 END)
        / COUNT(*) AS on_time_percent
FROM clean_orders
WHERE created_at >= '2026-09-28T00:00:00+05:30'
GROUP BY day_type
ORDER BY CASE day_type WHEN 'night' THEN 0 ELSE 1 END;

-- query: q6_contribution_margin_per_order_since_launch
WITH refund_by_original AS (
    SELECT original_order_id, SUM(refund_amount) AS refund_amount
    FROM refunds
    WHERE refund_counting_eligible = 'True'
      AND refund_link_status IN (
          'linked_unique_raw_original',
          'linked_after_duplicate_reconciliation'
      )
    GROUP BY original_order_id
), order_margin AS (
    SELECT
        CASE WHEN CAST(substr(o.created_at, 12, 2) AS INTEGER) < 4 THEN 'night' ELSE 'day' END AS day_type,
        o.order_id,
        0.22 * (o.gmv - o.discount) + o.delivery_fee
          - rc.rider_cost_per_order
          - 7.0
          - 0.22 * COALESCE(r.refund_amount, 0) AS margin_before_night_store_cost
    FROM clean_orders AS o
    JOIN rider_costs AS rc ON rc.hour = CAST(substr(o.created_at, 12, 2) AS INTEGER)
    LEFT JOIN refund_by_original AS r ON r.original_order_id = o.order_id
    WHERE o.created_at >= '2026-09-28T00:00:00+05:30'
)
SELECT
    m.day_type,
    COUNT(*) AS order_count,
    SUM(m.margin_before_night_store_cost) AS margin_before_night_store_cost,
    CASE WHEN m.day_type = 'night'
         THEN (SELECT SUM(night_store_cost) FROM store_nights)
         ELSE 0.0 END AS night_store_cost_included,
    SUM(m.margin_before_night_store_cost)
      - CASE WHEN m.day_type = 'night'
             THEN (SELECT SUM(night_store_cost) FROM store_nights)
             ELSE 0.0 END AS contribution_margin,
    (SUM(m.margin_before_night_store_cost)
      - CASE WHEN m.day_type = 'night'
             THEN (SELECT SUM(night_store_cost) FROM store_nights)
             ELSE 0.0 END) / COUNT(*) AS contribution_margin_per_order
FROM order_margin AS m
GROUP BY m.day_type
ORDER BY CASE m.day_type WHEN 'night' THEN 0 ELSE 1 END;

-- query: q7_city_night_contribution_margin_per_order
WITH refund_by_original AS (
    SELECT original_order_id, SUM(refund_amount) AS refund_amount
    FROM refunds
    WHERE refund_counting_eligible = 'True'
      AND refund_link_status IN (
          'linked_unique_raw_original',
          'linked_after_duplicate_reconciliation'
      )
    GROUP BY original_order_id
), night_order_margin AS (
    SELECT
        o.city,
        o.order_id,
        0.22 * (o.gmv - o.discount) + o.delivery_fee
          - rc.rider_cost_per_order
          - 7.0
          - 0.22 * COALESCE(r.refund_amount, 0) AS margin_before_store_cost
    FROM clean_orders AS o
    JOIN rider_costs AS rc ON rc.hour = CAST(substr(o.created_at, 12, 2) AS INTEGER)
    LEFT JOIN refund_by_original AS r ON r.original_order_id = o.order_id
    WHERE o.created_at >= '2026-09-28T00:00:00+05:30'
      AND CAST(substr(o.created_at, 12, 2) AS INTEGER) < 4
), fixed_cost_by_city AS (
    SELECT city, SUM(night_store_cost) AS night_store_cost
    FROM store_nights
    GROUP BY city
)
SELECT
    n.city,
    COUNT(*) AS night_orders,
    SUM(n.margin_before_store_cost) AS margin_before_store_cost,
    COALESCE(f.night_store_cost, 0) AS night_store_cost,
    SUM(n.margin_before_store_cost) - COALESCE(f.night_store_cost, 0) AS contribution_margin,
    (SUM(n.margin_before_store_cost) - COALESCE(f.night_store_cost, 0)) / COUNT(*)
        AS contribution_margin_per_night_order
FROM night_order_margin AS n
LEFT JOIN fixed_cost_by_city AS f ON f.city = n.city
GROUP BY n.city
ORDER BY contribution_margin_per_night_order ASC, n.city;

-- query: q8_night_repeat_rate_since_launch
WITH per_customer AS (
    SELECT customer_id, COUNT(*) AS night_orders
    FROM clean_orders
    WHERE created_at >= '2026-09-28T00:00:00+05:30'
      AND CAST(substr(created_at, 12, 2) AS INTEGER) < 4
    GROUP BY customer_id
)
SELECT
    SUM(CASE WHEN night_orders >= 1 THEN 1 ELSE 0 END) AS customers_with_night_order,
    SUM(CASE WHEN night_orders >= 2 THEN 1 ELSE 0 END) AS repeat_night_customers,
    100.0 * SUM(CASE WHEN night_orders >= 2 THEN 1 ELSE 0 END)
        / SUM(CASE WHEN night_orders >= 1 THEN 1 ELSE 0 END) AS night_repeat_percent
FROM per_customer;

-- query: q9_refund_rate_by_day_type_since_launch
WITH refund_by_original AS (
    SELECT original_order_id, SUM(refund_amount) AS refund_amount
    FROM refunds
    WHERE refund_counting_eligible = 'True'
      AND refund_link_status IN (
          'linked_unique_raw_original',
          'linked_after_duplicate_reconciliation'
      )
    GROUP BY original_order_id
)
SELECT
    CASE WHEN CAST(substr(o.created_at, 12, 2) AS INTEGER) < 4 THEN 'night' ELSE 'day' END AS day_type,
    SUM(COALESCE(r.refund_amount, 0)) AS refunded_gmv,
    SUM(o.gmv) AS gross_gmv,
    100.0 * SUM(COALESCE(r.refund_amount, 0)) / SUM(o.gmv) AS refund_percent
FROM clean_orders AS o
LEFT JOIN refund_by_original AS r ON r.original_order_id = o.order_id
WHERE o.created_at >= '2026-09-28T00:00:00+05:30'
GROUP BY day_type
ORDER BY CASE day_type WHEN 'night' THEN 0 ELSE 1 END;

-- query: q10_duplicate_order_rows_removed
SELECT CAST(value AS INTEGER) AS duplicate_order_rows_removed
FROM summary_metrics
WHERE metric = 'duplicate_rows_removed_from_canonical_views';

-- query: q11_raw_utc_timestamp_rows
SELECT COUNT(*) AS utc_timestamp_rows
FROM raw_timestamps
WHERE substr(created_at, -1) = 'Z';

-- query: q12_night_orders_per_assigned_user
WITH night_order_counts AS (
    SELECT customer_id, COUNT(*) AS night_orders
    FROM clean_orders
    WHERE created_at >= '2026-09-28T00:00:00+05:30'
      AND CAST(substr(created_at, 12, 2) AS INTEGER) < 4
    GROUP BY customer_id
)
SELECT
    a.experiment_group,
    COUNT(*) AS assigned_users,
    SUM(COALESCE(n.night_orders, 0)) AS night_orders,
    1.0 * SUM(COALESCE(n.night_orders, 0)) / COUNT(*) AS night_orders_per_assigned_user
FROM assignments AS a
LEFT JOIN night_order_counts AS n ON n.customer_id = a.customer_id
GROUP BY a.experiment_group
ORDER BY a.experiment_group;
