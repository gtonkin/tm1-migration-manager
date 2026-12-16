"""Settings: exclude patterns, cache age, member limit, and clearing the disk cache."""

from __future__ import annotations

from nicegui import ui

from .. import paths
from ..core.state import get_state
from .common import frame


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
