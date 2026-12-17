"""Simulated internal-model (IRB) RWA.

The output floor compares internal-model RWA with standardised RWA, so the
project needs an internal-model number. This module produces one by applying
the Basel IRB risk-weight functions (CRE31) and parameter floors (CRE32) to the
synthetic PD and LGD on each loan. It is a simulation of a model outcome, not a
validated IRB model.

Simplifications, all stated in the README:
  * corporates use F-IRB parameters (LGD 40%, M = 2.5 years, CRE32.6 and CRE32.44)
  * retail and mortgages use the loan's downturn LGD with the A-IRB input floors
  * defaulted retail: K = max(0, LGD - best-estimate EL) (CRE31.3), with the best
    estimate assumed at 90% of downturn LGD; defaulted F-IRB corporates carry K = 0
  * IRB EAD uses the standardised CCFs (CRE32.33) and is gross of provisions (CRE32.29)
"""
from __future__ import annotations

import numpy as np
from scipy.stats import norm

G_999 = norm.ppf(0.999)

PD_FLOOR = 0.0005            # CRE32.4 / CRE32.58
PD_FLOOR_QRRE_REVOLVER = 0.001
LGD_FIRB_CORPORATE = 0.40    # CRE32.6
LGD_FLOOR = {"RESI_MORTGAGE": 0.05, "QRRE": 0.50, "OTHER_RETAIL": 0.30, "CORPORATE_SECURED_RE": 0.10}
M_FIRB = 2.5
BEEL_SHARE_OF_LGD = 0.90   # assumption: best-estimate EL on defaulted retail as a share of downturn LGD


def _k(pd_, lgd, r):
    """Capital requirement K for a given asset correlation, before maturity adjustment."""
    return lgd * norm.cdf((norm.ppf(pd_) + np.sqrt(r) * G_999) / np.sqrt(1 - r)) - pd_ * lgd


def corporate_correlation(pd_, sales_eur=None):
    """CRE31.5 correlation with the CRE31.9 firm-size adjustment for SMEs."""
    w = (1 - np.exp(-50 * pd_)) / (1 - np.exp(-50))
    r = 0.12 * w + 0.24 * (1 - w)
    if sales_eur is not None:
        s = np.clip(np.nan_to_num(sales_eur, nan=5e7) / 1e6, 5, 50)
        r = r - 0.04 * (1 - (s - 5) / 45)
    return r


def corporate_rw(pd_, lgd, m=M_FIRB, sales_eur=None):
    """Risk weight (K x 12.5) for corporate exposures not in default."""
    pd_ = np.maximum(pd_, PD_FLOOR)
    b = (0.11852 - 0.05478 * np.log(pd_)) ** 2
    k = _k(pd_, lgd, corporate_correlation(pd_, sales_eur)) * (1 + (m - 2.5) * b) / (1 - 1.5 * b)
    return 12.5 * k


def retail_rw(pd_, lgd, function, transactor=None):
    """Risk weight for retail exposures not in default (CRE31.13-31.16)."""
    out = np.zeros_like(pd_, dtype=float)
    f = np.asarray(function)
    m = f == "RESI_MORTGAGE"
    if m.any():
        p = np.maximum(pd_[m], PD_FLOOR)
        out[m] = 12.5 * _k(p, np.maximum(lgd[m], LGD_FLOOR["RESI_MORTGAGE"]), 0.15)
    m = f == "QRRE"
    if m.any():
        floor = np.where(transactor[m], PD_FLOOR, PD_FLOOR_QRRE_REVOLVER) if transactor is not None else PD_FLOOR_QRRE_REVOLVER
        p = np.maximum(pd_[m], floor)
        out[m] = 12.5 * _k(p, np.maximum(lgd[m], LGD_FLOOR["QRRE"]), 0.04)
    m = f == "OTHER_RETAIL"
    if m.any():
        p = np.maximum(pd_[m], PD_FLOOR)
        w = (1 - np.exp(-35 * p)) / (1 - np.exp(-35))
        out[m] = 12.5 * _k(p, np.maximum(lgd[m], LGD_FLOOR["OTHER_RETAIL"]), 0.03 * w + 0.16 * (1 - w))
    return out


def irb_rwa(df):
    """Add irb_ead_eur, irb_risk_weight and irb_rwa_eur to a frame of engine output.

    Expects: irb_function, exposure_class, is_defaulted, pd, lgd_downturn,
    annual_sales_eur, transactor_flag, on_bs_gross_eur, off_bs_ead_eur, crm_benefit_eur.
    """
    fn = df["irb_function"].to_numpy()
    pd_ = np.clip(df["pd"].to_numpy(dtype=float), 1e-6, 0.9999)
    lgd = df["lgd_downturn"].to_numpy(dtype=float)
    dflt = df["is_defaulted"].to_numpy(dtype=bool)
    gross = df["on_bs_gross_eur"].to_numpy(dtype=float)
    ead = gross + df["off_bs_ead_eur"].to_numpy(dtype=float)
    cls = df["exposure_class"].to_numpy()

    rw = np.zeros(len(df))
    corp = fn == "CORPORATE"
    is_cre = np.isin(cls, ["CRE_GENERAL", "CRE_IPRE"])
    # F-IRB corporates: 40% on the unsecured part, 0% on the part covered by
    # financial collateral after haircuts (CRE32.9), so LGD* = 40% x E*/E.
    with np.errstate(divide="ignore", invalid="ignore"):
        unsecured_share = np.where(ead > 0, 1 - np.minimum(df["crm_benefit_eur"].to_numpy(dtype=float) / ead, 1), 1.0)
    lgd_corp = np.where(is_cre, np.maximum(lgd, LGD_FLOOR["CORPORATE_SECURED_RE"]), LGD_FIRB_CORPORATE * unsecured_share)
    sales = df["annual_sales_eur"].to_numpy(dtype=float)
    sme = np.nan_to_num(sales, nan=1e12) <= 5e7
    if corp.any():
        rw[corp] = np.where(sme[corp],
                            corporate_rw(pd_[corp], lgd_corp[corp], sales_eur=sales[corp]),
                            corporate_rw(pd_[corp], lgd_corp[corp]))
    ret = ~corp
    if ret.any():
        rw[ret] = retail_rw(pd_[ret], lgd[ret], fn[ret], df["transactor_flag"].to_numpy(dtype=bool)[ret])

    # Defaulted exposures
    floor_by_fn = np.select([fn == "RESI_MORTGAGE", fn == "QRRE", fn == "OTHER_RETAIL"], [0.05, 0.50, 0.30], 0.0)
    lgd_d = np.maximum(lgd, floor_by_fn)
    rw_default = np.where(corp, 0.0, 12.5 * (lgd_d - BEEL_SHARE_OF_LGD * lgd_d))
    rw = np.where(dflt, rw_default, rw)

    out = df[["loan_id"]].copy()
    out["irb_ead_eur"] = ead
    out["irb_risk_weight"] = rw
    out["irb_rwa_eur"] = ead * rw
    return out
