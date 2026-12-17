"""Settings: exclude patterns, cache age, member limit, known v11-to-v12 issues, and clearing the disk cache."""

from __future__ import annotations

from nicegui import ui

from .. import paths
from ..core import known_issues
from ..core.state import get_state
from .common import frame, pick_save_file


@ui.page("/settings")
def settings_page() -> None:
    st = get_state()
    s = st.settings
    with frame("Settings"):
        with ui.card().classes("w-[44rem] gap-2"):
            ui.label("Exclude patterns").classes("font-semibold")
            ui.label("Objects whose names match are left out of the tree and of dependency lists (an object you "
                     "pick yourself is always kept). One pattern per line; * matches anything; case is ignored. "
                     "Same idea as the Ignore list in a TM1 Git project.").classes("text-sm text-gray-600")
            pats = ui.textarea(value="\n".join(s.exclude)).classes("w-full").props("rows=8")
            ui.label("Cache").classes("font-semibold mt-4")
            ui.label("Objects read from a server are kept on disk under data/cache. An object with a server timestamp "
                     "(for example a cube's LastSchemaUpdate) is read again when that timestamp changes; anything else "
                     "is read again after this many hours. Compare always reads Target fresh.").classes(
                "text-sm text-gray-600")
            age = ui.number("Cache age (hours)", value=s.max_age_h, min=0, max=24 * 30).classes("w-48")
            ui.label("Large dimensions").classes("font-semibold mt-4")
            ui.label("A hierarchy or static subset with more members than this is counted, not read element by "
                     "element, and shows as Skipped in Compare. This keeps big dimensions such as Customer or "
                     "Product from timing out. Raise it to compare them in full.").classes("text-sm text-gray-600")
            limit = ui.number("Member limit", value=s.max_members, min=1, max=1_000_000, step=100,
                              format="%d").classes("w-48")

            def save() -> None:
                s.exclude = [p.strip() for p in (pats.value or "").splitlines() if p.strip()]
                s.max_age_h = float(age.value or 24)
                s.max_members = int(limit.value or 100)
                for inv in st._inventories.values():
                    inv.max_members = s.max_members
                st.save_settings()
                ui.notify("Saved", type="positive")

            ui.button("Save", on_click=save)
        with ui.card().classes("w-[44rem] gap-2"):
            ui.label("Known v11 to v12 issues").classes("font-semibold")
            ui.label("Used when the Target is TM1 v12 (PA as a Service). One issue per line: "
                     "type | name | action | note. Type is function (a TI function a process calls), cube (also "
                     "covers its rules and views) or dimension (also covers its subsets). * matches anything, for "
                     "example }Stats*. For a cube or dimension, action block stops the deploy: the item shows \u26A0 Not on v12 "
                     "and cannot be ticked; warn deploys it with a warning. Functions always warn: the process "
                     "still migrates, and each use is listed with its section and line in Findings and on the "
                     "Findings sheet of the Excel export. Lines starting with # are ignored.").classes(
                "text-sm text-gray-600")
            cur = s.v12_issues if s.v12_issues is not None else known_issues.default_lines()
            issues = ui.textarea(value="\n".join(cur)).classes("w-full font-mono text-xs").props("rows=14")
            issue_msg = ui.label().classes("text-sm whitespace-pre-wrap")

            def save_issues() -> None:
                lines = [ln.rstrip() for ln in (issues.value or "").splitlines() if ln.strip()]
                found, bad = known_issues.parse(lines)
                if bad:
                    issue_msg.set_text("Not saved. Fix these lines:\n" + "\n".join(bad))
                    issue_msg.classes(replace="text-sm whitespace-pre-wrap text-red-700")
                    return
                s.v12_issues = None if lines == known_issues.default_lines() else lines
                st.save_settings()
                issue_msg.set_text(f"Saved {len(found)} issue(s). Compare again to apply them to the table.")
                issue_msg.classes(replace="text-sm whitespace-pre-wrap text-green-700")

            def reset_issues() -> None:
                issues.set_value("\n".join(known_issues.default_lines()))
                issue_msg.set_text("Defaults loaded; press Save to keep them.")
                issue_msg.classes(replace="text-sm whitespace-pre-wrap text-gray-600")

            with ui.row():
                ui.button("Save issues", on_click=save_issues).mark("save-issues")
                ui.button("Reset to defaults", on_click=reset_issues).props("flat")
        with ui.card().classes("w-[60rem] max-w-full gap-2"):
            ui.label("Execution log").classes("font-semibold")
            ui.label("Every step the app takes, for troubleshooting: sign-ins, compares, deploy plans, each REST "
                     "call (method, path, HTTP status, time, size) and every error, with UTC times. Request bodies, "
                     "passwords, keys and tokens are never written. Kept in data/logs (5 files of 5 MB). Download "
                     "it and send it along when something goes wrong.").classes("text-sm text-gray-600")
            filt = ui.input("Filter (for example WARNING, Customer or tm1.Update)").props("dense clearable") \
                .classes("w-96")
            box = ui.code("", language="text").classes("w-full max-h-[50vh] overflow-auto text-xs").mark("exec-log")

            def show_log() -> None:
                box.set_content(tail_log(filt.value or "") or "The execution log is empty.")

            async def download() -> None:
                import shutil
                import time

                out = paths.REPORTS_DIR / time.strftime("execution-log-%Y%m%d-%H%M%SZ.txt", time.gmtime())
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(full_log(), encoding="utf-8")
                dest = await pick_save_file(out.name, ("Text files (*.txt)",))
                if dest:
                    shutil.copyfile(out, dest)
                    ui.notify(f"Saved {dest}", type="positive", multi_line=True)
                else:
                    ui.download(out)

            filt.on("keydown.enter", lambda _: show_log())
            with ui.row():
                ui.button("Refresh", icon="refresh", on_click=show_log).props("no-caps").mark("exec-log-refresh")
                ui.button("Download", icon="download", on_click=download).props("no-caps outline") \
                    .mark("exec-log-download")
            show_log()
        with ui.card().classes("w-[44rem] gap-2"):
            ui.label("Cached databases").classes("font-semibold")
            root = paths.CACHE_DIR
            found = sorted(p for p in root.glob("*/*") if p.is_dir()) if root.exists() else []
            if not found:
                ui.label("Nothing cached yet.").classes("text-sm text-gray-500")
            for d in found:
                with ui.row().classes("items-center w-full"):
                    n = sum(1 for _ in d.rglob("*.json"))
                    ui.label(f"{d.parent.name} / {d.name}: {n} files").classes("text-sm")
                    ui.space()

                    def clear(d=d) -> None:
                        from ..inventory.cache import DiskCache

                        DiskCache(root, d.parent.name, d.name).clear()
                        st._inventories.clear()
                        ui.notify(f"Cleared the cache index for {d.parent.name} / {d.name}", type="positive")

                    ui.button("Clear", on_click=clear).props("flat dense no-caps")


def _log_files() -> list:
    """The execution log and its rotated copies, oldest first."""
    base = paths.EXEC_LOG
    olds = sorted((p for p in base.parent.glob(base.name + ".*") if p.suffix.lstrip(".").isdigit()),
                  key=lambda p: -int(p.suffix[1:]))
    return [*olds, base] if base.exists() else olds


def full_log() -> str:
    return "".join(p.read_text(encoding="utf-8", errors="replace") for p in _log_files())


def tail_log(filter_text: str = "", lines: int = 500) -> str:
    """The last `lines` lines (matching the filter, case ignored), newest last."""
    out: list[str] = []
    f = filter_text.lower()
    for p in reversed(_log_files()):
        rows = p.read_text(encoding="utf-8", errors="replace").splitlines()
        if f:
            rows = [r for r in rows if f in r.lower()]
        out = rows + out
        if len(out) >= lines:
            break
    return "\n".join(out[-lines:])
