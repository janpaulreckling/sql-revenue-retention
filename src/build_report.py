"""Build reports/executive_summary.md and refresh the auto-generated block in README.md.

Every number is queried from DuckDB. Recommendation sizing reads config/assumptions.json
(single source of truth) - edit that file and re-run the pipeline.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
Y = 2025
README_START, README_END = "<!-- AUTO:findings:start -->", "<!-- AUTO:findings:end -->"


def load_assumptions() -> dict:
    raw = json.loads((ROOT / "config" / "assumptions.json").read_text())
    return {k: v for k, v in raw.items() if not k.startswith("_")}


def usd(x) -> str:
    return f"${x:,.0f}"


def k(x) -> str:
    return f"${x/1000:,.0f}K"


def metrics(con) -> dict:
    A = {n: a["value"] for n, a in load_assumptions().items()}
    q = lambda sql: con.execute(sql).fetchall()
    one = lambda sql: con.execute(sql).fetchone()[0]
    m = {"A": A}
    m["leak"] = {c: a for c, a in q(f"SELECT category, amount FROM rpt_leakage_by_year WHERE year = {Y}")}
    m["list_rev"] = one(f"SELECT MAX(list_revenue) FROM rpt_leakage_by_year WHERE year = {Y}")
    m["total_leak"] = sum(m["leak"].values())
    m["invol_arr"] = one(f"SELECT COALESCE(SUM(arr_lost),0) FROM rpt_churn_arr_by_year WHERE churn_year = {Y} AND churn_type = 'Involuntary'")
    m["early_social_arr"] = one(f"""SELECT COALESCE(SUM(mrr_lost),0) * 12 FROM int_churn_events
        WHERE churn_type='Voluntary' AND tenure_bucket='1) M0-M3' AND acquisition_channel='paid_social'
          AND last_active_month >= DATE '{Y}-01-01' - INTERVAL 1 MONTH""")
    # Final unrecovered invoice of an involuntary churner is already inside invol_arr -> net it out.
    m["overlap"] = one(f"""SELECT COALESCE(SUM(i.amount_billed),0) FROM int_churn_events e
        JOIN stg_invoices i ON i.customer_id=e.customer_id AND i.billing_month=e.last_active_month
        WHERE e.churn_type='Involuntary' AND i.payment_status='failed' AND EXTRACT(year FROM i.billing_month) = {Y}""")
    m["failed_net"] = m["leak"]["failed_payments"] - m["overlap"]
    m["rec1"] = A["dunning_invol_save_rate"] * m["invol_arr"] + A["dunning_failed_recover_rate"] * m["failed_net"]
    m["rec2"] = A["discount_enforce_rate"] * m["leak"]["excess_discounts"]
    m["rec3"] = A["billing_gap_recover_rate"] * m["leak"]["billing_gaps"]
    m["rec4"] = A["onboarding_cut"] * m["early_social_arr"]
    m["total_rec"] = m["rec1"] + m["rec2"] + m["rec3"] + m["rec4"]
    m["vintage"] = q("SELECT signup_half, customers, m3_logo_pct, m6_logo_pct, m12_logo_pct, m12_nrr_pct FROM rpt_cohort_vintage")
    m["nrr"] = q("SELECT strftime((month + INTERVAL 12 MONTH)::DATE, '%Y-%m'), nrr_12m_pct, grr_12m_pct, logo_retention_12m_pct FROM rpt_nrr_trailing_12m ORDER BY month DESC LIMIT 1")[0]
    m["churn_type"] = {t: (n, mm) for t, n, mm in q("SELECT churn_type, COUNT(*), SUM(mrr_lost) FROM int_churn_events GROUP BY 1")}
    m["plan_rates"] = q("""SELECT plan_tier, SUM(monthly_churn_rate_pct) FILTER (WHERE churn_type='Voluntary'),
                                  SUM(monthly_churn_rate_pct) FILTER (WHERE churn_type='Involuntary')
                           FROM rpt_churn_by_plan GROUP BY 1 ORDER BY 1""")
    m["tenure"] = q("SELECT tenure_bucket, SUM(monthly_churn_rate_pct) FROM rpt_churn_by_tenure GROUP BY 1 ORDER BY 1")
    m["channels"] = q("SELECT acquisition_channel, voluntary_rate_pct, involuntary_rate_pct FROM rpt_churn_by_channel")
    m["top_disc"] = q("SELECT plan_tier, acquisition_channel, excess_over_cap_total FROM rpt_discount_leakage LIMIT 3")
    m["fail_plan"] = q("SELECT plan_tier, first_attempt_failure_pct FROM rpt_failed_payments_by_plan ORDER BY first_attempt_failure_pct DESC")
    return m


def rec_rows(m) -> list:
    A, leak = m["A"], m["leak"]
    return [
        ("1", "Dunning overhaul: smart retries, card updater, pre-expiry emails",
         f"{usd(m['invol_arr'])} ARR lost to involuntary churn + {usd(m['failed_net'])} unrecovered invoices (net of {usd(m['overlap'])} final invoices already in churn ARR)",
         f"prevent {A['dunning_invol_save_rate']:.1%} of involuntary churn; recover {A['dunning_failed_recover_rate']:.0%} of failed invoices", m["rec1"]),
        ("2", "Deal-desk approval gate for discounts above the 20% cap",
         f"{usd(leak['excess_discounts'])} excess discount", f"recapture {A['discount_enforce_rate']:.0%}", m["rec2"]),
        ("3", "Daily billing-gap reconciliation + back-billing",
         f"{usd(leak['billing_gaps'])} un-invoiced MRR", f"recover {A['billing_gap_recover_rate']:.0%}", m["rec3"]),
        ("4", "90-day onboarding for paid-social signups",
         f"{usd(m['early_social_arr'])} ARR lost to early voluntary churn (paid_social)", f"cut that churn by {A['onboarding_cut']:.0%}", m["rec4"]),
    ]


def readme_block(m) -> str:
    v = m["vintage"]; first, last_m12 = v[0], [r for r in v if r[4] is not None][-1]
    last_m3 = [r for r in v if r[2] is not None][-1]
    ct, pr, ten, ch = m["churn_type"], m["plan_rates"], dict(m["tenure"]), m["channels"]
    n_tot = ct["Involuntary"][0] + ct["Voluntary"][0]
    basic = next(r for r in pr if r[0] == "Basic")
    soc = next(c for c in ch if c[0] == "paid_social"); ref = next(c for c in ch if c[0] == "referral")
    tp = m["top_disc"][0]
    L = [README_START, "_This block is regenerated by `python run_pipeline.py`; do not edit by hand._", ""]
    L.append(f"- **FY{Y} list revenue {usd(m['list_rev'])}; identifiable leakage {usd(m['total_leak'])} ({100*m['total_leak']/m['list_rev']:.1f}%)** - "
             f"failed payments {k(m['leak']['failed_payments'])}, off-policy discounts {k(m['leak']['excess_discounts'])}, "
             f"refunds {k(m['leak']['refunds'])}, billing gaps {k(m['leak']['billing_gaps'])}.")
    L.append(f"- **Trailing-12m NRR {m['nrr'][1]:.1f}%, GRR {m['nrr'][2]:.1f}%** (12 months ending {m['nrr'][0]}) - the existing base shrinks before new sales.")
    L.append(f"- **Cohorts are getting worse at M3 and M12** (customer-weighted): M3 logo retention {first[2]:.1f}% ({first[0]}) -> {last_m3[2]:.1f}% ({last_m3[0]}); "
             f"M12 {first[4]:.1f}% -> {last_m12[4]:.1f}% ({last_m12[0]}); M12 NRR {first[5]:.1f}% -> {last_m12[5]:.1f}%. M6 is noisy and not monotonic, so it is not claimed as a trend.")
    L.append(f"- **Churn drivers:** early tenure (M0-M3 {ten['1) M0-M3']:.1f}% monthly churn vs {ten['4) M13+']:.1f}% at M13+); "
             f"Basic plan ({basic[1]:.1f}% voluntary); paid-social customers churn {soc[1]/ref[1]:.1f}x referral ({soc[1]:.1f}% vs {ref[1]:.1f}%).")
    L.append(f"- **Involuntary churn** (failed payments) is {100*ct['Involuntary'][0]/n_tot:.0f}% of churned customers and {k(ct['Involuntary'][1]*12)} ARR lost; "
             f"{m['fail_plan'][0][0]} has the highest first-attempt failure rate ({m['fail_plan'][0][1]:.1f}% of invoices).")
    L.append(f"- **Discount leakage is concentrated** in {tp[0]} / {tp[1]} deals ({k(tp[2])} excess above the 20% cap, all years).")
    L += ["", "| # | Recommendation | Assumption (config/assumptions.json) | Est. annual impact |", "|---|---|---|---:|"]
    for n, rec, _, ass, imp in rec_rows(m):
        L.append(f"| {n} | {rec} | {ass} | {k(imp)} |")
    L.append(f"| | **Total** | | **~{k(m['total_rec'])}** |")
    L += ["", "Rec 1 nets out the final failed invoice of involuntary churners (already inside churn ARR) to avoid double counting. "
          "Impact = observed FY%d leakage x conservative recovery assumptions. Estimates, not forecasts." % Y, README_END]
    return "\n".join(L)


def build(con, path: Path) -> None:
    m = metrics(con)
    A, leak = m["A"], m["leak"]
    L = ["# Executive Summary - Retention & Revenue Leakage\n",
         f"_Auto-generated by `run_pipeline.py`. Base year: FY{Y}. Synthetic data; all figures USD. Assumptions: `config/assumptions.json`._\n",
         "## Headline\n",
         f"- FY{Y} list-price revenue: **{usd(m['list_rev'])}**; identifiable leakage: **{usd(m['total_leak'])}** (**{100*m['total_leak']/m['list_rev']:.1f}%** of list).",
         f"- Trailing-12-month NRR (12 months ending {m['nrr'][0]}): **{m['nrr'][1]:.1f}%**, GRR **{m['nrr'][2]:.1f}%**, logo retention **{m['nrr'][3]:.1f}%**.",
         f"- Estimated recoverable run-rate impact of the four recommendations: **{usd(m['total_rec'])} per year**.\n",
         f"## Leakage by category (FY{Y})\n", "| Category | Amount | % of list revenue |\n|---|---:|---:|"]
    for cat, label in [("failed_payments", "Failed payments (unrecovered)"), ("excess_discounts", "Off-policy discounts (above 20% cap)"),
                       ("billing_gaps", "Billing gaps (active, never invoiced)"), ("refunds", "Refunds")]:
        L.append(f"| {label} | {usd(leak[cat])} | {100*leak[cat]/m['list_rev']:.2f}% |")
    L.append(f"| **Total** | **{usd(m['total_leak'])}** | **{100*m['total_leak']/m['list_rev']:.2f}%** |\n")
    L += ["## Findings\n", "**1. Newer cohorts retain worse at M3 and M12** (M6 is noisy, not monotonic). Customer-weighted logo retention by signup half-year:\n",
          "| Signup half | Customers | M3 | M6 | M12 |\n|---|---:|---:|---:|---:|"]
    f = lambda v: "n/a" if v is None else f"{v:.1f}%"
    for h, c, m3, m6, m12, _ in m["vintage"]:
        L.append(f"| {h} | {c:,} | {f(m3)} | {f(m6)} | {f(m12)} |")
    L.append("")
    L.append("**2. Churn mix.** " + "; ".join(f"{t}: {n:,} customers, {usd(mm*12)} ARR lost" for t, (n, mm) in sorted(m["churn_type"].items())) + ".\n")
    L.append("Monthly churn rate by plan (voluntary / involuntary): " + "; ".join(f"{p} {(v or 0):.2f}% / {(i or 0):.2f}%" for p, v, i in m["plan_rates"]) + ".\n")
    L.append("Monthly churn rate by tenure bucket: " + "; ".join(f"{b[3:]} {r:.2f}%" for b, r in m["tenure"]) + ".\n")
    L.append("Voluntary monthly churn by channel: " + "; ".join(f"{c} {v:.2f}%" for c, v, _ in m["channels"]) + ".\n")
    L.append("**3. Discount leakage is concentrated:** " + "; ".join(f"{p} / {c}: {usd(a)}" for p, c, a in m["top_disc"]) + " (excess above the 20% cap, all years).\n")
    L += [f"## Business Recommendations & Estimated Impact\n", f"| # | Recommendation | Basis (FY{Y}) | Assumption | Est. annual impact |\n|---|---|---|---|---:|"]
    for n, rec, basis, ass, imp in rec_rows(m):
        L.append(f"| {n} | {rec} | {basis} | {ass} | {usd(imp)} |")
    L.append(f"| | **Total** | | | **{usd(m['total_rec'])}** |\n")
    L.append(f"_Estimates are directional: observed FY{Y} leakage x the conservative assumptions in `config/assumptions.json`. ARR annualizes lost MRR (x12)._\n")
    path.write_text("\n".join(L))

    readme = ROOT / "README.md"
    text = readme.read_text()
    pat = re.compile(re.escape(README_START) + r".*?" + re.escape(README_END), re.S)
    if not pat.search(text):
        raise SystemExit("README.md is missing the AUTO:findings markers")
    readme.write_text(pat.sub(lambda _: readme_block(m), text))
