"""Score the reconciliation against the planted errors.

This is the only module that opens the answer key. It measures:
  detection      share of planted error instances (contract-months) that appear in the break register
  classification share of detected instances whose assigned causes include the planted type
  precision      share of reported breaks that correspond to a planted error
and explains every miss.

Usage: python -m p2_reconciliation.evaluate
"""
from __future__ import annotations

import pandas as pd

from common.config import OUT
from p1_rwa_engine.run import connect
from p2_reconciliation.build_extracts import ANSWER_KEY
from p2_reconciliation.run import POLICY

REPORT_DIR = OUT / "recon"


def evaluate(con) -> dict[str, pd.DataFrame]:
    con.execute(f"ATTACH IF NOT EXISTS '{ANSWER_KEY}' AS answer_key (READ_ONLY)")
    con.execute("""
        CREATE OR REPLACE TEMP TABLE _scored AS
        SELECT s.*, (b.contract_id IS NOT NULL) AS detected,
               COALESCE(list_contains(b.all_causes, s.error_type), FALSE) AS classified_correctly,
               b.break_class AS assigned_class, b.misstatement_eur,
               -- what was actually visible in the two extracts for a missed instance
               f.contract_id IS NOT NULL AS in_gl, r.contract_id IS NOT NULL AS in_risk,
               ABS(COALESCE(f.eur, 0) - COALESCE(r.exposure_eur, 0)) AS visible_diff_eur, r.exposure_eur AS risk_eur
        FROM answer_key.seeded_errors s
        LEFT JOIN recon.break_register b USING (contract_id, period_end)
        LEFT JOIN (SELECT period_end, contract_id, SUM(balance_eur) eur FROM recon.fin_subledger
                   WHERE contract_id IN (SELECT contract_id FROM answer_key.seeded_errors) GROUP BY 1, 2) f
               USING (contract_id, period_end)
        LEFT JOIN recon.risk_extract r USING (contract_id, period_end)""")
    out = {}
    out["by_type"] = con.execute("""
        SELECT error_type, sub_type, COUNT(*) AS planted, SUM(detected::INT) AS detected,
               ROUND(100.0 * SUM(detected::INT) / COUNT(*), 2) AS detection_pct,
               ROUND(100.0 * SUM(classified_correctly::INT) / NULLIF(SUM(detected::INT), 0), 2) AS classified_correctly_pct
        FROM _scored GROUP BY ALL ORDER BY 1, 2""").df()
    out["overall"] = con.execute("""
        WITH s AS (SELECT COUNT(*) planted, SUM(detected::INT) detected, SUM(classified_correctly::INT) correct,
                          COALESCE(SUM(visible_diff_eur) FILTER (WHERE NOT detected AND (in_gl OR ABS(risk_eur) > 0.005)), 0) missed_eur
                   FROM _scored),
             b AS (SELECT COUNT(*) reported,
                          COUNT(*) FILTER (WHERE NOT EXISTS (SELECT 1 FROM answer_key.seeded_errors k
                                           WHERE k.contract_id = r.contract_id AND k.period_end = r.period_end)) false_positives
                   FROM recon.break_register r),
             n AS (SELECT (SELECT COUNT(*) FROM recon.risk_extract) risk_records,
                          (SELECT COUNT(*) FROM recon.fin_subledger) ledger_records)
        SELECT n.risk_records, n.ledger_records, n.risk_records + n.ledger_records AS records_reconciled,
               s.planted AS planted_error_instances, s.detected,
               ROUND(100.0 * s.detected / s.planted, 2) AS detection_pct,
               ROUND(100.0 * s.correct / s.detected, 2) AS classified_correctly_pct,
               ROUND(s.missed_eur, 2) AS visible_difference_missed_eur,
               b.reported AS breaks_reported, b.false_positives,
               ROUND(100.0 * (b.reported - b.false_positives) / b.reported, 2) AS precision_pct
        FROM s, b, n""").df()
    tol = con.execute("SELECT getvariable('tolerance_eur')").fetchone()[0] or POLICY["tolerance_eur"]
    out["misses"] = con.execute(f"""
        SELECT error_type, sub_type,
               CASE WHEN NOT in_gl AND (NOT in_risk OR ABS(risk_eur) <= 0.005)
                         THEN 'zero balance that month: nothing posted, so nothing to reconcile'
                    WHEN visible_diff_eur <= {tol}
                         THEN 'effect within tolerance (unchanged balance, or a small balance at a slightly wrong rate)'
                    ELSE 'visible difference not flagged: a gap in the checks' END AS reason,
               COUNT(*) AS missed, ROUND(SUM(visible_diff_eur), 2) AS visible_diff_eur
        FROM _scored WHERE NOT detected GROUP BY ALL ORDER BY 1, 2, 3""").df()
    out["confusion"] = con.execute("""
        PIVOT (SELECT error_type AS planted_type, COALESCE(assigned_class, 'NOT DETECTED') AS assigned, 1 AS n FROM _scored)
        ON assigned USING SUM(n) ORDER BY planted_type""").df().fillna(0)
    return out


def tolerance_sensitivity(con, tolerances=(0.25, 1.0, 10.0, 100.0, 1000.0)) -> pd.DataFrame:
    """Re-run the reconciliation at different contract-level tolerances.

    Too tight and harmless rounding noise is reported as breaks; too loose and
    real errors slip through. The default policy (EUR 1) is restored at the end.
    """
    from p2_reconciliation.run import run
    rows = []
    for tol in tolerances:
        run(con, {"tolerance_eur": tol}, verbose=False)
        o = evaluate(con)["overall"].iloc[0]
        rows.append({"tolerance_eur": tol, "breaks_reported": int(o.breaks_reported), "detection_pct": o.detection_pct,
                     "visible_difference_missed_eur": o.visible_difference_missed_eur, "false_positives": int(o.false_positives),
                     "precision_pct": o.precision_pct})
    run(con, verbose=False)
    return pd.DataFrame(rows)


def main() -> None:
    con = connect()
    res = evaluate(con)
    res["tolerance_sensitivity"] = tolerance_sensitivity(con)
    con.close()
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    pd.set_option("display.width", 250)
    for name, df in res.items():
        df.to_csv(REPORT_DIR / f"evaluation_{name}.csv", index=False)
        print(f"\n== {name} ==\n{df.to_string(index=False)}")


if __name__ == "__main__":
    main()
