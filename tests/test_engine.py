"""Compare engine details found in live use."""

from tm1_migration.compare import engine
from tm1_migration.ui.diff import diff_html


def hier(values, elements=None):
    return {"Hierarchies": {"Sales Measures": {
        "Attributes": {"Format": "String", "Allow User Input": "Numeric"},
        "Elements": elements or {e: "Numeric" for e in values}, "Edges": {}, "AttributeValues": values}}}


def test_attribute_values_match_on_names_with_spaces():
    vals = {"Gross Margin": {"Format": "#,##0.00", "Allow User Input": 1}}
    tgt = {"gross margin": {"Format": "#,##0.00", "allowuserinput": 1.0}}
    assert engine.dimension_diff(hier(vals), hier(tgt, {"Gross Margin": "Numeric"})) == []


def test_attribute_value_difference_shows_both_sides():
    rows = engine.dimension_diff(hier({"Sales Revenue": {"Allow User Input": 1}}),
                                 hier({"Sales Revenue": {"Allow User Input": 0}}))
    assert rows == [{"hierarchy": "Sales Measures", "item": "Sales Revenue . Allow User Input",
                     "change": "Attribute value", "source": 1, "target": 0}]


def test_diff_html_marks_added_and_removed_lines_and_escapes():
    rows = engine.side_by_side("a\n<b>\nc", "a\nx\nc", None)
    out = diff_html(rows, "Target", "Source")
    assert "<b>" not in out.split("</style>", 1)[1] and "&lt;b&gt;" in out
    assert "class='replace'" in out or ("class='insert'" in out and "class='delete'" in out)
    assert "color: #15803d" in out and "color: #b91c1c" in out
