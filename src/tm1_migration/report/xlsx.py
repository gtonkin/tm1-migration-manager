"""Package report in Excel: one sheet of items, one of findings, one of history."""

from __future__ import annotations

from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from ..compare.workflow import last_updated
from ..packages.store import Package

FILLS = {"New": "DCFCE7", "Differs": "FEF3C7", "Blocker": "FECACA", "Error": "FECACA", "Same": "F3F4F6"}


def write_package_report(pkg: Package, path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "Items"
    ws.append([f"Package: {pkg.name}"])
    ws.append([f"Source: {pkg.source.conn} / {pkg.source.database}   Target: {pkg.target.conn} / {pkg.target.database}"])
    ws.append([])
    head = ["Depth", "Type", "Name", "Link", "Status", "Deploy action", "+ lines", "- lines", "Source updated", "Target updated",
            "Findings", "Note", "Added", "Reason"]
    ws.append(head)
    for c in ws[4]:
        c.font = Font(bold=True)
    for depth, it, link in pkg.dependency_tree():
        ws.append([depth, it.r.type_label, ("  " * depth) + it.r.label, link, it.status, it.action, it.plus,
                   it.minus,
                   last_updated(it.source_meta), last_updated(it.target_meta), "; ".join(f["text"] for f in it.findings),
                   it.note, it.added, it.reason])
        fill = FILLS.get(it.status)
        if fill:
            ws.cell(ws.max_row, 5).fill = PatternFill("solid", fgColor=fill)
    widths = [7, 12, 48, 16, 12, 14, 9, 9, 20, 20, 60, 30, 20, 12]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A5"
    ws2 = wb.create_sheet("By type")
    ws2.append(["Type", "Name", "Status", "Deploy action", "+ lines", "- lines", "Findings"])
    for c in ws2[1]:
        c.font = Font(bold=True)
    for _typ, items in pkg.by_type().items():
        for it in items:
            ws2.append([it.r.type_label, it.r.label, it.status, it.action, it.plus, it.minus,
                        "; ".join(f["text"] for f in it.findings)])
    for i, w in enumerate([12, 48, 12, 14, 9, 9, 60], 1):
        ws2.column_dimensions[get_column_letter(i)].width = w
    ws4 = wb.create_sheet("Findings")
    ws4.append(["Type", "Name", "Status", "Deploy action", "Level", "Area", "Finding"])
    for c in ws4[1]:
        c.font = Font(bold=True)
    for _depth, it, _link in pkg.dependency_tree():
        for f in it.findings:
            text = f.get("text", "")
            area = "v11 to v12" if text.startswith("v12:") else ""
            ws4.append([it.r.type_label, it.r.label, it.status, it.action, f.get("level", ""), area, text])
    for i, w in enumerate([12, 48, 12, 14, 10, 12, 100], 1):
        ws4.column_dimensions[get_column_letter(i)].width = w
    ws4.auto_filter.ref = f"A1:G{max(ws4.max_row, 1)}"
    ws4.freeze_panes = "A2"
    ws3 = wb.create_sheet("History")
    ws3.append(["When (UTC)", "Event", "Detail"])
    for h in pkg.history:
        ws3.append([h.get("at"), h.get("event"), h.get("detail", "")])
    wb.save(path)
    return path
