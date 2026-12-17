"""The Power BI project is generated text, so check it is internally consistent:
every column and measure a visual, relationship or DAX expression names must exist."""
import json
import re

import pytest

from p1_rwa_engine.powerbi.build_pbip import MEASURES, PBIP_DIR

MODEL = PBIP_DIR / "RWA_Movement.SemanticModel" / "model.bim"


@pytest.fixture(scope="module")
def model():
    if not MODEL.exists():
        pytest.skip("run `make export` first")
    return json.loads(MODEL.read_text())["model"]


def test_relationships_and_sort_columns_exist(model):
    cols = {(t["name"], c["name"]) for t in model["tables"] for c in t["columns"]}
    for r in model["relationships"]:
        assert (r["fromTable"], r["fromColumn"]) in cols and (r["toTable"], r["toColumn"]) in cols
    for t in model["tables"]:
        for c in t["columns"]:
            if "sortByColumn" in c:
                assert (t["name"], c["sortByColumn"]) in cols


def test_dax_references_resolve(model):
    cols = {f"{t['name']}[{c['name']}]" for t in model["tables"] for c in t["columns"]}
    names = {m[1] for m in MEASURES}
    for _, name, dax, *_ in MEASURES:
        for ref in re.findall(r"([A-Za-z_]+\[[^\]]+\])", dax):
            assert ref in cols, f"{name}: unknown column {ref}"
        for ref in re.findall(r"(?<![A-Za-z_])\[([^\]]+)\]", dax):
            assert ref in names, f"{name}: unknown measure [{ref}]"
        assert dax.count("(") == dax.count(")")


def test_every_visual_field_exists_in_the_model(model):
    cols = {(t["name"], c["name"]) for t in model["tables"] for c in t["columns"]}
    meas = {(t["name"], m["name"]) for t in model["tables"] for m in t.get("measures", [])}
    visuals = list((PBIP_DIR / "RWA_Movement.Report").rglob("visual.json"))
    assert len(visuals) == 32
    for f in visuals:
        v = json.loads(f.read_text())["visual"]
        for role in v["query"]["queryState"].values():
            for p in role["projections"]:
                kind, body = next(iter(p["field"].items()))
                key = (body["Expression"]["SourceRef"]["Entity"], body["Property"])
                assert key in (cols if kind == "Column" else meas), f"{f.parent.name}: {key}"
