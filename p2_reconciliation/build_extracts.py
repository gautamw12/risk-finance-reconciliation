"""Build the two sides of the reconciliation and plant known errors.

Inputs : loan_snapshot, fx_rates, ref_product (Project 1 tables in out/portfolio.duckdb)
Outputs: recon.risk_extract    contract-level extract from the risk system
         recon.fin_subledger   contract-level finance sub-ledger
         recon.gl_balance      general ledger trial balance (sub-ledger rolled up)
         out/recon_answer_key.duckdb  the list of planted errors

The answer key is written to a separate database file on purpose. The
reconciliation never opens it; only evaluate.py does, to score the checks.

Error types planted
  MISSING_IN_GL    contract in risk, absent from the sub-ledger
  MISSING_IN_RISK  contract in the sub-ledger, absent from the risk extract
  TIMING           stale_balance: ledger still shows last month's balance
                   late_booking : new loan not booked until the following month
  FX               stale_rate   : converted at last month's rate
                   wrong_currency_rate: converted at another currency's rate
                   batch_stale_rate   : a whole currency/product batch at a stale rate
  MAPPING          wrong_account, wrong_entity, batch_wrong_account
  DUPLICATE        contract posted twice
  AMOUNT           x10, div10, transposition (difference divisible by 9)
  SIGN             balance posted with the wrong sign

Usage: python -m p2_reconciliation.build_extracts
"""
from __future__ import annotations

import duckdb

from common.config import OUT, SEED
from p1_rwa_engine.run import connect

ANSWER_KEY = OUT / "recon_answer_key.duckdb"

# (error_type, sub_type, contracts to hit, max duration in months, row filter)
PLAN = [
    ("MISSING_IN_GL",   "omitted",             2000, 5, "TRUE"),
    ("MISSING_IN_RISK", "omitted",             1500, 4, "TRUE"),
    ("TIMING",          "stale_balance",       3000, 1, "period_idx > 0 AND age_months >= 1"),
    ("TIMING",          "late_booking",        1000, 1, "period_idx > 0 AND age_months = 0"),
    ("FX",              "stale_rate",          1500, 3, "currency <> 'EUR' AND period_idx > 0"),
    ("FX",              "wrong_currency_rate",  500, 2, "currency <> 'EUR'"),
    ("MAPPING",         "wrong_account",       1500, 8, "TRUE"),
    ("MAPPING",         "wrong_entity",         500, 6, "TRUE"),
    ("DUPLICATE",       "double_posting",       500, 2, "TRUE"),
    ("AMOUNT",          "x10",                  200, 2, "TRUE"),
    ("AMOUNT",          "div10",                200, 2, "TRUE"),
    ("AMOUNT",          "transposition",        200, 2, "TRUE"),
    ("SIGN",            "sign_flip",            200, 1, "TRUE"),
]
WRONG_ACCOUNT = {"MTG_OO": 140110, "MTG_BTL": 140100, "CRE_OO": 140210, "CRE_INV": 140200, "CARD": 141200,
                 "OD": 141100, "PL": 141400, "AUTO": 141300, "SME_LOAN": 142100, "CORP_TERM": 142200,
                 "CORP_RCF": 142100, "TRADE_LC": 910200, "FIN_GTEE": 910300, "PERF_BOND": 910200}
WRONG_ENTITY = {"DE01": "UK01", "UK01": "US01", "US01": "DE01"}
WRONG_CCY = {"GBP": "USD", "USD": "CHF", "CHF": "GBP"}


def build(con: duckdb.DuckDBPyConnection) -> None:
    con.execute("CREATE SCHEMA IF NOT EXISTS recon")
    con.execute("""CREATE OR REPLACE TABLE recon.dim_period AS
                   SELECT snapshot_date AS period_end, ROW_NUMBER() OVER (ORDER BY snapshot_date) - 1 AS period_idx
                   FROM (SELECT DISTINCT snapshot_date FROM loan_snapshot)""")
    # The amount reconciled is the contract's carrying amount: drawn principal for
    # loan accounts, notional for contingent accounts (GL 9xxxxx).
    con.execute("""
        CREATE OR REPLACE TEMP TABLE _base AS
        SELECT l.snapshot_date AS period_end, d.period_idx, l.loan_id AS contract_id, l.entity, l.product_code,
               p.gl_account, l.currency, l.origination_date,
               DATE_DIFF('month', l.origination_date, l.snapshot_date) AS age_months,
               CASE WHEN p.gl_account >= 900000 THEN l.undrawn_commitment ELSE l.drawn_balance END AS amount_ccy
        FROM loan_snapshot l
        JOIN ref_product p USING (product_code)
        JOIN recon.dim_period d ON d.period_end = l.snapshot_date""")

    # ---- choose where each error starts, then expand it over its duration -------
    con.execute("""CREATE OR REPLACE TEMP TABLE _start (error_type VARCHAR, sub_type VARCHAR, contract_id BIGINT,
                   start_idx BIGINT, duration BIGINT)""")
    for k, (etype, sub, n, max_dur, where) in enumerate(PLAN):
        salt = SEED + 101 * k
        con.execute(f"""INSERT INTO _start
                        SELECT '{etype}', '{sub}', contract_id, period_idx, 1 + (hash(contract_id, {salt}) % {max_dur})
                        FROM _base WHERE {where} AND ABS(amount_ccy) > 0.005
                        ORDER BY hash(contract_id, period_idx, {salt}) LIMIT {n}""")
    # Two batch incidents: one bad FX batch, one new product line mapped to the wrong account
    con.execute("""INSERT INTO _start
                   SELECT 'FX', 'batch_stale_rate', contract_id, period_idx, 1 FROM _base
                   WHERE currency = 'CHF' AND entity = 'DE01' AND period_end = DATE '2026-05-31'""")
    con.execute("""INSERT INTO _start
                   SELECT 'MAPPING', 'batch_wrong_account', contract_id, period_idx, 1 FROM _base
                   WHERE product_code = 'TRADE_LC' AND entity = 'UK01'
                     AND period_end BETWEEN DATE '2026-07-31' AND DATE '2026-09-30' AND age_months = 0""")
    con.execute("""
        CREATE OR REPLACE TEMP TABLE _seed AS
        SELECT DISTINCT s.error_type, s.sub_type, b.contract_id, b.period_end, b.period_idx
        FROM _start s JOIN _base b
          ON b.contract_id = s.contract_id AND b.period_idx BETWEEN s.start_idx AND s.start_idx + s.duration - 1""")

    def seeded(etype: str, sub: str | None = None) -> str:
        cond = f"error_type = '{etype}'" + (f" AND sub_type = '{sub}'" if sub else "")
        return f"(SELECT contract_id, period_end, period_idx FROM _seed WHERE {cond})"

    wrong_acct = "CASE b.product_code " + " ".join(f"WHEN '{p}' THEN {a}" for p, a in WRONG_ACCOUNT.items()) + " END"
    wrong_ent = "CASE b.entity " + " ".join(f"WHEN '{a}' THEN '{b}'" for a, b in WRONG_ENTITY.items()) + " END"
    wrong_ccy = "CASE b.currency " + " ".join(f"WHEN '{a}' THEN '{b}'" for a, b in WRONG_CCY.items()) + " END"

    # ---- finance sub-ledger with the errors applied ------------------------------
    con.execute(f"""
        CREATE OR REPLACE TABLE recon.fin_subledger AS
        WITH flagged AS (
            SELECT b.*,
                   stale.amount_ccy AS prior_amount_ccy,
                   (ts.contract_id IS NOT NULL)  AS e_stale,
                   (fxs.contract_id IS NOT NULL) AS e_fx_stale,
                   (fxw.contract_id IS NOT NULL) AS e_fx_wrong,
                   (ma.contract_id IS NOT NULL)  AS e_map_acct,
                   (me.contract_id IS NOT NULL)  AS e_map_ent,
                   (a10.contract_id IS NOT NULL) AS e_x10,
                   (ad.contract_id IS NOT NULL)  AS e_div10,
                   (atr.contract_id IS NOT NULL) AS e_transp,
                   (sg.contract_id IS NOT NULL)  AS e_sign
            FROM _base b
            LEFT JOIN {seeded('TIMING', 'stale_balance')} ts USING (contract_id, period_end)
            LEFT JOIN _base stale ON stale.contract_id = b.contract_id AND stale.period_idx = b.period_idx - 1
                                 AND ts.contract_id IS NOT NULL
            LEFT JOIN (SELECT DISTINCT contract_id, period_end FROM _seed
                       WHERE error_type = 'FX' AND sub_type IN ('stale_rate', 'batch_stale_rate')) fxs USING (contract_id, period_end)
            LEFT JOIN {seeded('FX', 'wrong_currency_rate')} fxw USING (contract_id, period_end)
            LEFT JOIN (SELECT DISTINCT contract_id, period_end FROM _seed
                       WHERE error_type = 'MAPPING' AND sub_type IN ('wrong_account', 'batch_wrong_account')) ma USING (contract_id, period_end)
            LEFT JOIN {seeded('MAPPING', 'wrong_entity')} me USING (contract_id, period_end)
            LEFT JOIN {seeded('AMOUNT', 'x10')} a10 USING (contract_id, period_end)
            LEFT JOIN {seeded('AMOUNT', 'div10')} ad USING (contract_id, period_end)
            LEFT JOIN {seeded('AMOUNT', 'transposition')} atr USING (contract_id, period_end)
            LEFT JOIN {seeded('SIGN')} sg USING (contract_id, period_end)
            WHERE NOT EXISTS (SELECT 1 FROM _seed x WHERE x.contract_id = b.contract_id AND x.period_end = b.period_end
                              AND (x.error_type = 'MISSING_IN_GL' OR x.sub_type = 'late_booking'))
        ), amt AS (
            SELECT f.*,
                   ROUND((CASE WHEN e_stale THEN COALESCE(prior_amount_ccy, amount_ccy) ELSE amount_ccy END)
                         * CASE WHEN e_x10 THEN 10 WHEN e_div10 THEN 0.1 ELSE 1 END
                         * CASE WHEN e_sign THEN -1 ELSE 1 END
                         + CASE WHEN e_transp THEN 9 * POWER(10, 1 + contract_id % 3) ELSE 0 END, 2) AS posted_ccy
            FROM flagged f
        ), posted AS (
            SELECT a.period_end, a.contract_id,
                   CASE WHEN e_map_ent THEN {wrong_ent.replace('b.', 'a.')} ELSE a.entity END AS entity,
                   CASE WHEN e_map_acct THEN {wrong_acct.replace('b.', 'a.')} ELSE a.gl_account END AS gl_account,
                   a.currency, a.posted_ccy AS balance_ccy,
                   -- finance converts at the month-end rate, unless an FX error is planted
                   ROUND(a.posted_ccy * CASE WHEN e_fx_stale THEN COALESCE(fp.eur_rate, fx.eur_rate)
                                             WHEN e_fx_wrong THEN fw.eur_rate ELSE fx.eur_rate END, 2)
                   -- harmless sub-ledger rounding noise on ~2% of contracts (must not be flagged)
                   + CASE WHEN hash(a.contract_id, a.period_idx) % 50 = 0
                          THEN ROUND((CAST(hash(a.contract_id, a.period_idx, 7) % 81 AS INTEGER) - 40) / 100.0, 2) ELSE 0 END AS balance_eur
            FROM amt a
            JOIN fx_rates fx ON fx.snapshot_date = a.period_end AND fx.currency = a.currency
            LEFT JOIN recon.dim_period pp ON pp.period_idx = a.period_idx - 1
            LEFT JOIN fx_rates fp ON fp.snapshot_date = pp.period_end AND fp.currency = a.currency
            LEFT JOIN fx_rates fw ON fw.snapshot_date = a.period_end AND fw.currency = {wrong_ccy.replace('b.', 'a.')}
            WHERE ABS(a.posted_ccy) > 0.005        -- the ledger carries no zero-balance contracts
        )
        SELECT * FROM posted
        UNION ALL
        SELECT p.* FROM posted p JOIN {seeded('DUPLICATE')} d USING (contract_id, period_end)""")

    con.execute("""CREATE OR REPLACE TABLE recon.gl_balance AS
                   SELECT period_end, entity, gl_account, currency, COUNT(*) AS posting_count,
                          SUM(balance_ccy) AS balance_ccy, SUM(balance_eur) AS balance_eur
                   FROM recon.fin_subledger GROUP BY ALL""")

    # ---- risk extract ------------------------------------------------------------
    con.execute(f"""
        CREATE OR REPLACE TABLE recon.risk_extract AS
        SELECT b.period_end, b.contract_id, b.entity, b.product_code, b.currency, b.origination_date,
               ROUND(b.amount_ccy, 2) AS exposure_ccy, ROUND(b.amount_ccy * fx.eur_rate, 2) AS exposure_eur
        FROM _base b JOIN fx_rates fx ON fx.snapshot_date = b.period_end AND fx.currency = b.currency
        WHERE NOT EXISTS (SELECT 1 FROM {seeded('MISSING_IN_RISK')} x
                          WHERE x.contract_id = b.contract_id AND x.period_end = b.period_end)""")

    # ---- answer key, with the true EUR effect of each planted error ---------------
    key = con.execute("""
        SELECT ROW_NUMBER() OVER (ORDER BY s.error_type, s.sub_type, s.contract_id, s.period_end) AS error_id,
               s.error_type, s.sub_type, s.contract_id, s.period_end,
               b.entity, b.product_code, b.currency,
               ROUND(b.amount_ccy * fx.eur_rate, 2) AS true_amount_eur
        FROM _seed s JOIN _base b USING (contract_id, period_end)
        JOIN fx_rates fx ON fx.snapshot_date = b.period_end AND fx.currency = b.currency""").df()  # noqa: F841 (read by DuckDB below)
    ANSWER_KEY.unlink(missing_ok=True)
    ak = duckdb.connect(str(ANSWER_KEY))
    ak.execute("CREATE TABLE seeded_errors AS SELECT * FROM key")
    ak.close()


def main() -> None:
    con = connect()
    build(con)
    for t in ("recon.risk_extract", "recon.fin_subledger", "recon.gl_balance"):
        print(f"{t:<22}{con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]:>12,} rows")
    con.close()
    ak = duckdb.connect(str(ANSWER_KEY), read_only=True)
    print(ak.execute("SELECT error_type, sub_type, COUNT(DISTINCT contract_id) contracts, COUNT(*) contract_months "
                     "FROM seeded_errors GROUP BY ALL ORDER BY 1, 2").df().to_string(index=False))
    ak.close()


if __name__ == "__main__":
    main()
