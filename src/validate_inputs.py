"""Fail-fast schema validation for the three input CSVs (customers, subscriptions, invoices).

Checks, in order: file exists and has rows -> required columns present -> values parse as the
required type -> categorical columns only contain values the SQL understands.
Returns a list of human-readable, actionable error strings (empty list = OK).
"""
from __future__ import annotations

from pathlib import Path

import duckdb

# column -> type ("text" | "date" | "number")
SCHEMA = {
    "customers.csv": {"customer_id": "text", "signup_date": "date", "country": "text", "acquisition_channel": "text"},
    "subscriptions.csv": {"subscription_id": "text", "customer_id": "text", "plan_tier": "text", "start_date": "date",
                          "end_date": "date", "end_reason": "text", "list_price_monthly": "number",
                          "discount_pct": "number", "discount_months": "number", "discount_approved": "text"},
    "invoices.csv": {"invoice_id": "text", "subscription_id": "text", "customer_id": "text", "billing_month": "date",
                     "invoice_date": "date", "list_amount": "number", "discount_amount": "number",
                     "amount_billed": "number", "payment_status": "text", "retry_count": "number",
                     "amount_collected": "number", "refund_amount": "number", "refund_reason": "text"},
}
NOT_NULL = {"customers.csv": ["customer_id", "signup_date"],
            "subscriptions.csv": ["subscription_id", "customer_id", "plan_tier", "start_date", "list_price_monthly"],
            "invoices.csv": ["invoice_id", "subscription_id", "customer_id", "billing_month", "amount_billed", "payment_status"]}
# column -> allowed values (NULL/empty is always allowed unless listed in NOT_NULL)
DOMAINS = {("subscriptions.csv", "end_reason"): ["voluntary_cancel", "involuntary_failed_payment", "upgrade", "downgrade"],
           ("subscriptions.csv", "discount_approved"): ["Y", "N"],
           ("invoices.csv", "payment_status"): ["paid", "failed"]}
CAST = {"date": "DATE", "number": "DOUBLE"}


def validate(data_dir: Path) -> list:
    errors = []
    con = duckdb.connect(":memory:")
    for fname, cols in SCHEMA.items():
        path = data_dir / fname
        if not path.is_file():
            errors.append(f"{fname}: file not found in {data_dir}. Expected: {', '.join(SCHEMA)}.")
            continue
        q = str(path).replace("'", "''")
        try:
            rel = f"read_csv('{q}', header=true, all_varchar=true, delim=',')"
            have = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {rel}").fetchall()]
            n = con.execute(f"SELECT COUNT(*) FROM {rel}").fetchone()[0]
        except Exception as e:                                       # unreadable / malformed CSV
            errors.append(f"{fname}: cannot be read as CSV ({str(e).splitlines()[0]}).")
            continue
        missing = [c for c in cols if c not in have]
        if missing and len(have) == 1 and ";" in have[0]:
            errors.append(f"{fname}: looks semicolon-separated; save it as a comma-separated CSV.")
        elif missing:
            errors.append(f"{fname}: missing required column(s): {', '.join(missing)}. Found: {', '.join(have)}.")
        if n == 0:
            errors.append(f"{fname}: file has a header but no data rows.")
        for col, kind in cols.items():
            if col not in have or n == 0:
                continue
            if col in NOT_NULL.get(fname, []):
                nulls = con.execute(f"SELECT COUNT(*) FROM {rel} WHERE NULLIF(TRIM(\"{col}\"), '') IS NULL").fetchone()[0]
                if nulls:
                    errors.append(f"{fname}: column '{col}' is required but empty in {nulls} row(s).")
            if kind in CAST:
                bad = con.execute(f"""SELECT COUNT(*), MIN("{col}") FROM {rel}
                                      WHERE NULLIF(TRIM("{col}"), '') IS NOT NULL
                                        AND TRY_CAST("{col}" AS {CAST[kind]}) IS NULL""").fetchone()
                if bad[0]:
                    hint = "YYYY-MM-DD dates" if kind == "date" else "numbers"
                    errors.append(f"{fname}: column '{col}' must contain {hint}; {bad[0]} row(s) do not parse (e.g. '{bad[1]}').")
            dom = DOMAINS.get((fname, col))
            if dom:
                vals = ", ".join(f"'{v}'" for v in dom)
                bad = con.execute(f"""SELECT COUNT(*), MIN("{col}") FROM {rel}
                                      WHERE NULLIF(TRIM("{col}"), '') IS NOT NULL AND "{col}" NOT IN ({vals})""").fetchone()
                if bad[0]:
                    errors.append(f"{fname}: column '{col}' allows only {', '.join(dom)} (or empty); "
                                  f"{bad[0]} row(s) differ (e.g. '{bad[1]}').")
    return errors


def resolve_as_of(data_dir: Path, override: str | None = None):
    """Decide the analysis-period end month. Returns (as_of 'YYYY-MM-01', notes, errors).

    --as-of YYYY-MM wins. Otherwise: the last billing month whose invoice volume is >= 50% of the
    median monthly volume (so a stray future invoice cannot stretch the period with empty months).
    Hard error when billing_month runs more than one month ahead of the latest invoice_date.
    """
    import re
    from datetime import date

    notes, errors = [], []
    q = str(data_dir / "invoices.csv").replace("'", "''")
    rel = f"read_csv('{q}', header=true, all_varchar=true, delim=',')"
    con = duckdb.connect(":memory:")
    rows = con.execute(f"""SELECT DATE_TRUNC('month', TRY_CAST(billing_month AS DATE))::DATE AS m, COUNT(DISTINCT invoice_id)
                           FROM {rel} WHERE TRY_CAST(billing_month AS DATE) IS NOT NULL GROUP BY 1 ORDER BY 1""").fetchall()
    max_bm = rows[-1][0]
    max_inv = con.execute(f"SELECT MAX(TRY_CAST(invoice_date AS DATE)) FROM {rel}").fetchone()[0]
    if override:
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", override):
            return None, notes, [f"--as-of must look like YYYY-MM (got '{override}')."]
        as_of = date(int(override[:4]), int(override[5:7]), 1)
        notes.append(f"Analysis period: through {as_of:%Y-%m} (--as-of)")
    else:
        next_month = lambda d: date(d.year + (d.month == 12), d.month % 12 + 1, 1)
        if max_inv is not None and max_bm > next_month(max_inv):                # billing_month > invoice_date + ~1 month
            errors.append(f"invoices.csv: billing_month reaches {max_bm:%Y-%m} but the latest invoice_date is {max_inv}. "
                          "Likely a typo in billing_month. Fix the data, or pass --as-of YYYY-MM to choose the analysis period.")
            return None, notes, errors
        counts = sorted(n for _, n in rows)
        median = counts[len(counts) // 2] if len(counts) % 2 else (counts[len(counts) // 2 - 1] + counts[len(counts) // 2]) / 2
        as_of = max(m for m, n in rows if n >= 0.5 * median)
        notes.append(f"Analysis period: through {as_of:%Y-%m} (auto: last month with >= 50% of median monthly invoice volume)")
    later = sum(n for m, n in rows if m > as_of)
    if later:
        notes.append(f"WARNING: {later} invoice(s) are dated after {as_of:%Y-%m} and are excluded "
                     f"(latest billing_month in file: {max_bm:%Y-%m}). Use --as-of YYYY-MM to change the period.")
    return as_of.strftime("%Y-%m-01"), notes, errors
