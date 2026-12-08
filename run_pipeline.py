#!/usr/bin/env python3
"""Run the full SQL pipeline end-to-end on DuckDB (no external DB needed).

Steps: (optional) generate data -> run sql/*.sql in order -> validate -> export rpt_* tables
to reports/*.csv -> build reports/executive_summary.md.  Exit code != 0 on any failure.

Usage:  python run_pipeline.py [--regenerate]
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--regenerate", action="store_true", help="rebuild data/*.csv with the generator")
    args = ap.parse_args()

    data_dir, report_dir = ROOT / "data", ROOT / "reports"
    if args.regenerate or not (data_dir / "invoices.csv").exists():
        from generate_data import generate
        print("Generated data:", generate(data_dir))

    report_dir.mkdir(exist_ok=True)
    for old in list(report_dir.glob("*.csv")) + list(report_dir.glob("*.md")) + list((report_dir / "charts").glob("*.png")):
        old.unlink()                                 # never leave stale reports behind after a failed run
    con = duckdb.connect(":memory:")
    import os
    os.chdir(ROOT)                                   # SQL reads data/*.csv relative to repo root

    for sql_file in sorted((ROOT / "sql").glob("*.sql")):
        t0 = time.time()
        con.execute(sql_file.read_text())
        print(f"[ok] {sql_file.name:<30} {time.time() - t0:5.2f}s")

    failed = con.execute("SELECT check_name, expected, actual FROM rpt_validation WHERE status = 'FAIL'").fetchall()
    n_checks = con.execute("SELECT COUNT(*) FROM rpt_validation").fetchone()[0]
    print(f"\nValidation: {n_checks - len(failed)}/{n_checks} checks passed")
    for name, exp, act in failed:
        print(f"  FAIL: {name} (expected {exp}, got {act})")
    if failed:
        return 1

    print("\nExported reports:")
    for (tbl,) in con.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_name LIKE 'rpt\\_%' ESCAPE '\\' ORDER BY 1").fetchall():
        n = con.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
        if n == 0:
            print(f"  EMPTY OUTPUT: {tbl}")
            return 1
        con.execute(f"COPY {tbl} TO '{report_dir / (tbl[4:] + '.csv')}' (HEADER, DELIMITER ',')")
        print(f"  reports/{tbl[4:] + '.csv':<34} {n:>6} rows")

    from build_charts import build as build_charts
    for c in build_charts(con, report_dir / "charts"):
        print(f"  reports/charts/{c.name}")
    from build_report import build
    build(con, report_dir / "executive_summary.md")
    print("  reports/executive_summary.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
