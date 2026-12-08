-- =============================================================================
-- 00_staging.sql  |  Load raw CSVs and build clean, analysis-ready staging tables
-- -----------------------------------------------------------------------------
-- Raw tables are loaded as-is (defects included, so 01_data_quality_audit.sql can
-- measure them). Every downstream query reads ONLY the stg_* tables.
-- Key grain: stg_customer_months = one row per customer per active billing month
-- ("contracted MRR spine"). Invoices are later compared against this spine to
-- find billing gaps.
-- =============================================================================

-- Raw tables are loaded with explicit types so custom datasets behave like the sample data
-- (e.g. an all-empty end_date column must still be a DATE). {{DATA_DIR}} is filled in by run_pipeline.py.
CREATE OR REPLACE TABLE raw_customers AS SELECT * FROM read_csv('{{DATA_DIR}}/customers.csv', header = true, delim = ',',
    types = {'customer_id': 'VARCHAR', 'signup_date': 'DATE', 'country': 'VARCHAR', 'acquisition_channel': 'VARCHAR'});
CREATE OR REPLACE TABLE raw_subscriptions AS SELECT * FROM read_csv('{{DATA_DIR}}/subscriptions.csv', header = true, delim = ',',
    types = {'subscription_id': 'VARCHAR', 'customer_id': 'VARCHAR', 'plan_tier': 'VARCHAR', 'start_date': 'DATE',
             'end_date': 'DATE', 'end_reason': 'VARCHAR', 'list_price_monthly': 'DOUBLE', 'discount_pct': 'DOUBLE',
             'discount_months': 'BIGINT', 'discount_approved': 'VARCHAR'});
CREATE OR REPLACE TABLE raw_invoices AS SELECT * FROM read_csv('{{DATA_DIR}}/invoices.csv', header = true, delim = ',',
    types = {'invoice_id': 'VARCHAR', 'subscription_id': 'VARCHAR', 'customer_id': 'VARCHAR', 'billing_month': 'DATE',
             'invoice_date': 'DATE', 'list_amount': 'DOUBLE', 'discount_amount': 'DOUBLE', 'amount_billed': 'DOUBLE',
             'payment_status': 'VARCHAR', 'retry_count': 'BIGINT', 'amount_collected': 'DOUBLE',
             'refund_amount': 'DOUBLE', 'refund_reason': 'VARCHAR'});

CREATE OR REPLACE TABLE params AS
SELECT
    DATE '{{AS_OF}}' AS as_of_month,   -- analysis period end; resolved by run_pipeline.py (--as-of, else auto-detected)
    0.20             AS discount_cap;  -- max discount sales may grant without approval

-- Customers: drop future-dated signups and duplicate ids; keep NULL country/channel
-- (reported in the audit, bucketed as 'unknown' where segmented).
CREATE OR REPLACE TABLE stg_customers AS
WITH ranked AS (
    SELECT c.*,
           ROW_NUMBER() OVER (PARTITION BY customer_id ORDER BY signup_date) AS rn
    FROM raw_customers c
)
SELECT customer_id,
       signup_date,
       DATE_TRUNC('month', signup_date)::DATE            AS cohort_month,
       COALESCE(NULLIF(country, ''), 'unknown')          AS country,
       COALESCE(NULLIF(acquisition_channel, ''), 'unknown') AS acquisition_channel
FROM ranked, params
WHERE rn = 1
  AND signup_date IS NOT NULL
  AND signup_date < as_of_month + INTERVAL 1 MONTH;

-- Subscriptions: drop rows whose end_date precedes start_date and orphan customers.
-- Endings effective after the analysis period (first non-served month beyond as_of) have not happened yet: treat those subscriptions as still active.
CREATE OR REPLACE TABLE stg_subscriptions AS
SELECT s.* REPLACE (
           CASE WHEN s.end_date >= p.as_of_month + INTERVAL 1 MONTH THEN NULL ELSE s.end_date END   AS end_date,
           CASE WHEN s.end_date >= p.as_of_month + INTERVAL 1 MONTH THEN NULL ELSE s.end_reason END AS end_reason)
FROM raw_subscriptions s
JOIN stg_customers c USING (customer_id)
CROSS JOIN params p
WHERE s.end_date IS NULL OR s.end_date >= s.start_date;

-- Contracted-MRR spine: expand each subscription into one row per active month.
-- end_date is the first day of the first month NOT served, so last active month = end - 1 month.
CREATE OR REPLACE TABLE stg_customer_months AS
WITH span AS (
    SELECT s.*,
           DATE_TRUNC('month', s.start_date)::DATE AS first_month,
           COALESCE((DATE_TRUNC('month', s.end_date) - INTERVAL 1 MONTH)::DATE, p.as_of_month) AS last_month
    FROM stg_subscriptions s CROSS JOIN params p
),
expanded AS (
    SELECT sp.subscription_id, sp.customer_id, sp.plan_tier, sp.first_month,
           sp.list_price_monthly, sp.discount_pct, sp.discount_months, sp.discount_approved,
           UNNEST(generate_series(sp.first_month, sp.last_month, INTERVAL 1 MONTH))::DATE AS month
    FROM span sp
    WHERE sp.last_month >= sp.first_month
),
priced AS (
    SELECT e.*,
           (DATE_DIFF('month', e.first_month, e.month) < e.discount_months) AS discount_active
    FROM expanded e
)
SELECT pr.customer_id,
       pr.subscription_id,
       pr.month,
       pr.plan_tier,
       c.cohort_month,
       c.acquisition_channel,
       DATE_DIFF('month', c.cohort_month, pr.month)                       AS tenure_idx,   -- 0 = signup month
       pr.list_price_monthly::DOUBLE                                      AS list_mrr,
       CASE WHEN pr.discount_active THEN pr.discount_pct ELSE 0 END       AS discount_pct,
       CASE WHEN pr.discount_active THEN pr.discount_approved ELSE '' END AS discount_approved,
       ROUND(pr.list_price_monthly * (CASE WHEN pr.discount_active THEN pr.discount_pct ELSE 0 END) / 100.0, 2) AS discount_amount,
       ROUND(pr.list_price_monthly - ROUND(pr.list_price_monthly * (CASE WHEN pr.discount_active THEN pr.discount_pct ELSE 0 END) / 100.0, 2), 2) AS net_mrr
FROM priced pr
JOIN stg_customers c USING (customer_id);

-- Invoices: de-duplicate on invoice_id, then keep only invoices that match an active
-- customer-month on the spine (this removes orphans and post-cancellation "zombie" invoices).
CREATE OR REPLACE TABLE stg_invoices AS
WITH dedup AS (
    SELECT i.*,
           ROW_NUMBER() OVER (PARTITION BY invoice_id ORDER BY invoice_date) AS rn
    FROM raw_invoices i
)
SELECT d.invoice_id, d.subscription_id, d.customer_id, d.billing_month, d.invoice_date,
       d.list_amount, d.discount_amount, d.amount_billed, d.payment_status, d.retry_count,
       d.amount_collected, d.refund_amount, d.refund_reason
FROM dedup d
JOIN stg_customer_months m
  ON m.customer_id = d.customer_id
 AND m.subscription_id = d.subscription_id
 AND m.month = d.billing_month
WHERE d.rn = 1;
