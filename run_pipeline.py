#!/usr/bin/env python3
"""Run the full SQL pipeline end-to-end on DuckDB (no external DB needed).

Steps: validate input CSVs -> run sql/*.sql in order -> validate KPIs -> export rpt_* tables to CSV
-> charts -> executive_summary.md -> dashboard.html (-> refresh README findings for the bundled sample data).
Exit codes: 0 ok | 1 KPI validation/empty output | 2 invalid input data.

Usage:
  python run_pipeline.py                               # bundled sample data (data/) -> reports/
  python run_pipeline.py --data-dir my_data            # your CSVs -> output/my_data/ (README untouched)
  python run_pipeline.py --as-of 2025-06               # fix the analysis period (default: auto)
  python run_pipeline.py --regenerate                  # rebuild the sample data first (seed 42)
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

DEFAULT_DATA = ROOT / "data"
MAY_BE_EMPTY = {"rpt_discount_leakage"}      # legitimately empty when a dataset has no off-policy discounts


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="SQL cohort & revenue leakage pipeline")
    ap.add_argument("--data-dir", default=str(DEFAULT_DATA),
                    help="folder with customers.csv, subscriptions.csv, invoices.csv (default: data/)")
    ap.add_argument("--out-dir", default=None,
                    help="output folder (default: reports/ for the sample data, output/<data-dir name>/ otherwise)")
    ap.add_argument("--as-of", default=None, metavar="YYYY-MM",
                    help="last month of the analysis period (default: auto-detected from invoice volume)")
    ap.add_argument("--regenerate", action="store_true", help="rebuild the bundled sample data first")
    args = ap.parse_args(argv)

    data_dir = Path(args.data_dir).expanduser().resolve()
    is_sample = data_dir == DEFAULT_DATA
    if args.regenerate:
        if not is_sample:
            print("--regenerate only applies to the bundled sample data (data/).", file=sys.stderr)
            return 2
        from generate_data import generate
        print("Generated data:", generate(data_dir))

    from validate_inputs import validate
    errors = validate(data_dir)
    if errors:
        print(f"Input validation failed for {data_dir}:", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        print("\nSee 'Use your own data' in README.md for the required columns.", file=sys.stderr)
        return 2
    print(f"Input data OK: {data_dir}")
    from validate_inputs import resolve_as_of
    as_of, notes, errors = resolve_as_of(data_dir, args.as_of)
    if errors:
        print(f"Input validation failed for {data_dir}:", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 2
    for n in notes:
        print(n)

    out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else (
        ROOT / "reports" if is_sample else ROOT / "output" / data_dir.name)
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in (list(out_dir.glob("*.csv")) + list(out_dir.glob("*.md")) + list(out_dir.glob("*.html"))
                + list((out_dir / "charts").glob("*.png"))):
        old.unlink()                                 # never leave stale outputs behind after a failed run

    con = duckdb.connect(":memory:")
    for sql_file in sorted((ROOT / "sql").glob("*.sql")):
        t0 = time.time()
        sql = sql_file.read_text().replace("{{DATA_DIR}}", str(data_dir).replace("'", "''")).replace("{{AS_OF}}", as_of)
        con.execute(sql)
        print(f"[ok] {sql_file.name:<30} {time.time() - t0:5.2f}s")

    failed = con.execute("SELECT check_name, expected, actual FROM rpt_validation WHERE status = 'FAIL'").fetchall()
    n_checks = con.execute("SELECT COUNT(*) FROM rpt_validation").fetchone()[0]
    print(f"\nValidation: {n_checks - len(failed)}/{n_checks} checks passed")
    for name, exp, act in failed:
        print(f"  FAIL: {name} (expected {exp}, got {act})")
    if failed:
        return 1

    print(f"\nExported reports -> {out_dir}")
    for (tbl,) in con.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_name LIKE 'rpt\\_%' ESCAPE '\\' ORDER BY 1").fetchall():
        n = con.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
        if n == 0 and tbl not in MAY_BE_EMPTY:
            print(f"  EMPTY OUTPUT: {tbl}")
            return 1
        con.execute(f"COPY {tbl} TO '{out_dir / (tbl[4:] + '.csv')}' (HEADER, DELIMITER ',')")
        print(f"  {tbl[4:] + '.csv':<34} {n:>6} rows")

    from build_charts import build as build_charts
    for c in build_charts(con, out_dir / "charts"):
        print(f"  charts/{c.name}")
    from build_report import build, metrics
    readme = ROOT / "README.md" if is_sample else None      # never overwrite the README with someone else's numbers
    build(con, out_dir / "executive_summary.md", readme)
    print("  executive_summary.md" + ("  (+ README findings refreshed)" if readme else ""))
    from build_dashboard import build as build_dashboard
    build_dashboard(metrics(con), out_dir / "charts", out_dir / "dashboard.html")
    print("  dashboard.html")
    return 0


if __name__ == "__main__":
    sys.exit(main())
