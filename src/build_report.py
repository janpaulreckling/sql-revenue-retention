"""Build <out>/executive_summary.md and (for the bundled sample data) refresh the auto-generated block in README.md.

Every number is queried from DuckDB. Recommendation sizing reads config/assumptions.json
(single source of truth) - edit that file and re-run the pipeline.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
README_START, README_END = "<!-- AUTO:findings:start -->", "<!-- AUTO:findings:end -->"


def load_assumptions() -> dict:
    raw = json.loads((ROOT / "config" / "assumptions.json").read_text())
    return {k: v for k, v in raw.items() if not k.startswith("_")}


def usd(x) -> str:
    return f"${x:,.0f}"


def k(x) -> str:
    return f"${x/1000:,.0f}K"


def sizing(A: dict, base: dict) -> dict:
    """Annual impact of each recommendation. Same formulas are mirrored in the dashboard's JavaScript."""
    r1 = A["dunning_invol_save_rate"] * base["invol_arr"] + A["dunning_failed_recover_rate"] * base["failed_net"]
    r2 = A["discount_enforce_rate"] * base["excess_discounts"]
    r3 = A["billing_gap_recover_rate"] * base["billing_gaps"]
    r4 = A["onboarding_cut"] * base["early_social_arr"]
    return {"rec1": r1, "rec2": r2, "rec3": r3, "rec4": r4, "total": r1 + r2 + r3 + r4}


def metrics(con) -> dict:
    cfg = load_assumptions()
    A = {n: a["value"] for n, a in cfg.items()}
    q = lambda sql: con.execute(sql).fetchall()
    one = lambda sql: con.execute(sql).fetchone()[0]
    y, mth = con.execute("SELECT EXTRACT(year FROM as_of_month)::INT, EXTRACT(month FROM as_of_month)::INT FROM params").fetchone()
    m = {"A": A, "cfg": cfg, "Y": y, "label": f"FY{y}" + ("" if mth == 12 else " YTD")}
    m["leak"] = {c: a for c, a in q(f"SELECT category, amount FROM rpt_leakage_by_year WHERE year = {y}")}
    for c in ("failed_payments", "excess_discounts", "billing_gaps", "refunds"):
        m["leak"].setdefault(c, 0.0)
    m["list_rev"] = one(f"SELECT MAX(list_revenue) FROM rpt_leakage_by_year WHERE year = {y}")
    m["total_leak"] = sum(m["leak"].values())
    m["invol_arr"] = one(f"SELECT COALESCE(SUM(arr_lost),0) FROM rpt_churn_arr_by_year WHERE churn_year = {y} AND churn_type = 'Involuntary'")
    m["early_social_arr"] = one(f"""SELECT COALESCE(SUM(mrr_lost),0) * 12 FROM int_churn_events
        WHERE churn_type='Voluntary' AND tenure_bucket='1) M0-M3' AND acquisition_channel='paid_social'
          AND last_active_month >= DATE '{y}-01-01' - INTERVAL 1 MONTH""")
    # Final unrecovered invoice of an involuntary churner is already inside invol_arr -> net it out.
    m["overlap"] = one(f"""SELECT COALESCE(SUM(i.amount_billed),0) FROM int_churn_events e
        JOIN stg_invoices i ON i.customer_id=e.customer_id AND i.billing_month=e.last_active_month
        WHERE e.churn_type='Involuntary' AND i.payment_status='failed' AND EXTRACT(year FROM i.billing_month) = {y}""")
    m["failed_net"] = m["leak"]["failed_payments"] - m["overlap"]
    m["base"] = {"invol_arr": m["invol_arr"], "failed_net": m["failed_net"], "excess_discounts": m["leak"]["excess_discounts"],
                 "billing_gaps": m["leak"]["billing_gaps"], "early_social_arr": m["early_social_arr"]}
    s = sizing(A, m["base"])
    m.update(rec1=s["rec1"], rec2=s["rec2"], rec3=s["rec3"], rec4=s["rec4"], total_rec=s["total"])
    m["vintage"] = q("SELECT signup_half, customers, m3_logo_pct, m6_logo_pct, m12_logo_pct, m12_nrr_pct FROM rpt_cohort_vintage")
    nrr = q("SELECT strftime((month + INTERVAL 12 MONTH)::DATE, '%Y-%m'), nrr_12m_pct, grr_12m_pct, logo_retention_12m_pct FROM rpt_nrr_trailing_12m ORDER BY month DESC LIMIT 1")
    m["nrr"] = nrr[0] if nrr else None                  # None when the data spans < 13 months
    m["churn_type"] = {t: (n, mm) for t, n, mm in q("SELECT churn_type, COUNT(*), SUM(mrr_lost) FROM int_churn_events GROUP BY 1")}
    for t in ("Voluntary", "Involuntary"):
        m["churn_type"].setdefault(t, (0, 0.0))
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
    v, ct, pr, ten, ch = m["vintage"], m["churn_type"], m["plan_rates"], dict(m["tenure"]), m["channels"]
    n_tot = ct["Involuntary"][0] + ct["Voluntary"][0]
    L = [README_START, "_This block is regenerated by `python run_pipeline.py`; do not edit by hand._", ""]
    L.append(f"- **{m['label']} list revenue {usd(m['list_rev'])}; identifiable leakage {usd(m['total_leak'])} ({100*m['total_leak']/m['list_rev']:.1f}%)** - "
             f"failed payments {k(m['leak']['failed_payments'])}, off-policy discounts {k(m['leak']['excess_discounts'])}, "
             f"refunds {k(m['leak']['refunds'])}, billing gaps {k(m['leak']['billing_gaps'])}.")
    if m["nrr"]:
        L.append(f"- **Trailing-12m NRR {m['nrr'][1]:.1f}%, GRR {m['nrr'][2]:.1f}%** (12 months ending {m['nrr'][0]}) - the existing base shrinks before new sales.")
    m3 = [r for r in v if r[2] is not None]; m12 = [r for r in v if r[4] is not None]
    if m3 and m12:
        L.append(f"- **Cohorts are getting worse at M3 and M12** (customer-weighted): M3 logo retention {v[0][2]:.1f}% ({v[0][0]}) -> {m3[-1][2]:.1f}% ({m3[-1][0]}); "
                 f"M12 {v[0][4]:.1f}% -> {m12[-1][4]:.1f}% ({m12[-1][0]}); M12 NRR {v[0][5]:.1f}% -> {m12[-1][5]:.1f}%. M6 is noisy and not monotonic, so it is not claimed as a trend.")
    drivers = []
    if "1) M0-M3" in ten and "4) M13+" in ten:
        drivers.append(f"early tenure (M0-M3 {ten['1) M0-M3']:.1f}% monthly churn vs {ten['4) M13+']:.1f}% at M13+)")
    basic = next((r for r in pr if r[0] == "Basic"), None)
    if basic:
        drivers.append(f"Basic plan ({(basic[1] or 0):.1f}% voluntary)")
    soc = next((c for c in ch if c[0] == "paid_social"), None); ref = next((c for c in ch if c[0] == "referral"), None)
    if soc and ref and ref[1]:
        drivers.append(f"paid-social customers churn {soc[1]/ref[1]:.1f}x referral ({soc[1]:.1f}% vs {ref[1]:.1f}%)")
    if drivers:
        L.append("- **Churn drivers:** " + "; ".join(drivers) + ".")
    if n_tot and m["fail_plan"]:
        L.append(f"- **Involuntary churn** (failed payments) is {100*ct['Involuntary'][0]/n_tot:.0f}% of churned customers and {k(ct['Involuntary'][1]*12)} ARR lost; "
                 f"{m['fail_plan'][0][0]} has the highest first-attempt failure rate ({m['fail_plan'][0][1]:.1f}% of invoices).")
    if m["top_disc"]:
        tp = m["top_disc"][0]
        L.append(f"- **Discount leakage is concentrated** in {tp[0]} / {tp[1]} deals ({k(tp[2])} excess above the 20% cap, all years).")
    L += ["", "| # | Recommendation | Assumption (config/assumptions.json) | Est. annual impact |", "|---|---|---|---:|"]
    for n, rec, _, ass, imp in rec_rows(m):
        L.append(f"| {n} | {rec} | {ass} | {k(imp)} |")
    L.append(f"| | **Total** | | **~{k(m['total_rec'])}** |")
    L += ["", f"Rec 1 nets out the final failed invoice of involuntary churners (already inside churn ARR) to avoid double counting. "
          f"Impact = observed {m['label']} leakage x conservative recovery assumptions. Estimates, not forecasts.", README_END]
    return "\n".join(L)


def build(con, path: Path, readme: Path | None = None) -> None:
    m = metrics(con)
    leak, lab = m["leak"], m["label"]
    L = ["# Executive Summary - Retention & Revenue Leakage\n",
         f"_Auto-generated by `run_pipeline.py`. Base period: {lab}. All figures USD. Assumptions: `config/assumptions.json`._\n",
         "## Headline\n",
         f"- {lab} list-price revenue: **{usd(m['list_rev'])}**; identifiable leakage: **{usd(m['total_leak'])}** (**{100*m['total_leak']/m['list_rev']:.1f}%** of list)."]
    if m["nrr"]:
        L.append(f"- Trailing-12-month NRR (12 months ending {m['nrr'][0]}): **{m['nrr'][1]:.1f}%**, GRR **{m['nrr'][2]:.1f}%**, logo retention **{m['nrr'][3]:.1f}%**.")
    L += [f"- Estimated recoverable run-rate impact of the four recommendations: **{usd(m['total_rec'])} per year**.\n",
          f"## Leakage by category ({lab})\n", "| Category | Amount | % of list revenue |\n|---|---:|---:|"]
    for cat, label in [("failed_payments", "Failed payments (unrecovered)"), ("excess_discounts", "Off-policy discounts (above 20% cap)"),
                       ("billing_gaps", "Billing gaps (active, never invoiced)"), ("refunds", "Refunds")]:
        L.append(f"| {label} | {usd(leak[cat])} | {100*leak[cat]/m['list_rev']:.2f}% |")
    L.append(f"| **Total** | **{usd(m['total_leak'])}** | **{100*m['total_leak']/m['list_rev']:.2f}%** |\n")
    L += ["## Findings\n", "**1. Cohort retention** (M6 is noisy, not monotonic). Customer-weighted logo retention by signup half-year:\n",
          "| Signup half | Customers | M3 | M6 | M12 |\n|---|---:|---:|---:|---:|"]
    f = lambda v: "n/a" if v is None else f"{v:.1f}%"
    for h, c, m3, m6, m12, _ in m["vintage"]:
        L.append(f"| {h} | {c:,} | {f(m3)} | {f(m6)} | {f(m12)} |")
    L.append("")
    L.append("**2. Churn mix.** " + "; ".join(f"{t}: {n:,} customers, {usd(mm*12)} ARR lost" for t, (n, mm) in sorted(m["churn_type"].items())) + ".\n")
    L.append("Monthly churn rate by plan (voluntary / involuntary): " + "; ".join(f"{p} {(v or 0):.2f}% / {(i or 0):.2f}%" for p, v, i in m["plan_rates"]) + ".\n")
    L.append("Monthly churn rate by tenure bucket: " + "; ".join(f"{b[3:]} {r:.2f}%" for b, r in m["tenure"]) + ".\n")
    L.append("Voluntary monthly churn by channel: " + "; ".join(f"{c} {v:.2f}%" for c, v, _ in m["channels"]) + ".\n")
    L.append("**3. Discount leakage:** " + ("; ".join(f"{p} / {c}: {usd(a)}" for p, c, a in m["top_disc"]) + " (excess above the 20% cap, all years).\n"
             if m["top_disc"] else "no off-policy discounts found.\n"))
    L += [f"## Business Recommendations & Estimated Impact\n", f"| # | Recommendation | Basis ({lab}) | Assumption | Est. annual impact |\n|---|---|---|---|---:|"]
    for n, rec, basis, ass, imp in rec_rows(m):
        L.append(f"| {n} | {rec} | {basis} | {ass} | {usd(imp)} |")
    L.append(f"| | **Total** | | | **{usd(m['total_rec'])}** |\n")
    L.append(f"_Estimates are directional: observed {lab} leakage x the conservative assumptions in `config/assumptions.json`. ARR annualizes lost MRR (x12)._\n")
    path.write_text("\n".join(L))

    if readme is not None:
        text = readme.read_text()
        pat = re.compile(re.escape(README_START) + r".*?" + re.escape(README_END), re.S)
        if not pat.search(text):
            raise SystemExit("README.md is missing the AUTO:findings markers")
        readme.write_text(pat.sub(lambda _: readme_block(m), text))
