# SQL Cohort & Revenue Leakage Analysis

A SQL case study on **customer retention, churn and revenue leakage** for a subscription (SaaS) business.
Pure SQL on DuckDB, run by a small Python script - no database setup. Built for Business, Product, Growth and Operations Analyst roles.

## Business Problem

A B2B SaaS company (3 plan tiers, 36 months of history, ~3,000 customers) sees growth but a weakening revenue base. Leadership asks:

1. Are newer signup cohorts retaining worse than older ones, and what is our Net Revenue Retention (NRR)?
2. Who churns - voluntarily or involuntarily - and in which plan, tenure window and acquisition channel?
3. How much revenue leaks through failed payments, off-policy discounts and billing gaps, and what is it worth to fix?

> The dataset is **synthetic** (seeded generator, `src/generate_data.py`) with realistic anomalies built in. Findings illustrate the method, not a real company.

## Dataset Schema

```mermaid
erDiagram
    CUSTOMERS ||--o{ SUBSCRIPTIONS : "has (plan changes create new rows)"
    SUBSCRIPTIONS ||--o{ INVOICES : "billed monthly"
    CUSTOMERS ||--o{ INVOICES : "pays"
    CUSTOMERS {
        string customer_id PK
        date signup_date
        string country
        string acquisition_channel
    }
    SUBSCRIPTIONS {
        string subscription_id PK
        string customer_id FK
        string plan_tier "Basic / Pro / Business"
        date start_date
        date end_date "first month NOT served; NULL = active"
        string end_reason "voluntary_cancel / involuntary_failed_payment / upgrade / downgrade"
        int list_price_monthly
        int discount_pct
        int discount_months
        string discount_approved "Y / N"
    }
    INVOICES {
        string invoice_id PK
        string subscription_id FK
        string customer_id FK
        date billing_month
        decimal list_amount
        decimal discount_amount
        decimal amount_billed
        string payment_status "paid / failed"
        int retry_count
        decimal amount_collected
        decimal refund_amount
    }
```

Planted defects (found by the audit): duplicate invoices, orphan invoices, invoices after cancellation, end-before-start dates, future signups, NULL country/channel.
Planted business patterns: declining cohort quality (paid-social mix), early-tenure churn, failed-card churn, unapproved discounts (> 20% cap), silently skipped invoices.

## Key SQL Techniques

| Technique | Where |
|---|---|
| CTE pipelines, staging layer with `UNNEST(generate_series(...))` month spine | `00_staging.sql` |
| `ROW_NUMBER()` de-duplication and "latest subscription per customer" | `00_staging.sql`, `03_churn_drivers.sql` |
| `LAG()` overlap detection, cohort-over-cohort change, MoM churn change | `01`, `02`, `03` |
| `DATE_TRUNC`, `DATE_DIFF` cohort indexing (M0, M1, ... M12) | `00`, `02` |
| Logo retention, NRR and GRR (`LEAST` cap per customer), trailing-12m self-join | `02_cohort_retention.sql` |
| Rolling 3-month window frames, conditional aggregates (`FILTER`) | `02`, `03` |
| Churn rate = events / customer-months at risk (correct denominator) | `03_churn_drivers.sql` |
| Spine-vs-invoice `LEFT JOIN` to find gaps; disjoint leakage buckets that reconcile to list revenue; `UNPIVOT` | `04_revenue_leakage.sql` |
| `NULLIF` zero-division protection; automated sanity checks | all, `99_validation.sql` |

## Executive Findings & Dollar Impact (FY2025)

Full, auto-generated version: [`reports/executive_summary.md`](reports/executive_summary.md).

- **FY2025 list revenue $2.34M; identifiable leakage $194K (8.3%)** - failed payments $74K, off-policy discounts $48K, refunds $38K, billing gaps $34K.
- **Trailing-12m NRR 79.7%, GRR 68.8%** - the base shrinks about 20% a year before new sales.
- **Cohorts are getting worse at M3 and M12** (customer-weighted): M3 logo retention 84.0% -> 79.7% (2023-H1 -> 2025-H2); M12 62.6% -> 54.0% (2023-H1 -> 2024-H2); M12 NRR 84.5% -> 73.0%. M6 is noisy and not monotonic, so it is not claimed as a trend.
- **Churn drivers:** early tenure (M0-M3: 5.7% monthly churn vs 2.7% at M13+); Basic plan (4.8% voluntary); paid-social customers churn 2x referral (5.0% vs 2.1%).
- **Involuntary churn** (failed payments) is 29% of churned customers and $414K ARR lost; Basic has the highest failure rate (11.4% of invoices fail on first attempt).
- **Discount leakage is concentrated** in outbound-sales Business deals ($42K of excess above the 20% cap).

| # | Recommendation | Est. annual impact |
|---|---|---:|
| 1 | Dunning overhaul (smart retries, card updater, pre-expiry emails) | $129K |
| 2 | Deal-desk approval gate for discounts > 20% | $24K |
| 3 | Daily billing-gap reconciliation + back-billing | $31K |
| 4 | 90-day onboarding for paid-social signups | $12K |
| | **Total** | **~$196K** |

Rec 1 nets out the final failed invoice of involuntary churners (already inside churn ARR) to avoid double counting. Impact = observed FY2025 leakage x stated recovery assumptions (editable in `src/build_report.py`). They are estimates, not forecasts.

## How to Run

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python run_pipeline.py              # uses data/*.csv
python run_pipeline.py --regenerate # rebuild the dataset first (deterministic, seed 42)
```

The runner executes `sql/00..04` and `99`, **fails (exit 1) if any of the 17 validation checks fail**
(retention within 0-100%, GRR <= NRR, list revenue = collected + failed + gaps + discounts, raw invoices = staged + audited exclusions, ...),
exports every `rpt_*` table to `reports/*.csv`, and writes `reports/executive_summary.md`.

```
data/      customers.csv, subscriptions.csv, invoices.csv (synthetic)
sql/       00_staging  01_data_quality_audit  02_cohort_retention  03_churn_drivers  04_revenue_leakage  99_validation
src/       generate_data.py, build_report.py
reports/   result CSVs + executive_summary.md
```

### KPI definitions
- **Logo retention** = customers active in month M / cohort size. **NRR** = cohort MRR in M / MRR in M0 (includes expansion, contraction, churn). **GRR** = NRR with each customer capped at starting MRR.
- **Churn** = last subscription ended by cancel or failed payment (plan changes are not churn). **Involuntary** = failed-payment dunning exit.
- **Contracted MRR** = list price less any active discount, per active month.
