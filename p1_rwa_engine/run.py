"""Project 1 pipeline: load -> SA RWA -> simulated IRB RWA -> output floor -> movement.

Usage: python -m p1_rwa_engine.run
Writes everything to out/portfolio.duckdb.
"""
from __future__ import annotations

import time
from pathlib import Path

import duckdb
import pandas as pd

from common.config import DATA, DB_PATH, LOANS_DIR, OUT, SNAPSHOTS, month_end
from p1_rwa_engine import irb

HERE = Path(__file__).parent
ENGINE_SQL = (HERE / "sql" / "sa_engine.sql").read_text()

# Input fields grouped by the movement driver they belong to. A field not
# listed here is static or falls into "Other".
DRIVER_FIELDS = {
    "Volume": ["drawn_balance", "accrued_interest", "undrawn_commitment"],
    "Rating migration": ["external_rating", "internal_grade", "pd", "days_past_due",
                         "default_flag", "specific_provision"],
    "Collateral": ["property_value", "fin_collateral_type", "fin_collateral_value", "collateral_currency"],
}
DRIVERS = ["New lending", "Volume", "Rating migration", "Collateral", "FX", "Other",
           "Matured", "Repaid early", "Written off"]
DIMS = ["entity", "segment", "product_code", "reporting_class", "currency"]


def connect(path=DB_PATH) -> duckdb.DuckDBPyConnection:
    OUT.mkdir(exist_ok=True)
    con = duckdb.connect(str(path))
    con.execute("SET memory_limit='4GB'; SET threads=2; SET preserve_insertion_order=false;")
    con.execute(f"SET temp_directory='{OUT / 'duckdb_tmp'}'")
    return con


def load_reference(con) -> None:
    for f in sorted((HERE / "ref").glob("ref_*.csv")):
        con.execute(f"CREATE OR REPLACE TABLE {f.stem} AS SELECT * FROM read_csv_auto('{f}', header=true)")
    # One-row view so SQL can write prm.RW_CORPORATE_SME instead of a scalar subquery.
    params = con.execute("SELECT parameter, value FROM ref_parameter").fetchall()
    con.execute("CREATE OR REPLACE VIEW param AS SELECT " +
                ", ".join(f"CAST({v} AS DOUBLE) AS {p}" for p, v in params))


def load_data(con) -> None:
    con.execute(f"""CREATE OR REPLACE TABLE loan_snapshot AS
                    SELECT * REPLACE (CAST(snapshot_date AS DATE) AS snapshot_date,
                                      CAST(origination_date AS DATE) AS origination_date,
                                      CAST(maturity_date AS DATE) AS maturity_date)
                    FROM read_parquet('{LOANS_DIR}/loans_*.parquet') ORDER BY snapshot_date""")
    con.execute(f"""CREATE OR REPLACE TABLE fx_rates AS
                    SELECT CAST(snapshot_date AS DATE) AS snapshot_date, currency, eur_rate
                    FROM read_csv_auto('{DATA / 'fx_rates.csv'}', header=true)""")


def run_engine(con, input_sql: str, fx_date, target: str, temp: bool = True) -> None:
    """Run the SA engine over any input relation with FX rates as at fx_date."""
    con.execute(f"CREATE OR REPLACE TEMP VIEW engine_input AS {input_sql}")
    con.execute(f"""CREATE OR REPLACE TEMP VIEW engine_fx AS
                    SELECT currency, eur_rate FROM fx_rates WHERE snapshot_date = DATE '{fx_date}'""")
    con.execute(f"CREATE OR REPLACE {'TEMP ' if temp else ''}TABLE {target} AS {ENGINE_SQL}")


def run_sa(con) -> None:
    con.execute("DROP TABLE IF EXISTS rwa_sa")
    for m in SNAPSHOTS:
        d = month_end(m)
        run_engine(con, f"SELECT * FROM loan_snapshot WHERE snapshot_date = DATE '{d}'", d, "_sa")
        if not con.execute("SELECT 1 FROM information_schema.tables WHERE table_name='rwa_sa'").fetchone():
            con.execute(f"CREATE TABLE rwa_sa AS SELECT DATE '{d}' AS snapshot_date, * FROM _sa")
        else:
            con.execute(f"INSERT INTO rwa_sa SELECT DATE '{d}', * FROM _sa")


def run_irb(con) -> None:
    con.execute("DROP TABLE IF EXISTS rwa_irb")
    for m in SNAPSHOTS:
        d = month_end(m)
        df = con.execute(f"""
            SELECT s.loan_id, p.irb_function, s.exposure_class, s.is_defaulted, l.pd, l.lgd_downturn,
                   l.annual_sales_eur, l.transactor_flag, s.on_bs_gross_eur, s.off_bs_ead_eur,
                   s.provision_eur, s.crm_benefit_eur
            FROM rwa_sa s
            JOIN loan_snapshot l ON l.snapshot_date = s.snapshot_date AND l.loan_id = s.loan_id
            JOIN ref_product p ON p.product_code = s.product_code
            WHERE s.snapshot_date = DATE '{d}'""").df()
        res = irb.irb_rwa(df)  # noqa: F841  (referenced by DuckDB below)
        if not con.execute("SELECT 1 FROM information_schema.tables WHERE table_name='rwa_irb'").fetchone():
            con.execute(f"CREATE TABLE rwa_irb AS SELECT DATE '{d}' AS snapshot_date, * FROM res")
        else:
            con.execute(f"INSERT INTO rwa_irb SELECT DATE '{d}', * FROM res")


def run_floor(con) -> None:
    """Output floor at total level (RBC20.4), phase-in (RBC90.1) and optional cap (RBC90.2)."""
    con.execute("""
        CREATE OR REPLACE TABLE output_floor AS
        WITH tot AS (
            SELECT s.snapshot_date, COUNT(*) AS loan_count, SUM(s.ead_eur) AS sa_ead_eur,
                   SUM(s.rwa_eur) AS sa_rwa_eur, SUM(i.irb_rwa_eur) AS irb_rwa_eur
            FROM rwa_sa s JOIN rwa_irb i USING (snapshot_date, loan_id)
            GROUP BY 1
        ), f AS (
            SELECT t.*, arg_max(r.floor_pct, r.effective_from) AS floor_pct
            FROM tot t JOIN ref_output_floor r ON r.effective_from <= t.snapshot_date
            GROUP BY ALL
        )
        SELECT f.*,
               floor_pct * sa_rwa_eur                                         AS floor_rwa_eur,
               GREATEST(floor_pct * sa_rwa_eur - irb_rwa_eur, 0)              AS floor_add_on_eur,
               GREATEST(irb_rwa_eur, floor_pct * sa_rwa_eur)                  AS floored_rwa_eur,
               floor_pct * sa_rwa_eur > irb_rwa_eur                           AS floor_binding,
               LEAST(GREATEST(irb_rwa_eur, floor_pct * sa_rwa_eur),
                     irb_rwa_eur * (1 + prm.OUTPUT_FLOOR_TRANSITIONAL_CAP))   AS floored_rwa_capped_eur,
               GREATEST(irb_rwa_eur, prm.OUTPUT_FLOOR_FULLY_LOADED * sa_rwa_eur) AS floored_rwa_fully_loaded_eur,
               irb_rwa_eur / sa_rwa_eur                                       AS irb_to_sa_ratio
        FROM f CROSS JOIN param prm
        ORDER BY snapshot_date""")
    # The floor is a total-bank test. For reporting, the add-on is allocated to
    # exposure classes in proportion to each class's own shortfall.
    con.execute("""
        CREATE OR REPLACE TABLE output_floor_class AS
        WITH c AS (
            SELECT s.snapshot_date, s.entity, s.segment, s.reporting_class,
                   SUM(s.rwa_eur) AS sa_rwa_eur, SUM(i.irb_rwa_eur) AS irb_rwa_eur
            FROM rwa_sa s JOIN rwa_irb i USING (snapshot_date, loan_id)
            GROUP BY ALL
        ), g AS (
            SELECT c.*, o.floor_pct, o.floor_add_on_eur,
                   GREATEST(o.floor_pct * c.sa_rwa_eur - c.irb_rwa_eur, 0) AS shortfall
            FROM c JOIN output_floor o USING (snapshot_date)
        )
        SELECT snapshot_date, entity, segment, reporting_class, sa_rwa_eur, irb_rwa_eur, floor_pct,
               floor_add_on_eur * shortfall / NULLIF(SUM(shortfall) OVER (PARTITION BY snapshot_date), 0)
                   AS floor_add_on_allocated_eur
        FROM g""")


def hybrid_input(cols: list[str], prev, cur, current_groups: list[str]) -> str:
    """Continuing loans with the named driver groups taken from the current month
    and every other field taken from the prior month."""
    take_current = {c for g in current_groups for c in DRIVER_FIELDS[g]}
    sel = ", ".join(("c." if c in take_current else "p.") + c for c in cols)
    return f"""SELECT {sel} FROM loan_snapshot c JOIN loan_snapshot p ON p.loan_id = c.loan_id
               WHERE c.snapshot_date = DATE '{cur}' AND p.snapshot_date = DATE '{prev}'"""


def run_movement(con) -> None:
    """Exact month-on-month attribution of the change in SA RWA.

    Continuing loans are re-run through the engine four times, switching one
    group of inputs from prior to current each time (volume, then rating, then
    collateral, then FX). The differences between successive runs are the
    drivers; whatever is left between the last run and the actual current RWA
    is "Other". The steps telescope, so the drivers sum to the actual change
    with no unexplained residual.
    """
    cols = [r[0] for r in con.execute("DESCRIBE loan_snapshot").fetchall()]
    dims = ", ".join(DIMS)
    con.execute("DROP TABLE IF EXISTS rwa_movement; DROP TABLE IF EXISTS rwa_movement_loan_top")
    con.execute("""CREATE TABLE rwa_movement (period_end DATE, driver VARCHAR, entity VARCHAR, segment VARCHAR,
                    product_code VARCHAR, reporting_class VARCHAR, currency VARCHAR,
                    loan_count BIGINT, rwa_change_eur DOUBLE, ead_change_eur DOUBLE)""")
    con.execute("""CREATE TABLE rwa_movement_loan_top (period_end DATE, driver VARCHAR, loan_id BIGINT,
                   entity VARCHAR, product_code VARCHAR, reporting_class VARCHAR, rw_basis_prior VARCHAR,
                   rw_basis_current VARCHAR, rwa_prior_eur DOUBLE, rwa_current_eur DOUBLE, rwa_change_eur DOUBLE)""")
    for prev_m, cur_m in zip(SNAPSHOTS[:-1], SNAPSHOTS[1:]):
        prev, cur = month_end(prev_m), month_end(cur_m)
        run_engine(con, hybrid_input(cols, prev, cur, ["Volume"]), prev, "_s1")
        run_engine(con, hybrid_input(cols, prev, cur, ["Volume", "Rating migration"]), prev, "_s2")
        run_engine(con, hybrid_input(cols, prev, cur, ["Volume", "Rating migration", "Collateral"]), prev, "_s3")
        run_engine(con, hybrid_input(cols, prev, cur, ["Volume", "Rating migration", "Collateral"]), cur, "_s4")
        con.execute(f"""
            CREATE OR REPLACE TEMP TABLE _mv AS
            SELECT c.loan_id, c.entity, c.segment, c.product_code, c.reporting_class, c.currency,
                   p.rw_basis AS rw_basis_prior, c.rw_basis AS rw_basis_current,
                   p.rwa_eur AS rwa_prior, c.rwa_eur AS rwa_current,
                   s1.rwa_eur - p.rwa_eur  AS d_volume,   s1.ead_eur - p.ead_eur  AS e_volume,
                   s2.rwa_eur - s1.rwa_eur AS d_rating,   s2.ead_eur - s1.ead_eur AS e_rating,
                   s3.rwa_eur - s2.rwa_eur AS d_collateral, s3.ead_eur - s2.ead_eur AS e_collateral,
                   s4.rwa_eur - s3.rwa_eur AS d_fx,       s4.ead_eur - s3.ead_eur AS e_fx,
                   c.rwa_eur - s4.rwa_eur  AS d_other,    c.ead_eur - s4.ead_eur  AS e_other
            FROM rwa_sa c
            JOIN rwa_sa p ON p.loan_id = c.loan_id AND p.snapshot_date = DATE '{prev}'
            JOIN _s1 s1 ON s1.loan_id = c.loan_id JOIN _s2 s2 ON s2.loan_id = c.loan_id
            JOIN _s3 s3 ON s3.loan_id = c.loan_id JOIN _s4 s4 ON s4.loan_id = c.loan_id
            WHERE c.snapshot_date = DATE '{cur}'""")
        for driver, col in [("Volume", "volume"), ("Rating migration", "rating"), ("Collateral", "collateral"),
                            ("FX", "fx"), ("Other", "other")]:
            con.execute(f"""INSERT INTO rwa_movement
                            SELECT DATE '{cur}', '{driver}', {dims}, COUNT(*) FILTER (WHERE ABS(d_{col}) > 0.005),
                                   SUM(d_{col}), SUM(e_{col}) FROM _mv GROUP BY ALL""")
            con.execute(f"""INSERT INTO rwa_movement_loan_top
                            SELECT DATE '{cur}', '{driver}', loan_id, entity, product_code, reporting_class,
                                   rw_basis_prior, rw_basis_current, rwa_prior, rwa_current, d_{col}
                            FROM _mv ORDER BY ABS(d_{col}) DESC LIMIT 25""")
        # New lending: in the current month only
        con.execute(f"""INSERT INTO rwa_movement
                        SELECT DATE '{cur}', 'New lending', {dims}, COUNT(*), SUM(rwa_eur), SUM(ead_eur)
                        FROM rwa_sa c WHERE snapshot_date = DATE '{cur}'
                          AND NOT EXISTS (SELECT 1 FROM rwa_sa p WHERE p.snapshot_date = DATE '{prev}' AND p.loan_id = c.loan_id)
                        GROUP BY ALL""")
        # Exits: in the prior month only, split by why the loan left
        con.execute(f"""INSERT INTO rwa_movement
                        SELECT DATE '{cur}',
                               CASE WHEN l.maturity_date <= DATE '{cur}' THEN 'Matured'
                                    WHEN p.is_defaulted THEN 'Written off' ELSE 'Repaid early' END,
                               p.entity, p.segment, p.product_code, p.reporting_class, p.currency,
                               COUNT(*), -SUM(p.rwa_eur), -SUM(p.ead_eur)
                        FROM rwa_sa p
                        JOIN loan_snapshot l ON l.snapshot_date = p.snapshot_date AND l.loan_id = p.loan_id
                        WHERE p.snapshot_date = DATE '{prev}'
                          AND NOT EXISTS (SELECT 1 FROM rwa_sa c WHERE c.snapshot_date = DATE '{cur}' AND c.loan_id = p.loan_id)
                        GROUP BY ALL""")
    # Control: drivers must sum to the actual change, month by month
    con.execute("""
        CREATE OR REPLACE TABLE rwa_movement_check AS
        WITH t AS (SELECT snapshot_date, SUM(rwa_eur) AS rwa FROM rwa_sa GROUP BY 1),
             a AS (SELECT snapshot_date AS period_end, rwa AS closing_rwa_eur,
                          LAG(rwa) OVER (ORDER BY snapshot_date) AS opening_rwa_eur FROM t),
             m AS (SELECT period_end, SUM(rwa_change_eur) AS explained_eur FROM rwa_movement GROUP BY 1)
        SELECT a.period_end, a.opening_rwa_eur, a.closing_rwa_eur,
               a.closing_rwa_eur - a.opening_rwa_eur AS actual_change_eur, m.explained_eur,
               a.closing_rwa_eur - a.opening_rwa_eur - m.explained_eur AS unexplained_eur
        FROM a JOIN m USING (period_end) ORDER BY 1""")


def main() -> None:
    t0 = time.time()
    con = connect()
    for name, step in [("reference", load_reference), ("load", load_data), ("SA engine", run_sa),
                       ("IRB simulation", run_irb), ("output floor", run_floor), ("movement", run_movement)]:
        t = time.time(); step(con); print(f"{name:<16}{time.time() - t:6.1f}s")
    pd.set_option("display.width", 200); pd.set_option("display.float_format", "{:,.1f}".format)
    print(con.execute("""SELECT snapshot_date, loan_count, sa_ead_eur/1e9 AS ead_bn, sa_rwa_eur/1e9 AS sa_rwa_bn,
                         irb_rwa_eur/1e9 AS irb_rwa_bn, floor_pct*100 AS floor_pct, floor_add_on_eur/1e9 AS add_on_bn,
                         floor_binding FROM output_floor""").df().to_string(index=False))
    print(con.execute("SELECT period_end, actual_change_eur/1e6 AS actual_m, explained_eur/1e6 AS explained_m, "
                      "unexplained_eur FROM rwa_movement_check").df().to_string(index=False))
    print(f"total {time.time() - t0:.0f}s")
    con.close()


if __name__ == "__main__":
    main()
