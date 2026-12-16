"""The diff dialog: Target on the left, Source on the right. Rules and TI as text, dimensions as element changes."""

from __future__ import annotations

import html
from typing import Any

from nicegui import ui

from ..compare import engine
from ..compare.workflow import last_updated
from ..tm1.objects import Ref

CSS = """
<style>
.mm-diff {font-family: Consolas, 'Cascadia Mono', monospace; font-size: 12px; border-collapse: collapse; width: 100%;
  table-layout: fixed}
.mm-diff td {padding: 0 6px; white-space: pre-wrap; word-break: break-all; vertical-align: top}
.mm-diff td.n {width: 3.5em; color: #9ca3af; text-align: right; user-select: none}
.mm-diff td.t, .mm-diff td.s {color: #111827}
.mm-diff tr.replace td.t, .mm-diff tr.delete td.t {background: #fee2e2; color: #b91c1c}
.mm-diff tr.replace td.s, .mm-diff tr.insert td.s {background: #dcfce7; color: #15803d}
.mm-diff tr.replace td.t::before, .mm-diff tr.delete td.t::before {content: "- "; font-weight: 700}
.mm-diff tr.replace td.s::before, .mm-diff tr.insert td.s::before {content: "+ "; font-weight: 700}
.mm-diff tr.insert td.t, .mm-diff tr.delete td.s {background: #f9fafb}
.mm-legend span {padding: 0 6px; border-radius: 3px; margin-right: 8px; font-size: 12px}
.mm-diff tr.skip td {color: #6b7280; background: #f3f4f6; font-style: italic}
.mm-diff th {text-align: left; background: #1e293b; color: white; padding: 4px 6px; font-weight: 600}
</style>
"""


def diff_html(rows: list[dict[str, Any]], left: str, right: str) -> str:
    out = [CSS, f"<table class='mm-diff'><tr><th colspan='2'>{html.escape(left)}</th>"
                f"<th colspan='2'>{html.escape(right)}</th></tr>"]
    for r in rows:
        if r["tag"] == "skip":
            out.append(f"<tr class='skip'><td colspan='4'>{html.escape(r['tl'])}</td></tr>")
            continue
        out.append(f"<tr class='{r['tag']}'><td class='n'>{r.get('tn', '')}</td><td class='t'>{html.escape(r['tl'])}"
                   f"</td><td class='n'>{r.get('sn', '')}</td><td class='s'>{html.escape(r['sl'])}</td></tr>")
    out.append("</table>")
    return "".join(out)


def _legend() -> None:
    ui.html("<div class='mm-legend'><span style='background:#dcfce7;color:#15803d'>+ in Source, not on Target"
            "</span><span style='background:#fee2e2;color:#b91c1c'>- on Target, not in Source</span>"
            "<span style='color:#111827'>same on both</span></div>" + CSS, sanitize=False)


def open_diff(ref: Ref, src: dict[str, Any] | None, tgt: dict[str, Any] | None, *, source_name: str = "Source",
              target_name: str = "Target", result: engine.Result | None = None) -> None:
    res = result or engine.compare(ref, src, tgt)
    with ui.dialog().props("maximized") as dlg, ui.card().classes("w-full h-full"):
        with ui.row().classes("items-center w-full"):
            ui.label(f"{ref.type_label}: {ref.label}").classes("text-lg font-semibold")
            ui.label(res.status).classes("px-2 rounded bg-slate-100")
            if res.plus or res.minus:
                ui.label(f"+{res.plus} / -{res.minus}").classes("text-sm")
            ui.space()
            ui.button(icon="close", on_click=dlg.close).props("flat round")
        with ui.row().classes("text-sm text-gray-600 gap-8"):
            ui.label(f"Source: {source_name} · {last_updated((src or {}).get('meta', {})) or '-'}")
            ui.label(f"Target: {target_name} · {last_updated((tgt or {}).get('meta', {})) or 'not on Target'}")
        for f in res.findings:
            color = {"blocker": "text-red-700", "warning": "text-amber-700"}.get(f.level, "text-gray-600")
            ui.label(f"{f.level.capitalize()}: {f.text}").classes(f"text-sm {color}")
        if ref.type == "dim" and src and tgt:
            rows = engine.dimension_diff(src["body"], tgt["body"])
            with ui.tabs() as tabs:
                t1 = ui.tab("Element changes")
                t2 = ui.tab("Text")
            with ui.tab_panels(tabs, value=t1).classes("w-full"):
                with ui.tab_panel(t1):
                    if not rows:
                        ui.label("No element differences.")
                    else:
                        counts: dict[str, int] = {}
                        for r in rows:
                            counts[r["change"]] = counts.get(r["change"], 0) + 1
                        ui.label(", ".join(f"{v} {k.lower()}" for k, v in counts.items())).classes("text-sm")
                        _legend()
                        cols = [{"field": c, "filter": True, "sortable": True, "resizable": True}
                                for c in ("hierarchy", "change", "item", "source", "target")]
                        # green: what Source adds; red: what is only on Target (kept, never deleted)
                        cols[3][":cellStyle"] = ("p => p.value && !String(p.data.change).startsWith('Only on Target')"
                                                 " ? {background: '#dcfce7', color: '#15803d'} : null")
                        cols[4][":cellStyle"] = ("p => p.value ? {background: '#fee2e2', color: '#b91c1c'} : null")
                        ui.aggrid({"columnDefs": cols,
                                   "rowData": [{k: "" if v is None else str(v) for k, v in r.items()} for r in rows],
                                   ":getRowStyle": "p => String(p.data.change).startsWith('Only on Target') || "
                                                   "String(p.data.change).includes('only on Target') ? "
                                                   "{color: '#b91c1c'} : (/added|New hierarchy/.test(p.data.change) "
                                                   "? {color: '#15803d'} : null)",
                                   "pagination": True, "paginationPageSize": 200}).classes("w-full h-[60vh]")
                with ui.tab_panel(t2):
                    _text(src, tgt, source_name, target_name)
        else:
            _text(src, tgt, source_name, target_name)
    dlg.open()


def _text(src, tgt, source_name: str, target_name: str) -> None:
    a, b = engine.text_form(src), engine.text_form(tgt)
    state = {"context": 3}
    area = ui.column().classes("w-full")

    def draw() -> None:
        area.clear()
        rows = engine.side_by_side(a, b, state["context"])
        with area:
            if not rows:
                ui.label("Identical." if tgt else "Not on Target: everything shown is new.")
                if not tgt:
                    rows = engine.side_by_side(a, "", None)
            if rows:
                _legend()
                # our own markup, with every value escaped in diff_html; sanitising would strip the colours
                ui.html(diff_html(rows, f"Target: {target_name}", f"Source: {source_name}"),
                        sanitize=False).classes("w-full")

    ui.switch("Show all lines", on_change=lambda e: (state.update(context=None if e.value else 3), draw()))
    draw()
