"""Deploy tab (packages): list, create, open; each package's items by type or by dependency; remove, diff,
re-compare, drift check, notes, history, Excel export, and deploy to the Target (dry run first, then the writes,
with a log and a backup of what changed per run)."""

from __future__ import annotations

import logging
from typing import Any

from nicegui import ui

from ..compare import engine
from ..compare.workflow import fetch_group, last_updated
from ..core.state import get_state
from ..inventory.cache import body_hash
from ..packages.store import Package, PackageItem
from ..report.xlsx import write_package_report
from .common import (ACTION_FORMAT_JS, ACTION_STYLE_JS, STATUS_STYLE_JS, busy, describe_error, frame,
                     pick_save_file)
from .diff import open_diff

log = logging.getLogger("tm1_migration.ui")


def _item_row(it: PackageItem, depth: int = 0, link: str = "", drift: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        "key": f"{it.ref}#{depth}#{link}", "ref": it.ref, "type": it.r.type_label,
        "name": ("    " * depth) + it.r.label, "link": link or ("selected" if it.reason == "selected" else ""),
        "status": it.status, "action": it.action, "change": f"+{it.plus} / -{it.minus}" if (it.plus or it.minus) else "",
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

    with frame("Deploy"):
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
                recmp_btn = ui.button("Refresh comparison", icon="compare_arrows",
                                      on_click=lambda: recompare_busy()).props("no-caps")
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
                    {"field": "link", "headerName": "Object Type", "width": 120,
                     "headerTooltip": "How the row relates to its parent: selected (picked), dimension, control, "
                                      "view, rules, reads, writes..."},
                    {"field": "status", "headerName": "Status", "width": 110, ":cellStyle": STATUS_STYLE_JS},
                    {"field": "action", "headerName": "Deploy action", "width": 120, ":cellStyle": ACTION_STYLE_JS,
                     ":valueFormatter": ACTION_FORMAT_JS},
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

            with ui.card().classes("w-full gap-2"):
                with ui.row().classes("items-center gap-4 w-full"):
                    ui.label("Deploy to Target").classes("font-semibold")
                    sw_members = ui.switch("Insert new members", value=pkg.options.get("insert_members", True)) \
                        .tooltip("Add Source-only members and their parent links. Members are never deleted or moved.")
                    sw_values = ui.switch("Copy attribute values", value=pkg.options.get("attr_values", True)) \
                        .tooltip("Write the Source's attribute values (overwriting the Target's)")
                    ui.space()
                    recmp2_btn = ui.button("Refresh comparison", icon="sync",
                                           on_click=lambda: recompare_busy()).props("no-caps outline").mark(
                        "refresh-compare").tooltip("Read the Source and the Target again (at the current member limit), "
                                                        "update package copies that changed on the Source, and "
                                                        "compare every item")
                    dry_btn = ui.button("Dry run", icon="fact_check", on_click=lambda: deploy(dry=True)).props(
                        "no-caps outline").mark("dry-run")
                    dep_btn = ui.button("Deploy to Target", icon="rocket_launch",
                                        on_click=lambda: deploy(dry=False)).props(
                        "no-caps color=deep-orange").mark("deploy")
                    cancel_btn = ui.button("Cancel", icon="stop_circle", on_click=lambda: ask_cancel()).props(
                        "no-caps color=negative").mark("cancel-deploy")
                    cancel_btn.set_visibility(False)
                ui.label("Dry run and Deploy always read the Target fresh and compare the ticked items again "
                         "first, and the table shows that new comparison. Only the ticked items are deployed. "
                         "Cancel stops before the next call (a call already sent finishes). Order: dimensions (members, links, attributes, values), subsets, new cubes, views, "
                         "processes, rules, chores (inactive). Existing cubes are never recreated, members are "
                         "never deleted, and SaveDataAll is never called. Every call is shown before anything is "
                         "written. Cube data copy is not in this version yet.").classes("text-xs text-gray-500")
                deploy_status = ui.label().classes("text-sm whitespace-pre-wrap")
                deploy_bar = ui.linear_progress(value=0, show_value=False).props("instant-feedback")
                deploy_bar.set_visibility(False)

                with ui.row().classes("items-center gap-2 w-full"):
                    runs_box = ui.row().classes("items-center gap-2 text-sm")
                    ui.space()
                    ui.button("Deploy logs", icon="history", on_click=lambda: logs_dialog()).props(
                        "no-caps flat").mark("deploy-logs")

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

        def run_text(r: dict[str, Any]) -> str:
            return (f"{r['at'][:19].replace('T', ' ')} UTC  {'Dry run' if r['dry_run'] else 'Deploy'} to "
                    f"{r['target']}: " + ", ".join(f"{v} {k}" for k, v in sorted(r["counts"].items())))

        def draw_runs() -> None:
            from .. import paths
            from ..deploy import writer

            runs_box.clear()
            with runs_box:
                runs = writer.list_runs(paths.DEPLOYS_DIR, pkg.id)
                if not runs:
                    ui.label("No deploys or dry runs yet.").classes("text-gray-500")
                    return
                last = runs[0]
                ui.label("Latest: " + run_text(last))
                if last["log"]:
                    ui.button("Download log", icon="download", on_click=lambda: download_log(last["log"])).props(
                        "flat dense no-caps")

        async def download_log(path: Any) -> None:
            """Save a copy where the person picks (desktop window), or download it (browser)."""
            import shutil
            from pathlib import Path

            src = Path(path)
            dest = await pick_save_file(src.name, ("Excel workbooks (*.xlsx)",))
            if dest:
                shutil.copyfile(src, dest)
                ui.notify(f"Saved {dest}", type="positive", multi_line=True)
            else:
                ui.download(src)

        def logs_dialog() -> None:
            """Every deploy and dry run of this package, newest first: view the calls, or download the log."""
            from .. import paths
            from ..deploy import writer

            runs = writer.list_runs(paths.DEPLOYS_DIR, pkg.id)
            with ui.dialog() as dlg, ui.card().classes("w-[60rem] max-w-full gap-1"):
                with ui.row().classes("items-center w-full"):
                    ui.label(f"Deploy logs: {pkg.name}").classes("text-lg font-semibold")
                    ui.space()
                    ui.button(icon="close", on_click=dlg.close).props("flat round")
                if not runs:
                    ui.label("No deploys or dry runs yet.").classes("text-gray-500")
                for r in runs:
                    with ui.row().classes("items-center gap-2 w-full text-sm"):
                        ui.label(run_text(r)).classes("grow")
                        ui.button("View", on_click=lambda r=r: calls_dialog(
                            r["steps"], r["items"], str(r["folder"]), title=run_text(r), log=r["log"])).props(
                            "flat dense no-caps")
                        if r["log"]:
                            ui.button("Download", icon="download", on_click=lambda r=r: download_log(r["log"])
                                      ).props("flat dense no-caps")
            dlg.open()

        def calls_dialog(steps: list[dict[str, Any]], items: list[dict[str, Any]], folder: str = "",
                         then: Any = None, title: str = "", log: Any = None) -> None:
            """The items with what will happen to them, and every call (method, path, result)."""
            with ui.dialog().props("maximized") as dlg, ui.card().classes("w-full h-full gap-2"):
                with ui.row().classes("items-center w-full"):
                    ui.label(title or "Deploy calls").classes("text-lg font-semibold")
                    ui.space()
                    if log:
                        ui.button("Download log", icon="download", on_click=lambda: download_log(log)).props(
                            "no-caps outline").mark("download-log")
                    ui.button(icon="close", on_click=dlg.close).props("flat round")
                if folder:
                    ui.label(f"Log, plan and backup: {folder}").classes("text-xs text-gray-500 break-all")
                ui.aggrid({
                    "columnDefs": [{"field": "label", "headerName": "Item", "width": 320},
                                   {"field": "action", "headerName": "Deploy action", "width": 120,
                                    ":cellStyle": ACTION_STYLE_JS, ":valueFormatter": ACTION_FORMAT_JS},
                                   {"field": "status", "headerName": "Result", "width": 90},
                                   {"field": "reason", "headerName": "Reason", "width": 380, "tooltipField": "reason"},
                                   {"field": "findings", "headerName": "Findings", "width": 420,
                                    "tooltipField": "findings"}],
                    "rowData": [{**i, "findings": "; ".join(i.get("findings") or [])} for i in sorted(
                        items, key=lambda i: {"failed": 0, "deploy": 1, "done": 2}.get(i.get("status"), 3))],
                    "defaultColDef": {"resizable": True, "sortable": True, "filter": True},
                    "tooltipShowDelay": 300}, auto_size_columns=False).classes("w-full h-[30vh]")
                ui.aggrid({
                    "columnDefs": [{"field": "n", "headerName": "#", "width": 60},
                                   {"field": "what", "headerName": "What", "width": 420, "tooltipField": "what"},
                                   {"field": "method", "headerName": "Call", "width": 80},
                                   {"field": "path", "headerName": "Path", "width": 360, "tooltipField": "path"},
                                   {"field": "status", "headerName": "Result", "width": 90},
                                   {"field": "detail", "headerName": "Detail", "width": 400, "tooltipField": "detail"}],
                    "rowData": [{"n": n, **{k: v for k, v in st_.items() if k != "body"}}
                                for n, st_ in enumerate(steps, 1)],
                    "defaultColDef": {"resizable": True, "sortable": True, "filter": True},
                    "tooltipShowDelay": 300}, auto_size_columns=False).classes("w-full grow")
                if then is not None:
                    then(dlg)
            dlg.open()

        cancel_flag = {"on": False}

        def ask_cancel() -> None:
            cancel_flag["on"] = True
            cancel_btn.props("loading")
            deploy_status.set_text(deploy_status.text + "\nCancelling: stopping before the next call…")

        def show_cancel(on: bool) -> None:
            cancel_flag["on"] = False
            cancel_btn.props(remove="loading")
            cancel_btn.set_visibility(on)

        async def deploy(dry: bool) -> None:
            show_cancel(True)
            try:
                async with busy(dry_btn, dep_btn, recmp2_btn):
                    await _deploy(dry)
            finally:
                show_cancel(False)

        async def _deploy(dry: bool) -> None:
            from .. import paths
            from ..deploy import writer

            tgt = target_inv()
            c = st.conn(tgt_conn.value)
            if tgt is None or c is None:
                ui.notify("Pick a Target first", type="warning")
                return
            if not pkg.items:
                ui.notify("The package is empty", type="warning")
                return
            only = {r["ref"] for r in await grid.get_selected_rows()}
            if not only:
                ui.notify("Tick the items to deploy first (the box in the header ticks them all)", type="warning")
                return
            if not dry and not c.allow_deploy:
                ui.notify(f"'{c.name}' is not marked Allow deploy. Edit the connection on the Connections page "
                          "to turn it on (test or scratch databases). A dry run works without it.",
                          type="warning", multi_line=True, close_button="OK", timeout=0)
                return
            pkg.options["insert_members"], pkg.options["attr_values"] = sw_members.value, sw_values.value
            pkg.target.conn, pkg.target.database = tgt_conn.value, tgt_db.value
            store.save(pkg)
            deploy_bar.set_visibility(True)
            deploy_bar.props("indeterminate")
            try:
                if not st.session(tgt_conn.value).is_logged_in:
                    deploy_status.set_text(f"Signing in to {c.name}")
                    await st.session(tgt_conn.value).login()
                deploy_status.set_text("Reading the Target's object names")
                await tgt.connect()  # fresh names: what exists on the Target now decides Add or Overwrite
            except Exception as exc:
                deploy_status.set_text(describe_error(exc))
                deploy_bar.props(remove="indeterminate")
                deploy_bar.set_visibility(False)
                return
            target_name = f"{c.name} / {tgt_db.value}"
            try:
                source = st.tm1(pkg.source.conn, pkg.source.database) if st.conn(pkg.source.conn) else None
                big = [it.r.label for it in pkg.items if it.ref in only and it.r.type == "dim" and any(
                    "Truncated" in hb for hb in ((store.frozen(pkg, it.ref) or {}).get("body", {})
                                                 .get("Hierarchies") or {}).values())]
                if big and source is not None and not st.session(pkg.source.conn).is_logged_in:
                    sc = st.conn(pkg.source.conn)
                    deploy_status.set_text(
                        f"Signing in to the Source ({sc.name}) to read all members of {', '.join(big[:3])}"
                        + (" and more" if len(big) > 3 else "") + ": the package holds only their counts"
                        + ("; finish signing in in the browser window" if sc.is_oauth else ""))
                    await st.session(pkg.source.conn).login()
                plan = await writer.build_plan(
                    pkg, store, tgt.c, tgt, writer.Options(sw_members.value, sw_values.value),
                    target_name=target_name, progress=deploy_status.set_text, source=source, only=only,
                    cancelled=lambda: cancel_flag["on"])
            except writer.PlanCancelled as exc:
                deploy_status.set_text(str(exc))
                return
            except Exception as exc:
                deploy_status.set_text("Building the plan failed: " + describe_error(exc))
                return
            finally:
                deploy_bar.props(remove="indeterminate")
                deploy_bar.set_visibility(False)
            import getpass

            sc = st.conn(pkg.source.conn)
            plan.source = f"{sc.name if sc else pkg.source.conn} / {pkg.source.database}"
            tm1_user = (st.session(tgt_conn.value).user or {}).get("name") or ""
            plan.user = getpass.getuser() + (f" (TM1 user {tm1_user})" if tm1_user else "")
            for ip in plan.items:  # the fresh comparison goes into the package and the table
                if ip.result:
                    store.set_result(pkg, ip.item, ip.result, save=False)
            store.save(pkg)
            draw()
            calls = [s_ for s_ in plan.steps if s_.method != "NOTE"]
            n_dep, n_skip = len(plan.to_deploy), sum(1 for i in plan.items if i.status == "skip")
            summary_text = (f"{len(only)} ticked: {n_dep} item(s) to deploy with {len(calls)} call(s); {n_skip} skipped "
                            f"(hover Reason for why). Target: {target_name} (TM1 {plan.version}).")
            deploy_status.set_text(summary_text)
            if dry:
                folder = writer.save_run(plan, writer.run_dir(paths.DEPLOYS_DIR, pkg.id), dry_run=True)
                pkg.log("dry run", f"to {target_name}: {n_dep} to deploy, {len(calls)} calls, {n_skip} skipped")
                store.save(pkg)
                draw()
                draw_runs()
                calls_dialog([writer.asdict(s_) for s_ in plan.steps], [writer.asdict(i) for i in plan.items],
                             str(folder), title=f"Dry run: {summary_text}",
                             log=folder / writer.log_name(folder, True))
                return

            def confirm(dlg) -> None:
                with ui.row().classes("items-center gap-3 w-full"):
                    if not calls:
                        ui.label("Nothing to write.").classes("text-orange-700")
                        return
                    typed = None
                    if c.role == "prod":
                        ui.label(f"{c.name} is a production connection. Type the package name to deploy:") \
                            .classes("text-red-700 font-medium")
                        typed = ui.input(placeholder=pkg.name).classes("w-72").mark("confirm-name")
                    ui.space()
                    ui.button("Cancel", on_click=dlg.close).props("flat")

                    async def go() -> None:
                        if typed is not None and (typed.value or "").strip() != pkg.name:
                            ui.notify("Type the package name exactly to deploy to production", type="warning")
                            return
                        dlg.close()
                        show_cancel(True)
                        try:
                            async with busy(dry_btn, dep_btn, recmp2_btn):
                                await run(plan)
                        finally:
                            show_cancel(False)

                    ui.button(f"Deploy {len(calls)} call(s) to {target_name}", icon="rocket_launch",
                              on_click=go).props("no-caps color=deep-orange").mark("deploy-now")

            calls_dialog([writer.asdict(s_) for s_ in plan.steps], [writer.asdict(i) for i in plan.items],
                         then=confirm, title=f"Check before deploying: {summary_text}")

        async def run(plan) -> None:
            from .. import paths
            from ..deploy import writer

            tgt = target_inv()
            c = st.conn(tgt_conn.value)
            deploy_bar.set_visibility(True)
            deploy_bar.value = 0

            def prog(done: int, total: int, what: str) -> None:
                deploy_bar.value = done / max(total, 1)
                deploy_status.set_text(f"Call {done} of {total}: {what}")

            try:
                await writer.run_plan(plan, tgt.c, c, progress=prog, cancelled=lambda: cancel_flag["on"])
            except Exception as exc:
                deploy_status.set_text("Deploy stopped: " + describe_error(exc))
                return
            finally:
                deploy_bar.set_visibility(False)
            folder = writer.save_run(plan, writer.run_dir(paths.DEPLOYS_DIR, pkg.id), dry_run=False)
            counts: dict[str, int] = {}
            for i in plan.items:
                counts[i.status] = counts.get(i.status, 0) + 1
            failed = [s_ for s_ in plan.steps if s_.status == "failed"]
            text = ", ".join(f"{v} {k}" for k, v in sorted(counts.items()))
            stopped = any(s_.status == "cancelled" for s_ in plan.steps)
            pkg.log("deploy cancelled" if stopped else "deployed",
                    f"to {plan.target}: {text}; {len(failed)} call(s) failed; log in {folder.name}")
            store.save(pkg)
            deploy_status.set_text(("Cancelled part way. " if stopped else "")
                                   + f"Deployed to {plan.target}: {text}. "
                                   + (f"{len(failed)} call(s) failed; see Deploy runs. " if failed else "")
                                   + "Comparing again…")
            ui.notify(f"Deploy finished: {text}", type="warning" if failed else "positive", multi_line=True)
            # the result and its log first: the comparison afterwards can take minutes
            draw_runs()
            calls_dialog([writer.asdict(s_) for s_ in plan.steps], [writer.asdict(i) for i in plan.items],
                         str(folder), title=f"Deploy result: {text}", log=folder / writer.log_name(folder, False))
            try:
                await tgt.connect()  # new objects now exist on the Target
            except Exception:
                pass
            await recompare(quiet_source=True)

        def save_view() -> None:
            pkg.ui["view"] = view.value
            store.save(pkg)
            draw()

        view.on_value_change(lambda _: save_view())

        def target_inv():
            if not tgt_conn.value or not tgt_db.value:
                return None
            return st.inventory(tgt_conn.value, tgt_db.value)

        async def recompare(from_source: bool = True, quiet_source: bool = False) -> None:
            """Compare every package item with the Target, read fresh. With from_source, each item is first read
            again from the Source (at the current member limit) and the package copy is replaced where it changed,
            so the lines show what the Source holds now. quiet_source: only when already signed in to the Source
            (no browser sign-in after a deploy)."""
            tgt = target_inv()
            if tgt is None:
                ui.notify("Pick a Target", type="warning")
                return
            try:
                if not st.session(tgt_conn.value).is_logged_in:
                    await st.session(tgt_conn.value).login()
                status.set_text("Reading the Target's object names")
                await tgt.connect()  # fresh names: objects added since the last read show as existing
            except Exception as exc:
                status.set_text(describe_error(exc))
                log.warning("refresh comparison: Target not read: %s", describe_error(exc).splitlines()[0])
                return
            src_inv = None
            src_note = ""
            sc = st.conn(pkg.source.conn)
            if from_source and sc is not None:
                try:
                    if not st.session(pkg.source.conn).is_logged_in:
                        if quiet_source:
                            raise RuntimeError("not signed in")
                        status.set_text(f"Signing in to the Source ({sc.name})"
                                        + ("; finish signing in in the browser window" if sc.is_oauth else ""))
                        await st.session(pkg.source.conn).login()
                    status.set_text("Reading the Source's object names")
                    src_inv = st.inventory(pkg.source.conn, pkg.source.database)
                    await src_inv.connect()
                except Exception as exc:
                    src_inv = None
                    src_note = (" The Source was not read again (" + describe_error(exc).splitlines()[0]
                                + "), so the package copies were compared.")
                    log.warning("refresh comparison: Source not read: %s", describe_error(exc).splitlines()[0])
            elif from_source:
                src_note = " The package's Source connection is not set up here, so the package copies were compared."
            pkg.target.conn, pkg.target.database = tgt_conn.value, tgt_db.value
            log.info("refresh comparison: package %s, Source %s, Target %s / %s", pkg.name,
                     "live" if src_inv else "package copies", tgt_conn.value, tgt_db.value)
            refreshed: set[str] = set()
            src_read: set[str] = set()
            updates: list[dict[str, Any]] = []
            gone = 0
            for n, it in enumerate(pkg.items, 1):
                status.set_text(f"Comparing {n} of {len(pkg.items)}: {it.r.label}")
                src = store.frozen(pkg, it.ref)
                try:
                    if src_inv is not None:
                        sg = fetch_group(it.r)
                        cur = await src_inv.get(it.r, fresh=sg not in src_read)
                        src_read.add(sg)
                        if cur is None:
                            drift[it.ref] = "gone from Source"
                            gone += 1
                        elif body_hash(cur["body"]) != it.source_hash:
                            updates.append({"obj": cur, "reason": it.reason, "via": []})
                            drift[it.ref] = "updated from Source"
                            src = cur
                        else:
                            drift[it.ref] = "unchanged"
                    g = fetch_group(it.r)
                    t = await tgt.get(it.r, fresh=g not in refreshed)
                    refreshed.add(g)
                    res = engine.compare(it.r, src, t, target_version=tgt.version)
                    store.set_result(pkg, it.ref, res.as_dict(), (t or {}).get("meta", {}) if t else {}, save=False)
                    log.info("compared %s: %s %s", it.r.label, res.status, res.action or "")
                except Exception as exc:
                    store.set_result(pkg, it.ref, {"status": "Error", "findings": [
                        {"level": "blocker", "text": describe_error(exc)[:300]}]}, save=False)
                    log.warning("compare %s failed: %s", it.r.label, describe_error(exc).splitlines()[0])
            if updates:
                store.add(pkg, updates)
                for u in updates:
                    log.info("package copy of %s replaced with the Source's current version", u["obj"]["ref"])
            pkg.log("compared", f"with {tgt_conn.value} / {tgt_db.value}"
                    + (f"; {len(updates)} item(s) updated from Source" if updates else ""))
            store.save(pkg)
            status.set_text(f"Compared {len(pkg.items)} items with {tgt_conn.value} / {tgt_db.value}."
                            + (f" {len(updates)} item(s) changed on the Source and were updated in the package "
                               "(Drift column)." if updates else (" The Source is unchanged." if src_inv else ""))
                            + (f" {gone} item(s) are gone from the Source." if gone else "") + src_note)
            draw()

        async def recompare_busy() -> None:
            async with busy(recmp_btn, recmp2_btn, dry_btn, dep_btn):
                await recompare()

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
                    obj = await inv.get(it.r, fresh=True)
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

        async def on_selection(_) -> None:
            n = len({r["ref"] for r in await grid.get_selected_rows()})
            dry_btn.set_text(f"Dry run ({n} ticked)" if n else "Dry run")
            dep_btn.set_text(f"Deploy {n} ticked to Target" if n else "Deploy to Target")

        grid.on("selectionChanged", on_selection, throttle=0.3)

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
        draw_runs()
