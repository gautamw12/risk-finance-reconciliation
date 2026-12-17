"""Shared paths and constants for all three projects."""
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
OUT = ROOT / "out"
LOANS_DIR = DATA / "loans"
DB_PATH = OUT / "portfolio.duckdb"

SEED = 20261217
REPORTING_CCY = "EUR"

# 13 month-end snapshots -> 12 month-on-month movements.
# The window straddles 1 Jan 2026, when the output floor steps from 60% to 65%.
SNAPSHOTS = [np.datetime64(m, "M") for m in
             ["2025-11", "2025-12", "2026-01", "2026-02", "2026-03", "2026-04", "2026-05",
              "2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]]


def month_end(m) -> np.datetime64:
    """Last calendar day of a numpy month."""
    return (np.datetime64(m, "M") + np.timedelta64(1, "M")).astype("datetime64[D]") - np.timedelta64(1, "D")


ENTITIES = {"DE01": "EUR", "UK01": "GBP", "US01": "USD"}

# Events deliberately planted in the synthetic book. The movement analysis is
# expected to surface each one under the right driver (see tests and README).
STORIES = {
    "2026-03": "Rating: 50% of corporates in Retail & Leisure downgraded 3 notches",
    "2026-04": "Collateral: equity collateral marked down 15% in a sell-off",
    "2026-06": "Collateral: supervisor-required 12% downward revaluation of UK residential property",
    "2026-07": "Volume: corporates draw down revolving credit facilities (utilisation up 12 points)",
    "2026-08": "New: acquisition of a 40,000-loan US auto portfolio",
    "2026-10": "FX: USD appreciates about 4% against EUR",
}
