"""The Windows connection-reset noise filter."""

import asyncio
import sys

from tm1_migration import app


async def test_windows_reset_noise_is_dropped_and_other_errors_kept(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    loop = asyncio.get_running_loop()
    seen = []
    old = loop.get_exception_handler()
    loop.set_exception_handler(lambda lp, ctx: seen.append(ctx))
    try:
        app.quiet_windows_resets()
        h = loop.get_exception_handler()
        h(loop, {"message": "Exception in callback _ProactorBasePipeTransport._call_connection_lost(None)",
                 "exception": ConnectionResetError(10054, "forcibly closed")})
        assert seen == []
        h(loop, {"message": "something else", "exception": ValueError("x")})
        assert len(seen) == 1
    finally:
        loop.set_exception_handler(old)
