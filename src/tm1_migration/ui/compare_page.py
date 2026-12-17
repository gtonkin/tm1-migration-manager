"""Compare tab: pick Source and Target, pick an object, see it with its dependencies in one results table, compare
with Target, and add the ticked rows to a deployment package."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from nicegui import ui

from ..compare import engine, workflow
from ..compare.workflow import Row, last_updated
from ..core.state import get_state
from ..deps import graph
from ..packages.store import Endpoint
from ..tm1.objects import TYPE_LABELS, Ref, sort_key
from .common import ACTION_FORMAT_JS, ACTION_STYLE_JS, STATUS_STYLE_JS, busy, describe_error, frame
from .diff import open_diff

log = logging.getLogger("tm1_migration.ui.compare")

TREE_TYPES = [("cube", "Cubes"), ("rules", "Rules"), ("dim", "Dimensions"), ("process", "Processes"),
              ("chore", "Chores")]


def _row_dict(r: Row, depth: int = 0, kind: str = "") -> dict[str, Any]:
    res = r.result
    change = ""
    if res and (res.plus or res.minus):
        change = f"+{res.plus} / -{res.minus}"
    findings = res.summary if res else ""
    if r.unresolved:
        findings = (r.unresolved.note or "could not be resolved") + (f" ({r.unresolved.where})"
                                                                    if r.unresolved.where else "")
    return {
        "key": r.key, "tick": workflow.default_ticked(r),
        "selectable": not r.unresolved and not (res and res.action == engine.NOT_ON_V12),
        "type": "Unresolved " + r.unresolved.what if r.unresolved else r.ref.type_label,
        "name": ("    " * depth) + r.ref.label,
        "kind": kind, "link": r.link, "confidence": r.confidence,
        "src_upd": last_updated(r.source_meta), "tgt_upd": last_updated(r.target_meta) if r.target_meta else "",
        "status": r.status, "change": change, "findings": findings, "action": res.action if res else "",
        "diff": "map" if r.unresolved else ("retry" if res and res.status == "Error"
                                            else "diff" if res else ""),
    }


def order_rows(rows: list[Row], how: str) -> list[tuple[int, Row, str]]:
    """(depth, row, link) rows. By type: grouped by object type. By dependency: the same tree as the Deploy tab's
    By dependency view: each picked object (in type order: cubes, then dimensions, ...), then what it pulled in,
    sorted the same way, indented, with the link (dimension, control, view, reads...). Each object is shown once,
    under its first parent, as its tick stands for the object."""
    if how == "type":
        return [(0, r, "") for r in sorted(rows, key=lambda r: (bool(r.unresolved), sort_key(r.ref)))]
    by_key = {r.ref.key: r for r in rows if not r.unresolved}
    kids: dict[str, list[tuple[Row, str]]] = {}
    placed: set[str] = set()
    for r in rows:
        if r.unresolved or r.root:
            continue
        v = next((v for v in r.via if v.get("from") in by_key and v.get("from") != r.ref.key), None)
        if v:
            kids.setdefault(v["from"], []).append((r, v.get("kind", "")))
    out: list[tuple[int, Row, str]] = []

    def walk(r: Row, d: int, kind: str) -> None:
        if r.ref.key in placed:
            return
        placed.add(r.ref.key)
        out.append((d, r, kind))
        for k, kk in sorted(kids.get(r.ref.key, []), key=lambda x: sort_key(x[0].ref)):
            walk(k, d + 1, kk)

    for r in sorted((r for r in rows if r.root and not r.unresolved), key=lambda r: sort_key(r.ref)):
        walk(r, 0, "selected")
    for r in sorted((r for r in rows if not r.unresolved), key=lambda r: sort_key(r.ref)):
        if r.ref.key not in placed:
            walk(r, 0, "")
    out += [(0, r, "") for r in rows if r.unresolved]
    return out


def _pkg_options(st: Any) -> dict[str, str]:
    """Package picker labels: the name and how many objects it holds."""
    return {p.id: f"{p.name} ({len(p.items):,} object{'s' if len(p.items) != 1 else ''})" for p in st.packages.list()}


@ui.page("/compare")
def compare_page() -> None:
    st = get_state()
    s = st.settings
    ps: dict[str, Any] = st.compare_state  # survives moving to another tab and back

    with frame("Compare"):
        if not st.config.connections:
            ui.label("Add a connection on the Connections page first.").classes("text-orange-700")
            return
        conns = {c.id: f"{c.name} ({c.role})" if c.role != "other" else c.name for c in st.config.connections}

        def dbs(conn_id: str | None) -> list[str]:
            c = st.conn(conn_id)
            return list(c.databases) if c else []

        # ------------------------------------------------------------------ selections
        with ui.card().classes("w-full gap-2"):
            with ui.row().classes("items-end gap-3 w-full"):
                lights: dict[str, Any] = {}
                lights["Source"] = ui.icon("circle").classes("text-base self-center").mark("light-source")
                src_conn = ui.select(conns, value=s.source_conn, label="Source connection").classes("w-56")
                src_db = ui.select(dbs(s.source_conn), value=s.source_db or (dbs(s.source_conn) or [None])[0],
                                   label="Source database", new_value_mode="add-unique").classes("w-56")
                ui.icon("arrow_forward").classes("text-2xl text-gray-500 self-center")
                lights["Target"] = ui.icon("circle").classes("text-base self-center").mark("light-target")
                tgt_conn = ui.select(conns, value=s.target_conn, label="Target connection").classes("w-56")
                tgt_db = ui.select(dbs(s.target_conn), value=s.target_db or (dbs(s.target_conn) or [None])[0],
                                   label="Target database", new_value_mode="add-unique").classes("w-56")
                connect_btn = ui.button(icon="refresh").props("flat round").mark("connect").tooltip(
                    "Sign in again and re-read both object lists. Changing a connection or database does this "
                    "by itself.")
            with ui.row().classes("items-center gap-4 w-full"):
                sw_control = ui.switch("Control objects", value=s.control)
                sw_deps = ui.switch("Include dependencies", value=s.dependencies)
                sw_cells = ui.switch("Resolve config cells", value=s.resolve_lookups).tooltip(
                    "Read CellGetS config cells on Source (read-only) when a TI object name comes from one")
                ui.space()
                pkgs = _pkg_options(st)
                pkg_sel = ui.select(pkgs, value=s.package_id if s.package_id in pkgs else None,
                                    label="Package", with_input=True).classes("w-64")
                ui.button("New package", icon="add", on_click=lambda: new_package_dialog()).props("flat no-caps")
                add_btn = ui.button("Add ticked to package", icon="playlist_add").props("no-caps").mark("add-ticked")
            status = ui.label("").classes("text-sm text-gray-600 whitespace-pre-wrap")
            bar = ui.linear_progress(value=0, show_value=False).props("instant-feedback")
            bar.set_visibility(False)

        LIGHT = {True: ("text-green-600", "Connected"), False: ("text-red-600", "Connection failed"),
                 None: ("text-gray-400", "Not connected yet: click Connect")}

        def set_light(side: str, ok: bool | None, tip: str = "") -> None:
            cls, word = LIGHT[ok]
            icon = lights[side]
            icon.classes(remove="text-green-600 text-red-600 text-gray-400", add=cls)
            icon.props["data-state"] = {True: "ok", False: "failed", None: "unknown"}[ok]
            icon.clear()
            with icon:
                ui.tooltip(f"{side}: {word}" + (f"\n{tip}" if tip else "")).classes("whitespace-pre-wrap")
            icon.update()

        def refresh_lights() -> None:
            for side, fn in (("Source", lambda: src_inv()), ("Target", lambda: tgt_inv())):
                inv = fn()
                if inv is None:
                    set_light(side, None, "Pick a connection and database")
                elif inv.names:
                    set_light(side, True, f"TM1 {inv.version or '?'}")
                else:
                    set_light(side, None)

        def save_sel() -> None:
            s.source_conn, s.source_db = src_conn.value, src_db.value
            s.target_conn, s.target_db = tgt_conn.value, tgt_db.value
            s.control, s.dependencies, s.resolve_lookups = sw_control.value, sw_deps.value, sw_cells.value
            s.package_id = pkg_sel.value
            st.save_settings()

        def on_conn(sel, dbsel) -> None:
            dbsel.options = dbs(sel.value)
            dbsel.value = dbsel.options[0] if dbsel.options else None
            dbsel.update()
            save_sel()

        def source_changed() -> None:
            """A different Source: the old picks and rows belong to another database, so start again."""
            save_sel()
            if ps.get("source") == (src_conn.value, src_db.value):
                return
            ps.update(rows=[], roots=[], ticked=[], compared=False, status="")
            show_rows()
            on_ticked([])
            tree_area.refresh()
            refresh_lights()
            asyncio.create_task(connect(sides=("Source",)))

        def target_changed() -> None:
            save_sel()
            if ps.get("target") == (tgt_conn.value, tgt_db.value):
                return
            refresh_lights()
            asyncio.create_task(connect(sides=("Target",), recompare=True))

        src_conn.on_value_change(lambda _: (on_conn(src_conn, src_db), source_changed()))
        tgt_conn.on_value_change(lambda _: (on_conn(tgt_conn, tgt_db), target_changed()))
        src_db.on_value_change(lambda _: source_changed())
        tgt_db.on_value_change(lambda _: target_changed())
        sw_control.on_value_change(lambda _: (save_sel(), tree_area.refresh(), rediscover()))
        sw_deps.on_value_change(lambda _: (save_sel(), rediscover()))
        sw_cells.on_value_change(lambda _: (save_sel(), rediscover()))
        pkg_sel.on_value_change(lambda _: save_sel())

        def src_inv():
            return st.inventory(src_conn.value, src_db.value) if src_conn.value and src_db.value else None

        def tgt_inv():
            return st.inventory(tgt_conn.value, tgt_db.value) if tgt_conn.value and tgt_db.value else None

        refresh_lights()

        def say(msg: str) -> None:
            ps["status"] = msg
            status.set_text(msg)

        def fail(what: str, exc: BaseException) -> None:
            """Full detail in the status line and the log file; a short, readable toast."""
            log.error("%s failed", what, exc_info=exc)
            text = describe_error(exc)
            say(f"{what} failed.\n{text}")
            ui.notify(f"{what} failed: {text.splitlines()[0]}", type="negative", multi_line=True,
                      close_button="OK", timeout=0)

        def watch(conn_id: str | None, inv) -> None:
            """Show which object is being read, and when a slow read is being retried."""
            if inv is not None:
                inv.on_read = say
            if conn_id:
                st.session(conn_id).on_retry = say

        # ------------------------------------------------------------------ body
        # Drag the bar between the tree and the table to widen the tree; the width is remembered.
        splitter = ui.splitter(value=s.tree_width, limits=(12, 70)).classes("w-full").props(
            "before-class=pr-2 after-class=pl-2")
        splitter.on_value_change(lambda e: (setattr(s, "tree_width", round(e.value, 1)), st.save_settings()))
        with splitter.before:
            with ui.card().classes("w-full gap-1 h-[76vh] overflow-auto"):
                ui.label("Source objects").classes("font-semibold")
                filt = ui.input(placeholder="Filter").props("dense clearable").classes("w-full")
                with ui.row().classes("items-center gap-1 w-full"):
                    ui.button("Paste a list", icon="content_paste", on_click=lambda: paste_dialog()).props(
                        "flat dense no-caps")
                    ui.space()
                    tick_btn = ui.button("Compare ticked", icon="compare_arrows",
                                         on_click=lambda: compare_ticked_busy()).props("dense no-caps color=primary").mark(
                        "compare-ticked")
                    ui.button(icon="clear_all", on_click=lambda: set_ticked([])).props(
                        "flat dense round").tooltip("Clear all ticks")
                ui.label("Click a name to compare it, or tick boxes and click Compare ticked. A type's box "
                         "ticks all of that type (only the ones the filter shows).").classes(
                    "text-xs text-gray-500")

                @ui.refreshable
                def tree_area() -> None:
                    inv = src_inv()
                    if inv is None:
                        ui.label("Pick a Source.").classes("text-sm text-gray-500")
                        return
                    if not inv.names:
                        ui.label("Reading the Source's objects…").classes("text-sm text-gray-500")
                        return
                    nodes = []
                    for typ, label in TREE_TYPES:
                        if typ not in inv.names:
                            continue  # e.g. Rules, until Connect has listed the cubes that have rules
                        names = [n for n in inv.name_list(typ, control=sw_control.value) if not st.excluded(n)]
                        nodes.append({"id": f"group:{typ}", "label": f"{label} ({len(names)})",
                                      "children": [{"id": Ref(typ, (n,)).key, "label": n} for n in names]})
                    t = ui.tree(nodes, label_key="label", on_select=lambda e: pick_root(e.value),
                                tick_strategy="leaf-filtered", on_tick=lambda e: on_ticked(e.value)).mark(
                        "source-tree").classes("w-full text-sm").props("dense no-transition")
                    t.props["ticked"] = [k for k in ps["ticked"]]
                    ps["tree"] = t
                    filt.bind_value_to(t, "filter")
                    when = inv.cache.index.get("lists", {}).get("names", {}).get("at", "")
                    ui.label(f"Names read {when[:16].replace('T', ' ')} UTC · TM1 {inv.version or '?'}").classes(
                        "text-xs text-gray-500")

                tree_area()

        with splitter.after:
            with ui.column().classes("w-full gap-1 min-w-0"):
                with ui.row().classes("items-center w-full"):
                    head = ui.label("Pick an object in the tree.").classes("font-semibold")
                    ui.space()
                    ui.button("Retry failed", icon="refresh", on_click=lambda: retry()).props(
                        "flat dense no-caps").mark("retry-failed")
                    order = ui.toggle({"dependency": "By dependency", "type": "By type"}, value=s.group_by).props(
                        "dense no-caps")
                grid = ui.aggrid({
                    "columnDefs": [
                        {"field": "type", "headerName": "Type", "width": 110},
                        {"field": "name", "headerName": "Name", "width": 240,
                         "cellStyle": {"whiteSpace": "pre"}},
                        {"field": "kind", "headerName": "Object Type", "width": 110, "tooltipField": "link",
                         "headerTooltip": "How the row relates to its parent: selected (you picked it), or how its parent row "
                                          "uses it (dimension, control, view, rules, reads, writes...). Found by "
                                          "has the detail."},
                        {"field": "status", "headerName": "Status", "width": 110, ":cellStyle": STATUS_STYLE_JS},
                        {"field": "action", "headerName": "Deploy action", "width": 120,
                         "headerTooltip": "What the migration phase will do: Add, Overwrite, Replace (type changed), "
                                          "Add members (dimensions never lose members), Skip, Blocked "
                                          "(an existing cube is never recreated) or Not on v12 (a known "
                                          "v11-to-v12 issue in Settings; cannot be ticked)",
                         ":valueFormatter": ACTION_FORMAT_JS, "tooltipField": "findings",
                         ":cellStyle": ACTION_STYLE_JS},
                        {"field": "change", "headerName": "+ / -", "width": 90},
                        {"field": "diff", "headerName": "", "width": 70,
                         "cellStyle": {"color": "#2563eb", "cursor": "pointer", "textDecoration": "underline"}},
                        {"field": "src_upd", "headerName": "Source updated", "width": 150},
                        {"field": "tgt_upd", "headerName": "Target updated", "width": 150},
                        {"field": "findings", "headerName": "Findings", "width": 300, "tooltipField": "findings"},
                        {"field": "link", "headerName": "Found by", "width": 320, "tooltipField": "link"},
                        {"field": "confidence", "headerName": "Confidence", "width": 110},
                    ],
                    "rowData": [],
                    "defaultColDef": {"resizable": True, "sortable": True, "filter": True},
                    "rowSelection": {"mode": "multiRow", "checkboxes": True, "headerCheckbox": True,
                                     ":isRowSelectable": "node => node.data && node.data.selectable"},
                    ":getRowId": "params => params.data.key",
                    ":onRowDataUpdated": "params => params.api.forEachNode(n => n.setSelected(!!(n.data && n.data.tick)))",
                    "tooltipShowDelay": 300,
                }, auto_size_columns=False).classes("w-full h-[68vh]")

        def show_rows() -> None:
            rows = ps["rows"]
            dep = order.value == "dependency"
            data = [_row_dict(r, d if dep else 0, kind if dep else "") for d, r, kind in order_rows(rows, order.value)]
            if dep:  # a column sort would scramble the tree
                grid.run_grid_method("applyColumnState", {"defaultState": {"sort": None}})
            kept = ps.get("grid_sel")
            if kept is not None:  # the ticks the person set, kept when they come back to the tab
                for row in data:
                    row["tick"] = row["key"] in kept and row["selectable"]
            grid.options["rowData"] = data
            grid.update()
            counts: dict[str, int] = {}
            for r in rows:
                counts[r.status] = counts.get(r.status, 0) + 1
            picked = ps["roots"]
            if len(picked) <= 3:
                roots = ", ".join(r.label for r in picked)
            else:  # say how many of each type were picked, so a large list is never a surprise
                by_type: dict[str, int] = {}
                for r in picked:
                    by_type[r.type_label] = by_type.get(r.type_label, 0) + 1
                roots = f"{len(picked)} picked (" + ", ".join(f"{v} {k}" for k, v in by_type.items()) + ")"
            found = len(rows) - len(picked)
            head.set_text(f"{roots}: {len(rows)} rows ({found} found as dependencies) · "
                          + ", ".join(f"{v} {k}" for k, v in sorted(counts.items())))

        order.on_value_change(lambda _: (setattr(s, "group_by", order.value), st.save_settings(), show_rows()))

        # ------------------------------------------------------------------ actions
        async def connect(sides: tuple[str, ...] = ("Source", "Target"), recompare: bool = False,
                          fresh: bool = True) -> None:
            """Sign in and read the object names. fresh=False skips a side whose names are already read (opening
            the tab again). With recompare, rows already in the table are compared with the new Target."""
            save_sel()
            for label, inv_fn, sel in (("Source", src_inv, src_conn), ("Target", tgt_inv, tgt_conn)):
                inv = inv_fn()
                if inv is None or label not in sides or (not fresh and inv.names):
                    continue
                c = st.conn(sel.value)
                say(f"Signing in to {label} ({c.name})" + ("; finish in the browser window" if c.is_oauth else ""))
                try:
                    await st.session(sel.value).login()
                    say(f"Reading {label} object names")
                    await inv.connect()
                except Exception as exc:
                    set_light(label, False, describe_error(exc).splitlines()[0])
                    fail(f"Connecting to {label}", exc)
                    return
                set_light(label, True, f"TM1 {inv.version or '?'}")
            ps["source"] = (src_conn.value, src_db.value)
            ps["target"] = (tgt_conn.value, tgt_db.value)
            if "Source" in sides:
                tree_area.refresh()
            if recompare and ps["rows"]:
                await compare()
            elif not ps["rows"]:
                say("Connected. Click a name in the tree, or tick several and click Compare ticked.")

        async def refresh_busy() -> None:
            async with busy(connect_btn, tick_btn):
                await connect(recompare=True)

        connect_btn.on_click(refresh_busy)

        def opts() -> graph.Options:
            return graph.Options(control=sw_control.value, dependencies=sw_deps.value)

        async def discover() -> None:
            inv = src_inv()
            if inv is None or not ps["roots"]:
                return
            watch(src_conn.value, inv)
            bar.set_visibility(True)
            bar.props("indeterminate")
            try:
                rows, res = await workflow.discover_rows(
                    inv, ps["roots"], opts(), st.process_index(src_conn.value, src_db.value),
                    resolve_cells=sw_cells.value, excluded=st.excluded, progress=say)
            except Exception as exc:
                fail(f"Reading {ps['roots'][0].label}" if len(ps["roots"]) == 1 else "Reading the objects", exc)
                return
            finally:
                bar.props(remove="indeterminate")
                bar.set_visibility(False)
            ps["rows"], ps["compared"], ps["grid_sel"] = rows, False, None
            note = ""
            if res.lookups_needed and not sw_cells.value:
                note = f" {len(res.lookups_needed)} TI name(s) come from config cells; switch on Resolve config cells."
            say(f"Found {len(rows)} rows." + note + (" " + "; ".join(res.warnings) if res.warnings else "")
                + ("\n\nSome reads failed, so the list may be incomplete:\n" + "\n\n".join(res.errors)
                   if res.errors else ""))
            if res.errors:
                ui.notify(f"{len(res.errors)} read(s) failed; the list may be incomplete. Details under the "
                          "selection.", type="warning", multi_line=True, close_button="OK", timeout=0)
            show_rows()
            if tgt_inv() is not None and rows:
                found = status.text
                await compare()  # compare straight away
                if res.errors:
                    say(status.text + "\n\n" + found)

        def rediscover() -> None:
            if ps["roots"]:
                asyncio.create_task(discover())

        def on_ticked(keys: list[str] | None) -> None:
            ps["ticked"] = [k for k in keys or [] if not k.startswith("group:")]
            n = len(ps["ticked"])
            tick_btn.set_text(f"Compare ticked ({n})" if n else "Compare ticked")

        def set_ticked(keys: list[str]) -> None:
            t = ps.get("tree")
            if t is not None:
                t.props["ticked"] = list(keys)
                t.update()
            on_ticked(keys)

        async def compare_ticked_busy() -> None:
            async with busy(tick_btn, connect_btn):
                await compare_ticked()

        async def compare_ticked() -> None:
            if not ps["ticked"]:
                ui.notify("Tick some objects first (a type's box ticks all of that type)", type="warning")
                return
            ps["roots"] = [Ref.parse(k) for k in ps["ticked"]]
            f = (filt.value or "").strip().lower()
            hidden = [r for r in ps["roots"] if f and f not in r.name.lower()]
            if hidden:
                ui.notify(f"{len(hidden)} of the {len(ps['roots'])} ticked objects are hidden by the filter and are "
                          "included too. Use the clear button to start again.", type="warning", multi_line=True,
                          close_button="OK", timeout=10000)
            if len(ps["roots"]) > 50 and sw_deps.value:
                ui.notify(f"{len(ps['roots'])} objects with their dependencies: this can take a while. Switch off "
                          "Include dependencies to compare just these.", type="info", multi_line=True)
            await discover()

        async def pick_root(key: str | None) -> None:
            if key and key.startswith("group:"):
                ui.notify("Tick the box beside the type to pick all of them, then click Compare ticked.",
                          type="info")
                return
            if not key:
                return
            ps["roots"] = [Ref.parse(key)]
            await discover()

        async def compare() -> None:
            src, tgt = src_inv(), tgt_inv()
            if src is None or tgt is None:
                ui.notify("Pick a Source and a Target first", type="warning")
                return
            if not ps["rows"]:
                ui.notify("Pick an object first", type="warning")
                return
            if not tgt.names:
                try:
                    await st.session(tgt_conn.value).login()
                    await tgt.connect()
                except Exception as exc:
                    set_light("Target", False, describe_error(exc).splitlines()[0])
                    fail("Connecting to Target", exc)
                    return
                set_light("Target", True, f"TM1 {tgt.version or '?'}")
            bar.set_visibility(True)
            bar.value = 0

            def prog(done: int, total: int, label: str) -> None:
                bar.value = done / max(total, 1)
                say(f"Compared {done} of {total}: {label}")

            watch(src_conn.value, src)
            watch(tgt_conn.value, tgt)
            try:
                await workflow.compare_rows(ps["rows"], src, tgt, progress=prog)
            except Exception as exc:
                fail("Compare", exc)
                return
            finally:
                bar.set_visibility(False)
            ps["compared"], ps["grid_sel"] = True, None
            say(f"Compared with {st.conn(tgt_conn.value).name} / {tgt_db.value} (TM1 {tgt.version}). "
                "Click diff to see what is different.")
            show_rows()

        async def retry(rows: list[Row] | None = None) -> None:
            """Compare again only the rows that failed (or the ones given)."""
            rows = rows if rows is not None else [r for r in ps["rows"] if r.status == "Error"]
            if not rows:
                ui.notify("No rows failed", type="info")
                return
            src, tgt = src_inv(), tgt_inv()
            if src is None or tgt is None:
                ui.notify("Pick a Source and a Target first", type="warning")
                return
            watch(src_conn.value, src)
            watch(tgt_conn.value, tgt)
            say(f"Trying {len(rows)} row(s) again")
            try:
                await workflow.compare_rows(rows, src, tgt)
            except Exception as exc:
                fail("Retry", exc)
                return
            still = sum(1 for r in rows if r.status == "Error")
            say(f"Tried {len(rows)} row(s) again: {len(rows) - still} worked" + (f", {still} still failed. Hover "
                "the Findings column for why." if still else "."))
            show_rows()

        async def on_cell(e) -> None:
            args = e.args
            if args.get("colId") != "diff":
                return
            key = (args.get("data") or {}).get("key")
            row = next((r for r in ps["rows"] if r.key == key), None)
            if row is None:
                return
            if (args.get("data") or {}).get("diff") == "retry":
                await retry([row])
                return
            if row.unresolved:
                map_dialog(row)
                return
            src, tgt = src_inv(), tgt_inv()
            s_obj = await src.get(row.ref) if src else None
            t_obj = tgt.cached(row.ref) if tgt else None
            open_diff(row.ref, s_obj, t_obj, result=row.result,
                      source_name=f"{st.conn(src_conn.value).name} / {src_db.value}",
                      target_name=f"{st.conn(tgt_conn.value).name} / {tgt_db.value}" if tgt else "Target")

        grid.on("cellClicked", on_cell)

        async def on_selection(_) -> None:
            ps["grid_sel"] = {r["key"] for r in await grid.get_selected_rows()}

        grid.on("selectionChanged", on_selection, throttle=0.3)

        async def add_ticked() -> None:
            if not pkg_sel.value:
                new_package_dialog(then_add=True)
                return
            selected = await grid.get_selected_rows()
            keys = {r["key"] for r in selected}
            rows = [r for r in ps["rows"] if r.key in keys and not r.unresolved]
            # what the ticked rows need on the Target and is missing there comes along (mandatory)
            by_key = {r.ref.key.lower(): r for r in ps["rows"] if not r.unresolved}
            taken = {r.key for r in rows}
            extra = []
            todo = list(rows)
            while todo:
                for need in todo.pop().needs:
                    other = by_key.get(need.key.lower())
                    if other is not None and other.key not in taken:
                        taken.add(other.key)
                        extra.append(other)
                        todo.append(other)
            if extra:
                rows += extra
                ui.notify(f"Also added {len(extra)} object(s) the ticked ones need and the Target lacks: "
                          + ", ".join(r.ref.label for r in extra[:6]) + ("…" if len(extra) > 6 else ""),
                          type="info", multi_line=True, close_button="OK", timeout=10000)
            v12 = [r for r in rows if r.result and r.result.action == engine.NOT_ON_V12]
            if v12:
                rows = [r for r in rows if r not in v12]
                ui.notify(f"Left out {len(v12)} item(s) that cannot be deployed to v12 (known issues in Settings): "
                          + ", ".join(r.ref.label for r in v12[:5]) + ("…" if len(v12) > 5 else ""),
                          type="warning", multi_line=True, close_button="OK", timeout=0)
            if not rows:
                ui.notify("Tick the rows to add first", type="warning")
                return
            pkg = st.packages.load(pkg_sel.value)
            src = src_inv()
            if pkg.source.conn and (pkg.source.conn, pkg.source.database) != (src_conn.value, src_db.value):
                ui.notify(f"This package's Source is {pkg.source.conn} / {pkg.source.database}; adding objects "
                          "from a different Source.", type="warning", multi_line=True)
            entries = []
            for r in rows:
                obj = await src.get(r.ref)
                if obj is None:
                    continue
                entries.append({"obj": obj, "reason": "selected" if r.root else "dependency", "via": r.via,
                                "result": r.result.as_dict() if r.result else None,
                                "target_meta": r.target_meta if ps["compared"] else None})
            if not pkg.source.conn:
                pkg.source = Endpoint(conn=src_conn.value, database=src_db.value, version=src.version)
            if tgt_conn.value and not pkg.target.conn:
                pkg.target = Endpoint(conn=tgt_conn.value, database=tgt_db.value)
            pkg.options = {"control": sw_control.value, "dependencies": sw_deps.value,
                           "resolve_lookups": sw_cells.value}
            new = st.packages.add(pkg, entries)
            pkg_sel.options = _pkg_options(st)  # the item count beside the name
            pkg_sel.update()
            ui.notify(f"Saved {len(entries)} item(s) to '{pkg.name}' ({new} new)", type="positive")
            big = [e["obj"]["ref"].split(":", 1)[-1] for e in entries
                   if any("Truncated" in h for h in (e["obj"]["body"].get("Hierarchies") or {}).values())
                   or "ElementCount" in e["obj"]["body"]]
            if big:
                ui.notify(f"{len(big)} item(s) are over the member limit, so the package holds their counts, not "
                          "their elements. Raise the limit in Settings and refresh them before a deploy.",
                          type="warning", multi_line=True, close_button="OK", timeout=0)

        add_btn.on_click(add_ticked)

        def new_package_dialog(then_add: bool = False) -> None:
            with ui.dialog() as dlg, ui.card().classes("w-[28rem]"):
                ui.label("New deployment package").classes("text-lg")
                name = ui.input("Name", placeholder="Sales cube release").classes("w-full")
                desc = ui.textarea("Description (optional)").classes("w-full")

                async def go() -> None:
                    if not (name.value or "").strip():
                        ui.notify("Give it a name", type="warning")
                        return
                    src = src_inv()
                    pkg = st.packages.create(
                        name.value, description=desc.value or "",
                        source=Endpoint(conn=src_conn.value or "", database=src_db.value or "",
                                        version=src.version if src else ""),
                        target=Endpoint(conn=tgt_conn.value or "", database=tgt_db.value or ""),
                        options={"control": sw_control.value, "dependencies": sw_deps.value})
                    pkg_sel.options = _pkg_options(st)
                    pkg_sel.value = pkg.id
                    pkg_sel.update()
                    save_sel()
                    dlg.close()
                    ui.notify(f"Created '{pkg.name}'", type="positive")
                    if then_add:
                        await add_ticked()

                with ui.row():
                    ui.button("Cancel", on_click=dlg.close).props("flat")
                    ui.button("Create", on_click=go)
            dlg.open()

        def paste_dialog() -> None:
            inv = src_inv()
            if inv is None or not inv.names:
                ui.notify("Connect to the Source first", type="warning")
                return
            with ui.dialog() as dlg, ui.card().classes("w-[36rem]"):
                ui.label("Paste a list of objects").classes("text-lg")
                ui.label("One per line. A name is looked up among cubes, dimensions, processes and chores; "
                         "prefix it to be specific (cube: Sales, process: D-GL Load). * matches anything "
                         "(process: D-GL*).").classes("text-sm text-gray-600")
                text = ui.textarea().classes("w-full").props("rows=10")
                msg = ui.label().classes("text-sm")

                async def go() -> None:
                    resolver = graph.Resolver(inv)
                    roots: list[Ref] = []
                    missing = []
                    prefixes = {"cube": "cube", "dimension": "dim", "dim": "dim", "process": "process",
                                "chore": "chore"}
                    for line in (text.value or "").splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        typ, _, name = line.partition(":")
                        types = [prefixes[typ.strip().lower()]] if name and typ.strip().lower() in prefixes else \
                            ["cube", "dim", "process", "chore"]
                        name = name.strip() if name and typ.strip().lower() in prefixes else line
                        hits = [(t, n) for t in types for n, _ in resolver(t, name)]
                        if not hits:
                            missing.append(line)
                        for t, n in hits:
                            r = Ref(t, (n,))
                            if r not in roots:
                                roots.append(r)
                    if not roots:
                        msg.set_text("Nothing matched.")
                        return
                    ps["roots"] = roots
                    dlg.close()
                    if missing:
                        ui.notify(f"Not found: {', '.join(missing[:10])}", type="warning", multi_line=True)
                    await discover()

                with ui.row():
                    ui.button("Cancel", on_click=dlg.close).props("flat")
                    ui.button("Use these", on_click=go)
            dlg.open()

        def map_dialog(row: Row) -> None:
            inv = src_inv()
            u = row.unresolved
            typ = u.what if u.what in ("cube", "dim", "process") else "cube"
            with ui.dialog() as dlg, ui.card().classes("w-[32rem]"):
                ui.label("Map an unresolved reference").classes("text-lg")
                ui.label(f"{Ref.parse(u.source).label}: {u.function}({u.expr}) {u.where}").classes(
                    "text-sm text-gray-600 break-all")
                t_sel = ui.select({k: TYPE_LABELS[k] for k in ("cube", "dim", "process")}, value=typ,
                                  label="Type").classes("w-40")
                n_sel = ui.select(inv.name_list(typ, control=True), label="Object", with_input=True).classes("w-full")
                t_sel.on_value_change(lambda e: (n_sel.set_options(inv.name_list(e.value, control=True))))

                def go() -> None:
                    if not n_sel.value:
                        return
                    ref = Ref(t_sel.value, (n_sel.value,))
                    if not any(r.ref == ref and not r.unresolved for r in ps["rows"]):
                        ps["rows"].insert(ps["rows"].index(row), Row(ref, [
                            {"from": u.source, "kind": "mapped by you", "confidence": "manual",
                             "detail": f"{u.function}({u.expr})"}], "manual"))
                    ps["rows"].remove(row)
                    dlg.close()
                    show_rows()

                with ui.row():
                    ui.button("Cancel", on_click=dlg.close).props("flat")
                    ui.button("Map", on_click=go)
            dlg.open()

        # opening the tab again: put back the ticks, the table and the status line; read names only if needed
        on_ticked(ps["ticked"])
        if ps["rows"]:
            show_rows()
        if ps["status"]:
            status.set_text(ps["status"])
        si, ti = src_inv(), tgt_inv()
        if (si is not None and not si.names) or (ti is not None and not ti.names):
            ui.timer(0.1, lambda: connect(fresh=False), once=True)
        else:
            ps["source"], ps["target"] = (src_conn.value, src_db.value), (tgt_conn.value, tgt_db.value)
