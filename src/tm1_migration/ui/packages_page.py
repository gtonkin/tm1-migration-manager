"""Packages tab: list, create, open; each package's items by type or by dependency; remove, diff, re-compare,
drift check, notes, history and Excel export."""

from __future__ import annotations

from typing import Any

from nicegui import ui

from ..compare import engine
from ..compare.workflow import last_updated
from ..core.state import get_state
from ..inventory.cache import body_hash
from ..packages.store import Package, PackageItem
from ..report.xlsx import write_package_report
from .common import STATUS_STYLE_JS, describe_error, frame, pick_save_file
from .diff import open_diff


def _item_row(it: PackageItem, depth: int = 0, link: str = "", drift: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        "key": f"{it.ref}#{depth}#{link}", "ref": it.ref, "type": it.r.type_label,
        "name": ("    " * depth) + it.r.label, "link": link or ("selected" if it.reason == "selected" else ""),
        "status": it.status, "change": f"+{it.plus} / -{it.minus}" if (it.plus or it.minus) else "",
        "src_upd": last_updated(it.source_meta), "tgt_upd": last_updated(it.target_meta) if it.target_meta else "",
        "drift": (drift or {}).get(it.ref, ""), "findings": "; ".join(f["text"] for f in it.findings),
        "note": it.note, "added": it.added[:16].replace("T", " "), "diff": "diff",
    }


@ui.page("/packages")
def packages_page(id: str | None = None) -> None:  # noqa: A002 - query parameter name
    st = get_state()
    store = st.packages
    current = id or st.settings.package_id
    if current and not store.exists(current):
        current = None
    drift: dict[str, str] = {}

    with frame("Packages"):
        with ui.row().classes("w-full no-wrap items-start gap-4"):
            with ui.card().classes("w-80 shrink-0 gap-2"):
                with ui.row().classes("items-center w-full"):
                    ui.label("Packages").classes("font-semibold")
                    ui.space()
                    ui.button(icon="add", on_click=lambda: new_dialog()).props("flat round dense").tooltip(
                        "New package")
                for p in store.list():
                    with ui.card().classes("w-full p-2 cursor-pointer" + (" bg-blue-50" if p.id == current else "")) \
                            .on("click", lambda p=p: open_pkg(p.id)):
                        ui.label(p.name).classes("font-medium")
                        ui.label(f"{len(p.items)} items · updated {p.updated[:16].replace('T', ' ')}").classes(
                            "text-xs text-gray-500")
                if not store.list():
                    ui.label("No packages yet. Create one here or on the Compare tab.").classes(
                        "text-sm text-gray-500")

            detail = ui.column().classes("grow gap-2 min-w-0")

        def open_pkg(pkg_id: str) -> None:
            st.settings.package_id = pkg_id
            st.save_settings()
            ui.navigate.to(f"/packages?id={pkg_id}")

        def new_dialog() -> None:
            with ui.dialog() as dlg, ui.card().classes("w-[28rem]"):
                ui.label("New deployment package").classes("text-lg")
                name = ui.input("Name").classes("w-full")
                desc = ui.textarea("Description (optional)").classes("w-full")

                def go() -> None:
                    if not (name.value or "").strip():
                        return
                    from ..packages.store import Endpoint

                    src, tgt = st.source, st.target
                    pkg = store.create(name.value, description=desc.value or "",
                                       source=Endpoint(conn=src[0], database=src[1]) if src else None,
                                       target=Endpoint(conn=tgt[0], database=tgt[1]) if tgt else None)
                    dlg.close()
                    open_pkg(pkg.id)

                with ui.row():
                    ui.button("Cancel", on_click=dlg.close).props("flat")
                    ui.button("Create", on_click=go)
            dlg.open()

        if not current:
            with detail:
                ui.label("Pick or create a package.").classes("text-gray-500")
            return

        pkg: Package = store.load(current)

        with detail:
            with ui.row().classes("items-center w-full gap-2"):
                title = ui.label(pkg.name).classes("text-xl font-semibold")
                ui.button(icon="edit", on_click=lambda: rename_dialog()).props("flat dense round").tooltip("Rename")
                ui.space()
                ui.button("Duplicate", icon="content_copy", on_click=lambda: dup()).props("flat no-caps")
                ui.button("Delete", icon="delete", on_click=lambda: delete_dialog()).props("flat no-caps color=negative")
            src_name = (st.conn(pkg.source.conn).name if st.conn(pkg.source.conn) else pkg.source.conn) or "?"
            ui.label(f"Source: {src_name} / {pkg.source.database or '?'}"
                     + (f" (TM1 {pkg.source.version})" if pkg.source.version else "")).classes("text-sm")
            if pkg.description:
                ui.label(pkg.description).classes("text-sm text-gray-600")
            with ui.row().classes("items-end gap-3 w-full"):
                conns = {c.id: c.name for c in st.config.connections}
                tgt_conn = ui.select(conns, value=pkg.target.conn or None, label="Target connection").classes("w-56")
                tdbs = list(st.conn(pkg.target.conn).databases) if st.conn(pkg.target.conn) else []
                tgt_db = ui.select(tdbs, value=pkg.target.database or (tdbs[0] if tdbs else None),
                                   label="Target database", new_value_mode="add-unique").classes("w-56")
                ui.button("Re-compare all", icon="compare_arrows", on_click=lambda: recompare()).props("no-caps")
                ui.button("Check Source drift", icon="history", on_click=lambda: check_drift()).props(
                    "no-caps flat")
                ui.button("Remove ticked", icon="remove_circle", on_click=lambda: remove()).props(
                    "no-caps flat color=negative")
                ui.button("Export to Excel", icon="table_view", on_click=lambda: export()).props("no-caps flat")
                ui.space()
                view = ui.toggle({"dependency": "By dependency", "type": "By type"},
                                 value=pkg.ui.get("view", "dependency")).props("dense no-caps")
            summary = ui.label().classes("text-sm text-gray-600")
            status = ui.label().classes("text-sm text-gray-600 whitespace-pre-wrap")

            def on_tconn() -> None:
                c = st.conn(tgt_conn.value)
                tgt_db.options = list(c.databases) if c else []
                tgt_db.value = tgt_db.options[0] if tgt_db.options else None
                tgt_db.update()

            tgt_conn.on_value_change(lambda _: on_tconn())

            grid = ui.aggrid({
                "columnDefs": [
                    {"field": "type", "headerName": "Type", "width": 110},
                    {"field": "name", "headerName": "Name", "width": 260, "cellStyle": {"whiteSpace": "pre"}},
                    {"field": "link", "headerName": "Link", "width": 120},
                    {"field": "status", "headerName": "Status", "width": 110, ":cellStyle": STATUS_STYLE_JS},
                    {"field": "change", "headerName": "+ / -", "width": 90},
                    {"field": "diff", "headerName": "", "width": 60,
                     "cellStyle": {"color": "#2563eb", "cursor": "pointer", "textDecoration": "underline"}},
                    {"field": "src_upd", "headerName": "Source updated", "width": 150},
                    {"field": "tgt_upd", "headerName": "Target updated", "width": 150},
                    {"field": "drift", "headerName": "Source drift", "width": 140},
                    {"field": "findings", "headerName": "Findings", "width": 280, "tooltipField": "findings"},
                    {"field": "note", "headerName": "Note (edit)", "width": 200, "editable": True},
                    {"field": "added", "headerName": "Added", "width": 130},
                ],
                "rowData": [],
                "defaultColDef": {"resizable": True, "sortable": True, "filter": True},
                "rowSelection": {"mode": "multiRow", "checkboxes": True, "headerCheckbox": True},
                ":getRowId": "params => params.data.key",
                "tooltipShowDelay": 300,
            }, auto_size_columns=False).classes("w-full h-[60vh]")

            with ui.expansion("History", icon="history").classes("w-full"):
                hist = ui.column().classes("gap-0 text-sm")

        def draw() -> None:
            if view.value == "type":
                rows = []
                for _typ, items in pkg.by_type().items():
                    rows += [_item_row(i, 0, "", drift) for i in items]
            else:
                rows = [_item_row(it, d, link, drift) for d, it, link in pkg.dependency_tree()]
            grid.options["rowData"] = rows
            grid.update()
            counts: dict[str, int] = {}
            for it in pkg.items:
                counts[it.status] = counts.get(it.status, 0) + 1
            types: dict[str, int] = {}
            for it in pkg.items:
                types[it.r.type_label] = types.get(it.r.type_label, 0) + 1
            summary.set_text(f"{len(pkg.items)} items: " + ", ".join(f"{v} {k}" for k, v in types.items())
                             + " · " + ", ".join(f"{v} {k}" for k, v in sorted(counts.items())))
            hist.clear()
            with hist:
                for h in reversed(pkg.history[-50:]):
                    ui.label(f"{h['at'][:16].replace('T', ' ')}  {h['event']}  {h.get('detail', '')}")

        def save_view() -> None:
            pkg.ui["view"] = view.value
            store.save(pkg)
            draw()

        view.on_value_change(lambda _: save_view())

        def target_inv():
            if not tgt_conn.value or not tgt_db.value:
                return None
            return st.inventory(tgt_conn.value, tgt_db.value)

        async def recompare() -> None:
            tgt = target_inv()
            if tgt is None:
                ui.notify("Pick a Target", type="warning")
                return
            try:
                if not st.session(tgt_conn.value).is_logged_in:
                    await st.session(tgt_conn.value).login()
                if not tgt.names:
                    await tgt.connect()
            except Exception as exc:
                status.set_text(describe_error(exc))
                return
            pkg.target.conn, pkg.target.database = tgt_conn.value, tgt_db.value
            refreshed: set[str] = set()
            for n, it in enumerate(pkg.items, 1):
                status.set_text(f"Comparing {n} of {len(pkg.items)}: {it.r.label}")
                src = store.frozen(pkg, it.ref)
                g = {"rules": "cube", "subset": "dim"}.get(it.r.type, it.r.type) + ":" + it.r.parts[0].lower()
                try:
                    t = await tgt.get(it.r, fresh=g not in refreshed)
                    refreshed.add(g)
                    res = engine.compare(it.r, src, t, target_version=tgt.version)
                    store.set_result(pkg, it.ref, res.as_dict(), (t or {}).get("meta", {}) if t else {}, save=False)
                except Exception as exc:
                    store.set_result(pkg, it.ref, {"status": "Error", "findings": [
                        {"level": "blocker", "text": describe_error(exc)[:300]}]}, save=False)
            pkg.log("compared", f"with {tgt_conn.value} / {tgt_db.value}")
            store.save(pkg)
            status.set_text(f"Compared {len(pkg.items)} items with {tgt_conn.value} / {tgt_db.value}.")
            draw()

        async def check_drift() -> None:
            c = st.conn(pkg.source.conn)
            if not c:
                ui.notify("The package's Source connection is not set up here", type="warning")
                return
            inv = st.inventory(pkg.source.conn, pkg.source.database)
            try:
                if not st.session(pkg.source.conn).is_logged_in:
                    await st.session(pkg.source.conn).login()
                await inv.connect()
            except Exception as exc:
                status.set_text(describe_error(exc))
                return
            drift.clear()
            changed = 0
            for n, it in enumerate(pkg.items, 1):
                status.set_text(f"Checking {n} of {len(pkg.items)}: {it.r.label}")
                cur = await inv.get(it.r, fresh=True)
                if cur is None:
                    drift[it.ref] = "gone from Source"
                    changed += 1
                elif body_hash(cur["body"]) != it.source_hash:
                    drift[it.ref] = "changed on Source"
                    changed += 1
                else:
                    drift[it.ref] = "unchanged"
            status.set_text(f"{changed} item(s) changed on Source since they were added."
                            + (" Use Refresh from Source (tick them, then Refresh) to take the new version."
                               if changed else ""))
            pkg.log("drift check", f"{changed} changed")
            store.save(pkg)
            draw()
            if changed:
                refresh_btn.set_visibility(True)

        async def refresh_from_source() -> None:
            inv = st.inventory(pkg.source.conn, pkg.source.database)
            sel = await grid.get_selected_rows()
            refs = {r["ref"] for r in sel}
            entries = []
            for it in pkg.items:
                if it.ref in refs:
                    obj = await inv.get(it.r)
                    if obj:
                        entries.append({"obj": obj, "reason": it.reason, "via": []})
                        drift[it.ref] = "refreshed"
            store.add(pkg, entries)
            ui.notify(f"Refreshed {len(entries)} item(s) from Source", type="positive")
            draw()

        with detail:
            refresh_btn = ui.button("Refresh ticked from Source", icon="sync",
                                    on_click=refresh_from_source).props("no-caps")
            refresh_btn.set_visibility(False)

        async def remove() -> None:
            sel = await grid.get_selected_rows()
            refs = list({r["ref"] for r in sel})
            if not refs:
                ui.notify("Tick the items to remove", type="warning")
                return
            n = store.remove(pkg, refs)
            ui.notify(f"Removed {n} item(s)", type="positive")
            draw()

        async def on_cell(e) -> None:
            args = e.args
            ref = (args.get("data") or {}).get("ref")
            it = pkg.item(ref) if ref else None
            if it is None or args.get("colId") != "diff":
                return
            tgt = target_inv()
            t = None
            if tgt is not None:
                try:
                    if not st.session(tgt_conn.value).is_logged_in:
                        await st.session(tgt_conn.value).login()
                    t = await tgt.get(it.r)
                except Exception as exc:
                    ui.notify(describe_error(exc), type="negative", multi_line=True)
            src = store.frozen(pkg, it.ref)
            open_diff(it.r, src, t, source_name=f"package copy ({it.added[:10]})",
                      target_name=f"{tgt_conn.value} / {tgt_db.value}" if tgt else "Target",
                      result=engine.compare(it.r, src, t, target_version=tgt.version if tgt else ""))

        grid.on("cellClicked", on_cell)

        def on_edit(e) -> None:
            data = e.args.get("data") or {}
            it = pkg.item(data.get("ref", ""))
            if it is not None and e.args.get("colId") == "note":
                it.note = data.get("note", "") or ""
                store.save(pkg)

        grid.on("cellValueChanged", on_edit)

        async def export() -> None:
            name = f"{pkg.id}.xlsx"
            path = await pick_save_file(name, ("Excel workbooks (*.xlsx)",))
            from .. import paths

            out = path or str(paths.REPORTS_DIR / name)
            write_package_report(pkg, out)
            ui.notify(f"Saved {out}", type="positive", multi_line=True)
            if not path:
                ui.download(out)

        def rename_dialog() -> None:
            with ui.dialog() as dlg, ui.card():
                name = ui.input("Name", value=pkg.name).classes("w-80")

                def go() -> None:
                    store.rename(pkg, name.value or pkg.name)
                    title.set_text(pkg.name)
                    dlg.close()

                with ui.row():
                    ui.button("Cancel", on_click=dlg.close).props("flat")
                    ui.button("Save", on_click=go)
            dlg.open()

        def dup() -> None:
            new = store.duplicate(pkg, f"{pkg.name} (copy)")
            open_pkg(new.id)

        def delete_dialog() -> None:
            with ui.dialog() as dlg, ui.card():
                ui.label(f"Delete package '{pkg.name}' and its saved object copies? This cannot be undone.")
                with ui.row():
                    ui.button("Cancel", on_click=dlg.close).props("flat")

                    def go() -> None:
                        store.delete(pkg.id)
                        st.settings.package_id = None
                        st.save_settings()
                        dlg.close()
                        ui.navigate.to("/packages")

                    ui.button("Delete", color="negative", on_click=go)
            dlg.open()

        draw()
