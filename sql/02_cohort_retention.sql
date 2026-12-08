-- =============================================================================
-- 02_cohort_retention.sql  |  Monthly signup cohorts: logo retention, NRR, GRR
-- -----------------------------------------------------------------------------
-- Definitions
--   Cohort            = month of customer signup
--   tenure_idx (M)    = months since signup month (M0 = signup month)
--   Logo retention %  = customers still active in month M / cohort size
--   NRR %             = cohort MRR in month M / cohort MRR in M0   (includes expansion,
--                       contraction and churn; can exceed 100%)
--   GRR %             = like NRR but each customer capped at its M0 MRR (no expansion credit)
-- Only observable cells are reported (cohort_month + M <= as_of_month).
-- =============================================================================

-- 1) Cohort x tenure matrix (long format; ready for a heatmap)
CREATE OR REPLACE TABLE rpt_cohort_retention AS
WITH base AS (                                   -- each customer's starting MRR
    SELECT customer_id, cohort_month, net_mrr AS mrr0
    FROM stg_customer_months
    WHERE tenure_idx = 0
),
cohort_size AS (
    SELECT cohort_month, COUNT(*) AS cohort_customers, SUM(mrr0) AS cohort_mrr_m0
    FROM base GROUP BY cohort_month
),
activity AS (
    SELECT b.cohort_month,
           m.tenure_idx,
           COUNT(DISTINCT m.customer_id)      AS active_customers,
           SUM(m.net_mrr)                     AS mrr,
           SUM(LEAST(m.net_mrr, b.mrr0))      AS mrr_capped            -- for GRR
    FROM stg_customer_months m
    JOIN base b ON b.customer_id = m.customer_id
    GROUP BY b.cohort_month, m.tenure_idx
)
SELECT a.cohort_month,
       a.tenure_idx,
       s.cohort_customers,
       a.active_customers,
       ROUND(100.0 * a.active_customers / NULLIF(s.cohort_customers, 0), 2) AS logo_retention_pct,
       ROUND(s.cohort_mrr_m0, 2)                                            AS cohort_mrr_m0,
       ROUND(a.mrr, 2)                                                      AS mrr,
       ROUND(100.0 * a.mrr / NULLIF(s.cohort_mrr_m0, 0), 2)                 AS nrr_pct,
       ROUND(100.0 * a.mrr_capped / NULLIF(s.cohort_mrr_m0, 0), 2)          AS grr_pct
FROM activity a
JOIN cohort_size s USING (cohort_month)
ORDER BY a.cohort_month, a.tenure_idx;

-- 2) One row per cohort: key milestones + change vs. the previous cohort (LAG)
CREATE OR REPLACE TABLE rpt_cohort_summary AS
WITH pivoted AS (
    SELECT cohort_month,
           MAX(cohort_customers) AS cohort_customers,
           MAX(CASE WHEN tenure_idx = 1  THEN logo_retention_pct END) AS m1_logo_pct,
           MAX(CASE WHEN tenure_idx = 3  THEN logo_retention_pct END) AS m3_logo_pct,
           MAX(CASE WHEN tenure_idx = 6  THEN logo_retention_pct END) AS m6_logo_pct,
           MAX(CASE WHEN tenure_idx = 12 THEN logo_retention_pct END) AS m12_logo_pct,
           MAX(CASE WHEN tenure_idx = 6  THEN nrr_pct END)            AS m6_nrr_pct,
           MAX(CASE WHEN tenure_idx = 12 THEN nrr_pct END)            AS m12_nrr_pct
    FROM rpt_cohort_retention
    GROUP BY cohort_month
)
SELECT p.*,
       ROUND(m6_logo_pct - LAG(m6_logo_pct) OVER (ORDER BY cohort_month), 2) AS m6_logo_change_vs_prev_cohort_pts,
       ROUND(AVG(m6_logo_pct) OVER (ORDER BY cohort_month ROWS BETWEEN 2 PRECEDING AND CURRENT ROW), 2) AS m6_logo_3cohort_avg
FROM pivoted p
ORDER BY cohort_month;

-- 3) Cohort quality by signup half-year, weighted by customers:
--    SUM(active) / SUM(cohort size) over cohorts where month M is observable (not a simple average of cohort %).
CREATE OR REPLACE TABLE rpt_cohort_vintage AS
WITH cohorts AS (
    SELECT DISTINCT cohort_month, cohort_customers FROM rpt_cohort_retention
),
halves AS (
    SELECT CAST(EXTRACT(year FROM cohort_month) AS INTEGER) || '-H' ||
               CASE WHEN EXTRACT(month FROM cohort_month) <= 6 THEN '1' ELSE '2' END AS signup_half,
           SUM(cohort_customers) AS customers
    FROM cohorts GROUP BY 1
),
milestones AS (
    SELECT CAST(EXTRACT(year FROM cohort_month) AS INTEGER) || '-H' ||
               CASE WHEN EXTRACT(month FROM cohort_month) <= 6 THEN '1' ELSE '2' END AS signup_half,
           tenure_idx, SUM(active_customers) AS active, SUM(cohort_customers) AS size, SUM(mrr) AS mrr, SUM(cohort_mrr_m0) AS mrr0
    FROM rpt_cohort_retention WHERE tenure_idx IN (3, 6, 12) GROUP BY 1, 2
)
SELECT h.signup_half, h.customers,
       ROUND(100.0 * MAX(m.active) FILTER (WHERE m.tenure_idx = 3)  / NULLIF(MAX(m.size) FILTER (WHERE m.tenure_idx = 3), 0), 2)  AS m3_logo_pct,
       ROUND(100.0 * MAX(m.active) FILTER (WHERE m.tenure_idx = 6)  / NULLIF(MAX(m.size) FILTER (WHERE m.tenure_idx = 6), 0), 2)  AS m6_logo_pct,
       ROUND(100.0 * MAX(m.active) FILTER (WHERE m.tenure_idx = 12) / NULLIF(MAX(m.size) FILTER (WHERE m.tenure_idx = 12), 0), 2) AS m12_logo_pct,
       ROUND(100.0 * MAX(m.mrr) FILTER (WHERE m.tenure_idx = 12) / NULLIF(MAX(m.mrr0) FILTER (WHERE m.tenure_idx = 12), 0), 2)    AS m12_nrr_pct
FROM halves h LEFT JOIN milestones m USING (signup_half)
GROUP BY h.signup_half, h.customers
ORDER BY h.signup_half;

-- 4) Blended trailing-12-month NRR / GRR by calendar month.
--    Base = customers active in month t-12. NRR = their MRR today / their MRR 12 months ago.
CREATE OR REPLACE TABLE rpt_nrr_trailing_12m AS
SELECT cur.month,
       COUNT(*)                                                      AS base_customers,
       COUNT(now.customer_id)                                        AS retained_customers,
       ROUND(100.0 * COUNT(now.customer_id) / NULLIF(COUNT(*), 0), 2)       AS logo_retention_12m_pct,
       ROUND(SUM(cur.net_mrr), 2)                                    AS base_mrr,
       ROUND(SUM(COALESCE(now.net_mrr, 0)), 2)                       AS current_mrr_of_base,
       ROUND(100.0 * SUM(COALESCE(now.net_mrr, 0)) / NULLIF(SUM(cur.net_mrr), 0), 2) AS nrr_12m_pct,
       ROUND(100.0 * SUM(LEAST(COALESCE(now.net_mrr, 0), cur.net_mrr)) / NULLIF(SUM(cur.net_mrr), 0), 2) AS grr_12m_pct
FROM stg_customer_months cur
LEFT JOIN stg_customer_months now
       ON now.customer_id = cur.customer_id
      AND now.month = (cur.month + INTERVAL 12 MONTH)::DATE
WHERE (cur.month + INTERVAL 12 MONTH) <= (SELECT as_of_month FROM params)
GROUP BY cur.month
ORDER BY cur.month;
