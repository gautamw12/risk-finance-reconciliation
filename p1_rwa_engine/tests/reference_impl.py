"""A second, independent implementation of the standardised rules in plain Python.

It shares no code with sql/sa_engine.sql and reads the Basel numbers from its own
literals rather than the ref_* tables, so a wrong reference value or a wrong join
in the SQL shows up as a disagreement between the two.
"""
import math

CCF = {"CARD": 0.10, "OD": 0.10, "TRADE_LC": 0.20, "PERF_BOND": 0.50, "FIN_GTEE": 1.00}
RRE = [(0.5, 0.20), (0.6, 0.25), (0.8, 0.30), (0.9, 0.40), (1.0, 0.50), (math.inf, 0.70)]
RRE_IP = [(0.5, 0.30), (0.6, 0.35), (0.8, 0.45), (0.9, 0.60), (1.0, 0.75), (math.inf, 1.05)]
CRE_IP = [(0.6, 0.70), (0.8, 0.90), (math.inf, 1.10)]
HAIRCUT = {"CASH": 0.0, "GOVT_BOND_1Y": 0.005, "EQUITY_MAIN_INDEX": 0.20, "EQUITY_OTHER": 0.30}


def rating_rw(rating):
    if rating is None:
        return None
    letters = rating.rstrip("+-")
    if letters in ("AAA", "AA"):
        return 0.20
    if letters == "A":
        return 0.50
    if letters == "BBB":
        return 0.75
    if letters == "BB":
        return 1.00
    return 1.50


def lookup(table, ltv):
    for upper, rw in table:
        if ltv <= upper:
            return rw


def ead_pre_crm(loan, fx):
    rate = fx[loan["currency"]]
    on_bs = max(loan["drawn_balance"] + loan["accrued_interest"] - loan["specific_provision"], 0.0) * rate
    return on_bs + loan["undrawn_commitment"] * rate * CCF.get(loan["product_code"], 0.40)


def sa_rwa(loan, fx, cp_retail_exposure, retail_portfolio):
    """Return (ead_after_crm, risk_weight, rwa) in EUR for one loan dict."""
    p = loan["product_code"]
    rate = fx[loan["currency"]]
    ead = ead_pre_crm(loan, fx)
    defaulted = bool(loan["default_flag"]) or loan["days_past_due"] > 90
    sales = loan["annual_sales_eur"]
    sme = sales is not None and not math.isnan(sales) and sales <= 50_000_000
    r_rw = rating_rw(loan["external_rating"])
    cp_rw = r_rw if r_rw is not None else (0.85 if sme else 1.00)
    individual_mismatch = False
    ltv = None
    if p in ("MTG_OO", "MTG_BTL", "CRE_OO", "CRE_INV"):
        pv = loan["property_value"]
        if pv is not None and not math.isnan(pv) and pv > 0:
            ltv = (loan["drawn_balance"] + loan["undrawn_commitment"]) * rate / (pv * fx[loan["collateral_currency"]])

    if p == "MTG_OO":
        rw = lookup(RRE, ltv) if ltv is not None else 0.75
    elif p == "MTG_BTL":
        rw = lookup(RRE_IP, ltv) if ltv is not None else 1.50
    elif p == "CRE_INV":
        rw = lookup(CRE_IP, ltv) if ltv is not None else 1.50
    elif p == "CRE_OO":
        rw = min(0.60, cp_rw) if (ltv is not None and ltv <= 0.60) else cp_rw
    elif p in ("CARD", "OD", "PL", "AUTO", "SME_LOAN"):
        qualifies = cp_retail_exposure <= 1_000_000 and cp_retail_exposure <= 0.002 * retail_portfolio
        if qualifies:
            rw = 0.45 if loan["transactor_flag"] else 0.75
        elif p == "SME_LOAN" and sme:
            rw = 0.85
        else:
            rw = 1.00
    else:
        rw = cp_rw

    is_rre = p in ("MTG_OO", "MTG_BTL")
    is_retail_class = p in ("CARD", "OD", "PL", "AUTO")
    if p == "SME_LOAN":   # stays in a retail class unless it was moved to corporate SME
        qualifies = cp_retail_exposure <= 1_000_000 and cp_retail_exposure <= 0.002 * retail_portfolio
        is_retail_class = qualifies or not sme
    inc = loan["borrower_income_currency"]
    if inc is not None and inc != loan["currency"] and not loan["fx_hedged_flag"] and (is_rre or is_retail_class):
        individual_mismatch = True

    if defaulted:
        gross = (loan["drawn_balance"] + loan["accrued_interest"]) * rate
        if p == "MTG_OO":
            rw = 1.00
        elif gross > 0 and loan["specific_provision"] * rate >= 0.20 * gross:
            rw = 1.00
        else:
            rw = 1.50
    elif individual_mismatch:
        rw = min(rw * 1.5, 1.5)

    ctype = loan["fin_collateral_type"]
    if ctype is not None and loan["fin_collateral_value"] > 0:
        h = HAIRCUT[ctype] + (0.08 if loan["collateral_currency"] != loan["currency"] else 0.0)
        c = loan["fin_collateral_value"] * fx[loan["collateral_currency"]] * max(1 - h * math.sqrt(2), 0.0)
        ead = max(ead - c, 0.0)
    return ead, rw, ead * rw
