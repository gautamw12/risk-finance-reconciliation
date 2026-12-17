"""Generate a Power BI Project (PBIP) for the RWA engine: semantic model + four report pages.

A PBIP is Power BI's text-based project format. Power BI Desktop opens the .pbip
file directly, and File > Save as writes a normal .pbix. Building it from code keeps
the model, the DAX measures and the page layout under version control.

  RWA_Movement.pbip            full report (4 pages)
  RWA_Model_Only.pbip          same semantic model with one blank page: a fallback if
                               your Desktop version rejects a visual definition
  measures.dax                 every measure, for reading or pasting

The model imports the CSVs written by export_powerbi.py. After opening, set the
DataFolder parameter (Transform data > Edit parameters) to your out/powerbi folder.

Usage: python -m p1_rwa_engine.powerbi.build_pbip
"""
from __future__ import annotations

import json
import shutil
import uuid
from pathlib import Path

import pandas as pd

from common.config import OUT

HERE = Path(__file__).parent
PBIP_DIR = HERE / "pbip"
CSV_DIR = OUT / "powerbi"
SCHEMA = "https://developer.microsoft.com/json-schemas/fabric"
NS = uuid.UUID("7d2a7c0e-5b1f-4a57-9b0e-6a7f0c5b2e11")


def guid(name: str) -> str:
    """Stable identifiers, so regenerating the project produces no spurious diffs."""
    return str(uuid.uuid5(NS, name))


# ---------------------------------------------------------------------------------
# Semantic model
# ---------------------------------------------------------------------------------
TABLES = ["dim_date", "dim_product", "dim_entity", "dim_exposure_class", "dim_bridge_step", "fact_rwa",
          "fact_rwa_movement", "fact_rwa_bridge", "fact_output_floor", "fact_output_floor_class",
          "fact_rw_basis", "fact_top_movers"]
SORT_BY = {("dim_date", "month_label"): "month_sort", ("dim_bridge_step", "step"): "step_sort",
           ("dim_exposure_class", "class_name"): "class_sort"}
RELATIONSHIPS = [
    ("fact_rwa", ["period_end", "entity", "product_code", "reporting_class"]),
    ("fact_rwa_movement", ["period_end", "entity", "product_code", "reporting_class", "step"]),
    ("fact_rwa_bridge", ["period_end", "entity", "product_code", "reporting_class", "step"]),
    ("fact_output_floor", ["period_end"]),
    ("fact_output_floor_class", ["period_end", "entity", "reporting_class"]),
    ("fact_rw_basis", ["period_end", "reporting_class"]),
    ("fact_top_movers", ["period_end", "entity", "product_code", "reporting_class", "step"]),
]
KEY_TO_DIM = {"period_end": "dim_date", "entity": "dim_entity", "product_code": "dim_product",
              "reporting_class": "dim_exposure_class", "step": "dim_bridge_step"}

EUR = "#,0"
PCT = "0.0%"
# (home table, name, DAX, format, description)
MEASURES = [
    ("fact_rwa", "SA RWA", "SUM ( fact_rwa[sa_rwa_eur] )", EUR, "Standardised approach risk-weighted assets, EUR."),
    ("fact_rwa", "IRB RWA", "SUM ( fact_rwa[irb_rwa_eur] )", EUR, "Simulated internal-model risk-weighted assets, EUR."),
    ("fact_rwa", "EAD", "SUM ( fact_rwa[ead_eur] )", EUR, "Exposure at default after credit conversion factors and collateral, EUR."),
    ("fact_rwa", "Loans", "SUM ( fact_rwa[loan_count] )", "#,0", "Number of loans."),
    ("fact_rwa", "Average risk weight", "DIVIDE ( [SA RWA], [EAD] )", PCT, "SA RWA divided by EAD."),
    ("fact_rwa", "SA RWA (latest)", "CALCULATE ( [SA RWA], LASTDATE ( dim_date[period_end] ) )", EUR,
     "SA RWA at the last month-end in the current filter context."),
    ("fact_rwa", "IRB RWA (latest)", "CALCULATE ( [IRB RWA], LASTDATE ( dim_date[period_end] ) )", EUR, "IRB RWA at the last month-end in context."),
    ("fact_rwa", "EAD (latest)", "CALCULATE ( [EAD], LASTDATE ( dim_date[period_end] ) )", EUR, "EAD at the last month-end in context."),
    ("fact_rwa", "Loans (latest)", "CALCULATE ( [Loans], LASTDATE ( dim_date[period_end] ) )", "#,0", "Loans at the last month-end in context."),
    ("fact_rwa", "Average risk weight (latest)", "DIVIDE ( [SA RWA (latest)], [EAD (latest)] )", PCT, "Average risk weight at the last month-end in context."),
    ("fact_rwa", "IRB to SA ratio", "DIVIDE ( [IRB RWA (latest)], [SA RWA (latest)] )", PCT,
     "Below the floor percentage means the output floor binds."),
    ("fact_rwa", "Floor %", "CALCULATE ( MAX ( dim_date[floor_pct] ), LASTDATE ( dim_date[period_end] ) )", PCT,
     "Output floor calibration in force at the month-end (RBC90.1 phase-in)."),
    ("fact_rwa", "Output floor RWA", "[Floor %] * [SA RWA (latest)]", EUR, "Floor percentage times SA RWA."),
    ("fact_rwa", "Floor add-on", "MAX ( 0, [Output floor RWA] - [IRB RWA (latest)] )", EUR,
     "RWA added by the output floor. Responds to slicers, so it shows the floor at any sub-portfolio level."),
    ("fact_rwa", "Floored RWA", "MAX ( [IRB RWA (latest)], [Output floor RWA] )", EUR, "max(IRB RWA, floor % x SA RWA), RBC20.4."),
    ("fact_rwa", "Floored RWA (72.5% fully loaded)", "MAX ( [IRB RWA (latest)], 0.725 * [SA RWA (latest)] )", EUR,
     "What the floor would require at its final 72.5% calibration."),
    ("fact_rwa", "Floor add-on (72.5% fully loaded)", "[Floored RWA (72.5% fully loaded)] - [IRB RWA (latest)]", EUR,
     "Add-on at the final 72.5% calibration."),
    ("fact_rwa_bridge", "Bridge amount", "SUM ( fact_rwa_bridge[amount_eur] )", EUR,
     "Opening RWA plus each movement driver. Its total over all steps is the closing RWA of the selected month."),
    ("fact_rwa_bridge", "Opening RWA", "CALCULATE ( [Bridge amount], dim_bridge_step[step] = \"Opening RWA\" )", EUR, "RWA at the prior month-end."),
    ("fact_rwa_movement", "RWA change", "SUM ( fact_rwa_movement[rwa_change_eur] )", EUR, "Month-on-month change in SA RWA attributed to a driver."),
    ("fact_rwa_movement", "EAD change", "SUM ( fact_rwa_movement[ead_change_eur] )", EUR, "Month-on-month change in EAD attributed to a driver."),
    ("fact_rwa_movement", "Loans affected", "SUM ( fact_rwa_movement[loan_count] )", "#,0", "Loans contributing to the driver."),
    ("fact_rwa_movement", "RWA change % of opening", "DIVIDE ( [RWA change], CALCULATE ( [Opening RWA], ALL ( dim_bridge_step ) ) )", "0.00%",
     "Driver as a share of opening RWA."),
    ("fact_rwa_movement", "Movement check", "CALCULATE ( [Bridge amount], ALL ( dim_bridge_step ) ) - [SA RWA]", "#,0.00",
     "Control: opening plus all drivers minus closing RWA. Zero for any single month after November 2025."),
    ("fact_output_floor_class", "Floor add-on allocated",
     "CALCULATE ( SUM ( fact_output_floor_class[floor_add_on_allocated_eur] ), LASTDATE ( dim_date[period_end] ) )", EUR,
     "Bank-level floor add-on allocated to exposure classes in proportion to each class's shortfall."),
    ("fact_rw_basis", "Basis EAD", "CALCULATE ( SUM ( fact_rw_basis[ead_eur] ), LASTDATE ( dim_date[period_end] ) )", EUR, "EAD by Basel paragraph."),
    ("fact_rw_basis", "Basis RWA", "CALCULATE ( SUM ( fact_rw_basis[sa_rwa_eur] ), LASTDATE ( dim_date[period_end] ) )", EUR, "SA RWA by Basel paragraph."),
    ("fact_rw_basis", "Basis loans", "CALCULATE ( SUM ( fact_rw_basis[loan_count] ), LASTDATE ( dim_date[period_end] ) )", "#,0", "Loans by Basel paragraph."),
    ("fact_top_movers", "Mover RWA change", "SUM ( fact_top_movers[rwa_change_eur] )", EUR, "RWA change of an individual loan."),
]


def _col_type(series: pd.Series, name: str) -> tuple[str, str]:
    """(tabular dataType, Power Query type) for a CSV column."""
    if name == "period_end":
        return "dateTime", "type date"
    if series.dtype == bool:
        return "boolean", "type logical"
    if pd.api.types.is_integer_dtype(series):
        return "int64", "Int64.Type"
    if pd.api.types.is_float_dtype(series):
        return "double", "type number"
    return "string", "type text"


def build_model() -> dict:
    tables = []
    for t in TABLES:
        df = pd.read_csv(CSV_DIR / f"{t}.csv", nrows=2000)
        cols, m_types = [], []
        for c in df.columns:
            dtype, mtype = _col_type(df[c], c)
            col = {"name": c, "dataType": dtype, "sourceColumn": c, "summarizeBy": "none", "lineageTag": guid(f"{t}.{c}")}
            if dtype == "dateTime":
                col["formatString"] = "Short Date"
                col["annotations"] = [{"name": "UnderlyingDateTimeDataType", "value": "Date"}]
            if (t, c) in SORT_BY:
                col["sortByColumn"] = SORT_BY[(t, c)]
            if c.endswith("_sort"):
                col["isHidden"] = True
            cols.append(col)
            m_types.append(f'{{"{c}", {mtype}}}')
        m = ["let",
             f'    Source = Csv.Document(File.Contents(DataFolder & "\\{t}.csv"), [Delimiter = ",", Encoding = 65001, QuoteStyle = QuoteStyle.Csv]),',
             "    Promoted = Table.PromoteHeaders(Source, [PromoteAllScalars = true]),",
             f'    Typed = Table.TransformColumnTypes(Promoted, {{{", ".join(m_types)}}}, "en-US")',
             "in",
             "    Typed"]
        table = {"name": t, "lineageTag": guid(t), "columns": cols,
                 "partitions": [{"name": t, "mode": "import", "source": {"type": "m", "expression": m}}]}
        ms = [{"name": n, "expression": dax, "formatString": fmt, "description": desc, "lineageTag": guid(f"m.{n}")}
              for home, n, dax, fmt, desc in MEASURES if home == t]
        if ms:
            table["measures"] = ms
        tables.append(table)
    rels = [{"name": guid(f"rel.{fact}.{k}"), "fromTable": fact, "fromColumn": k, "toTable": KEY_TO_DIM[k], "toColumn": k}
            for fact, keys in RELATIONSHIPS for k in keys]
    return {
        "compatibilityLevel": 1567,
        "model": {
            "culture": "en-US",
            "sourceQueryCulture": "en-US",
            "defaultPowerBIDataSourceVersion": "powerBI_V3",
            "dataAccessOptions": {"legacyRedirects": True, "returnErrorValuesAsNull": True},
            "tables": tables,
            "relationships": rels,
            "expressions": [{
                "name": "DataFolder", "kind": "m", "lineageTag": guid("DataFolder"),
                "expression": '"C:\\basel-risk-portfolio\\out\\powerbi" meta [IsParameterQuery = true, Type = "Text", IsParameterQueryRequired = true]',
                "annotations": [{"name": "PBI_ResultType", "value": "Text"}],
            }],
            "annotations": [{"name": "__PBI_TimeIntelligenceEnabled", "value": "0"},
                            {"name": "PBI_QueryOrder", "value": json.dumps(["DataFolder"] + TABLES)}],
        },
    }


# ---------------------------------------------------------------------------------
# Report (PBIR)
# ---------------------------------------------------------------------------------
def col(table: str, column: str) -> dict:
    return {"field": {"Column": {"Expression": {"SourceRef": {"Entity": table}}, "Property": column}},
            "queryRef": f"{table}.{column}", "nativeQueryRef": column}


def mea(name: str) -> dict:
    home = next(h for h, n, *_ in MEASURES if n == name)
    return {"field": {"Measure": {"Expression": {"SourceRef": {"Entity": home}}, "Property": name}},
            "queryRef": f"{home}.{name}", "nativeQueryRef": name}


def lit(value) -> dict:
    if isinstance(value, bool):
        return {"expr": {"Literal": {"Value": "true" if value else "false"}}}
    if isinstance(value, (int, float)):
        return {"expr": {"Literal": {"Value": f"{value}D"}}}
    return {"expr": {"Literal": {"Value": "'" + str(value).replace("'", "''") + "'"}}}


def visual(name, vtype, x, y, w, h, roles: dict, title=None, sort=None, objects=None, z=0) -> dict:
    v = {"visualType": vtype,
         "query": {"queryState": {r: {"projections": p} for r, p in roles.items()}},
         "drillFilterOtherVisuals": True}
    if sort:
        field, direction = sort
        v["query"]["sortDefinition"] = {"sort": [{"field": field["field"], "direction": direction}], "isDefaultSort": False}
    if objects:
        v["objects"] = objects
    if title:
        v["visualContainerObjects"] = {"title": [{"properties": {"show": lit(True), "text": lit(title)}}]}
    return {"$schema": f"{SCHEMA}/item/report/definition/visualContainer/1.0.0/schema.json", "name": name,
            "position": {"x": x, "y": y, "z": z, "width": w, "height": h, "tabOrder": z}, "visual": v}


def slicer(name, x, y, w, h, field, title, single=False):
    objs = {"data": [{"properties": {"mode": lit("Dropdown")}}]}
    if single:
        objs["selection"] = [{"properties": {"strictSingleSelect": lit(True)}}]
    return visual(name, "slicer", x, y, w, h, {"Values": [field]}, title=title, objects=objs)


def card(name, x, y, w, h, measure, title):
    return visual(name, "card", x, y, w, h, {"Values": [mea(measure)]}, title=title)


MONTH = col("dim_date", "month_label")
PAGES = [
    ("overview", "RWA overview", [
        slicer("ov_slicer_entity", 20, 16, 200, 78, col("dim_entity", "entity_name"), "Entity"),
        slicer("ov_slicer_segment", 232, 16, 200, 78, col("dim_product", "segment_name"), "Segment"),
        card("ov_card_rwa", 452, 16, 196, 78, "SA RWA (latest)", "SA RWA, latest month-end (EUR)"),
        card("ov_card_ead", 656, 16, 196, 78, "EAD (latest)", "Exposure at default (EUR)"),
        card("ov_card_rw", 860, 16, 196, 78, "Average risk weight (latest)", "Average risk weight"),
        card("ov_card_loans", 1064, 16, 196, 78, "Loans (latest)", "Loans"),
        visual("ov_line_rwa", "lineChart", 20, 106, 620, 290, {"Category": [MONTH], "Y": [mea("SA RWA"), mea("IRB RWA")]},
               title="Standardised and internal-model RWA by month-end (EUR)", sort=(MONTH, "Ascending")),
        visual("ov_bar_class", "clusteredBarChart", 652, 106, 608, 290,
               {"Category": [col("dim_exposure_class", "class_name")], "Y": [mea("SA RWA (latest)")]},
               title="SA RWA by exposure class, latest month-end (EUR)"),
        visual("ov_matrix", "pivotTable", 20, 408, 1240, 296,
               {"Rows": [col("dim_product", "segment_name"), col("dim_product", "product_name")],
                "Values": [mea("Loans (latest)"), mea("EAD (latest)"), mea("SA RWA (latest)"),
                           mea("Average risk weight (latest)"), mea("IRB RWA (latest)")]},
               title="Portfolio by segment and product, latest month-end"),
    ]),
    ("movement", "RWA movement", [
        slicer("mv_slicer_month", 20, 16, 220, 78, MONTH, "Month (pick one)", single=True),
        slicer("mv_slicer_entity", 252, 16, 200, 78, col("dim_entity", "entity_name"), "Entity"),
        slicer("mv_slicer_segment", 464, 16, 200, 78, col("dim_product", "segment_name"), "Segment"),
        card("mv_card_open", 684, 16, 186, 78, "Opening RWA", "Opening RWA (EUR)"),
        card("mv_card_close", 878, 16, 186, 78, "SA RWA (latest)", "Closing RWA (EUR)"),
        card("mv_card_check", 1072, 16, 188, 78, "Movement check", "Unexplained (should be 0)"),
        visual("mv_waterfall", "waterfallChart", 20, 106, 800, 320,
               {"Category": [col("dim_bridge_step", "step")], "Y": [mea("Bridge amount")]},
               title="RWA bridge for the selected month: opening, drivers, closing (EUR)",
               sort=(col("dim_bridge_step", "step"), "Ascending")),
        visual("mv_stack", "columnChart", 832, 106, 428, 320,
               {"Category": [MONTH], "Series": [col("dim_bridge_step", "step")], "Y": [mea("RWA change")]},
               title="Drivers by month (clear the month slicer to compare)", sort=(MONTH, "Ascending")),
        visual("mv_matrix", "pivotTable", 20, 438, 560, 266,
               {"Rows": [col("dim_bridge_step", "step")], "Columns": [col("dim_product", "segment_name")],
                "Values": [mea("RWA change")]}, title="Driver by segment (EUR)"),
        visual("mv_top", "tableEx", 592, 438, 668, 266,
               {"Values": [col("fact_top_movers", "loan_id"), col("fact_top_movers", "step"),
                           col("fact_top_movers", "product_code"), col("fact_top_movers", "rw_basis_prior"),
                           col("fact_top_movers", "rw_basis_current"), mea("Mover RWA change")]},
               title="Largest single-loan movers and the Basel rule that changed"),
    ]),
    ("floor", "Output floor", [
        slicer("fl_slicer_entity", 20, 16, 200, 78, col("dim_entity", "entity_name"), "Entity"),
        card("fl_card_pct", 240, 16, 196, 78, "Floor %", "Floor calibration in force"),
        card("fl_card_ratio", 444, 16, 196, 78, "IRB to SA ratio", "IRB RWA as % of SA RWA"),
        card("fl_card_addon", 648, 16, 196, 78, "Floor add-on", "Floor add-on (EUR)"),
        card("fl_card_floored", 852, 16, 196, 78, "Floored RWA", "Floored RWA (EUR)"),
        card("fl_card_full", 1056, 16, 204, 78, "Floor add-on (72.5% fully loaded)", "Add-on at 72.5% (EUR)"),
        visual("fl_line", "lineChart", 20, 106, 760, 300,
               {"Category": [MONTH], "Y": [mea("SA RWA (latest)"), mea("IRB RWA (latest)"), mea("Output floor RWA"), mea("Floored RWA")]},
               title="Internal-model RWA against the output floor (EUR)", sort=(MONTH, "Ascending")),
        visual("fl_addon", "clusteredColumnChart", 792, 106, 468, 300,
               {"Category": [MONTH], "Y": [mea("Floor add-on"), mea("Floor add-on (72.5% fully loaded)")]},
               title="Floor add-on: phase-in vs fully loaded (EUR)", sort=(MONTH, "Ascending")),
        visual("fl_class", "clusteredBarChart", 20, 418, 620, 286,
               {"Category": [col("dim_exposure_class", "class_name")], "Y": [mea("Floor add-on allocated")]},
               title="Where the add-on comes from, latest month-end (EUR)"),
        visual("fl_matrix", "pivotTable", 652, 418, 608, 286,
               {"Rows": [col("dim_exposure_class", "class_name")],
                "Values": [mea("SA RWA (latest)"), mea("IRB RWA (latest)"), mea("IRB to SA ratio"), mea("Floor add-on allocated")]},
               title="IRB against SA by exposure class"),
    ]),
    ("basis", "Risk weight basis", [
        slicer("rb_slicer_month", 20, 16, 220, 78, MONTH, "Month (pick one)", single=True),
        slicer("rb_slicer_class", 252, 16, 300, 78, col("dim_exposure_class", "class_name"), "Exposure class"),
        visual("rb_table", "tableEx", 20, 106, 1240, 598,
               {"Values": [col("fact_rw_basis", "rw_basis"), col("fact_rw_basis", "risk_weight"), mea("Basis loans"),
                           mea("Basis EAD"), mea("Basis RWA")]},
               title="Every euro of RWA traced to the Basel paragraph that produced its risk weight"),
    ]),
]


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")


def write_report(folder: Path, display: str, model_folder: str, pages) -> None:
    write_json(folder / ".platform", {
        "$schema": f"{SCHEMA}/gitIntegration/platformProperties/2.0.0/schema.json",
        "metadata": {"type": "Report", "displayName": display},
        "config": {"version": "2.0", "logicalId": guid(f"report.{display}")}})
    write_json(folder / "definition.pbir", {
        "$schema": f"{SCHEMA}/item/report/definitionProperties/1.0.0/schema.json",
        "version": "4.0", "datasetReference": {"byPath": {"path": f"../{model_folder}"}}})
    d = folder / "definition"
    write_json(d / "version.json", {"$schema": f"{SCHEMA}/item/report/definition/versionMetadata/1.0.0/schema.json", "version": "1.0.0"})
    write_json(d / "report.json", {"$schema": f"{SCHEMA}/item/report/definition/report/1.0.0/schema.json",
                                   "themeCollection": {}, "layoutOptimization": "None"})
    write_json(d / "pages" / "pages.json", {
        "$schema": f"{SCHEMA}/item/report/definition/pagesMetadata/1.0.0/schema.json",
        "pageOrder": [p[0] for p in pages], "activePageName": pages[0][0]})
    for name, display_name, visuals in pages:
        write_json(d / "pages" / name / "page.json", {
            "$schema": f"{SCHEMA}/item/report/definition/page/1.0.0/schema.json",
            "name": name, "displayName": display_name, "displayOption": "FitToPage", "height": 720, "width": 1280})
        for z, v in enumerate(visuals):
            v["position"]["z"] = z * 1000
            v["position"]["tabOrder"] = z * 1000
            write_json(d / "pages" / name / "visuals" / v["name"] / "visual.json", v)


def main() -> None:
    if PBIP_DIR.exists():
        shutil.rmtree(PBIP_DIR)
    model_folder = "RWA_Movement.SemanticModel"
    sm = PBIP_DIR / model_folder
    write_json(sm / ".platform", {
        "$schema": f"{SCHEMA}/gitIntegration/platformProperties/2.0.0/schema.json",
        "metadata": {"type": "SemanticModel", "displayName": "RWA_Movement"},
        "config": {"version": "2.0", "logicalId": guid("semantic-model")}})
    write_json(sm / "definition.pbism", {"version": "1.0", "settings": {}})
    write_json(sm / "model.bim", build_model())
    for stem, pages in (("RWA_Movement", PAGES), ("RWA_Model_Only", [("blank", "Start here", [])])):
        write_report(PBIP_DIR / f"{stem}.Report", stem, model_folder, pages)
        write_json(PBIP_DIR / f"{stem}.pbip", {
            "$schema": f"{SCHEMA}/pbip/pbipProperties/1.0.0/schema.json", "version": "1.0",
            "artifacts": [{"report": {"path": f"{stem}.Report"}}], "settings": {"enableAutoRecovery": True}})
    lines = ["// DAX measures of the RWA_Movement semantic model (generated by build_pbip.py)", ""]
    for home, n, dax, fmt, desc in MEASURES:
        lines += [f"// {desc}", f"// table: {home}   format: {fmt}", f"[{n}] =", f"    {dax}", ""]
    (HERE / "measures.dax").write_text("\n".join(lines), encoding="utf-8")
    n_vis = sum(len(p[2]) for p in PAGES)
    print(f"wrote {PBIP_DIR.relative_to(HERE.parents[1])}: {len(TABLES)} tables, {len(MEASURES)} measures, "
          f"{len(PAGES)} pages, {n_vis} visuals")


if __name__ == "__main__":
    main()
