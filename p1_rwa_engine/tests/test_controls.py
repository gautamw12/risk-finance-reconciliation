"""Control tests on the built database (out/portfolio.duckdb)."""
import numpy as np
import pytest

from p1_rwa_engine import irb
from p1_rwa_engine.tests import reference_impl as ref

LAST = "2026-11-30"


def test_every_loan_gets_exactly_one_result_per_snapshot(db):
    a = db.execute("SELECT snapshot_date, COUNT(*) FROM loan_snapshot GROUP BY 1 ORDER BY 1").fetchall()
    b = db.execute("SELECT snapshot_date, COUNT(*), COUNT(DISTINCT loan_id) FROM rwa_sa GROUP BY 1 ORDER BY 1").fetchall()
    assert [(d, n, n) for d, n in a] == b


def test_outputs_are_complete_and_in_range(db):
    bad = db.execute("""SELECT COUNT(*) FROM rwa_sa WHERE rwa_eur IS NULL OR ead_eur < 0
                        OR risk_weight NOT BETWEEN 0.20 AND 1.50 OR rw_basis IS NULL""").fetchone()[0]
    assert bad == 0


def test_sql_engine_agrees_with_independent_python_implementation(db):
    """Recalculate 20,000 loans, stratified across every product, outside the SQL engine."""
    fx = dict(db.execute(f"SELECT currency, eur_rate FROM fx_rates WHERE snapshot_date = DATE '{LAST}'").fetchall())
    retail = db.execute(f"""SELECT * FROM loan_snapshot WHERE snapshot_date = DATE '{LAST}'
                            AND product_code IN ('CARD','OD','PL','AUTO','SME_LOAN')""").df()
    retail["ead"] = [ref.ead_pre_crm(r, fx) for r in retail.to_dict("records")]
    cp_agg = retail.groupby("counterparty_id")["ead"].sum().to_dict()
    dflt = retail["default_flag"] | (retail["days_past_due"] > 90)
    retail_portfolio = float(retail.loc[~dflt, "ead"].sum())

    sample = db.execute(f"""
        SELECT l.*, s.ead_eur AS sql_ead, s.risk_weight AS sql_rw, s.rwa_eur AS sql_rwa
        FROM loan_snapshot l JOIN rwa_sa s USING (snapshot_date, loan_id)
        WHERE l.snapshot_date = DATE '{LAST}'
        QUALIFY ROW_NUMBER() OVER (PARTITION BY l.product_code ORDER BY hash(l.loan_id)) <= 1430""").df()
    sample = sample.astype(object).where(sample.notna(), None)
    assert len(sample) >= 20_000
    mism = []
    for r in sample.to_dict("records"):
        ead, rw, rwa = ref.sa_rwa(r, fx, cp_agg.get(r["counterparty_id"], 0.0), retail_portfolio)
        if abs(rw - r["sql_rw"]) > 1e-9 or abs(rwa - r["sql_rwa"]) > max(0.01, 1e-9 * abs(rwa)):
            mism.append((r["loan_id"], r["product_code"], rw, r["sql_rw"], rwa, r["sql_rwa"]))
    assert not mism, f"{len(mism)} of {len(sample)} loans disagree, first: {mism[:5]}"


def test_movement_drivers_sum_to_actual_change_every_month(db):
    chk = db.execute("SELECT period_end, actual_change_eur, unexplained_eur FROM rwa_movement_check").df()
    assert len(chk) == 12
    assert chk["unexplained_eur"].abs().max() < 1.0, chk      # under EUR 1 on a book of ~EUR 80bn


def _driver(db, driver):
    return db.execute(f"SELECT period_end, SUM(rwa_change_eur) v FROM rwa_movement WHERE driver = '{driver}' "
                      "GROUP BY 1 ORDER BY 1").df().set_index("period_end")["v"]


def test_planted_uk_property_revaluation_lands_in_collateral(db):
    s = _driver(db, "Collateral")
    assert str(s.idxmax())[:7] == "2026-06"
    share = db.execute("""SELECT SUM(rwa_change_eur) FILTER (WHERE entity = 'UK01' AND product_code LIKE 'MTG%')
                                 / SUM(rwa_change_eur)
                          FROM rwa_movement WHERE driver = 'Collateral' AND period_end = DATE '2026-06-30'""").fetchone()[0]
    assert share > 0.95


def test_planted_downgrade_wave_lands_in_rating_migration(db):
    s = _driver(db, "Rating migration")
    assert str(s.idxmax())[:7] == "2026-03"
    assert s.max() > 3 * s.drop(s.idxmax()).abs().median()


def test_planted_equity_selloff_lands_in_corporate_collateral(db):
    v = db.execute("""SELECT period_end, SUM(rwa_change_eur) v FROM rwa_movement
                      WHERE driver = 'Collateral' AND segment = 'CORPORATE' GROUP BY 1 ORDER BY 2 DESC""").fetchone()
    assert str(v[0])[:7] == "2026-04" and v[1] > 0


def test_planted_rcf_drawdown_lands_in_volume(db):
    v = db.execute("""SELECT period_end, SUM(rwa_change_eur) v FROM rwa_movement
                      WHERE driver = 'Volume' AND product_code = 'CORP_RCF' GROUP BY 1 ORDER BY 2 DESC""").fetchall()
    assert str(v[0][0])[:7] == "2026-07" and v[0][1] > 3 * abs(v[1][1])


def test_planted_auto_acquisition_lands_in_new_lending(db):
    n = db.execute("""SELECT SUM(loan_count) FROM rwa_movement WHERE driver = 'New lending'
                      AND product_code = 'AUTO' AND entity = 'US01' AND period_end = DATE '2026-08-31'""").fetchone()[0]
    assert n >= 40_000


def test_planted_usd_appreciation_lands_in_fx(db):
    v = db.execute("""SELECT currency, SUM(rwa_change_eur) FROM rwa_movement WHERE driver = 'FX'
                      AND period_end = DATE '2026-10-31' GROUP BY 1 ORDER BY 2 DESC""").fetchall()
    assert v[0][0] == "USD" and v[0][1] > 0
    # EUR loans move only through USD-denominated collateral, which is now worth more
    assert dict(v).get("EUR", 0.0) <= 0


def test_output_floor_arithmetic_and_phase_in(db):
    f = db.execute("SELECT * FROM output_floor ORDER BY snapshot_date").df()
    assert list(f.floor_pct.round(3).unique()) == [0.60, 0.65]          # RBC90.1: steps up on 1 Jan 2026
    np.testing.assert_allclose(f.floored_rwa_eur, np.maximum(f.irb_rwa_eur, f.floor_pct * f.sa_rwa_eur))
    np.testing.assert_allclose(f.floor_add_on_eur, f.floored_rwa_eur - f.irb_rwa_eur, atol=1e-3)
    assert (f.floored_rwa_capped_eur <= f.irb_rwa_eur * 1.25 + 1e-3).all()   # RBC90.2
    alloc = db.execute("SELECT snapshot_date, SUM(floor_add_on_allocated_eur) a FROM output_floor_class GROUP BY 1 ORDER BY 1").df()
    np.testing.assert_allclose(alloc.a, f.floor_add_on_eur, rtol=1e-9)


def test_irb_corporate_formula_reproduces_bcbs_illustrative_weight():
    # PD 1%, LGD 45%, M 2.5 years -> 92.32% (illustrative IRB risk weights, Basel II Annex 5)
    rw = irb.corporate_rw(np.array([0.01]), np.array([0.45]), m=2.5)[0]
    assert rw == pytest.approx(0.9232, abs=5e-5)


def test_irb_parameter_floors_bind():
    lo = irb.corporate_rw(np.array([0.0001]), np.array([0.40]))[0]
    at_floor = irb.corporate_rw(np.array([0.0005]), np.array([0.40]))[0]
    assert lo == pytest.approx(at_floor)                                  # CRE32.4 PD floor 0.05%
    fn = np.array(["RESI_MORTGAGE", "RESI_MORTGAGE"])
    r = irb.retail_rw(np.array([0.01, 0.01]), np.array([0.01, 0.05]), fn)
    assert r[0] == pytest.approx(r[1])                                    # CRE32.58 mortgage LGD floor 5%


def test_irb_sme_firm_size_adjustment_lowers_risk_weight():
    big = irb.corporate_rw(np.array([0.01]), np.array([0.40]))[0]
    sme = irb.corporate_rw(np.array([0.01]), np.array([0.40]), sales_eur=np.array([5e6]))[0]
    assert sme < big
