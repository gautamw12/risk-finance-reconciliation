"""Tests for the reconciliation: classifier rules on hand-built extracts, then controls on the full run."""
# ruff: noqa: F841  (frames are read by DuckDB by name)
import datetime as dt
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from common.config import DB_PATH
from p1_rwa_engine.run import load_reference
from p2_reconciliation.build_extracts import ANSWER_KEY
from p2_reconciliation.run import run

P = [dt.date(2026, 8, 31), dt.date(2026, 9, 30), dt.date(2026, 10, 31), dt.date(2026, 11, 30)]
RATES = {"EUR": [1, 1, 1, 1], "GBP": [1.10, 1.12, 1.15, 1.16], "USD": [0.90, 0.91, 0.92, 0.93]}
GL = {"PL": 141300, "MTG_OO": 140100, "MTG_BTL": 140110}


def build(risk_rows, fin_rows):
    """risk: (period_idx, id, entity, product, ccy, amount[, origination]); fin: (period_idx, id, entity, gl, ccy, amount[, eur])"""
    con = duckdb.connect()
    load_reference(con)
    con.execute("CREATE SCHEMA recon")
    dim = pd.DataFrame({"period_end": P, "period_idx": range(4)})  # noqa: F841
    fx = pd.DataFrame([(P[i], c, r[i]) for c, r in RATES.items() for i in range(4)],  # noqa: F841
                      columns=["snapshot_date", "currency", "eur_rate"])
    risk = pd.DataFrame([(P[r[0]], r[1], r[2], r[3], r[4], r[6] if len(r) > 6 else dt.date(2024, 1, 1),
                          r[5], round(r[5] * RATES[r[4]][r[0]], 2)) for r in risk_rows],
                        columns=["period_end", "contract_id", "entity", "product_code", "currency",
                                 "origination_date", "exposure_ccy", "exposure_eur"])
    fin = pd.DataFrame([(P[f[0]], f[1], f[2], f[3], f[4], f[5],
                         f[6] if len(f) > 6 else round(f[5] * RATES[f[4]][f[0]], 2)) for f in fin_rows],
                       columns=["period_end", "contract_id", "entity", "gl_account", "currency", "balance_ccy", "balance_eur"])
    con.execute("CREATE TABLE recon.dim_period AS SELECT CAST(period_end AS DATE) period_end, period_idx FROM dim")
    con.execute("CREATE TABLE fx_rates AS SELECT CAST(snapshot_date AS DATE) snapshot_date, currency, CAST(eur_rate AS DOUBLE) eur_rate FROM fx")
    con.execute("CREATE TABLE recon.risk_extract AS SELECT * REPLACE (CAST(period_end AS DATE) AS period_end, CAST(origination_date AS DATE) AS origination_date) FROM risk")
    con.execute("CREATE TABLE recon.fin_subledger AS SELECT * REPLACE (CAST(period_end AS DATE) AS period_end) FROM fin")
    con.execute("""CREATE TABLE recon.gl_balance AS SELECT period_end, entity, gl_account, currency, COUNT(*) posting_count,
                   SUM(balance_ccy) balance_ccy, SUM(balance_eur) balance_eur FROM recon.fin_subledger GROUP BY ALL""")
    run(con, verbose=False)
    return con


def classes(con, period_idx=3):
    rows = con.execute("SELECT contract_id, break_class, break_sub_class FROM recon.break_register WHERE period_end = ?",
                       [P[period_idx]]).fetchall()
    return {r[0]: (r[1], r[2]) for r in rows}


def test_each_root_cause_is_recognised():
    risk = [(2, i, "UK01", "PL", "GBP", 1000.0) for i in range(1, 12)] + \
           [(3, i, "UK01", "PL", "GBP", 950.0 if i == 4 else 1000.0)    # contract 4 repaid 50 this month
            for i in range(1, 12) if i != 3]                            # contract 3 dropped out of risk
    risk.append((3, 12, "UK01", "PL", "GBP", 500.0, dt.date(2026, 11, 1)))   # new loan this month
    fin = [
        (3, 1, "UK01", GL["PL"], "GBP", 1000.0),                        # clean
        # contract 2 missing from the ledger
        (3, 3, "UK01", GL["PL"], "GBP", 1000.0),                        # in ledger, gone from risk
        (3, 4, "UK01", GL["PL"], "GBP", 1000.0),                        # stale: still last month's balance
        (3, 5, "UK01", GL["PL"], "GBP", 1000.0, 1150.0),                # converted at October's 1.15
        (3, 6, "UK01", GL["PL"], "GBP", 1000.0, 930.0),                 # converted at the USD rate
        (3, 7, "UK01", GL["MTG_OO"], "GBP", 1000.0),                    # wrong account
        (3, 8, "DE01", GL["PL"], "GBP", 1000.0),                        # wrong entity
        (3, 9, "UK01", GL["PL"], "GBP", 1000.0), (3, 9, "UK01", GL["PL"], "GBP", 1000.0),   # posted twice
        (3, 10, "UK01", GL["PL"], "GBP", -1000.0),                      # sign flipped
        (3, 11, "UK01", GL["PL"], "GBP", 10000.0),                      # keyed x10
        # contract 12 (new this month) not booked yet
    ]
    got = classes(build(risk, fin))
    assert 1 not in got
    assert got[2] == ("MISSING_IN_GL", "in risk, not in ledger")
    assert got[3] == ("MISSING_IN_RISK", "dropped from risk extract")
    assert got[4] == ("TIMING", "stale_balance")
    assert got[5] == ("FX", "stale_rate")
    assert got[6] == ("FX", "wrong_currency_rate (USD)")
    assert got[7] == ("MAPPING", "wrong_account")
    assert got[8] == ("MAPPING", "wrong_entity")
    assert got[9] == ("DUPLICATE", "double_posting")
    assert got[10] == ("SIGN", "sign_flip")
    assert got[11] == ("AMOUNT", "x10")
    assert got[12] == ("TIMING", "late_booking")


def test_differences_within_tolerance_are_not_breaks():
    con = build([(3, 1, "DE01", "PL", "EUR", 1000.0), (3, 2, "DE01", "PL", "EUR", 0.0)],
                [(3, 1, "DE01", GL["PL"], "EUR", 1000.0, 1000.40)])     # 40 cents of rounding; zero-balance loan unposted
    assert classes(con) == {}
    assert con.execute("SELECT status FROM recon.l1_recon").fetchall() == [("MATCHED",)]


def test_unpatterned_difference_is_left_unexplained_not_forced_into_a_class():
    con = build([(3, 1, "DE01", "PL", "EUR", 1000.0)], [(3, 1, "DE01", GL["PL"], "EUR", 1234.56)])
    assert classes(con)[1][0] == "UNEXPLAINED"


def test_ageing_carries_across_reclassification_and_resets_after_a_clean_month():
    # contract 1: new in Sept and unbooked for Sept and Oct (late booking -> missing), booked in Nov
    # contract 2: wrong account in Aug, fixed in Sept, wrong again in Oct and Nov
    risk = [(i, 1, "DE01", "PL", "EUR", 800.0, dt.date(2026, 9, 1)) for i in (1, 2, 3)] + \
           [(i, 2, "DE01", "PL", "EUR", 500.0) for i in range(4)]
    fin = [(3, 1, "DE01", GL["PL"], "EUR", 800.0),
           (0, 2, "DE01", GL["MTG_OO"], "EUR", 500.0), (1, 2, "DE01", GL["PL"], "EUR", 500.0),
           (2, 2, "DE01", GL["MTG_OO"], "EUR", 500.0), (3, 2, "DE01", GL["MTG_OO"], "EUR", 500.0)]
    con = build(risk, fin)
    reg = con.execute("""SELECT contract_id, period_end, break_class, status, age_months, age_bucket, break_id
                         FROM recon.break_register ORDER BY 1, 2""").df()
    c1 = reg[reg.contract_id == 1]
    assert list(c1.break_class) == ["TIMING", "MISSING_IN_GL"]
    assert list(c1.status) == ["NEW", "RECLASSIFIED"] and list(c1.age_months) == [0, 1]
    assert c1.break_id.nunique() == 1                                   # same break, new diagnosis
    c2 = reg[reg.contract_id == 2]
    assert list(c2.age_months) == [0, 0, 1] and c2.break_id.nunique() == 2
    closed = con.execute("SELECT contract_id, closed_period_end FROM recon.break_closed ORDER BY 1").fetchall()
    assert closed == [(1, P[3]), (2, P[1])]


def test_materiality_and_priority():
    con = build([(i, 1, "DE01", "PL", "EUR", 300_000.0) for i in (2, 3)] + [(3, 2, "DE01", "PL", "EUR", 5_000.0)], [])
    reg = con.execute("SELECT contract_id, period_end, materiality, priority FROM recon.break_register ORDER BY 1, 2").fetchall()
    assert reg == [(1, P[2], "HIGH", "2 - Investigate now"), (1, P[3], "HIGH", "1 - Escalate"), (2, P[3], "LOW", "4 - Monitor")]


# ---- controls on the full run ---------------------------------------------------
@pytest.fixture(scope="module")
def full():
    if not DB_PATH.exists() or not ANSWER_KEY.exists():
        pytest.skip("run `make p2` first")
    con = duckdb.connect(str(DB_PATH), read_only=True)
    yield con
    con.close()


def test_reconciliation_code_never_reads_the_answer_key():
    here = Path(__file__).parents[1]
    for f in list((here / "sql").glob("*.sql")) + [here / "run.py"]:
        text = f.read_text().lower()
        assert "seeded" not in text and "answer_key" not in text and "answer key" not in text.replace(
            "it never opens the answer key", ""), f.name


def test_contract_level_breaks_explain_the_ledger_level_differences(full):
    worst, total_diff, total_resid = full.execute(
        "SELECT MAX(ABS(residual_eur)), SUM(ABS(diff_eur)), SUM(ABS(residual_eur)) FROM recon.l1_explained").fetchone()
    assert worst < 100.0                      # every cell explained to within the cell tolerance
    assert total_resid / total_diff < 1e-5


def test_detection_precision_and_no_unexplained_gaps(full):
    from p2_reconciliation.evaluate import evaluate
    con = duckdb.connect(str(DB_PATH), read_only=True)
    res = evaluate(con)
    con.close()
    o = res["overall"].iloc[0]
    assert o.detection_pct >= 99.0 and o.precision_pct >= 99.9 and o.classified_correctly_pct >= 99.0
    assert not res["misses"].reason.str.contains("gap in the checks").any(), res["misses"]
