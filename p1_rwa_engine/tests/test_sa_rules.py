"""Rule-by-rule tests of the standardised engine against hand-calculated answers.

Each test names the Basel paragraph it checks. Amounts are in EUR unless a
currency is given; FX in the fixture is GBP 1.15, USD 0.92, CHF 1.05.
"""
import math

import pytest

SQRT2 = math.sqrt(2)


def one(engine, **loan):
    return engine([loan]).iloc[0]


# ---- EAD and credit conversion factors (CRE20.94-101) -------------------------
@pytest.mark.parametrize("product, expected_ccf", [
    ("CARD", 0.10), ("OD", 0.10), ("CORP_RCF", 0.40), ("SME_LOAN", 0.40),
    ("TRADE_LC", 0.20), ("PERF_BOND", 0.50), ("FIN_GTEE", 1.00)])
def test_ccf_by_commitment_type(engine, product, expected_ccf):
    r = one(engine, product_code=product, drawn_balance=0.0, undrawn_commitment=50_000.0, annual_sales_eur=8e7)
    assert r.ccf == expected_ccf
    assert r.ead_eur == pytest.approx(50_000 * expected_ccf)


def test_ead_is_net_of_specific_provisions_and_includes_accrued_interest(engine):
    r = one(engine, drawn_balance=10_000.0, accrued_interest=50.0, specific_provision=300.0)
    assert r.ead_eur == pytest.approx(9_750.0)          # CRE20.1


def test_foreign_currency_exposure_is_converted_to_eur(engine):
    r = one(engine, currency="GBP", drawn_balance=10_000.0)
    assert r.ead_eur == pytest.approx(11_500.0)


# ---- Retail (CRE20.65-67) ------------------------------------------------------
def test_regulatory_retail_75(engine):
    assert one(engine, product_code="PL").risk_weight == 0.75


def test_card_transactor_45(engine):
    r = one(engine, product_code="CARD", transactor_flag=True, drawn_balance=1_000.0, undrawn_commitment=4_000.0)
    assert r.exposure_class == "RETAIL_TRANSACTOR" and r.risk_weight == 0.45
    assert r.rwa_eur == pytest.approx((1_000 + 4_000 * 0.10) * 0.45)


def test_retail_above_one_million_aggregate_is_other_retail_100(engine):
    # two loans to the same customer, EUR 600k each: aggregate 1.2m breaches the low-value test
    out = engine([dict(counterparty_id=77, drawn_balance=600_000.0), dict(counterparty_id=77, drawn_balance=600_000.0)])
    assert set(out.exposure_class) == {"RETAIL_OTHER"} and set(out.risk_weight) == {1.0}


def test_small_business_loan_failing_retail_test_becomes_corporate_sme_85(engine):
    r = one(engine, product_code="SME_LOAN", drawn_balance=1_500_000.0, annual_sales_eur=4e6)
    assert r.exposure_class == "CORPORATE_SME" and r.risk_weight == 0.85


def test_granularity_limit_of_0_2_percent(engine):
    # retail portfolio is ~EUR 60m, so the limit is ~EUR 120k; 300k fails although it is under EUR 1m
    assert one(engine, drawn_balance=300_000.0).exposure_class == "RETAIL_OTHER"


# ---- Corporates (CRE20.42-47) --------------------------------------------------
@pytest.mark.parametrize("rating, rw", [("AA-", 0.20), ("A", 0.50), ("BBB-", 0.75), ("BB", 1.00), ("B+", 1.50), ("CCC", 1.50)])
def test_rated_corporate(engine, rating, rw):
    assert one(engine, product_code="CORP_TERM", external_rating=rating, annual_sales_eur=9e8).risk_weight == rw


def test_unrated_corporate_100_and_sme_85(engine):
    assert one(engine, product_code="CORP_TERM", annual_sales_eur=8e7).risk_weight == 1.00
    assert one(engine, product_code="CORP_TERM", annual_sales_eur=5e7).risk_weight == 0.85   # threshold inclusive
    assert one(engine, product_code="CORP_TERM", annual_sales_eur=5e7, external_rating="BB").risk_weight == 1.00


# ---- Real estate (CRE20.74-87) -------------------------------------------------
@pytest.mark.parametrize("ltv, rw", [(0.50, 0.20), (0.55, 0.25), (0.80, 0.30), (0.8001, 0.40), (0.95, 0.50), (1.10, 0.70)])
def test_residential_general_ltv_table(engine, ltv, rw):
    r = one(engine, product_code="MTG_OO", drawn_balance=200_000.0 * ltv, property_value=200_000.0)
    assert r.risk_weight == rw and r.ltv == pytest.approx(ltv)


@pytest.mark.parametrize("ltv, rw", [(0.45, 0.30), (0.70, 0.45), (0.85, 0.60), (0.99, 0.75), (1.20, 1.05)])
def test_residential_income_producing_ltv_table(engine, ltv, rw):
    assert one(engine, product_code="MTG_BTL", drawn_balance=100_000.0 * ltv, property_value=100_000.0).risk_weight == rw


def test_ltv_uses_gross_loan_including_undrawn(engine):
    r = one(engine, product_code="MTG_OO", drawn_balance=150_000.0, undrawn_commitment=20_000.0,
            specific_provision=5_000.0, property_value=200_000.0)
    assert r.ltv == pytest.approx(0.85) and r.risk_weight == 0.40


def test_ltv_converts_loan_and_property_currencies(engine):
    # CHF 200k loan (EUR 210k) against a EUR 300k property: LTV 70%
    r = one(engine, product_code="MTG_OO", currency="CHF", drawn_balance=200_000.0, property_value=300_000.0,
            collateral_currency="EUR", borrower_income_currency="CHF")
    assert r.ltv == pytest.approx(0.70) and r.risk_weight == 0.30


def test_commercial_general_takes_min_of_60_and_counterparty(engine):
    base = dict(product_code="CRE_OO", drawn_balance=500_000.0, property_value=1_000_000.0)
    assert one(engine, **base, annual_sales_eur=1e7).risk_weight == 0.60                     # min(60%, 85%)
    assert one(engine, **base, annual_sales_eur=9e8, external_rating="AA").risk_weight == 0.20  # min(60%, 20%)
    assert one(engine, **dict(base, drawn_balance=700_000.0), annual_sales_eur=1e7).risk_weight == 0.85


@pytest.mark.parametrize("ltv, rw", [(0.60, 0.70), (0.75, 0.90), (0.90, 1.10)])
def test_commercial_income_producing(engine, ltv, rw):
    assert one(engine, product_code="CRE_INV", drawn_balance=1e6 * ltv, property_value=1e6, annual_sales_eur=1e7).risk_weight == rw


def test_missing_property_value_falls_back(engine):
    assert one(engine, product_code="MTG_OO", drawn_balance=1e5, property_value=None).risk_weight == 0.75
    assert one(engine, product_code="MTG_BTL", drawn_balance=1e5, property_value=None).risk_weight == 1.50


# ---- Currency mismatch (CRE20.92-93) -------------------------------------------
def test_unhedged_currency_mismatch_multiplies_by_1_5(engine):
    base = dict(product_code="MTG_OO", currency="CHF", drawn_balance=200_000.0, property_value=300_000.0,
                collateral_currency="EUR", borrower_income_currency="EUR")
    assert one(engine, **base).risk_weight == pytest.approx(0.45)
    assert one(engine, **base, fx_hedged_flag=True).risk_weight == pytest.approx(0.30)


def test_currency_mismatch_capped_at_150(engine):
    r = one(engine, product_code="MTG_BTL", currency="CHF", drawn_balance=400_000.0, property_value=300_000.0,
            collateral_currency="EUR", borrower_income_currency="EUR")
    assert r.base_risk_weight == 1.05 and r.risk_weight == 1.50


# ---- Defaulted exposures (CRE20.104-107) ---------------------------------------
def test_defaulted_unsecured_depends_on_provision_coverage(engine):
    low = one(engine, days_past_due=120, specific_provision=1_000.0)      # 10% coverage
    high = one(engine, days_past_due=120, specific_provision=2_000.0)     # 20% coverage
    assert (low.risk_weight, high.risk_weight) == (1.50, 1.00)
    assert low.rwa_eur == pytest.approx(9_000 * 1.5) and low.reporting_class == "DEFAULTED"


def test_90_days_past_due_is_not_yet_default(engine):
    assert not one(engine, days_past_due=90).is_defaulted
    assert one(engine, days_past_due=91).is_defaulted


def test_defaulted_residential_general_100(engine):
    r = one(engine, product_code="MTG_OO", drawn_balance=150_000.0, property_value=200_000.0, default_flag=True)
    assert r.risk_weight == 1.00


# ---- Financial collateral, comprehensive approach (CRE22) ----------------------
def test_cash_collateral_reduces_exposure_one_for_one(engine):
    r = one(engine, product_code="CORP_TERM", annual_sales_eur=8e7, drawn_balance=1e6,
            fin_collateral_type="CASH", fin_collateral_value=4e5)
    assert r.ead_eur == pytest.approx(6e5) and r.rwa_eur == pytest.approx(6e5)


def test_equity_collateral_haircut_scaled_to_20_day_holding_period(engine):
    r = one(engine, product_code="CORP_TERM", annual_sales_eur=8e7, drawn_balance=1e6,
            fin_collateral_type="EQUITY_MAIN_INDEX", fin_collateral_value=4e5)
    assert r.ead_eur == pytest.approx(1e6 - 4e5 * (1 - 0.20 * SQRT2))


def test_collateral_currency_mismatch_adds_8_percent_haircut(engine):
    r = one(engine, product_code="CORP_TERM", annual_sales_eur=8e7, drawn_balance=1e6,
            fin_collateral_type="GOVT_BOND_1Y", fin_collateral_value=4e5, collateral_currency="USD")
    assert r.ead_eur == pytest.approx(1e6 - 4e5 * 0.92 * (1 - (0.005 + 0.08) * SQRT2))


def test_over_collateralised_exposure_floors_at_zero(engine):
    r = one(engine, product_code="CORP_TERM", annual_sales_eur=8e7, drawn_balance=1e5,
            fin_collateral_type="CASH", fin_collateral_value=5e5)
    assert r.ead_eur == 0 and r.rwa_eur == 0 and r.crm_benefit_eur == pytest.approx(1e5)
