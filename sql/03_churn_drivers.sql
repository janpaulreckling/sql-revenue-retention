-- =============================================================================
-- 03_churn_drivers.sql  |  Voluntary vs. involuntary churn by plan, tenure, channel
-- -----------------------------------------------------------------------------
-- Churn event = a customer's LAST subscription ended for a cancel reason
-- (voluntary_cancel | involuntary_failed_payment). Plan changes are NOT churn.
-- Monthly churn rate = churn events / customer-months at risk (same segment).
-- Tenure buckets use tenure_idx at the customer's last active month.
-- =============================================================================

-- Customer-level churn events (ROW_NUMBER picks each customer's most recent subscription)
CREATE OR REPLACE TABLE int_churn_events AS
WITH last_sub AS (
    SELECT s.*,
           ROW_NUMBER() OVER (PARTITION BY customer_id ORDER BY start_date DESC, subscription_id DESC) AS rn
    FROM stg_subscriptions s
),
churned AS (
    SELECT customer_id, end_date,
           (DATE_TRUNC('month', end_date) - INTERVAL 1 MONTH)::DATE AS last_active_month,
           CASE end_reason WHEN 'voluntary_cancel' THEN 'Voluntary'
                           WHEN 'involuntary_failed_payment' THEN 'Involuntary' END AS churn_type
    FROM last_sub
    WHERE rn = 1 AND end_reason IN ('voluntary_cancel', 'involuntary_failed_payment')
)
SELECT ch.customer_id,
       ch.churn_type,
       ch.last_active_month,
       m.plan_tier,
       m.acquisition_channel,
       m.cohort_month,
       m.tenure_idx,
       CASE WHEN m.tenure_idx <= 3 THEN '1) M0-M3'
            WHEN m.tenure_idx <= 6 THEN '2) M4-M6'
            WHEN m.tenure_idx <= 12 THEN '3) M7-M12'
            ELSE '4) M13+' END AS tenure_bucket,
       m.net_mrr AS mrr_lost
FROM churned ch
JOIN stg_customer_months m
  ON m.customer_id = ch.customer_id AND m.month = ch.last_active_month;

-- Exposure (denominator): customer-months at risk, same segment keys as the events
CREATE OR REPLACE TABLE int_exposure AS
SELECT customer_id, month, plan_tier, acquisition_channel, cohort_month, tenure_idx,
       CASE WHEN tenure_idx <= 3 THEN '1) M0-M3'
            WHEN tenure_idx <= 6 THEN '2) M4-M6'
            WHEN tenure_idx <= 12 THEN '3) M7-M12'
            ELSE '4) M13+' END AS tenure_bucket
FROM stg_customer_months;

-- 1) Plan tier x churn type
CREATE OR REPLACE TABLE rpt_churn_by_plan AS
WITH exposure AS (
    SELECT plan_tier, COUNT(*) AS customer_months FROM int_exposure GROUP BY plan_tier
),
events AS (
    SELECT plan_tier, churn_type, COUNT(*) AS churned_customers, SUM(mrr_lost) AS mrr_lost
    FROM int_churn_events GROUP BY plan_tier, churn_type
)
SELECT e.plan_tier, e.churn_type, e.churned_customers,
       ROUND(e.mrr_lost, 2) AS mrr_lost,
       ROUND(100.0 * e.churned_customers / NULLIF(SUM(e.churned_customers) OVER (PARTITION BY e.plan_tier), 0), 1) AS share_of_plan_churn_pct,
       x.customer_months,
       ROUND(100.0 * e.churned_customers / NULLIF(x.customer_months, 0), 2) AS monthly_churn_rate_pct
FROM events e JOIN exposure x USING (plan_tier)
ORDER BY e.plan_tier, e.churn_type;

-- 2) Tenure bucket x churn type
CREATE OR REPLACE TABLE rpt_churn_by_tenure AS
WITH exposure AS (
    SELECT tenure_bucket, COUNT(*) AS customer_months FROM int_exposure GROUP BY tenure_bucket
),
events AS (
    SELECT tenure_bucket, churn_type, COUNT(*) AS churned_customers, SUM(mrr_lost) AS mrr_lost
    FROM int_churn_events GROUP BY tenure_bucket, churn_type
)
SELECT e.tenure_bucket, e.churn_type, e.churned_customers,
       ROUND(e.mrr_lost, 2) AS mrr_lost,
       x.customer_months,
       ROUND(100.0 * e.churned_customers / NULLIF(x.customer_months, 0), 2) AS monthly_churn_rate_pct
FROM events e JOIN exposure x USING (tenure_bucket)
ORDER BY e.tenure_bucket, e.churn_type;

-- 3) Plan x tenure heatmap (total monthly churn rate, split voluntary / involuntary)
CREATE OR REPLACE TABLE rpt_churn_plan_tenure AS
WITH exposure AS (
    SELECT plan_tier, tenure_bucket, COUNT(*) AS customer_months
    FROM int_exposure GROUP BY 1, 2
),
events AS (
    SELECT plan_tier, tenure_bucket,
           COUNT(*) FILTER (WHERE churn_type = 'Voluntary')   AS voluntary_churned,
           COUNT(*) FILTER (WHERE churn_type = 'Involuntary') AS involuntary_churned
    FROM int_churn_events GROUP BY 1, 2
)
SELECT x.plan_tier, x.tenure_bucket, x.customer_months,
       COALESCE(e.voluntary_churned, 0)   AS voluntary_churned,
       COALESCE(e.involuntary_churned, 0) AS involuntary_churned,
       ROUND(100.0 * COALESCE(e.voluntary_churned, 0)   / NULLIF(x.customer_months, 0), 2) AS voluntary_rate_pct,
       ROUND(100.0 * COALESCE(e.involuntary_churned, 0) / NULLIF(x.customer_months, 0), 2) AS involuntary_rate_pct,
       ROUND(100.0 * (COALESCE(e.voluntary_churned, 0) + COALESCE(e.involuntary_churned, 0)) / NULLIF(x.customer_months, 0), 2) AS total_rate_pct
FROM exposure x
LEFT JOIN events e USING (plan_tier, tenure_bucket)
ORDER BY x.plan_tier, x.tenure_bucket;

-- 4) Acquisition channel
CREATE OR REPLACE TABLE rpt_churn_by_channel AS
WITH exposure AS (
    SELECT acquisition_channel, COUNT(*) AS customer_months, COUNT(DISTINCT customer_id) AS customers
    FROM int_exposure GROUP BY 1
),
events AS (
    SELECT acquisition_channel,
           COUNT(*) FILTER (WHERE churn_type = 'Voluntary')   AS voluntary_churned,
           COUNT(*) FILTER (WHERE churn_type = 'Involuntary') AS involuntary_churned,
           SUM(mrr_lost) AS mrr_lost
    FROM int_churn_events GROUP BY 1
)
SELECT x.acquisition_channel, x.customers, x.customer_months,
       COALESCE(e.voluntary_churned, 0) AS voluntary_churned,
       COALESCE(e.involuntary_churned, 0) AS involuntary_churned,
       ROUND(COALESCE(e.mrr_lost, 0), 2) AS mrr_lost,
       ROUND(100.0 * COALESCE(e.voluntary_churned, 0)   / NULLIF(x.customer_months, 0), 2) AS voluntary_rate_pct,
       ROUND(100.0 * COALESCE(e.involuntary_churned, 0) / NULLIF(x.customer_months, 0), 2) AS involuntary_rate_pct
FROM exposure x LEFT JOIN events e USING (acquisition_channel)
ORDER BY voluntary_rate_pct DESC;

-- 5) Monthly trend with month-over-month change (LAG) and 3-month rolling average
CREATE OR REPLACE TABLE rpt_churn_monthly_trend AS
WITH active AS (
    SELECT month, COUNT(DISTINCT customer_id) AS active_customers, SUM(net_mrr) AS active_mrr
    FROM stg_customer_months GROUP BY month
),
events AS (
    SELECT last_active_month AS month,
           COUNT(*) FILTER (WHERE churn_type = 'Voluntary')   AS voluntary_churned,
           COUNT(*) FILTER (WHERE churn_type = 'Involuntary') AS involuntary_churned,
           SUM(mrr_lost) AS mrr_lost
    FROM int_churn_events GROUP BY 1
),
joined AS (
    SELECT a.month, a.active_customers, ROUND(a.active_mrr, 2) AS active_mrr,
           COALESCE(e.voluntary_churned, 0)   AS voluntary_churned,
           COALESCE(e.involuntary_churned, 0) AS involuntary_churned,
           ROUND(COALESCE(e.mrr_lost, 0), 2)  AS mrr_lost,
           100.0 * (COALESCE(e.voluntary_churned, 0) + COALESCE(e.involuntary_churned, 0)) / NULLIF(a.active_customers, 0) AS churn_rate_raw
    FROM active a LEFT JOIN events e USING (month)
)
SELECT month, active_customers, active_mrr, voluntary_churned, involuntary_churned, mrr_lost,
       ROUND(churn_rate_raw, 2) AS logo_churn_rate_pct,
       ROUND(churn_rate_raw - LAG(churn_rate_raw) OVER (ORDER BY month), 2) AS mom_change_pts,
       ROUND(AVG(churn_rate_raw) OVER (ORDER BY month ROWS BETWEEN 2 PRECEDING AND CURRENT ROW), 2) AS churn_rate_3m_avg_pct
FROM joined
ORDER BY month;

-- 6) Quarterly churn rate by plan tier, voluntary vs. involuntary (feeds the churn trend chart)
CREATE OR REPLACE TABLE rpt_churn_trend_by_plan AS
WITH exposure AS (
    SELECT DATE_TRUNC('quarter', month)::DATE AS quarter, plan_tier, COUNT(*) AS customer_months
    FROM int_exposure GROUP BY 1, 2
),
events AS (
    SELECT DATE_TRUNC('quarter', last_active_month)::DATE AS quarter, plan_tier,
           COUNT(*) FILTER (WHERE churn_type = 'Voluntary')   AS voluntary_churned,
           COUNT(*) FILTER (WHERE churn_type = 'Involuntary') AS involuntary_churned
    FROM int_churn_events GROUP BY 1, 2
)
SELECT x.quarter, x.plan_tier, x.customer_months,
       COALESCE(e.voluntary_churned, 0)   AS voluntary_churned,
       COALESCE(e.involuntary_churned, 0) AS involuntary_churned,
       ROUND(100.0 * COALESCE(e.voluntary_churned, 0)   / NULLIF(x.customer_months, 0), 2) AS voluntary_rate_pct,
       ROUND(100.0 * COALESCE(e.involuntary_churned, 0) / NULLIF(x.customer_months, 0), 2) AS involuntary_rate_pct
FROM exposure x LEFT JOIN events e USING (quarter, plan_tier)
ORDER BY x.quarter, x.plan_tier;
