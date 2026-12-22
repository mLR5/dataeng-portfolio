"""The Power BI project (powerbi/) must follow the Gold contract: no Spark needed."""
import json
from pathlib import Path
import re

import gold_dashboard as gold

PROJECT = Path(__file__).resolve().parents[2] / "powerbi"
TABLES = PROJECT / "WeatherAPI.SemanticModel" / "definition" / "tables"
PAGES = PROJECT / "WeatherAPI.Report" / "definition" / "pages"


def _model():
    """{table: (gold source or None, {columns}, {measures}, native columns, text)}"""
    result = {}
    for path in TABLES.glob("*.tmdl"):
        text = path.read_text(encoding="utf-8")
        name = re.search(r"^table (.+)$", text, re.M).group(1).strip("'")
        members = {kind: {m.strip("'").replace("''", "'") for m in re.findall(
            rf"^\t{kind} ('(?:[^']|'')+'|\w+)", text, re.M)} for kind in ("column", "measure")}
        source = re.search(r'Gold\{\[Name = "(\w+)"\]\}', text)
        native = re.search(r"Table\.SelectColumns\(\w+, \{(.*?)\}\)", text)
        result[name] = (source and source.group(1), members["column"], members["measure"],
                        set(re.findall(r'"(\w+)"', native.group(1))) if native else set(), text)
    return result


def test_model_reads_only_columns_published_by_gold():
    schemas = {**gold.GOLD_SCHEMAS, **gold.DASHBOARD_SCHEMAS}
    views = gold.gold_dashboard_view_queries("catalog.gold")
    sources = {name: entry for name, entry in _model().items() if entry[0]}
    assert len(sources) == 12
    for name, (source, _, _, native, _) in sources.items():
        if source in views:
            final_select = views[source].rsplit("\nSELECT ", 1)[1].split("\nFROM ", 1)[0]
            published = set(re.findall(r"(?:AS |\.)`?(\w+)`?(?=,|\s*$)", final_select, re.M)) | {"as_of_utc"}
        else:
            published = set(schemas[source].fieldNames())
        assert native and native <= published, (name, native - published)


def test_every_reference_of_the_report_and_of_dax_exists():
    model = _model()
    measures = [m for _, _, names, _, _ in model.values() for m in names]
    assert len(measures) == len(set(measures))
    for name, (_, columns, names, _, text) in model.items():
        assert not {c.lower() for c in columns} & {m.lower() for m in names}, name
        for table, member in re.findall(r"'([^'\n]+)'\[([^\]\n]+)\]", text):
            assert member in model[table][1], (name, table, member)

    def references(node):
        if isinstance(node, dict):
            for kind, index in (("Column", 1), ("Measure", 2)):
                if kind in node:
                    entity = node[kind]["Expression"]["SourceRef"]["Entity"]
                    assert node[kind]["Property"] in model[entity][index], node
                    yield entity
            for value in node.values():
                yield from references(value)
        elif isinstance(node, list):
            for value in node:
                yield from references(value)
    visuals = list(PAGES.glob("*/visuals/*/visual.json"))
    assert len(visuals) > 40
    assert sum(1 for path in visuals for _ in references(json.loads(path.read_text(encoding="utf-8")))) > 100


def test_project_holds_no_connection_value():
    text = (TABLES.parent / "expressions.tmdl").read_text(encoding="utf-8")
    assert text.count("A_RENSEIGNER") == 3
    assert not re.search(r"adb-\d+", text)
