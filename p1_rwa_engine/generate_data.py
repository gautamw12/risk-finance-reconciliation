"""Synthetic loan book generator.

Builds ~1.1M loans across mortgage, retail and corporate products and rolls them
forward for 13 month-ends (amortisation, utilisation, rating migration, default
and cure, collateral revaluation, new business, maturities, FX). One parquet
file per snapshot is written to data/loans/, plus data/fx_rates.csv.

Everything is seeded, so the book is reproducible. No real customer data is used.

Usage: python -m p1_rwa_engine.generate_data [--scale 1.0]
"""
from __future__ import annotations

import argparse
import time

import numpy as np
import pandas as pd

from common.config import DATA, ENTITIES, LOANS_DIR, SEED, SNAPSHOTS, month_end

# product -> (segment, count at t0, monthly new-business rate, monthly early-exit rate)
PRODUCTS = {
    "MTG_OO":    ("MORTGAGE",  300_000, 0.011, 0.006),
    "MTG_BTL":   ("MORTGAGE",   45_000, 0.010, 0.006),
    "CRE_OO":    ("MORTGAGE",    6_000, 0.022, 0.006),
    "CRE_INV":   ("MORTGAGE",    6_000, 0.022, 0.006),
    "CARD":      ("RETAIL",    330_000, 0.010, 0.005),
    "OD":        ("RETAIL",     60_000, 0.008, 0.005),
    "PL":        ("RETAIL",    190_000, 0.022, 0.010),
    "AUTO":      ("RETAIL",    100_000, 0.020, 0.008),
    "SME_LOAN":  ("RETAIL",     45_000, 0.018, 0.008),
    "CORP_TERM": ("CORPORATE",  14_000, 0.036, 0.008),
    "CORP_RCF":  ("CORPORATE",   9_000, 0.034, 0.006),
    "TRADE_LC":  ("CORPORATE",   4_000, 0.250, 0.000),
    "FIN_GTEE":  ("CORPORATE",   2_000, 0.050, 0.004),
    "PERF_BOND": ("CORPORATE",   2_000, 0.050, 0.004),
}
RATINGS = ["AAA", "AA+", "AA", "AA-", "A+", "A", "A-", "BBB+", "BBB", "BBB-",
           "BB+", "BB", "BB-", "B+", "B", "B-", "CCC"]
GRADE_PD = np.array([0.0003, 0.0008, 0.0020, 0.0045, 0.0090, 0.0180, 0.0350, 0.0700, 0.1400, 0.2800])
SECTORS = ["Manufacturing", "Retail & Leisure", "Real Estate", "Energy & Utilities",
           "Technology", "Healthcare", "Transport", "Agriculture"]
COLL_TYPES = ["CASH", "GOVT_BOND_1Y", "EQUITY_MAIN_INDEX", "EQUITY_OTHER"]
N_CORP_CP = 14_000
N_SME_CP = 38_000
BURN_IN_MONTHS = 6


class IdAllocator:
    def __init__(self):
        self.next_loan = 100_000_001
        self.next_cp = 5_000_000_001

    def loans(self, n):
        out = np.arange(self.next_loan, self.next_loan + n, dtype=np.int64)
        self.next_loan += n
        return out

    def cps(self, n):
        out = np.arange(self.next_cp, self.next_cp + n, dtype=np.int64)
        self.next_cp += n
        return out


def make_counterparties(rng, ids: IdAllocator) -> pd.DataFrame:
    """Corporate and SME counterparties. Ratings, grades and sales live here so
    every loan to the same borrower migrates together."""
    n = N_CORP_CP + N_SME_CP
    is_sme_pool = np.arange(n) >= N_CORP_CP
    sales = np.where(is_sme_pool,
                     rng.lognormal(np.log(2.5e6), 1.0, n).clip(1.5e5, 3.0e7),
                     rng.lognormal(np.log(6.0e7), 1.5, n).clip(2.0e6, 4.0e10))
    grade = np.clip(rng.normal(np.where(is_sme_pool, 5.2, 4.2), 1.5, n).round(), 1, 10).astype(np.int8)
    # Larger corporates are more likely to carry an external rating.
    p_rated = np.where(is_sme_pool, 0.0, np.clip(0.10 + 0.14 * np.log10(sales / 2e6), 0.05, 0.9))
    rated = rng.random(n) < p_rated
    notch = np.clip((grade - 1) * 1.7 + rng.normal(0.5, 1.2, n), 0, 16).round().astype(np.int8)
    return pd.DataFrame({
        "counterparty_id": ids.cps(n),
        "is_sme_pool": is_sme_pool,
        "annual_sales_eur": sales.round(-3),
        "cp_grade": grade,
        "rating_idx": np.where(rated, notch, -1).astype(np.int8),
        "sector": rng.choice(SECTORS, n, p=[.2, .16, .14, .1, .12, .1, .1, .08]),
        "cp_default": False,
    })


def make_loans(product: str, n: int, month, rng, ids: IdAllocator, cps: pd.DataFrame,
               seasoned: bool, entity: str | None = None) -> pd.DataFrame:
    """Create n loans of one product as at `month` (a numpy datetime64[M])."""
    seg = PRODUCTS[product][0]
    ent = (np.full(n, entity) if entity else
           rng.choice(list(ENTITIES), n, p=[0.45, 0.35, 0.20]))
    ent_ccy = pd.Series(ent).map(ENTITIES).to_numpy()
    ccy = ent_ccy.copy()
    u = rng.random(n)

    # ---- product economics -------------------------------------------------
    term = np.zeros(n, dtype=np.int32)
    orig_bal = np.zeros(n)
    limit = np.zeros(n)           # committed limit for revolving / off-balance products
    rate = np.zeros(n)
    revolving = product in ("CARD", "OD", "CORP_RCF")
    off_bs = product in ("TRADE_LC", "FIN_GTEE", "PERF_BOND")
    if product in ("MTG_OO", "MTG_BTL"):
        term = rng.choice([180, 240, 300, 360], n, p=[.1, .25, .35, .3])
        orig_bal = rng.lognormal(np.log(190e3 if product == "MTG_OO" else 150e3), 0.55, n).clip(25e3, 2.5e6)
        rate = rng.normal(0.038, 0.009, n).clip(0.012, 0.075)
    elif product in ("CRE_OO", "CRE_INV"):
        term = rng.choice([60, 84, 120, 180], n)
        orig_bal = rng.lognormal(np.log(1.0e6), 0.9, n).clip(1.5e5, 6e7)
        rate = rng.normal(0.052, 0.01, n).clip(0.025, 0.09)
    elif product == "CARD":
        term = np.full(n, 600); limit = rng.lognormal(np.log(5500), 0.6, n).clip(500, 60e3).round(-2)
        rate = rng.normal(0.19, 0.03, n).clip(0.09, 0.3)
    elif product == "OD":
        term = np.full(n, 600); limit = rng.lognormal(np.log(1800), 0.6, n).clip(200, 25e3).round(-2)
        rate = rng.normal(0.16, 0.03, n).clip(0.08, 0.3)
    elif product == "PL":
        term = rng.choice([24, 36, 48, 60, 84], n, p=[.15, .3, .25, .2, .1])
        orig_bal = rng.lognormal(np.log(9500), 0.6, n).clip(1e3, 75e3); rate = rng.normal(0.085, 0.02, n).clip(0.03, 0.2)
    elif product == "AUTO":
        term = rng.choice([36, 48, 60, 72], n); orig_bal = rng.lognormal(np.log(17e3), 0.45, n).clip(3e3, 120e3)
        rate = rng.normal(0.062, 0.015, n).clip(0.02, 0.15)
    elif product == "SME_LOAN":
        term = rng.choice([24, 36, 60, 84, 120], n); orig_bal = rng.lognormal(np.log(1.3e5), 1.0, n).clip(1e4, 2.5e6)
        rate = rng.normal(0.068, 0.015, n).clip(0.03, 0.15)
        limit = np.where(u < 0.25, orig_bal * rng.uniform(0.1, 0.5, n), 0.0)  # undrawn top-up
    elif product == "CORP_TERM":
        term = rng.choice([12, 24, 36, 60, 84], n, p=[.1, .2, .3, .3, .1])
        orig_bal = rng.lognormal(np.log(1.2e6), 1.1, n).clip(1e5, 2.5e8); rate = rng.normal(0.055, 0.012, n).clip(0.02, 0.12)
    elif product == "CORP_RCF":
        term = rng.choice([12, 36, 60], n, p=[.3, .4, .3])
        limit = rng.lognormal(np.log(1.5e6), 1.1, n).clip(2.5e5, 3e8); rate = rng.normal(0.05, 0.012, n).clip(0.02, 0.12)
    else:  # trade LC, guarantees, performance bonds: off-balance notional only
        term = rng.choice([3, 4, 6], n) if product == "TRADE_LC" else rng.choice([12, 24, 36], n)
        limit = rng.lognormal(np.log(9e5 if product == "TRADE_LC" else 1.6e6), 1.0, n).clip(5e4, 1.5e8)

    age = (np.minimum(rng.integers(0, 10_000, n) % np.maximum(term - 1, 1),
                      rng.geometric(1 / 40.0, n) if seg == "MORTGAGE" else 10_000)
           if seasoned else np.zeros(n, dtype=np.int64))
    orig_month = month - age.astype("timedelta64[M]")

    # ---- balances ----------------------------------------------------------
    i = rate / 12
    if revolving:
        util = rng.beta(2, 4, n) if product != "OD" else rng.beta(1.2, 6, n)
        drawn = limit * util
        undrawn = limit - drawn
    elif off_bs:
        drawn = np.zeros(n); undrawn = limit.copy(); util = np.zeros(n)
    else:
        bullet = (product == "CORP_TERM") & (u < 0.35)
        with np.errstate(divide="ignore", invalid="ignore"):
            frac = np.where(i > 0, ((1 + i) ** term - (1 + i) ** age) / ((1 + i) ** term - 1), 1 - age / term)
        drawn = orig_bal * np.where(bullet, 1.0, frac)
        undrawn = limit.copy(); util = bullet.astype(float)   # util doubles as a bullet marker for term loans

    # ---- counterparty and credit quality ------------------------------------
    if seg == "CORPORATE" or product in ("CRE_OO", "CRE_INV"):
        pick = rng.integers(0, N_CORP_CP, n)
        cp_id = cps["counterparty_id"].to_numpy()[pick]
    elif product == "SME_LOAN":
        pick = N_CORP_CP + rng.integers(0, N_SME_CP, n)
        cp_id = cps["counterparty_id"].to_numpy()[pick]
    else:
        pick = np.full(n, -1)
        cp_id = ids.cps(n)
        if product in ("CARD", "PL", "OD", "AUTO"):   # ~12% of retail loans share a customer
            share = rng.random(n) < 0.12
            cp_id[share] = cp_id[rng.integers(0, n, share.sum())]
    grade = np.clip(rng.normal({"MORTGAGE": 3.4, "RETAIL": 4.6, "CORPORATE": 4.2}[seg], 1.5, n).round(), 1, 10).astype(np.int8)

    # ---- collateral ----------------------------------------------------------
    prop_val = np.zeros(n); coll_ccy = ent_ccy.copy()
    fin_val = np.zeros(n); fin_type = np.full(n, None, dtype=object)
    income_ccy = np.full(n, None, dtype=object); hedged = np.zeros(n, dtype=bool)
    if seg == "MORTGAGE":
        oltv = (rng.beta(5, 2.2, n) * 0.85 + 0.2) if product.startswith("MTG") else (rng.beta(4, 3, n) * 0.6 + 0.25)
        prop_val = (orig_bal / oltv).round(-2)
        if product.startswith("MTG"):
            income_ccy = ent_ccy.copy()
            chf = (ent == "DE01") & (rng.random(n) < 0.04)      # CHF mortgages to EUR earners
            ccy = np.where(chf, "CHF", ccy)
            hedged = chf & (rng.random(n) < 0.15)
    elif seg == "RETAIL" and product != "SME_LOAN":
        income_ccy = ent_ccy.copy()
    if product in ("CORP_TERM", "CORP_RCF"):
        usd = rng.random(n) < 0.12
        ccy = np.where(usd, "USD", ccy)
        has = rng.random(n) < 0.14
        fin_type = np.where(has, rng.choice(COLL_TYPES, n, p=[.4, .25, .22, .13]), None)
        fin_val = np.where(has, (drawn + 0.4 * undrawn) * rng.uniform(0.2, 0.95, n), 0.0)
        coll_ccy = np.where(has & (rng.random(n) < 0.2), "USD", ccy)

    lgd = {"MTG_OO": rng.uniform(.08, .22, n), "MTG_BTL": rng.uniform(.12, .28, n),
           "CRE_OO": rng.uniform(.2, .35, n), "CRE_INV": rng.uniform(.25, .4, n),
           "CARD": rng.uniform(.62, .88, n), "OD": rng.uniform(.6, .85, n),
           "PL": rng.uniform(.45, .7, n), "AUTO": rng.uniform(.3, .5, n),
           "SME_LOAN": rng.uniform(.35, .55, n)}.get(product, np.full(n, 0.40))

    return pd.DataFrame({
        "loan_id": ids.loans(n), "counterparty_id": cp_id, "cp_idx": pick.astype(np.int32),
        "entity": ent, "product_code": product, "segment": seg, "currency": ccy,
        "orig_month": orig_month, "term_months": term.astype(np.int32),
        "interest_rate": rate.round(5), "original_balance": orig_bal.round(2),
        "credit_limit": limit.round(2), "utilisation": util,
        "drawn_balance": drawn.round(2), "undrawn_commitment": undrawn.round(2),
        "specific_provision": 0.0, "internal_grade": grade, "lgd_downturn": lgd.round(4),
        "days_past_due": np.int16(0), "default_flag": False,
        "transactor_flag": (rng.random(n) < 0.32) if product == "CARD" else np.zeros(n, dtype=bool),
        "property_value_origination": prop_val, "property_value": prop_val.copy(),
        "collateral_currency": coll_ccy, "fin_collateral_type": fin_type,
        "fin_collateral_value": fin_val.round(2),
        "borrower_income_currency": income_ccy, "fx_hedged_flag": hedged,
    })


def evolve(df: pd.DataFrame, cps: pd.DataFrame, month, rng) -> pd.DataFrame:
    """Roll the book forward one month, in place where possible."""
    n = len(df); ym = str(month)
    prod = df["product_code"].to_numpy()
    drawn = df["drawn_balance"].to_numpy().copy(); limit = df["credit_limit"].to_numpy()
    util = df["utilisation"].to_numpy().copy(); undrawn = df["undrawn_commitment"].to_numpy().copy()
    dflt = df["default_flag"].to_numpy().copy()

    # 1. counterparty-level migration (corporates and SMEs)
    m = len(cps); r = rng.random(m)
    g = cps["cp_grade"].to_numpy().astype(np.int16)
    g = np.clip(g + (r < 0.020).astype(np.int16) - (r > 0.975).astype(np.int16), 1, 10)
    ri = cps["rating_idx"].to_numpy().astype(np.int16)
    r2 = rng.random(m); rated = ri >= 0
    ri = np.where(rated, np.clip(ri + (r2 < 0.018) - (r2 > 0.985).astype(np.int16), 0, 16), ri)
    if ym == "2026-03":   # planted downgrade wave
        hit = (cps["sector"].to_numpy() == "Retail & Leisure") & (rng.random(m) < 0.50)
        ri = np.where(hit & rated, np.clip(ri + 3, 0, 16), ri); g = np.where(hit, np.clip(g + 2, 1, 10), g)
    cpd = cps["cp_default"].to_numpy().copy()
    new_cpd = (~cpd) & (rng.random(m) < GRADE_PD[g - 1] / 12 * 0.8)
    cured_cp = cpd & (rng.random(m) < 0.03)
    cpd = (cpd | new_cpd) & ~cured_cp
    cps["cp_grade"] = g.astype(np.int8); cps["rating_idx"] = ri.astype(np.int8); cps["cp_default"] = cpd
    cps["annual_sales_eur"] = (cps["annual_sales_eur"].to_numpy() * rng.lognormal(0.002, 0.012, m)).round(-3)

    # 2. loan-level grade migration and default (retail and mortgage)
    cp_idx = df["cp_idx"].to_numpy(); has_cp = cp_idx >= 0
    grade = df["internal_grade"].to_numpy().astype(np.int16)
    r = rng.random(n)
    grade = np.clip(grade + (r < 0.022).astype(np.int16) - (r > 0.975).astype(np.int16), 1, 10)
    grade = np.where(has_cp, g[np.maximum(cp_idx, 0)], grade)
    was = dflt.copy()
    new_d = (~dflt) & (rng.random(n) < GRADE_PD[grade - 1] / 12)
    cure = dflt & (rng.random(n) < 0.035)
    dflt = np.where(has_cp, cpd[np.maximum(cp_idx, 0)], (dflt | new_d) & ~cure)
    dpd = df["days_past_due"].to_numpy().astype(np.int32)
    arrears = rng.random(n) < GRADE_PD[grade - 1] * 0.9
    dpd = np.where(dflt, np.where(was, np.minimum(dpd + 30, 720), 91 + rng.integers(0, 3, n) * 30),
                   np.where(arrears, rng.choice([30, 60], n), 0))

    # 3. balances
    age = (month - df["orig_month"].to_numpy().astype("datetime64[M]")).astype(np.int64)
    term = df["term_months"].to_numpy(); rem = np.maximum(term - age + 1, 1)
    i = df["interest_rate"].to_numpy() / 12
    amort = np.isin(prod, ["MTG_OO", "MTG_BTL", "CRE_OO", "CRE_INV", "PL", "AUTO", "SME_LOAN"]) | \
        ((prod == "CORP_TERM") & (util < 0.5))
    with np.errstate(divide="ignore", invalid="ignore"):
        princ = np.where(i > 0, drawn * i / ((1 + i) ** rem - 1), drawn / rem)
    overpay = np.where(np.isin(prod, ["MTG_OO", "MTG_BTL"]) & (rng.random(n) < 0.03), drawn * rng.uniform(0.01, 0.06, n), 0.0)
    drawn = np.where(amort & ~dflt, np.maximum(drawn - princ - overpay, 0.0), drawn)
    rev = np.isin(prod, ["CARD", "OD", "CORP_RCF"])
    drift = 0.045 if (ym == "2026-11") else (0.02 if ym == "2025-12" else (-0.02 if ym == "2026-01" else 0.0))
    shock = rng.normal(0, 0.05, n) + np.where(np.isin(prod, ["CARD", "OD"]), drift, 0.0) + (0.3 - util) * 0.04
    if ym == "2026-07":   # planted drawdown wave on corporate revolving facilities
        shock = shock + np.where(prod == "CORP_RCF", 0.12, 0.0)
    util = np.where(rev, np.clip(util + shock, 0.0, 1.0), util)
    util = np.where(rev & dflt, np.maximum(util, 0.9), util)
    drawn = np.where(rev, limit * util, drawn)
    undrawn = np.where(rev, limit - drawn, undrawn)
    undrawn = np.where(dflt & ~np.isin(prod, ["TRADE_LC", "FIN_GTEE", "PERF_BOND"]), 0.0, undrawn)

    # 4. provisions: raised at default, released on cure
    prov = df["specific_provision"].to_numpy().copy()
    fresh = dflt & ~was
    prov = np.where(fresh, drawn * rng.uniform(0.05, 0.55, n), prov)
    prov = np.where(dflt & was, np.minimum(prov * rng.uniform(1.0, 1.08, n), drawn), prov)
    prov = np.where(dflt, prov, 0.0)

    # 5. collateral
    pv = df["property_value"].to_numpy().copy()
    if ym == "2026-06":   # planted supervisory downward revision
        hit = (df["entity"].to_numpy() == "UK01") & np.isin(prod, ["MTG_OO", "MTG_BTL"])
        pv = np.where(hit, (pv * 0.88).round(-2), pv)
    fv = df["fin_collateral_value"].to_numpy().copy()
    ft = df["fin_collateral_type"].to_numpy()
    is_eq = np.isin(ft, ["EQUITY_MAIN_INDEX", "EQUITY_OTHER"])
    eq_ret = rng.normal(-0.15 if ym == "2026-04" else 0.006, 0.03, n)
    fv = np.where(is_eq, fv * (1 + eq_ret), fv)
    topup = (fv > 0) & (rng.random(n) < 0.02)
    fv = np.where(topup, fv * rng.uniform(1.1, 1.4, n), fv)

    tr = df["transactor_flag"].to_numpy().copy()
    flip = (prod == "CARD") & (rng.random(n) < 0.008)
    tr = np.where(flip, ~tr, tr) & ~dflt

    df = df.assign(drawn_balance=drawn.round(2), undrawn_commitment=undrawn.round(2), utilisation=util,
                   specific_provision=prov.round(2), internal_grade=grade.astype(np.int8),
                   days_past_due=dpd.astype(np.int16), default_flag=dflt, property_value=pv,
                   fin_collateral_value=fv.round(2), transactor_flag=tr)

    # 6. exits: contractual maturity, early repayment, write-off of old defaults
    early = np.array([PRODUCTS[p][3] for p in PRODUCTS])[pd.Categorical(prod, categories=list(PRODUCTS)).codes]
    matured = age >= term
    repaid = (~dflt) & (rng.random(n) < early)
    written_off = dflt & was & (rng.random(n) < 0.06)
    zero = amort & (drawn < 1.0)
    return df.loc[~(matured | repaid | written_off | zero)].reset_index(drop=True)


def finalise(df: pd.DataFrame, cps: pd.DataFrame, month, rng) -> pd.DataFrame:
    """Shape the working frame into the canonical loan_snapshot layout."""
    idx = df["cp_idx"].to_numpy(); has = idx >= 0; j = np.maximum(idx, 0)
    ri = np.where(has, cps["rating_idx"].to_numpy()[j], -1)
    rating = np.where(ri >= 0, np.array(RATINGS, dtype=object)[np.maximum(ri, 0)], None)
    seg = df["segment"].to_numpy(); prod = df["product_code"].to_numpy()
    rating = np.where((seg == "CORPORATE") | np.isin(prod, ["CRE_OO", "CRE_INV"]), rating, None)
    grade = df["internal_grade"].to_numpy()
    om = df["orig_month"].to_numpy().astype("datetime64[M]")
    mat = (om + df["term_months"].to_numpy().astype("timedelta64[M]") + np.timedelta64(1, "M")).astype("datetime64[D]") - np.timedelta64(1, "D")
    drawn = df["drawn_balance"].to_numpy()
    day_frac = (df["loan_id"].to_numpy() % 28 + 1) / 30.0     # stable accrual day per loan
    out = pd.DataFrame({
        "snapshot_date": month_end(month),
        "loan_id": df["loan_id"], "counterparty_id": df["counterparty_id"], "entity": df["entity"],
        "product_code": df["product_code"], "segment": df["segment"], "currency": df["currency"],
        "origination_date": om.astype("datetime64[D]"), "maturity_date": mat,
        "interest_rate": df["interest_rate"],
        "drawn_balance": drawn,
        "accrued_interest": (drawn * df["interest_rate"].to_numpy() / 12 * day_frac).round(2),
        "undrawn_commitment": df["undrawn_commitment"],
        "specific_provision": df["specific_provision"],
        "external_rating": rating,
        "internal_grade": grade,
        "pd": np.where(df["default_flag"], 1.0, GRADE_PD[grade - 1]),
        "lgd_downturn": df["lgd_downturn"],
        "annual_sales_eur": np.where(has, cps["annual_sales_eur"].to_numpy()[j], np.nan),
        "sector": np.where(has, cps["sector"].to_numpy()[j], None),
        "days_past_due": df["days_past_due"], "default_flag": df["default_flag"],
        "transactor_flag": df["transactor_flag"],
        "property_value_origination": df["property_value_origination"],
        "property_value": df["property_value"],
        "collateral_currency": df["collateral_currency"],
        "fin_collateral_type": df["fin_collateral_type"],
        "fin_collateral_value": df["fin_collateral_value"],
        "borrower_income_currency": df["borrower_income_currency"],
        "fx_hedged_flag": df["fx_hedged_flag"],
    })
    for c in ("property_value_origination", "property_value"):
        out[c] = out[c].where(out[c] > 0)
    return out


def make_fx(rng) -> pd.DataFrame:
    lvl = {"GBP": 1.150, "USD": 0.920, "CHF": 1.050}
    rows = []
    for m in SNAPSHOTS:
        for c in lvl:
            if m != SNAPSHOTS[0]:
                lvl[c] *= float(np.exp(rng.normal(0, 0.005)))
                if str(m) == "2026-10" and c == "USD":
                    lvl[c] *= 1.04
            rows.append((month_end(m), c, round(lvl[c], 6)))
        rows.append((month_end(m), "EUR", 1.0))
    return pd.DataFrame(rows, columns=["snapshot_date", "currency", "eur_rate"])


def main(scale: float = 1.0) -> None:
    t0 = time.time()
    rng = np.random.default_rng(SEED)
    ids = IdAllocator()
    LOANS_DIR.mkdir(parents=True, exist_ok=True)
    for f in LOANS_DIR.glob("*.parquet"):
        f.unlink()
    make_fx(np.random.default_rng(SEED + 1)).to_csv(DATA / "fx_rates.csv", index=False)
    cps = make_counterparties(rng, ids)
    book = pd.concat([make_loans(p, int(v[1] * scale), SNAPSHOTS[0] - np.timedelta64(BURN_IN_MONTHS, "M"), rng, ids, cps, seasoned=True)
                      for p, v in PRODUCTS.items()], ignore_index=True)
    total = 0
    burn_in = [SNAPSHOTS[0] - np.timedelta64(k, "M") for k in range(BURN_IN_MONTHS, 0, -1)]
    for k, m in enumerate(burn_in + SNAPSHOTS):
        if k > 0:
            book = evolve(book, cps, m, rng)
            new = [make_loans(p, int(rng.poisson(v[1] * scale * v[2])), m, rng, ids, cps, seasoned=False)
                   for p, v in PRODUCTS.items()]
            if str(m) == "2026-08":   # planted portfolio acquisition
                new.append(make_loans("AUTO", int(40_000 * scale), m, rng, ids, cps, seasoned=True, entity="US01"))
            book = pd.concat([book] + new, ignore_index=True)
        if m < SNAPSHOTS[0]:
            continue   # burn-in months season the book (arrears, defaults, provisions) and are not written
        snap = finalise(book, cps, m, rng)
        snap.to_parquet(LOANS_DIR / f"loans_{month_end(m)}.parquet", index=False, compression="zstd")
        total += len(snap)
        print(f"{month_end(m)}  loans={len(snap):>9,}  cumulative rows={total:>11,}  ({time.time() - t0:.0f}s)")
    print(f"distinct loans issued: {ids.next_loan - 100_000_001:,}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--scale", type=float, default=1.0, help="1.0 = ~1.1M loans per month; 0.02 for a quick test book")
    main(ap.parse_args().scale)
