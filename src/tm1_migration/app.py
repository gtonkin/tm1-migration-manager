"""Entry point: registers the pages and starts NiceGUI as a desktop window (or a browser tab)."""

from __future__ import annotations

import argparse

from nicegui import app, ui

from .core.state import get_state


def register_pages() -> None:
    from .ui import compare_page, connections_page, packages_page, settings_page  # noqa: F401


def setup_logging() -> None:
    """Errors and tracebacks go to data/tm1-migration-manager.log (rotated at 2 MB, 3 kept)."""
    import logging
    from logging.handlers import RotatingFileHandler

    from . import paths

    paths.DATA_DIR.mkdir(parents=True, exist_ok=True)
    h = RotatingFileHandler(paths.DATA_DIR / "tm1-migration-manager.log", maxBytes=2_000_000, backupCount=3,
                            encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    log = logging.getLogger("tm1_migration")
    log.setLevel(logging.INFO)
    if not log.handlers:
        log.addHandler(h)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="tm1-migration-manager")
    parser.add_argument("--browser", action="store_true", help="open in a browser tab instead of a desktop window")
    parser.add_argument("--port", type=int, default=8767,
                        help="port (8767, so it can run beside TM1 Health Check on 8766 and PAW Workbench on 8765)")
    parser.add_argument("--no-show", action="store_true", help=argparse.SUPPRESS)
    args, _ = parser.parse_known_args(argv)

    setup_logging()
    register_pages()
    state = get_state()
    app.on_shutdown(state.close_all)
    common = dict(title="TM1 Migration Manager", reload=False, dark=False, favicon="🔀", show_welcome_message=False,
                  port=args.port)
    if args.browser:
        ui.run(host="127.0.0.1", show=not args.no_show, **common)
    else:
        ui.run(native=True, window_size=(1600, 960), **common)
