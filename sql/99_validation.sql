-- =============================================================================
-- 99_validation.sql  |  Deterministic sanity checks on KPI logic (runner fails if any FAIL)
-- =============================================================================
CREATE OR REPLACE TABLE rpt_validation AS
WITH checks AS (
    SELECT 'logo retention within 0-100%' AS check_name, 0::DOUBLE AS expected,
           (SELECT COUNT(*) FROM rpt_cohort_retention WHERE logo_retention_pct < 0 OR logo_retention_pct > 100)::DOUBLE AS actual
    UNION ALL SELECT 'M0 logo retention = 100% for every cohort', 0,
           (SELECT COUNT(*) FROM rpt_cohort_retention WHERE tenure_idx = 0 AND logo_retention_pct <> 100)
    UNION ALL SELECT 'GRR within 0-100% and <= NRR', 0,
           (SELECT COUNT(*) FROM rpt_cohort_retention WHERE grr_pct < 0 OR grr_pct > 100 OR grr_pct > nrr_pct + 0.01)
    UNION ALL SELECT 'trailing-12m GRR within 0-100% and <= NRR', 0,
           (SELECT COUNT(*) FROM rpt_nrr_trailing_12m WHERE grr_12m_pct < 0 OR grr_12m_pct > 100 OR grr_12m_pct > nrr_12m_pct + 0.01)
    UNION ALL SELECT 'churn rates within 0-100%', 0,
           (SELECT COUNT(*) FROM rpt_churn_plan_tenure WHERE total_rate_pct < 0 OR total_rate_pct > 100)
    UNION ALL SELECT 'no duplicate customer-month rows in spine', 0,
           (SELECT COUNT(*) FROM (SELECT customer_id, month FROM stg_customer_months GROUP BY 1, 2 HAVING COUNT(*) > 1))
    UNION ALL SELECT 'cohort sizes sum to customers on spine',
           (SELECT COUNT(DISTINCT customer_id) FROM stg_customer_months),
           (SELECT SUM(cohort_customers) FROM (SELECT DISTINCT cohort_month, cohort_customers FROM rpt_cohort_retention))
    UNION ALL SELECT 'churned + active customers = total customers',
           (SELECT COUNT(DISTINCT customer_id) FROM stg_customer_months),
           (SELECT COUNT(*) FROM int_churn_events) +
           (SELECT COUNT(DISTINCT customer_id) FROM stg_customer_months WHERE month = (SELECT as_of_month FROM params))
    UNION ALL SELECT 'churn by plan table = churn events',
           (SELECT COUNT(*) FROM int_churn_events), (SELECT SUM(churned_customers) FROM rpt_churn_by_plan)
    UNION ALL SELECT 'churn by tenure table = churn events',
           (SELECT COUNT(*) FROM int_churn_events), (SELECT SUM(churned_customers) FROM rpt_churn_by_tenure)
    UNION ALL SELECT 'churn trend table = churn events',
           (SELECT COUNT(*) FROM int_churn_events), (SELECT SUM(voluntary_churned + involuntary_churned) FROM rpt_churn_monthly_trend)
    UNION ALL SELECT 'churn trend by plan = churn events',
           (SELECT COUNT(*) FROM int_churn_events), (SELECT SUM(voluntary_churned + involuntary_churned) FROM rpt_churn_trend_by_plan)
    UNION ALL SELECT 'revenue reconciliation: list = collected + failed + gap + discounts (abs diff $)', 0,
           (SELECT ABS(SUM(list_revenue) - SUM(cash_collected_gross + failed_payment_loss + billing_gap_loss + total_discounts)) FROM rpt_leakage_monthly)
    UNION ALL SELECT 'leakage by year = leakage monthly (abs diff $)', 0,
           (SELECT ABS((SELECT SUM(total_leakage) FROM rpt_leakage_monthly) - (SELECT SUM(amount) FROM rpt_leakage_by_year)))
    UNION ALL SELECT 'invoice math: list - discount = billed (rows off)', 0,
           (SELECT COUNT(*) FROM stg_invoices WHERE ROUND(list_amount - discount_amount - amount_billed, 2) <> 0)
    UNION ALL SELECT 'staged invoice discounts = spine discounts on invoiced months (abs diff $)', 0,
           (SELECT ABS(SUM(i.discount_amount) - SUM(m.discount_amount))
            FROM stg_invoices i JOIN stg_customer_months m
              ON m.customer_id = i.customer_id AND m.month = i.billing_month)
    UNION ALL SELECT 'raw invoices = staged + audit exclusions (dupes + orphans + post-cancel + out-of-period)',
           (SELECT COUNT(*) FROM raw_invoices),
           (SELECT COUNT(*) FROM stg_invoices) +
           (SELECT SUM(issue_rows) FROM rpt_data_quality_audit
            WHERE check_name IN ('duplicate_invoice_id', 'orphan_customer_id', 'billed_after_cancellation', 'billed_after_analysis_period') AND table_name = 'invoices')
    UNION ALL SELECT 'no zero-division / NULL KPIs in cohort matrix', 0,
           (SELECT COUNT(*) FROM rpt_cohort_retention WHERE logo_retention_pct IS NULL OR nrr_pct IS NULL)
)
SELECT check_name, expected, actual,
       CASE WHEN ABS(expected - actual) < 0.01 THEN 'PASS' ELSE 'FAIL' END AS status
FROM checks;
