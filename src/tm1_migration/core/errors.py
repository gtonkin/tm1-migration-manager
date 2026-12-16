"""Turn an exception into text a person can act on: what failed, where, and how long it waited."""

from __future__ import annotations

import json
from urllib.parse import unquote, urlsplit


def short_url(url: str) -> str:
    """The TM1 part of a URL (after /api/v1/), decoded, without the host or tenant."""
    try:
        parts = urlsplit(str(url))
    except ValueError:
        return str(url)
    path = unquote(parts.path)
    i = path.rfind("/api/v1/")
    path = path[i + len("/api/v1/"):] if i >= 0 else path
    q = unquote(parts.query)
    return path + ("?" + q if q else "")


def describe_error(exc: BaseException) -> str:
    """Everything useful about a failed call. Never includes keys or tokens (they are in headers, not URLs)."""
    import httpx

    from ..tm1.client import IncompleteAnswer, Tm1Error

    if isinstance(exc, IncompleteAnswer):
        return (f"TM1 sent an incomplete answer ({exc.size:,} bytes; it was probably cut off because it was too "
                f"large).\nRequest: GET {short_url(exc.url)}\nDetail: {exc.detail}")

    if isinstance(exc, Tm1Error):
        lines = [f"HTTP {exc.status} from TM1", f"Request: {short_url(exc.url)}",
                 f"TM1 message: {exc.tm1_message or '(none)'}"]
        if exc.sent is not None:
            lines.append(f"Sent: {json.dumps(exc.sent)[:500]}")
        return "\n".join(lines)
    req = getattr(exc, "_request", None)  # httpx keeps it here; .request raises when it is missing
    where = f"\nRequest: {req.method} {short_url(str(req.url))}" if req is not None else ""
    if isinstance(exc, httpx.TimeoutException):
        waited = getattr(exc, "waited_s", None)
        kind = {"ReadTimeout": "TM1 did not answer in time", "ConnectTimeout": "could not reach the server",
                "PoolTimeout": "too many requests were waiting", "WriteTimeout": "the request could not be sent"
                }.get(type(exc).__name__, "timed out")
        wait = f" after waiting {waited:.0f} s" if waited else ""
        return (f"{type(exc).__name__}: {kind}{wait}.{where}\n"
                "Large dimensions can take longer than the connection's timeout; raise Timeout (s) in the "
                "connection's Edit dialog on the Connections page and try again. Everything read so far is cached.")
    if isinstance(exc, httpx.HTTPError):
        return f"{type(exc).__name__}: {exc or 'no message'}{where}"
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
