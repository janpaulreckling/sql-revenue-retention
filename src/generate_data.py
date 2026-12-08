"""Generate a deterministic, synthetic SaaS subscription dataset.

Business story baked into the data (so the SQL has something real to find):
  * Newer signup cohorts retain worse (growth pushed into paid-social channel).
  * Early-tenure (first 3 months) voluntary churn is highest.
  * Failed card payments cause involuntary churn, worst on the Basic plan.
  * Sales reps grant unapproved deep discounts (> 20% policy cap), mostly outbound deals.
  * A billing-system bug silently skips ~1.5% of invoices ("billing gaps").
  * A handful of deliberate data-quality defects (duplicates, orphans, bad dates).

Outputs (CSV) -> data/customers.csv, data/subscriptions.csv, data/invoices.csv
All amounts are USD. Reproducible: fixed seed.
"""
from __future__ import annotations

import csv
import random
from datetime import date
from pathlib import Path

SEED = 42
N_MONTHS = 36            # 2023-01 .. 2025-12
AS_OF_IDX = N_MONTHS - 1
START_YEAR = 2023

PRICE = {"Basic": 29, "Pro": 99, "Business": 299}
VOL_HAZARD = {"Basic": 0.035, "Pro": 0.022, "Business": 0.012}   # monthly base
PAY_FAIL = {"Basic": 0.09, "Pro": 0.06, "Business": 0.035}       # first-attempt failure
COUNTRIES = ["US", "US", "US", "US", "CA", "UK", "DE", "FR", "AU", "NL"]

CHANNELS = ["organic", "referral", "paid_search", "paid_social", "outbound_sales"]
CHANNEL_MIX_EARLY = [0.30, 0.20, 0.20, 0.15, 0.15]
CHANNEL_MIX_LATE = [0.20, 0.12, 0.18, 0.35, 0.15]
CHANNEL_CHURN_MULT = {"organic": 0.85, "referral": 0.70, "paid_search": 1.0,
                      "paid_social": 1.5, "outbound_sales": 1.0}


def month_start(idx: int) -> date:
    y, m = divmod(idx, 12)
    return date(START_YEAR + y, m + 1, 1)


def tenure_mult(k: int) -> float:
    return 1.8 if k < 3 else 1.3 if k < 6 else 1.0 if k < 12 else 0.8


def pick_plan(rng: random.Random, channel: str) -> str:
    w = [0.20, 0.40, 0.40] if channel == "outbound_sales" else [0.50, 0.35, 0.15]
    return rng.choices(["Basic", "Pro", "Business"], weights=w)[0]


def pick_discount(rng: random.Random, plan: str, channel: str):
    """Return (pct, months, approved) ; approved in {'Y','N',''}."""
    p_unapproved = 0.25 if channel == "outbound_sales" else (0.10 if plan != "Basic" else 0.03)
    r = rng.random()
    if r < p_unapproved:
        return rng.choice([25, 30, 35, 40, 50]), 999, "N"        # permanent, off-policy
    if r < p_unapproved + 0.20:
        return rng.choice([10, 15, 20]), rng.choice([3, 6, 12]), "Y"   # approved promo
    return 0, 0, ""


def generate(out_dir: Path) -> dict:
    rng = random.Random(SEED)
    customers, subs, invoices = [], [], []
    cust_seq = sub_seq = inv_seq = 0

    def new_sub(cid, plan, start, disc, end_reason=None, end=None):
        nonlocal sub_seq
        sub_seq += 1
        row = {"subscription_id": f"SUB-{sub_seq:05d}", "customer_id": cid, "plan_tier": plan,
               "start_date": start, "end_date": end, "end_reason": end_reason,
               "list_price_monthly": PRICE[plan], "discount_pct": disc[0],
               "discount_months": disc[1], "discount_approved": disc[2]}
        subs.append(row)
        return row

    for s in range(N_MONTHS):
        n = int(round(55 + 1.6 * s + rng.gauss(0, 4)))
        late = min(1.0, max(0.0, (s - 12) / 12))                 # mix shifts toward paid_social
        mix = [a + (b - a) * late for a, b in zip(CHANNEL_MIX_EARLY, CHANNEL_MIX_LATE)]
        cohort_mult = 1.0 + 0.012 * s                            # declining cohort quality
        for _ in range(n):
            cust_seq += 1
            cid = f"C{cust_seq:05d}"
            channel = rng.choices(CHANNELS, weights=mix)[0]
            day = rng.randint(1, 28)
            signup = date(month_start(s).year, month_start(s).month, day)
            customers.append({"customer_id": cid, "signup_date": signup,
                              "country": rng.choice(COUNTRIES), "acquisition_channel": channel})

            plan = pick_plan(rng, channel)
            disc = pick_discount(rng, plan, channel)
            sub = new_sub(cid, plan, signup, disc)
            sub_start_idx = s
            bad_card = pending_invol = False

            for m in range(s, AS_OF_IDX + 1):
                k = m - s
                if m > s:
                    if pending_invol:
                        sub["end_date"], sub["end_reason"] = month_start(m), "involuntary_failed_payment"
                        break
                    haz = (VOL_HAZARD[plan] * tenure_mult(k) *
                           CHANNEL_CHURN_MULT[channel] * cohort_mult)
                    if rng.random() < haz:
                        sub["end_date"], sub["end_reason"] = month_start(m), "voluntary_cancel"
                        break
                    r = rng.random()
                    new_plan = None
                    if k >= 2 and r < 0.02 and plan != "Business":
                        new_plan = "Pro" if plan == "Basic" else "Business"
                    elif r > 0.992 and plan != "Basic":
                        new_plan = "Pro" if plan == "Business" else "Basic"
                    if new_plan:
                        sub["end_date"] = month_start(m)
                        sub["end_reason"] = "upgrade" if PRICE[new_plan] > PRICE[plan] else "downgrade"
                        left = max(0, sub["discount_months"] - (m - sub_start_idx))
                        carried = (sub["discount_pct"] if left > 0 else 0, left,
                                   sub["discount_approved"] if left > 0 else "")
                        plan = new_plan
                        sub = new_sub(cid, plan, month_start(m), carried)
                        sub_start_idx = m

                # ---- invoice for month m ----
                if m > s and rng.random() < 0.015:               # billing gap (no invoice)
                    continue
                list_amt = float(PRICE[plan])
                in_disc = (m - sub_start_idx) < sub["discount_months"]
                disc_amt = round(list_amt * sub["discount_pct"] / 100, 2) if in_disc else 0.0
                billed = round(list_amt - disc_amt, 2)
                pf = 0.55 if bad_card else PAY_FAIL[plan] * (1.3 if channel == "paid_social" else 1.0)
                retry = 0
                status, collected = "paid", billed
                if rng.random() < pf:
                    retry = 1
                    if rng.random() < (0.25 if bad_card else 0.50):
                        pass                                      # recovered on retry
                    else:
                        status, collected = "failed", 0.0
                        if bad_card:
                            pending_invol = True
                        bad_card = True
                if status == "paid":
                    bad_card = False
                refund, reason = 0.0, ""
                if status == "paid" and rng.random() < 0.022:
                    refund = round(collected * rng.choice([1.0, 1.0, 1.0, 0.5, 0.5]), 2)
                    reason = rng.choice(["service_issue", "duplicate_charge", "goodwill"])
                inv_seq += 1
                invoices.append({
                    "invoice_id": f"INV-{inv_seq:06d}", "subscription_id": sub["subscription_id"],
                    "customer_id": cid, "billing_month": month_start(m),
                    "invoice_date": date(month_start(m).year, month_start(m).month, day),
                    "list_amount": list_amt, "discount_amount": disc_amt, "amount_billed": billed,
                    "payment_status": status, "retry_count": retry, "amount_collected": collected,
                    "refund_amount": refund, "refund_reason": reason})

    # ------------------------------------------------------------------
    # Deliberate data-quality defects (documented, counted by 01_data_quality_audit.sql)
    # ------------------------------------------------------------------
    drng = random.Random(SEED + 1)
    dup_rows = drng.sample(invoices, 12)                                  # exact duplicates
    invoices.extend(dict(r) for r in dup_rows)
    for i in range(8):                                                    # orphan invoices
        base = dict(drng.choice(invoices))
        inv_seq += 1
        base.update(invoice_id=f"INV-{inv_seq:06d}", customer_id=f"C9{i:04d}",
                    subscription_id=f"SUB-9{i:04d}")
        invoices.append(base)
    churned = [s_ for s_ in subs if s_["end_reason"] in ("voluntary_cancel", "involuntary_failed_payment")]
    for s_ in drng.sample(churned, 6):                                    # billed after cancellation
        src = next(i for i in invoices if i["subscription_id"] == s_["subscription_id"])
        inv_seq += 1
        invoices.append({**src, "invoice_id": f"INV-{inv_seq:06d}", "billing_month": s_["end_date"],
                         "invoice_date": s_["end_date"], "payment_status": "paid",
                         "amount_collected": src["amount_billed"], "refund_amount": 0.0,
                         "refund_reason": "", "retry_count": 0})
    for c in drng.sample(customers, 15):
        c["country"] = ""                                                 # null country
    for c in drng.sample(customers, 10):
        c["acquisition_channel"] = ""                                     # null channel
    for i, c in enumerate(drng.sample(customers, 5)):                     # end_date < start_date
        sub_seq_local = 80000 + i
        subs.append({"subscription_id": f"SUB-{sub_seq_local}", "customer_id": c["customer_id"],
                     "plan_tier": "Basic", "start_date": date(2025, 6, 15), "end_date": date(2025, 5, 1),
                     "end_reason": "voluntary_cancel", "list_price_monthly": 29, "discount_pct": 0,
                     "discount_months": 0, "discount_approved": ""})
    for i in range(3):                                                    # future signup dates
        customers.append({"customer_id": f"C8{i:04d}", "signup_date": date(2026, 2 + i, 10),
                          "country": "US", "acquisition_channel": "organic"})

    out_dir.mkdir(parents=True, exist_ok=True)
    for name, rows in (("customers", customers), ("subscriptions", subs), ("invoices", invoices)):
        with open(out_dir / f"{name}.csv", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
    return {"customers": len(customers), "subscriptions": len(subs), "invoices": len(invoices)}


if __name__ == "__main__":
    out = Path(__file__).resolve().parent.parent / "data"
    print(generate(out))
