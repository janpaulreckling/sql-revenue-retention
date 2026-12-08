-- =============================================================================
-- 01_data_quality_audit.sql  |  Null checks, duplicates, orphans, date anomalies
-- -----------------------------------------------------------------------------
-- Output: rpt_data_quality_audit (one row per check). Runs on RAW tables so that
-- every defect is counted before staging removes it. 'treatment' documents how
-- 00_staging.sql handles each defect.
-- =============================================================================

CREATE OR REPLACE TABLE rpt_data_quality_audit AS
WITH
-- Invoices that repeat an invoice_id (rows beyond the first occurrence)
dup_invoices AS (
    SELECT COUNT(*) AS n FROM (
        SELECT ROW_NUMBER() OVER (PARTITION BY invoice_id ORDER BY invoice_date) AS rn
        FROM raw_invoices) WHERE rn > 1
),
-- Customers that repeat a customer_id
dup_customers AS (
    SELECT COUNT(*) AS n FROM (
        SELECT ROW_NUMBER() OVER (PARTITION BY customer_id ORDER BY signup_date) AS rn
        FROM raw_customers) WHERE rn > 1
),
-- Same customer holding two overlapping subscriptions (LAG on previous period end)
overlapping_subs AS (
    SELECT COUNT(*) AS n FROM (
        SELECT start_date,
               LAG(COALESCE(end_date, DATE '9999-12-31')) OVER (PARTITION BY customer_id ORDER BY start_date) AS prev_end
        FROM raw_subscriptions
        WHERE end_date IS NULL OR end_date >= start_date)
    WHERE prev_end > start_date
),
-- Invoices for a real subscription but dated after that subscription ended
zombie_invoices AS (
    SELECT COUNT(DISTINCT i.invoice_id) AS n
    FROM raw_invoices i
    JOIN raw_subscriptions s USING (subscription_id)
    WHERE s.end_date IS NOT NULL AND i.billing_month >= DATE_TRUNC('month', s.end_date)
      AND i.billing_month <= (SELECT as_of_month FROM params)
      AND EXISTS (SELECT 1 FROM raw_customers c WHERE c.customer_id = i.customer_id)
),
-- Invoices dated after the analysis period (stray future dates or an --as-of cut-off)
future_invoices AS (
    SELECT COUNT(DISTINCT i.invoice_id) AS n
    FROM raw_invoices i
    WHERE i.billing_month > (SELECT as_of_month FROM params)
      AND EXISTS (SELECT 1 FROM raw_customers c WHERE c.customer_id = i.customer_id)
      AND EXISTS (SELECT 1 FROM raw_subscriptions s WHERE s.subscription_id = i.subscription_id)
),
checks AS (
    SELECT 'customers' AS table_name, 'null_country' AS check_name, 'Low' AS severity,
           (SELECT COUNT(*) FROM raw_customers WHERE country IS NULL) AS issue_rows,
           (SELECT COUNT(*) FROM raw_customers) AS total_rows,
           'Kept; bucketed as "unknown" in segment cuts' AS treatment
    UNION ALL SELECT 'customers', 'null_acquisition_channel', 'Low',
           (SELECT COUNT(*) FROM raw_customers WHERE acquisition_channel IS NULL),
           (SELECT COUNT(*) FROM raw_customers), 'Kept; bucketed as "unknown"'
    UNION ALL SELECT 'customers', 'future_signup_date', 'Medium',
           (SELECT COUNT(*) FROM raw_customers WHERE signup_date >= (SELECT as_of_month + INTERVAL 1 MONTH FROM params)),
           (SELECT COUNT(*) FROM raw_customers), 'Excluded from stg_customers'
    UNION ALL SELECT 'customers', 'duplicate_customer_id', 'High',
           (SELECT n FROM dup_customers), (SELECT COUNT(*) FROM raw_customers), 'First row kept'
    UNION ALL SELECT 'subscriptions', 'end_date_before_start_date', 'High',
           (SELECT COUNT(*) FROM raw_subscriptions WHERE end_date < start_date),
           (SELECT COUNT(*) FROM raw_subscriptions), 'Excluded from stg_subscriptions'
    UNION ALL SELECT 'subscriptions', 'orphan_customer_id', 'High',
           (SELECT COUNT(*) FROM raw_subscriptions s WHERE NOT EXISTS
                (SELECT 1 FROM raw_customers c WHERE c.customer_id = s.customer_id)),
           (SELECT COUNT(*) FROM raw_subscriptions), 'Excluded (inner join to customers)'
    UNION ALL SELECT 'subscriptions', 'overlapping_periods_same_customer', 'High',
           (SELECT n FROM overlapping_subs), (SELECT COUNT(*) FROM raw_subscriptions), 'None expected'
    UNION ALL SELECT 'invoices', 'duplicate_invoice_id', 'High',
           (SELECT n FROM dup_invoices), (SELECT COUNT(*) FROM raw_invoices),
           'De-duplicated (ROW_NUMBER) - would double-count revenue otherwise'
    UNION ALL SELECT 'invoices', 'orphan_customer_id', 'High',
           (SELECT COUNT(DISTINCT invoice_id) FROM raw_invoices i WHERE NOT EXISTS
                (SELECT 1 FROM raw_customers c WHERE c.customer_id = i.customer_id)),
           (SELECT COUNT(*) FROM raw_invoices), 'Excluded - no matching customer'
    UNION ALL SELECT 'invoices', 'orphan_subscription_id', 'High',
           (SELECT COUNT(DISTINCT invoice_id) FROM raw_invoices i WHERE NOT EXISTS
                (SELECT 1 FROM raw_subscriptions s WHERE s.subscription_id = i.subscription_id)),
           (SELECT COUNT(*) FROM raw_invoices), 'Excluded - no matching subscription'
    UNION ALL SELECT 'invoices', 'billed_after_cancellation', 'High',
           (SELECT n FROM zombie_invoices), (SELECT COUNT(*) FROM raw_invoices),
           'Excluded from revenue; refund/compliance risk to review'
    UNION ALL SELECT 'invoices', 'billed_after_analysis_period', 'High',
           (SELECT n FROM future_invoices), (SELECT COUNT(*) FROM raw_invoices),
           'Excluded - outside the analysis period (check for typos in billing_month)'
    UNION ALL SELECT 'invoices', 'amount_math_mismatch', 'Medium',
           (SELECT COUNT(*) FROM raw_invoices WHERE ROUND(list_amount - discount_amount - amount_billed, 2) <> 0),
           (SELECT COUNT(*) FROM raw_invoices), 'None expected (list - discount = billed)'
    UNION ALL SELECT 'invoices', 'null_or_negative_amount', 'High',
           (SELECT COUNT(*) FROM raw_invoices WHERE amount_billed IS NULL OR amount_billed < 0),
           (SELECT COUNT(*) FROM raw_invoices), 'None expected'
)
SELECT ROW_NUMBER() OVER (ORDER BY table_name, check_name) AS check_id,
       table_name, check_name, severity, issue_rows, total_rows,
       ROUND(100.0 * issue_rows / NULLIF(total_rows, 0), 3) AS issue_pct,
       CASE WHEN issue_rows = 0 THEN 'PASS' ELSE 'ISSUE' END AS status,
       treatment
FROM checks
ORDER BY check_id;
