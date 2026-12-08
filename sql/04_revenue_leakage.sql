-- =============================================================================
-- 04_revenue_leakage.sql  |  Quantify revenue lost to failed payments, off-policy
--                            discounts, billing gaps (and refunds)
-- -----------------------------------------------------------------------------
-- Approach: start from the contracted-MRR spine (stg_customer_months) and LEFT JOIN
-- invoices. Every list-price dollar lands in exactly ONE bucket:
--     list = collected + failed_payment_loss + billing_gap_loss + total_discounts
-- Refunds are netted out of collected cash and reported as a fourth leak.
-- Leakage buckets (all disjoint):
--   failed_payment_loss  = billed amount of invoices that never got paid after retries
--   billing_gap_loss     = contracted net MRR for active months with NO invoice
--   excess_discount_loss = list x (discount% - policy cap) on UNAPPROVED discounts above the cap
--   refunds              = refunded cash
-- =============================================================================

CREATE OR REPLACE TABLE int_leakage_lines AS
SELECT m.month,
       m.customer_id,
       m.plan_tier,
       m.acquisition_channel,
       m.list_mrr,
       m.discount_pct,
       m.discount_approved,
       m.discount_amount,
       m.net_mrr,
       i.invoice_id,
       i.payment_status,
       i.retry_count,
       COALESCE(i.amount_collected, 0) AS collected,
       COALESCE(i.refund_amount, 0)    AS refunds,
       CASE WHEN i.invoice_id IS NULL THEN m.net_mrr ELSE 0 END                 AS billing_gap_loss,
       CASE WHEN i.payment_status = 'failed' THEN i.amount_billed ELSE 0 END    AS failed_payment_loss,
       CASE WHEN m.discount_approved = 'N' AND m.discount_pct > 100 * p.discount_cap
            THEN ROUND(m.list_mrr * (m.discount_pct / 100.0 - p.discount_cap), 2) ELSE 0 END AS excess_discount_loss
FROM stg_customer_months m
CROSS JOIN params p
LEFT JOIN stg_invoices i
       ON i.customer_id = m.customer_id AND i.subscription_id = m.subscription_id AND i.billing_month = m.month;

-- 1) Monthly leakage waterfall
CREATE OR REPLACE TABLE rpt_leakage_monthly AS
SELECT month,
       ROUND(SUM(list_mrr), 2)             AS list_revenue,
       ROUND(SUM(discount_amount), 2)      AS total_discounts,
       ROUND(SUM(collected), 2)            AS cash_collected_gross,
       ROUND(SUM(failed_payment_loss), 2)  AS failed_payment_loss,
       ROUND(SUM(billing_gap_loss), 2)     AS billing_gap_loss,
       COUNT(*) FILTER (WHERE invoice_id IS NULL) AS billing_gap_months,
       ROUND(SUM(excess_discount_loss), 2) AS excess_discount_loss,
       ROUND(SUM(refunds), 2)              AS refunds,
       ROUND(SUM(failed_payment_loss + billing_gap_loss + excess_discount_loss + refunds), 2) AS total_leakage,
       ROUND(100.0 * SUM(failed_payment_loss + billing_gap_loss + excess_discount_loss + refunds)
             / NULLIF(SUM(list_mrr), 0), 2) AS leakage_pct_of_list
FROM int_leakage_lines
GROUP BY month
ORDER BY month;

-- 2) Annual summary by leakage category (unpivoted for easy charting)
CREATE OR REPLACE TABLE rpt_leakage_by_year AS
WITH y AS (
    SELECT CAST(EXTRACT(year FROM month) AS INTEGER) AS year,
           SUM(list_revenue) AS list_revenue,
           SUM(failed_payment_loss) AS failed_payments,
           SUM(excess_discount_loss) AS excess_discounts,
           SUM(billing_gap_loss) AS billing_gaps,
           SUM(refunds) AS refunds
    FROM rpt_leakage_monthly GROUP BY 1
)
SELECT year, category, ROUND(amount, 2) AS amount,
       ROUND(100.0 * amount / NULLIF(list_revenue, 0), 2) AS pct_of_list_revenue,
       ROUND(list_revenue, 2) AS list_revenue
FROM y
UNPIVOT (amount FOR category IN (failed_payments, excess_discounts, billing_gaps, refunds))
ORDER BY year, category;

-- 3) Failed payments by plan: first-attempt failures, retry recovery, loss, involuntary churn
CREATE OR REPLACE TABLE rpt_failed_payments_by_plan AS
WITH inv AS (
    SELECT plan_tier,
           COUNT(invoice_id)                                              AS invoices,
           COUNT(*) FILTER (WHERE retry_count > 0)                        AS first_attempt_failures,
           COUNT(*) FILTER (WHERE retry_count > 0 AND payment_status = 'paid')   AS recovered_on_retry,
           COUNT(*) FILTER (WHERE payment_status = 'failed')              AS unrecovered_failures,
           SUM(failed_payment_loss)                                       AS failed_amount
    FROM int_leakage_lines GROUP BY plan_tier
),
churn AS (
    SELECT plan_tier, COUNT(*) AS involuntary_churners, SUM(mrr_lost) AS involuntary_mrr_lost
    FROM int_churn_events WHERE churn_type = 'Involuntary' GROUP BY plan_tier
)
SELECT i.plan_tier, i.invoices, i.first_attempt_failures, i.recovered_on_retry, i.unrecovered_failures,
       ROUND(100.0 * i.first_attempt_failures / NULLIF(i.invoices, 0), 2)  AS first_attempt_failure_pct,
       ROUND(100.0 * i.recovered_on_retry / NULLIF(i.first_attempt_failures, 0), 2) AS retry_recovery_pct,
       ROUND(i.failed_amount, 2) AS unrecovered_amount,
       COALESCE(c.involuntary_churners, 0) AS involuntary_churners,
       ROUND(COALESCE(c.involuntary_mrr_lost, 0) * 12, 2) AS involuntary_arr_lost
FROM inv i LEFT JOIN churn c USING (plan_tier)
ORDER BY i.plan_tier;

-- 4) Off-policy discounting by plan x channel
CREATE OR REPLACE TABLE rpt_discount_leakage AS
SELECT plan_tier,
       acquisition_channel,
       COUNT(DISTINCT customer_id) FILTER (WHERE excess_discount_loss > 0)  AS customers_over_cap,
       COUNT(*)                    FILTER (WHERE excess_discount_loss > 0)  AS months_over_cap,
       ROUND(AVG(discount_pct) FILTER (WHERE excess_discount_loss > 0), 1)  AS avg_discount_pct_over_cap,
       ROUND(SUM(discount_amount) FILTER (WHERE discount_approved = 'N'), 2) AS unapproved_discount_total,
       ROUND(SUM(excess_discount_loss), 2)                                  AS excess_over_cap_total,
       ROUND(100.0 * SUM(excess_discount_loss) / NULLIF(SUM(list_mrr), 0), 2) AS excess_pct_of_list
FROM int_leakage_lines
GROUP BY plan_tier, acquisition_channel
HAVING SUM(excess_discount_loss) > 0
ORDER BY excess_over_cap_total DESC;

-- 5) Involuntary churn: annualized recurring revenue lost, by churn year
CREATE OR REPLACE TABLE rpt_churn_arr_by_year AS
SELECT CAST(EXTRACT(year FROM last_active_month + INTERVAL 1 MONTH) AS INTEGER) AS churn_year,
       churn_type,
       COUNT(*)                     AS churned_customers,
       ROUND(SUM(mrr_lost), 2)      AS mrr_lost,
       ROUND(SUM(mrr_lost) * 12, 2) AS arr_lost
FROM int_churn_events
GROUP BY 1, 2
ORDER BY 1, 2;
