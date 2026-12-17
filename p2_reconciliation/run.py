"""Project 2 pipeline: reconcile the finance ledger to the risk extract and manage the breaks.

Usage: python -m p2_reconciliation.run
Reads only the recon.* extracts, fx_rates and the product-to-GL mapping. It never opens the answer key.
"""
from __future__ import annotations

import time
from pathlib import Path

import pandas as pd

from p1_rwa_engine.run import connect

SQL_DIR = Path(__file__).parent / "sql"
POLICY = {
    "tolerance_eur": 1.00,            # contract level: differences up to EUR 1 are rounding
    "tolerance_ccy": 0.05,            # contract level, transaction currency
    "cell_tolerance_eur": 100.00,     # ledger cell level
    "materiality_medium_eur": 10_000.0,
    "materiality_high_eur": 250_000.0,
}


def run(con, policy: dict | None = None, verbose: bool = True) -> None:
    for k, v in {**POLICY, **(policy or {})}.items():
        con.execute(f"SET VARIABLE {k} = {v}")
    con.execute("""CREATE OR REPLACE TABLE recon.product_gl_map AS
                   SELECT product_code, gl_account, gl_account_name FROM ref_product""")
    for f in sorted(SQL_DIR.glob("0*.sql")):
        t = time.time()
        con.execute(f.read_text())
        if verbose:
            print(f"{f.name:<28}{time.time() - t:6.1f}s")


def summary(con) -> None:
    pd.set_option("display.width", 220); pd.set_option("display.float_format", "{:,.0f}".format)
    q = lambda s: con.execute(s).df().to_string(index=False)  # noqa: E731
    print("\nLevel 1, latest month-end:")
    print(q("""SELECT status, COUNT(*) cells, SUM(ABS(diff_eur)) abs_diff_eur FROM recon.l1_recon
               WHERE period_end = (SELECT MAX(period_end) FROM recon.l1_recon) GROUP BY 1"""))
    print("\nOpen breaks at latest month-end by class and age:")
    print(q("""PIVOT (SELECT break_class, age_bucket, 1 n FROM recon.break_register
                      WHERE period_end = (SELECT MAX(period_end) FROM recon.break_register))
               ON age_bucket USING SUM(n) ORDER BY break_class"""))
    print("\nLevel 1 difference explained by contract-level breaks (all months):")
    print(q("""SELECT SUM(ABS(diff_eur)) l1_abs_diff_eur, SUM(ABS(residual_eur)) residual_abs_eur,
                      MAX(ABS(residual_eur)) worst_cell_residual_eur FROM recon.l1_explained"""))


def main() -> None:
    con = connect()
    run(con)
    summary(con)
    con.close()


if __name__ == "__main__":
    main()
