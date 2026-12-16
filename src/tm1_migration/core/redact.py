"""Mask secrets before anything is shown, logged or saved."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

MASK = "••••••"
SENSITIVE_HEADERS = {"authorization", "cookie", "set-cookie", "proxy-authorization", "x-csrf-token"}
SENSITIVE_KEY = re.compile(r"(api[-_]?key|secret|password|passwd|token|cookie|authorization)", re.IGNORECASE)


def redact_headers(headers: Mapping[str, str] | Any) -> dict[str, str]:
    out: dict[str, str] = {}
    items = headers.multi_items() if hasattr(headers, "multi_items") else dict(headers).items()
    for k, v in items:
        if k.lower() in SENSITIVE_HEADERS:
            v = _mask_cookie(v) if k.lower() in {"cookie", "set-cookie"} else MASK
        if k in out:  # repeated header, e.g. Set-Cookie
            out[k] = f"{out[k]}\n{v}"
        else:
            out[k] = v
    return out


def _mask_cookie(value: str) -> str:
    """Keep cookie names (useful for learning) but hide their values."""
    parts = []
    for piece in value.split(";"):
        name, sep, _ = piece.strip().partition("=")
        if sep and name.lower() not in {"path", "domain", "expires", "max-age", "samesite"}:
            parts.append(f"{name}={MASK}")
        else:
            parts.append(piece.strip())
    return "; ".join(p for p in parts if p)


def redact_json(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: (MASK if SENSITIVE_KEY.search(str(k)) and v not in (None, "") else redact_json(v))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_json(v) for v in obj]
    return obj


def redact_text(text: str, secrets: list[str]) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, MASK)
    return text
