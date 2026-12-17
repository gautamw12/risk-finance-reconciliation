"""Export a small star schema for Power BI from out/portfolio.duckdb to out/powerbi/*.csv.

The loan-level tables hold 14.7M rows, far more than a report needs. The export
aggregates to month x entity x product x exposure class x currency, which keeps
every slicer working while the files stay a few megabytes.

Usage: python -m p1_rwa_engine.export_powerbi
"""
from __future__ import annotations

from common.config import ENTITIES, OUT, STORIES
from p1_rwa_engine.run import DRIVERS, connect

PBI_DIR = OUT / "powerbi"
CLASS_NAMES = {
    "RRE_GENERAL": ("Residential real estate", 1), "RRE_IPRE": ("Residential real estate - income producing", 2),
    "CRE_GENERAL": ("Commercial real estate", 3), "CRE_IPRE": ("Commercial real estate - income producing", 4),
    "RETAIL_REGULATORY": ("Regulatory retail", 5), "RETAIL_TRANSACTOR": ("Retail transactors", 6),
    "RETAIL_OTHER": ("Other retail", 7), "CORPORATE_RATED": ("Corporate - rated", 8),
    "CORPORATE_SME": ("Corporate - SME", 9), "CORPORATE_UNRATED": ("Corporate - unrated", 10),
    "DEFAULTED": ("Defaulted", 11),
}
DRIVER_GROUP = {"New lending": "New and exited loans", "Matured": "New and exited loans",
                "Repaid early": "New and exited loans", "Written off": "New and exited loans",
                "Volume": "Existing loans", "Rating migration": "Existing loans", "Collateral": "Existing loans",
                "FX": "Existing loans", "Other": "Existing loans"}


def export(con) -> dict[str, int]:
    PBI_DIR.mkdir(parents=True, exist_ok=True)
    q = {}
    stories = " ".join(f"WHEN '{k}' THEN '{v}'" for k, v in STORIES.items())
    q["dim_date"] = f"""
        SELECT snapshot_date AS period_end, STRFTIME(snapshot_date, '%b %Y') AS month_label,
               CAST(STRFTIME(snapshot_date, '%Y%m') AS INTEGER) AS month_sort, floor_pct,
               COALESCE(CASE STRFTIME(snapshot_date, '%Y-%m') {stories} END, '') AS planted_event
        FROM output_floor ORDER BY 1"""
    q["dim_product"] = """SELECT product_code, product_name, segment,
                                 CASE segment WHEN 'MORTGAGE' THEN 'Mortgage' WHEN 'RETAIL' THEN 'Retail' ELSE 'Corporate' END AS segment_name,
                                 sa_treatment, commitment_type FROM ref_product ORDER BY 1"""
    q["dim_entity"] = "SELECT * FROM (VALUES " + ", ".join(
        f"('{e}', '{n}', '{c}')" for (e, c), n in zip(ENTITIES.items(), ["Germany", "United Kingdom", "United States"])
    ) + ") t(entity, entity_name, home_currency)"
    q["dim_exposure_class"] = "SELECT * FROM (VALUES " + ", ".join(
        f"('{k}', '{v[0]}', {v[1]})" for k, v in CLASS_NAMES.items()) + ") t(reporting_class, class_name, class_sort)"
    q["dim_bridge_step"] = "SELECT * FROM (VALUES ('Opening RWA', 0, 'Opening')," + ", ".join(
        f"('{d}', {i + 1}, '{DRIVER_GROUP[d]}')" for i, d in enumerate(DRIVERS)) + ") t(step, step_sort, step_group)"
    q["fact_rwa"] = """
        SELECT s.snapshot_date AS period_end, s.entity, s.product_code, s.reporting_class, s.currency,
               COALESCE(s.ltv_bucket, 'n/a') AS ltv_bucket, COUNT(*) AS loan_count,
               ROUND(SUM(s.on_bs_gross_eur), 2) AS on_balance_gross_eur, ROUND(SUM(s.provision_eur), 2) AS provision_eur,
               ROUND(SUM(s.undrawn_eur), 2) AS undrawn_eur, ROUND(SUM(s.off_bs_ead_eur), 2) AS off_balance_ead_eur,
               ROUND(SUM(s.crm_benefit_eur), 2) AS crm_benefit_eur, ROUND(SUM(s.ead_eur), 2) AS ead_eur,
               ROUND(SUM(s.rwa_eur), 2) AS sa_rwa_eur, ROUND(SUM(i.irb_rwa_eur), 2) AS irb_rwa_eur
        FROM rwa_sa s JOIN rwa_irb i USING (snapshot_date, loan_id) GROUP BY ALL ORDER BY ALL"""
    q["fact_rwa_movement"] = """
        SELECT period_end, driver AS step, entity, product_code, reporting_class, currency, loan_count,
               ROUND(rwa_change_eur, 2) AS rwa_change_eur, ROUND(ead_change_eur, 2) AS ead_change_eur
        FROM rwa_movement ORDER BY ALL"""
    # Bridge = opening RWA plus every driver, so a waterfall's total column is the closing RWA
    q["fact_rwa_bridge"] = """
        SELECT period_end, step, entity, product_code, reporting_class, currency, ROUND(SUM(amount_eur), 2) AS amount_eur
        FROM (SELECT d.period_end, 'Opening RWA' AS step, s.entity, s.product_code, s.reporting_class, s.currency,
                     s.rwa_eur AS amount_eur
              FROM rwa_sa s JOIN (SELECT snapshot_date AS period_end, LAG(snapshot_date) OVER (ORDER BY snapshot_date) AS prior
                                  FROM (SELECT DISTINCT snapshot_date FROM rwa_sa)) d ON d.prior = s.snapshot_date
              UNION ALL
              SELECT period_end, driver, entity, product_code, reporting_class, currency, rwa_change_eur FROM rwa_movement)
        GROUP BY ALL ORDER BY ALL"""
    q["fact_output_floor"] = """
        SELECT snapshot_date AS period_end, loan_count, ROUND(sa_ead_eur, 2) AS sa_ead_eur, ROUND(sa_rwa_eur, 2) AS sa_rwa_eur,
               ROUND(irb_rwa_eur, 2) AS irb_rwa_eur, floor_pct, ROUND(floor_rwa_eur, 2) AS floor_rwa_eur,
               ROUND(floor_add_on_eur, 2) AS floor_add_on_eur, ROUND(floored_rwa_eur, 2) AS floored_rwa_eur,
               floor_binding, ROUND(floored_rwa_capped_eur, 2) AS floored_rwa_capped_eur,
               ROUND(floored_rwa_fully_loaded_eur, 2) AS floored_rwa_fully_loaded_eur, ROUND(irb_to_sa_ratio, 6) AS irb_to_sa_ratio
        FROM output_floor ORDER BY 1"""
    q["fact_output_floor_class"] = """
        SELECT snapshot_date AS period_end, entity, segment, reporting_class, ROUND(sa_rwa_eur, 2) AS sa_rwa_eur,
               ROUND(irb_rwa_eur, 2) AS irb_rwa_eur, ROUND(COALESCE(floor_add_on_allocated_eur, 0), 2) AS floor_add_on_allocated_eur
        FROM output_floor_class ORDER BY ALL"""
    q["fact_rw_basis"] = """
        SELECT snapshot_date AS period_end, reporting_class, rw_basis, ROUND(AVG(risk_weight), 4) AS risk_weight,
               COUNT(*) AS loan_count, ROUND(SUM(ead_eur), 2) AS ead_eur, ROUND(SUM(rwa_eur), 2) AS sa_rwa_eur
        FROM rwa_sa GROUP BY ALL ORDER BY ALL"""
    q["fact_top_movers"] = """
        SELECT period_end, driver AS step, loan_id, entity, product_code, reporting_class, rw_basis_prior, rw_basis_current,
               ROUND(rwa_prior_eur, 2) AS rwa_prior_eur, ROUND(rwa_current_eur, 2) AS rwa_current_eur,
               ROUND(rwa_change_eur, 2) AS rwa_change_eur
        FROM rwa_movement_loan_top ORDER BY period_end, driver, ABS(rwa_change_eur) DESC"""
    q["control_movement_check"] = "SELECT * FROM rwa_movement_check ORDER BY 1"
    counts = {}
    for name, sql in q.items():
        con.execute(f"COPY ({sql}) TO '{PBI_DIR / (name + '.csv')}' (HEADER, DELIMITER ',')")
        counts[name] = con.execute(f"SELECT COUNT(*) FROM ({sql})").fetchone()[0]
    return counts


def main() -> None:
    con = connect()
    for name, n in export(con).items():
        print(f"{name:<28}{n:>8,} rows")
    con.close()


if __name__ == "__main__":
    main()
