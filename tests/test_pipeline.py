"""End-to-end tests for --data-dir support and input validation.

Run:  python -m unittest discover -s tests -v
Each test works on a temp copy of the sample data; the repo's data/, reports/ and README.md are never touched.
"""
from __future__ import annotations

import csv
import hashlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from validate_inputs import validate  # noqa: E402

FILES = ("customers.csv", "subscriptions.csv", "invoices.csv")


def read(name):
    with open(ROOT / "data" / name, newline="") as f:
        r = csv.DictReader(f)
        return r.fieldnames, list(r)


def write(path: Path, fields, rows):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def make_subset(dest: Path, n_customers=400):
    """Copy of the sample data limited to the first n customers (keeps referential integrity)."""
    cf, customers = read("customers.csv")
    keep = {c["customer_id"] for c in customers[:n_customers]}
    write(dest / "customers.csv", cf, [c for c in customers if c["customer_id"] in keep])
    for name in FILES[1:]:
        fields, rows = read(name)
        write(dest / name, fields, [r for r in rows if r["customer_id"] in keep])


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def run(data_dir: Path, out_dir: Path, *extra):
    return subprocess.run([sys.executable, str(ROOT / "run_pipeline.py"), "--data-dir", str(data_dir),
                           "--out-dir", str(out_dir), *extra], capture_output=True, text=True, cwd=ROOT)


class DataDirTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.data = self.tmp / "my_data"
        self.data.mkdir()
        make_subset(self.data)

    def tearDown(self):
        self._tmp.cleanup()

    def test_sample_data_is_valid(self):
        self.assertEqual(validate(ROOT / "data"), [])

    def test_custom_dataset_runs_end_to_end_without_touching_repo_outputs(self):
        readme_before, reports_before = sha(ROOT / "README.md"), sha(ROOT / "reports" / "executive_summary.md")
        out = self.tmp / "out"
        res = run(self.data, out)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("checks passed", res.stdout)
        for f in ("dashboard.html", "executive_summary.md", "cohort_retention.csv", "validation.csv",
                  "charts/cohort_retention_heatmap.png", "charts/revenue_leakage_waterfall.png", "charts/churn_by_tier.png"):
            self.assertTrue((out / f).is_file(), f"missing output {f}")
        html = (out / "dashboard.html").read_text()
        self.assertIn('type="range"', html)
        self.assertNotIn("http://", html.replace("http://www.w3.org", ""))      # zero external dependencies
        self.assertNotIn("https://", html)
        self.assertEqual(sha(ROOT / "README.md"), readme_before)               # README only refreshed for sample data
        self.assertEqual(sha(ROOT / "reports" / "executive_summary.md"), reports_before)

    def test_missing_column_fails_fast_with_actionable_message(self):
        fields, rows = read("invoices.csv")
        keep = [f for f in fields if f != "amount_billed"]
        with open(self.data / "customers.csv", newline="") as f:
            ids = {c["customer_id"] for c in csv.DictReader(f)}
        write(self.data / "invoices.csv", keep, [{k: r[k] for k in keep} for r in rows if r["customer_id"] in ids])
        res = run(self.data, self.tmp / "out")
        self.assertEqual(res.returncode, 2)
        self.assertIn("invoices.csv", res.stderr)
        self.assertIn("amount_billed", res.stderr)
        self.assertIn("missing required column", res.stderr)
        self.assertFalse((self.tmp / "out" / "dashboard.html").exists())      # failed before running any SQL

    def test_bad_date_type_is_reported(self):
        fields, rows = read("customers.csv")
        rows = [r for r in rows][:50]
        rows[3]["signup_date"] = "not-a-date"
        write(self.data / "customers.csv", fields, rows)
        errs = validate(self.data)
        self.assertTrue(any("signup_date" in e and "not-a-date" in e for e in errs), errs)

    def test_unknown_category_value_is_reported(self):
        fields, rows = read("invoices.csv")
        rows = rows[:20]
        rows[0]["payment_status"] = "pending"
        write(self.data / "invoices.csv", fields, rows)
        errs = validate(self.data)
        self.assertTrue(any("payment_status" in e and "pending" in e for e in errs), errs)

    def test_missing_file_is_reported(self):
        (self.data / "subscriptions.csv").unlink()
        errs = validate(self.data)
        self.assertTrue(any("subscriptions.csv" in e and "not found" in e for e in errs), errs)


class AnalysisPeriodTests(unittest.TestCase):
    """Regression: one stray future invoice must never stretch the period with empty 'billing gap' months."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.data = self.tmp / "d"
        self.data.mkdir()
        make_subset(self.data)

    def tearDown(self):
        self._tmp.cleanup()

    def add_stray(self, billing_month, invoice_date):
        fields, rows = read_path(self.data / "invoices.csv")
        stray = dict(rows[-1], invoice_id="INV-STRAY-1", billing_month=billing_month, invoice_date=invoice_date)
        write(self.data / "invoices.csv", fields, rows + [stray])

    def test_future_billing_month_with_inconsistent_invoice_date_exits_2(self):
        self.add_stray("2027-06-01", "2025-12-15")
        res = run(self.data, self.tmp / "out")
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn("billing_month reaches 2027-06", res.stderr)
        self.assertIn("--as-of", res.stderr)

    def test_stray_future_invoice_is_excluded_and_period_not_stretched(self):
        self.add_stray("2027-06-01", "2027-06-15")                      # internally consistent, so only the volume rule catches it
        res = run(self.data, self.tmp / "out")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("through 2025-12", res.stdout)
        self.assertIn("WARNING: 1 invoice(s) are dated after 2025-12", res.stdout)
        summary = (self.tmp / "out" / "executive_summary.md").read_text()
        self.assertIn("FY2025", summary)
        self.assertNotIn("FY2027", summary)
        audit = (self.tmp / "out" / "data_quality_audit.csv").read_text()
        self.assertRegex(audit, r"billed_after_analysis_period,High,1,")

    def test_as_of_override_and_format_check(self):
        res = run(self.data, self.tmp / "out", "--as-of", "2025-06")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("through 2025-06 (--as-of)", res.stdout)
        self.assertIn("FY2025 YTD", (self.tmp / "out" / "executive_summary.md").read_text())
        bad = run(self.data, self.tmp / "out2", "--as-of", "June 2025")
        self.assertEqual(bad.returncode, 2)
        self.assertIn("YYYY-MM", bad.stderr)


def read_path(path: Path):
    with open(path, newline="") as f:
        r = csv.DictReader(f)
        return r.fieldnames, list(r)


if __name__ == "__main__":
    unittest.main()
