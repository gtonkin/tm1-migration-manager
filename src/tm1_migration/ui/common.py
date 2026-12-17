"""Shared page frame (header and navigation) and small helpers. Taken from TM1 Health Check."""

from __future__ import annotations

import contextlib


from contextlib import contextmanager
from pathlib import Path
from typing import Any

from nicegui import ui

from ..core.errors import describe_error  # noqa: F401  (re-exported for the pages)
from ..core.state import get_state

NAV = [
    ("/", "Connections", "settings_ethernet"),
    ("/compare", "Compare", "compare_arrows"),
    ("/packages", "Deploy", "rocket_launch"),
    ("/settings", "Settings", "tune"),
]

STATUS_CLASSES = {"New": "bg-green-100 text-green-900", "Differs": "bg-amber-100 text-amber-900",
                  "Blocker": "bg-red-200 text-red-900", "Same": "bg-gray-100 text-gray-600",
                  "Unresolved": "bg-red-50 text-red-800", "Error": "bg-red-200 text-red-900",
                  "Not compared": "bg-slate-50 text-slate-500", "Skipped": "bg-gray-100 text-gray-500 italic"}
STATUS_STYLE_JS = (
    "params => ({New: {background: '#dcfce7'}, Differs: {background: '#fef3c7'}, Blocker: {background: '#fecaca'}, "
    "Same: {color: '#6b7280'}, Skipped: {color: '#6b7280', fontStyle: 'italic'}, Unresolved: {background: '#fee2e2'}, Error: {background: '#fecaca'}})"
    "[params.value] || null")


ICON_PNG = Path(__file__).resolve().parents[1] / "assets" / "tm1mm.png"

ACTION_STYLE_JS = (
    "params => ({Add: {color: '#15803d', fontWeight: 600}, Overwrite: {color: '#b45309'}, "
    "Replace: {color: '#b91c1c', fontWeight: 600}, 'Add members': {color: '#15803d'}, Skip: {color: '#6b7280'}, "
    "Blocked: {background: '#fecaca', color: '#7f1d1d', fontWeight: 600}, "
    "'Not on v12': {background: '#fef3c7', color: '#92400e', fontWeight: 600}})[params.value] || null")
# a warning sign in front of actions a known v11-to-v12 issue stops
ACTION_FORMAT_JS = "params => params.value === 'Not on v12' ? '\u26A0 Not on v12' : (params.value || '')"


def pick(d: dict[str, Any], *keys: str, default: Any = "") -> Any:
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return default


def pair_text() -> str:
    st = get_state()
    s, t = st.source, st.target
    left = f"{st.conn(s[0]).name} / {s[1]}" if s else "no Source"
    right = f"{st.conn(t[0]).name} / {t[1]}" if t else "no Target"
    return f"{left}  →  {right}"


@contextmanager
def frame(title: str):
    st = get_state()
    ui.page_title(f"{title} · TM1 Migration Manager")
    with ui.header().classes("items-center gap-4 px-4 py-2 bg-slate-800"):
        ui.image(ICON_PNG).classes("w-7 h-7")
        ui.label("TM1 Migration Manager").classes("text-lg font-semibold")
        with ui.row().classes("gap-1"):
            for path, label, icon in NAV:
                ui.button(label, icon=icon, on_click=lambda p=path: ui.navigate.to(p)).props(
                    "flat dense no-caps color=white" + (" outline" if label == title else ""))
        ui.space()
        ui.label(pair_text()).classes("text-sm text-slate-200")
        pkg = st.settings.package_id
        if pkg and st.packages.exists(pkg):
            ui.label(f"Package: {st.packages.load(pkg).name}").classes("text-sm text-slate-300")
    with ui.column().classes("w-full p-4 gap-4"):
        yield


def status_badge(status: str) -> None:
    ui.label(status).classes(f"px-2 py-0.5 rounded text-sm font-medium {STATUS_CLASSES.get(status, '')}")


async def pick_save_file(default_name: str, file_types: tuple[str, ...]) -> str | None:
    from nicegui import app

    win = getattr(app.native, "main_window", None)
    if not win:
        return None
    try:
        import webview

        kind = webview.FileDialog.SAVE if hasattr(webview, "FileDialog") else webview.SAVE_DIALOG
        res = await win.create_file_dialog(dialog_type=kind, save_filename=default_name, file_types=file_types)
    except Exception:
        return None
    if not res:
        return None
    return str(res[0]) if isinstance(res, (list, tuple)) else str(res)


@contextlib.asynccontextmanager
async def busy(*buttons: Any):
    """While a long action runs: a spinner on its buttons, and they cannot be clicked again."""
    for b in buttons:
        b.props("loading")
        b.disable()
    try:
        yield
    finally:
        for b in buttons:
            b.props(remove="loading")
            b.enable()
