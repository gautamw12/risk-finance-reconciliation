"""Fixtures: an in-memory engine for rule tests and the built database for control tests."""
import datetime as dt

import duckdb
import pandas as pd
import pytest

from common.config import DB_PATH
from p1_rwa_engine.run import ENGINE_SQL, load_reference

DEFAULT_LOAN = dict(
    snapshot_date=dt.date(2026, 11, 30), loan_id=1, counterparty_id=1, entity="DE01", product_code="PL",
    segment="RETAIL", currency="EUR", origination_date=dt.date(2024, 1, 1), maturity_date=dt.date(2029, 1, 31),
    interest_rate=0.05, drawn_balance=10_000.0, accrued_interest=0.0, undrawn_commitment=0.0,
    specific_provision=0.0, external_rating=None, internal_grade=4, pd=0.0045, lgd_downturn=0.5,
    annual_sales_eur=None, sector=None, days_past_due=0, default_flag=False, transactor_flag=False,
    property_value_origination=None, property_value=None, collateral_currency="EUR",
    fin_collateral_type=None, fin_collateral_value=0.0, borrower_income_currency=None, fx_hedged_flag=False,
)
FX = {"EUR": 1.0, "GBP": 1.15, "USD": 0.92, "CHF": 1.05}
SEGMENT = {"MTG_OO": "MORTGAGE", "MTG_BTL": "MORTGAGE", "CRE_OO": "MORTGAGE", "CRE_INV": "MORTGAGE",
           "CARD": "RETAIL", "OD": "RETAIL", "PL": "RETAIL", "AUTO": "RETAIL", "SME_LOAN": "RETAIL"}


@pytest.fixture(scope="session")
def engine():
    """Returns run(loans) -> DataFrame of engine output for hand-built loans.

    600 filler personal loans of EUR 100k are added so the retail portfolio is
    large enough for the 0.2% granularity test to behave as it would in a bank.
    """
    con = duckdb.connect()
    load_reference(con)
    con.execute("CREATE TABLE engine_fx AS SELECT * FROM (VALUES " +
                ", ".join(f"('{c}', {r})" for c, r in FX.items()) + ") t(currency, eur_rate)")
    filler = [dict(DEFAULT_LOAN, loan_id=900_000 + i, counterparty_id=900_000 + i, drawn_balance=100_000.0)
              for i in range(600)]

    def run(loans):
        rows = []
        for i, over in enumerate(loans, start=1):
            row = dict(DEFAULT_LOAN, loan_id=i, counterparty_id=i)
            row.update(over)
            row.setdefault("segment", "RETAIL")
            row["segment"] = SEGMENT.get(row["product_code"], "CORPORATE")
            rows.append(row)
        frame = pd.DataFrame(rows + filler)
        for col in ("external_rating", "sector", "fin_collateral_type", "borrower_income_currency"):
            frame[col] = frame[col].astype("object")
        con.register("_frame", frame)
        con.execute("CREATE OR REPLACE TABLE engine_input AS SELECT * FROM _frame")
        out = con.execute(ENGINE_SQL).df()
        return out[out.loan_id < 900_000].sort_values("loan_id").reset_index(drop=True)

    return run


@pytest.fixture(scope="session")
def db():
    if not DB_PATH.exists():
        pytest.skip("run `make p1` first: control tests read out/portfolio.duckdb")
    con = duckdb.connect(str(DB_PATH), read_only=True)
    yield con
    con.close()
