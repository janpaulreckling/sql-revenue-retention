"""Render the three portfolio charts to reports/charts/*.png from the pipeline's result tables.

Style: muted neutrals + one accent (#C2410C = the 'problem' color); a second blue (#4A78B5) is used only where
two series must be told apart. Palette validated for CVD separation. Static PNGs, no hover layer.
"""
from __future__ import annotations

from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.colors import LinearSegmentedColormap

INK, MUTED, GRID = "#1F2937", "#6B7280", "#E5E7EB"
ACCENT, BLUE, SLATE = "#C2410C", "#4A78B5", "#475569"
plt.rcParams.update({"font.family": "sans-serif", "font.size": 10, "text.color": INK, "axes.edgecolor": GRID,
                     "axes.labelcolor": MUTED, "xtick.color": MUTED, "ytick.color": MUTED,
                     "axes.spines.top": False, "axes.spines.right": False})


def _title(fig, title, sub):
    fig.text(0.01, 0.98, title, fontsize=14, fontweight="bold", va="top", ha="left")
    fig.text(0.01, 0.925, sub, fontsize=9.5, color=MUTED, va="top", ha="left")


def heatmap(con, out):
    rows = con.execute("""SELECT cohort_month, tenure_idx, logo_retention_pct FROM rpt_cohort_retention
                          WHERE tenure_idx <= 24 ORDER BY 1, 2""").fetchall()
    cohorts = sorted({r[0] for r in rows})
    grid = np.full((len(cohorts), 25), np.nan)
    for c, k, v in rows:
        grid[cohorts.index(c), k] = v
    cmap = LinearSegmentedColormap.from_list("seq", ["#EEF2F7", "#9DB4D2", "#2F4F7F"])
    fig, ax = plt.subplots(figsize=(11, 8.2))
    fig.subplots_adjust(top=0.86, left=0.09, right=0.93, bottom=0.07)
    im = ax.imshow(np.ma.masked_invalid(grid), aspect="auto", cmap=cmap, vmin=30, vmax=100)
    for k in (1, 3, 6, 12, 24):                                 # selective data labels, not every cell
        for i in range(len(cohorts)):
            if not np.isnan(grid[i, k]):
                ax.text(k, i, f"{grid[i, k]:.0f}", ha="center", va="center", fontsize=6.5,
                        color="white" if grid[i, k] >= 80 else INK)
    ax.set_xticks([0, 1, 3, 6, 9, 12, 18, 24]); ax.set_xticklabels([f"M{k}" for k in (0, 1, 3, 6, 9, 12, 18, 24)])
    ax.set_yticks(range(0, len(cohorts), 3)); ax.set_yticklabels([cohorts[i].strftime("%b %Y") for i in range(0, len(cohorts), 3)])
    ax.set_xlabel("Months since signup"); ax.set_ylabel("Signup cohort")
    for s in ax.spines.values():
        s.set_visible(False)
    cb = fig.colorbar(im, ax=ax, fraction=0.025, pad=0.02); cb.set_label("Logo retention (%)"); cb.outline.set_visible(False)
    _title(fig, "Newer cohorts retain worse", "Logo retention by monthly signup cohort (labels at M1, M3, M6, M12, M24)")
    fig.savefig(out, dpi=160); plt.close(fig)


def waterfall(con, out):
    year = con.execute("SELECT EXTRACT(year FROM as_of_month)::INT, EXTRACT(month FROM as_of_month)::INT FROM params").fetchone()
    period = f"FY{year[0]}" + ("" if year[1] == 12 else " YTD")
    lst, disc, excess, fail, gap, refunds, coll = con.execute(f"""SELECT SUM(list_revenue), SUM(total_discounts),
        SUM(excess_discount_loss), SUM(failed_payment_loss), SUM(billing_gap_loss), SUM(refunds), SUM(cash_collected_gross)
        FROM rpt_leakage_monthly WHERE EXTRACT(year FROM month) = {year[0]}""").fetchone()
    net = coll - refunds
    leak = excess + fail + gap + refunds                         # same definition as README / executive summary
    steps = [("List\nrevenue", lst, "total"), ("Contracted\ndiscounts", -(disc - excess), "neutral"),
             ("Off-policy\ndiscounts", -excess, "loss"), ("Failed\npayments", -fail, "loss"),
             ("Billing\ngaps", -gap, "loss"), ("Refunds", -refunds, "loss"), ("Net cash\ncollected", net, "total")]
    fig, ax = plt.subplots(figsize=(11, 5.8))
    fig.subplots_adjust(top=0.82, left=0.08, right=0.97, bottom=0.14)
    run = 0
    for i, (name, v, kind) in enumerate(steps):
        if kind == "total":
            bottom, h, col, run = 0, v, SLATE, v
        else:
            bottom, h, col = run + v, -v, (ACCENT if kind == "loss" else "#B8C0CC")
            run = run + v
        ax.bar(i, h, bottom=bottom, color=col, width=0.55)
        txt = f"\\${v/1e6:.2f}M" if kind == "total" else f"-\\${-v/1e3:,.0f}K"
        ax.text(i, bottom + h + lst * 0.012, txt, ha="center", va="bottom", fontsize=10, fontweight="bold")
        if i < len(steps) - 1:
            ax.plot([i + 0.275, i + 1 - 0.275], [run, run], color=GRID, lw=1, zorder=0)
    ax.set_xticks(range(len(steps))); ax.set_xticklabels([s[0] for s in steps])
    ax.set_ylim(0, lst * 1.12); ax.yaxis.set_major_formatter(lambda v, _: f"${v/1e6:.1f}M")
    ax.grid(axis="y", color=GRID, lw=0.6); ax.set_axisbelow(True)
    _title(fig, f"{period}: \\${leak/1e3:,.0f}K ({100*leak/lst:.1f}%) of list revenue leaks",
           "List revenue to net cash, USD. Orange = leakage; grey = contracted (approved or within-cap) discounts, not leakage")
    fig.savefig(out, dpi=160); plt.close(fig)


def churn_trend(con, out):
    rows = con.execute("""SELECT quarter, plan_tier, voluntary_rate_pct, involuntary_rate_pct
                          FROM rpt_churn_trend_by_plan ORDER BY plan_tier, quarter""").fetchall()
    plans = [r[0] for r in con.execute(
        "SELECT plan_tier FROM stg_customer_months GROUP BY 1 ORDER BY AVG(list_mrr)").fetchall()]   # cheapest first
    fig, axes = plt.subplots(1, len(plans), figsize=(4 * len(plans), 4.8), sharey=True, squeeze=False)
    axes = axes[0]
    fig.subplots_adjust(top=0.76, left=0.06, right=0.99, bottom=0.17, wspace=0.08)
    for ax, plan in zip(axes, plans):
        d = [r for r in rows if r[1] == plan]
        x = np.arange(len(d)); vol = np.array([r[2] for r in d]); inv = np.array([r[3] for r in d])
        ax.bar(x, vol, color=BLUE, width=0.7, label="Voluntary")
        ax.bar(x, inv, bottom=vol + 0.03, color=ACCENT, width=0.7, label="Involuntary (failed payment)")
        ax.set_title(plan, fontsize=11, fontweight="bold", loc="left")
        ax.set_xticks(x[::2]); ax.set_xticklabels([f"Q{(r[0].month-1)//3+1}'{str(r[0].year)[2:]}" for r in d][::2], fontsize=8)
        ax.grid(axis="y", color=GRID, lw=0.6); ax.set_axisbelow(True)
        ax.text(x[-1], vol[-1] + inv[-1] + 0.15, f"{vol[-1]+inv[-1]:.1f}%", ha="center", fontsize=8.5, color=INK)
    axes[0].set_ylabel("Monthly churn rate (% of customers)")
    h, l = axes[0].get_legend_handles_labels()
    fig.legend(h, l, loc="upper right", bbox_to_anchor=(0.99, 0.90), ncol=2, frameon=False)
    _title(fig, "Churn is highest on Basic; failed-payment churn shows up on every plan",
           "Quarterly churn rate by plan tier, voluntary vs. involuntary (label = latest quarter total)")
    fig.savefig(out, dpi=160); plt.close(fig)


def build(con, out_dir: Path) -> list:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for fn, name in ((heatmap, "cohort_retention_heatmap.png"), (waterfall, "revenue_leakage_waterfall.png"),
                     (churn_trend, "churn_by_tier.png")):
        fn(con, out_dir / name)
        paths.append(out_dir / name)
    return paths
