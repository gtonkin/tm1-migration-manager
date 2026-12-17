"""Entry point: registers the pages and starts NiceGUI as a desktop window (or a browser tab)."""

from __future__ import annotations

import argparse
import logging

from pathlib import Path

from nicegui import app, ui

from .core.state import get_state


def register_pages() -> None:
    from .ui import compare_page, connections_page, packages_page, settings_page  # noqa: F401


def setup_logging() -> None:
    """Two files under data/:
    tm1-migration-manager.log  errors and tracebacks (rotated at 2 MB, 3 kept)
    logs/execution.log         the execution log for troubleshooting: every step and every REST call with its
                               time (UTC), status and duration, no bodies or secrets (rotated at 5 MB, 5 kept).
                               Viewable and downloadable on the Settings page."""
    import logging
    import time as _time
    from logging.handlers import RotatingFileHandler

    from . import paths

    paths.DATA_DIR.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger("tm1_migration")
    log.setLevel(logging.DEBUG)
    for old in [x for x in log.handlers if getattr(x, "_tm1mm", False)]:  # set up again (tests move DATA_DIR)
        log.removeHandler(old)
        old.close()
    h = RotatingFileHandler(paths.DATA_DIR / "tm1-migration-manager.log", maxBytes=2_000_000, backupCount=3,
                            encoding="utf-8")
    h.setLevel(logging.WARNING)
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    h._tm1mm = True  # type: ignore[attr-defined]
    log.addHandler(h)
    paths.EXEC_LOG.parent.mkdir(parents=True, exist_ok=True)
    x = RotatingFileHandler(paths.EXEC_LOG, maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    fmt = logging.Formatter("%(asctime)s.%(msecs)03dZ %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%dT%H:%M:%S")
    fmt.converter = _time.gmtime
    x.setFormatter(fmt)
    x.setLevel(logging.DEBUG)
    x._tm1mm = True  # type: ignore[attr-defined]
    log.addHandler(x)
    log.info("app started")


def quiet_windows_resets() -> None:
    """On Windows, asyncio's Proactor loop prints "Exception in callback _ProactorBasePipeTransport.
    _call_connection_lost ... ConnectionResetError: [WinError 10054]" when the window or a browser drops a
    connection without closing it first. It is harmless (CPython issue 83413: the socket is already gone when
    asyncio tries to shut it down), so it goes to the log at debug level instead of the console. Other errors
    are still shown."""
    import asyncio
    import logging
    import sys

    if sys.platform != "win32":
        return
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()

    def handler(lp: asyncio.AbstractEventLoop, context: dict) -> None:
        exc = context.get("exception")
        where = f"{context.get('message', '')} {context.get('handle', '')}"
        if isinstance(exc, ConnectionResetError) and "_call_connection_lost" in where:
            logging.getLogger("tm1_migration").debug("ignored Windows connection reset: %s", exc)
            return
        if previous is not None:
            previous(lp, context)
        else:
            lp.default_exception_handler(context)

    loop.set_exception_handler(handler)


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
    app.on_startup(quiet_windows_resets)
    app.on_exception(lambda exc: logging.getLogger("tm1_migration").error(
        "unhandled error: %s", exc, exc_info=(type(exc), exc, exc.__traceback__)))
    # Our own icon (two databases and an arrow), used for the window, the taskbar and the browser tab.
    icon = Path(__file__).parent / "assets" / "tm1mm.ico"
    common = dict(title="TM1 Migration Manager", reload=False, dark=False, favicon=icon, show_welcome_message=False,
                  port=args.port)
    if args.browser:
        ui.run(host="127.0.0.1", show=not args.no_show, **common)
    else:
        ui.run(native=True, window_size=(1600, 960), **common)
