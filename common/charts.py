"""Static charts for the READMEs, drawn from the built databases -> docs/img/*.png.

Usage: python -m common.charts
"""
from __future__ import annotations

import duckdb
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

from common.config import DB_PATH, OUT, ROOT, STORIES

IMG = ROOT / "docs" / "img"
BLUE, ORANGE, AQUA, INK, INK2, GRID, AXIS, NEUTRAL = "#257de0", "#f47230", "#00b894", "#191919", "#666666", "#e7e7e7", "#c2c2c2", "#9c9c9c"
plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 10, "axes.edgecolor": AXIS, "axes.labelcolor": INK2,
                     "xtick.color": INK2, "ytick.color": INK2, "text.color": INK, "axes.spines.top": False,
                     "axes.spines.right": False, "axes.spines.left": False, "axes.grid": True, "axes.grid.axis": "y",
                     "grid.color": GRID, "grid.linewidth": 0.8, "axes.axisbelow": True, "ytick.major.size": 0,
                     "figure.dpi": 150, "savefig.bbox": "tight", "savefig.facecolor": "white"})


def _title(fig, title, sub):
    fig.text(0.01, 1.04, title, fontsize=13, fontweight="bold", ha="left", va="bottom")
    fig.text(0.01, 0.995, sub, fontsize=9.5, color=INK2, ha="left", va="bottom")


def waterfall(con, month="2026-06-30"):
    steps = ["New lending", "Volume", "Rating migration", "Collateral", "FX", "Other", "Matured", "Repaid early", "Written off"]
    mv = dict(con.execute(f"SELECT driver, SUM(rwa_change_eur)/1e9 FROM rwa_movement WHERE period_end = DATE '{month}' GROUP BY 1").fetchall())
    opening, closing = con.execute(f"SELECT opening_rwa_eur/1e9, closing_rwa_eur/1e9 FROM rwa_movement_check WHERE period_end = DATE '{month}'").fetchone()
    fig, ax = plt.subplots(figsize=(10, 4.3))
    labels = ["Opening\n31 May"] + [s.replace(" ", "\n") for s in steps] + ["Closing\n30 Jun"]
    level, lo = opening, min(opening, closing) - 3.2
    ax.bar(0, opening - lo, bottom=lo, color=NEUTRAL, width=0.62)
    ax.text(0, opening + 0.08, f"{opening:.1f}", ha="center", va="bottom", fontsize=9)
    for i, s in enumerate(steps, start=1):
        v = mv.get(s, 0.0)
        ax.bar(i, abs(v), bottom=min(level, level + v), color=BLUE if v >= 0 else ORANGE, width=0.62)
        ax.plot([i - 1 + 0.31, i - 0.31], [level, level], color=AXIS, lw=0.8)
        ax.text(i, max(level, level + v) + 0.08, f"{v:+.2f}", ha="center", va="bottom", fontsize=9)
        level += v
    n = len(steps) + 1
    ax.plot([n - 1 + 0.31, n - 0.31], [level, level], color=AXIS, lw=0.8)
    ax.bar(n, closing - lo, bottom=lo, color=NEUTRAL, width=0.62)
    ax.text(n, closing + 0.08, f"{closing:.1f}", ha="center", va="bottom", fontsize=9)
    ax.set_xticks(range(n + 1), labels, fontsize=8.5)
    ax.set_ylim(lo, max(opening, closing) + 3.6)
    ax.set_ylabel("SA RWA, EUR bn (axis truncated)")
    ax.bar(0, 0, color=BLUE, label="Increase"); ax.bar(0, 0, color=ORANGE, label="Decrease"); ax.bar(0, 0, color=NEUTRAL, label="Opening / closing")
    ax.legend(frameon=False, ncol=3, loc="upper left", fontsize=9)
    _title(fig, "June 2026: a 12% UK property revaluation adds EUR 2.2bn of RWA",
           "Month-on-month bridge of standardised RWA. The drivers sum to the actual change exactly.")
    fig.savefig(IMG / "p1_rwa_bridge_june_2026.png"); plt.close(fig)


def drivers(con):
    df = con.execute("""SELECT period_end, CASE WHEN driver IN ('Matured', 'Repaid early', 'Written off') THEN 'Exits (matured, repaid, written off)'
                                               WHEN driver = 'Other' THEN NULL ELSE driver END AS d, SUM(rwa_change_eur)/1e9 AS v
                        FROM rwa_movement GROUP BY ALL HAVING d IS NOT NULL ORDER BY 1""").df()
    order = ["Volume", "Rating migration", "Collateral", "FX", "New lending", "Exits (matured, repaid, written off)"]
    months = sorted(df.period_end.unique())
    lab = [pd.Timestamp(m).strftime("%b") for m in months]
    fig, axes = plt.subplots(2, 3, figsize=(11, 5.2), sharex=True)
    keys = [pd.Timestamp(m).strftime("%Y-%m") for m in months]
    for ax, d in zip(axes.ravel(), order):
        s = df[df.d == d].set_index("period_end").v.reindex(months).fillna(0)
        story = {k: v.split(": ", 1)[1].split(" (")[0] for k, v in STORIES.items()
                 if v.split(":")[0].replace("Rating", "Rating migration").replace("New", "New lending") == d}
        colors = [ORANGE if k in story else BLUE for k in keys]
        ax.bar(range(len(months)), s.values, color=colors, width=0.7)
        ax.axhline(0, color=AXIS, lw=0.8)
        note = "; ".join(f"{pd.Timestamp(k + '-01').strftime('%b')}: {v}" for k, v in story.items()) or "no planted event"
        if len(note) > 62:
            cut = note.rfind(" ", 0, 62); note = note[:cut] + "\n" + note[cut + 1:]
        ax.set_title(d, fontsize=10, loc="left", color=INK, pad=26)
        ax.text(0, 1.02, note, transform=ax.transAxes, fontsize=7.5, color=INK2, va="bottom")
        ax.set_xticks(range(len(months)), lab, fontsize=7)
        ax.margins(y=0.1)
    for ax in axes[:, 0]:
        ax.set_ylabel("EUR bn")
    _title(fig, "Each planted event shows up under the right driver",
           "Monthly change in standardised RWA by driver, December 2025 to November 2026. Orange bars are months with a planted event. Panels have independent scales.")
    fig.tight_layout(); fig.savefig(IMG / "p1_drivers_by_month.png"); plt.close(fig)


def floor(con):
    f = con.execute("SELECT * FROM output_floor ORDER BY snapshot_date").df()
    x = range(len(f)); lab = [d.strftime("%b\n%Y") if d.month in (11, 1) else d.strftime("%b") for d in f.snapshot_date]
    fig, ax = plt.subplots(figsize=(10, 4.3))
    ax.fill_between(x, f.irb_rwa_eur / 1e9, f.floored_rwa_eur / 1e9, color=ORANGE, alpha=0.22, lw=0, step=None)
    ax.plot(x, f.sa_rwa_eur / 1e9, color=NEUTRAL, lw=2); ax.plot(x, f.floor_rwa_eur / 1e9, color=ORANGE, lw=2)
    ax.plot(x, f.irb_rwa_eur / 1e9, color=BLUE, lw=2)
    e = len(f) - 1
    ax.text(e + 0.15, f.sa_rwa_eur.iloc[-1] / 1e9, "Standardised RWA", va="center", fontsize=9, color=INK)
    ax.text(e + 0.15, f.floor_rwa_eur.iloc[-1] / 1e9, "Output floor\n(floor % x standardised)", va="center", fontsize=9, color=INK)
    ax.text(e + 0.15, f.irb_rwa_eur.iloc[-1] / 1e9, "Internal-model RWA\n(simulated)", va="center", fontsize=9, color=INK)
    ax.annotate("Floor steps from 60% to 65%\non 1 January 2026:\nadd-on rises from EUR 2.3bn to 6.2bn", (2, f.floor_rwa_eur.iloc[2] / 1e9), xytext=(2.5, 58),
                fontsize=8.5, color=INK2, arrowprops=dict(arrowstyle="-", color=AXIS))
    ax.annotate("March downgrade wave lifts\ninternal-model RWA, not standardised:\nadd-on shrinks", (4, f.irb_rwa_eur.iloc[4] / 1e9), xytext=(4.4, 36.2),
                fontsize=8.5, color=INK2, arrowprops=dict(arrowstyle="-", color=AXIS))
    ax.set_xticks(list(x), lab, fontsize=8.5); ax.set_xlim(-0.3, e + 3.4); ax.set_ylim(33, 90); ax.set_ylabel("EUR bn (axis truncated)")
    _title(fig, "The output floor binds all year; the shaded gap is the RWA it adds",
           "Floored RWA = max(internal-model RWA, floor % x standardised RWA), RBC20.4 with RBC90.1 phase-in.")
    fig.savefig(IMG / "p1_output_floor.png"); plt.close(fig)


def recon():
    by = pd.read_csv(OUT / "recon" / "evaluation_by_type.csv")
    tol = pd.read_csv(OUT / "recon" / "evaluation_tolerance_sensitivity.csv")
    by["label"] = by.error_type.str.replace("_", " ").str.title().str.replace("Gl", "GL").str.replace("Fx", "FX") + ": " + by.sub_type.str.replace("_", " ")
    by = by.sort_values("detection_pct")
    fig, (a, b, c) = plt.subplots(1, 3, figsize=(13, 4.6), gridspec_kw={"width_ratios": [1.5, 1, 1]})
    a.barh(by.label, by.detection_pct, color=BLUE, height=0.62)
    for y, (v, n) in enumerate(zip(by.detection_pct, by.planted)):
        a.text(v + 0.05, y, f"{v:.1f}%  (n={n:,})", va="center", fontsize=8)
    a.set_xlim(92, 101.8); a.grid(axis="x"); a.grid(axis="y", visible=False); a.set_xlabel("Planted errors detected, % (axis starts at 92)")
    a.set_title("Detection by planted error type", loc="left", fontsize=10)
    xs = range(len(tol)); labs = [f"{t:,g}" for t in tol.tolerance_eur]
    b.bar(xs, tol.detection_pct, color=BLUE, width=0.62)
    for i, v in enumerate(tol.detection_pct):
        b.text(i, v + 1, f"{v:.1f}%", ha="center", fontsize=8.5)
    b.set_xticks(list(xs), labs, fontsize=8); b.set_ylim(0, 110); b.set_title("Detection by tolerance", loc="left", fontsize=10); b.set_xlabel("Contract-level tolerance, EUR")
    c.bar(xs, tol.false_positives / 1000, color=ORANGE, width=0.62)
    for i, v in enumerate(tol.false_positives):
        c.text(i, v / 1000 + 2, f"{v:,}", ha="center", fontsize=8.5)
    c.set_xticks(list(xs), labs, fontsize=8); c.set_title("False positives by tolerance (thousands)", loc="left", fontsize=10); c.set_xlabel("Contract-level tolerance, EUR")
    _title(fig, "99.1% of planted errors found with no false positives at the EUR 1 tolerance",
           "Scored against 32,462 planted error instances. Tighter than EUR 1 flags rounding noise; looser lets real errors through.")
    fig.tight_layout(); fig.savefig(IMG / "p2_detection.png"); plt.close(fig)


def main() -> None:
    IMG.mkdir(parents=True, exist_ok=True)
    if DB_PATH.exists():
        con = duckdb.connect(str(DB_PATH), read_only=True)
        if con.execute("SELECT 1 FROM information_schema.tables WHERE table_name = 'rwa_movement'").fetchone():
            waterfall(con); drivers(con); floor(con)
        con.close()
    if (OUT / "recon" / "evaluation_by_type.csv").exists():
        recon()
    print("charts written to", IMG.relative_to(ROOT))


if __name__ == "__main__":
    main()
