"""PawSession: one authenticated HTTP session per connection.

Login is a single GET on {PAW base}/rolemgmt/v1/users/me with HTTP Basic `apikey:<key>`.
PAW answers with a `paSession` cookie that every later call reuses; the key is not sent again.
Sessions end after ~60 minutes idle, so a 401 (or a redirect to a login page) triggers one
automatic re-login and a retry.

OAuth connections (PAW 2.1.x on Planning Analytics on Cloud) sign in through the browser instead
(see oauth.py) and send `Authorization: Bearer <token>`. The access token is refreshed with the refresh
token when it is about to expire or a call answers 401; the browser opens again only if that fails.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from . import oauth
from .config import Connection
from .secrets import get_api_key

log = logging.getLogger("tm1_migration.session")
xlog = logging.getLogger("tm1_migration.http")  # the execution log: one line per call (no bodies, no secrets)


def _short(url: str) -> str:
    """Host-less path for the execution log; the query string is kept only for TM1 calls (never OAuth codes)."""
    from .errors import short_url

    u = short_url(url)
    return u.split("?")[0] + " ?…" if ("oauth" in u.lower() or "code=" in u) and "?" in u else u


def _size(body) -> int:
    return len(body) if isinstance(body, list) else 0
FAILED_LOGIN_HOLD_S = 30  # after a failed sign-in, other requests fail at once instead of each trying again
_interactive_lock: asyncio.Lock | None = None


def _browser_lock() -> asyncio.Lock:
    """One browser sign-in at a time across every connection: they all listen on the same callback port."""
    global _interactive_lock
    if _interactive_lock is None:
        _interactive_lock = asyncio.Lock()
    return _interactive_lock


RETRY_MIN_TIMEOUT_S = 300  # a GET that timed out is tried once more with at least this long a wait

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


class AuthError(Exception):
    """Login failed or no API key / client secret is stored."""


class ReadOnlyError(Exception):
    """A write call was blocked because the connection is read-only."""


@dataclass
class CallResult:
    method: str
    url: str
    status: int
    elapsed_ms: float
    response: httpx.Response
    relogged: bool = False
    request_headers: dict[str, str] = field(default_factory=dict)


class PawSession:
    def __init__(
        self,
        conn: Connection,
        *,
        key_provider: Callable[[str], str | None] = get_api_key,
        transport: httpx.AsyncBaseTransport | None = None,
        browser_opener: Callable[[str], Any] | None = None,
    ) -> None:
        self.conn = conn
        self._key_provider = key_provider
        self._client = httpx.AsyncClient(
            verify=conn.verify_tls,
            timeout=httpx.Timeout(conn.timeout_s),
            follow_redirects=False,
            transport=transport,
            headers={"Accept": "application/json", "User-Agent": "tm1-migration-manager/0.1"},
        )
        self._lock = asyncio.Lock()
        self.user: dict[str, Any] | None = None
        self.logged_in_at: float | None = None
        self.last_activity: float | None = None
        self.login_count = 0
        self.api_path: str | None = conn.api_path  # detected or configured
        self.on_api_path_detected: Callable[[str], None] | None = None
        self.endpoints: dict[str, str] = dict(conn.endpoints)
        self.on_endpoint_detected: Callable[[str, str], None] | None = None
        self._login_failed: tuple[float, str] | None = None
        self.on_retry: Callable[[str], None] | None = None  # shown on screen while a slow read is retried
        self.endpoint_reports: dict[str, list[dict[str, Any]]] = {}
        self.unavailable: set[str] = set()  # named endpoints that answered 404 everywhere this session
        self.tokens: oauth.TokenSet | None = None  # OAuth only; memory only
        self._opener = browser_opener

    # ---------------------------------------------------------------- auth
    @property
    def is_logged_in(self) -> bool:
        return self.logged_in_at is not None

    async def login(self) -> dict[str, Any] | None:
        async with self._lock:
            xlog.info("%s signing in (%s)", self.conn.id, "OAuth" if self.conn.is_oauth else "basic")
            try:
                user = await self._login_locked()
            except Exception as exc:
                xlog.warning("%s sign-in failed: %s", self.conn.id, f"{type(exc).__name__}: {exc}"[:300])
                raise
            xlog.info("%s signed in as %s", self.conn.id, (self.user or {}).get("name") or "?")
            return user

    async def _login_locked(self, *, interactive: bool = True) -> dict[str, Any] | None:
        key = self._key_provider(self.conn.id)
        if not key:
            raise AuthError(f"No {self.conn.secret_label} stored for '{self.conn.id}'. Add it on the Connections page.")
        if self.conn.is_oauth:
            try:
                await self._oauth_login(key, interactive=interactive)
            finally:
                del key
            return await self._after_login()
        self._client.cookies.clear()
        try:
            r = await self._client.get(self.conn.login_url, auth=(self.conn.username, key))
        except httpx.HTTPError as exc:
            raise AuthError(f"Could not reach {self.conn.pa_host}: {exc.__class__.__name__}: {exc}") from exc
        finally:
            del key
        if r.status_code != 200:
            raise AuthError(f"Login failed: HTTP {r.status_code} {r.reason_phrase}")
        self.user = _json_or_none(r)
        return await self._after_login()

    async def _oauth_login(self, secret: str, *, interactive: bool) -> None:
        """Refresh if we hold a refresh token, else (if allowed) the browser flow."""
        tok = None
        if self.tokens and self.tokens.refresh_token:
            try:
                tok = await oauth.refresh(self._client, self.conn, secret, self.tokens.refresh_token)
            except oauth.OAuthError:
                tok = None
        if tok is None:
            if not interactive:
                raise AuthError("OAuth token expired and could not be refreshed. Sign in again.")
            kwargs = {"opener": self._opener} if self._opener else {}
            async with _browser_lock():
                try:
                    tok = await oauth.interactive_login(self._client, self.conn, secret, **kwargs)
                except oauth.OAuthError as exc:
                    raise AuthError(f"Sign-in to {self.conn.name} needs the browser again, and it failed: {exc}"
                                    ) from exc
        self._set_tokens(tok)

    def _set_tokens(self, tok: oauth.TokenSet | None) -> None:
        self.tokens = tok
        if tok:
            self._client.headers["Authorization"] = f"Bearer {tok.access_token}"
            c = tok.claims
            self.user = {k: c[k] for k in ("name", "email", "preferred_username", "sub", "given_name",
                                            "family_name") if k in c} or None
            if self.user and "name" not in self.user:
                self.user["name"] = c.get("preferred_username") or c.get("email") or c.get("sub")
        else:
            self._client.headers.pop("Authorization", None)

    async def _relogin(self, gen: int) -> None:
        """Sign in again after a 401, once for all the requests that hit it together: a request that waited
        while another one signed in just retries; after a failed sign-in the others fail fast with its error."""
        async with self._lock:
            if self.login_count != gen:
                return
            if self._login_failed and time.time() - self._login_failed[0] < FAILED_LOGIN_HOLD_S:
                raise AuthError(self._login_failed[1])
            try:
                await self._login_locked()
                self._login_failed = None
            except AuthError as exc:
                self._login_failed = (time.time(), str(exc))
                raise

    async def refresh_token(self) -> bool:
        """OAuth only: refresh without opening the browser. True if it worked."""
        if not (self.conn.is_oauth and self.tokens and self.tokens.refresh_token):
            return False
        async with self._lock:
            try:
                await self._login_locked(interactive=False)
                return True
            except AuthError:
                return False

    async def _after_login(self) -> dict[str, Any] | None:
        self.logged_in_at = self.last_activity = time.time()
        self.login_count += 1
        if not self.api_path:
            report = await self._probe()
            found = next((row["api_path"] for row in report if row["chosen"]), None)
            if found:
                self.api_path = found
                if self.on_api_path_detected:
                    self.on_api_path_detected(found)
        return self.user

    async def ensure_login(self) -> None:
        if self.conn.is_oauth and self.tokens and self.tokens.expires_soon():
            await self.refresh_token()
        if not self.is_logged_in or (self.conn.is_oauth and (not self.tokens or self.tokens.expires_soon(0))):
            async with self._lock:
                if not self.is_logged_in or (self.conn.is_oauth and (not self.tokens or self.tokens.expires_soon(0))):
                    await self._login_locked()

    def logout(self) -> None:
        self._client.cookies.clear()
        self._set_tokens(None)
        self.user = None
        self.logged_in_at = None

    async def close(self) -> None:
        self.logout()
        await self._client.aclose()

    @property
    def cookie_names(self) -> list[str]:
        return sorted({c.name for c in self._client.cookies.jar})

    # ---------------------------------------------------------------- API path detection
    PROBES = ("content/assettypes", "Ping")

    async def _probe(self) -> list[dict[str, Any]]:
        """Try each candidate API path with two harmless GETs. A path is chosen when the content probe
        answers 200, or failing that when Ping answers 200. Must be called while signed in."""
        report: list[dict[str, Any]] = []
        for cand in self.conn.api_path_candidates():
            root = self.conn.api_root_for(cand)
            row: dict[str, Any] = {"api_path": cand, "url": root, "chosen": False}
            for probe in self.PROBES:
                try:
                    r = await self._client.get(f"{root}/{probe}", headers=self._csrf_headers())
                    row[probe] = r.status_code
                except httpx.HTTPError as exc:
                    row[probe] = exc.__class__.__name__
            report.append(row)
        best = next((r for r in report if r["content/assettypes"] == 200), None) or \
            next((r for r in report if r["Ping"] == 200), None)
        if best:
            best["chosen"] = True
        return report

    async def detect_api_path(self) -> list[dict[str, Any]]:
        """Re-run detection on demand (Connections page). Returns one row per candidate."""
        await self.ensure_login()
        report = await self._probe()
        chosen = next((r["api_path"] for r in report if r["chosen"]), None)
        if chosen:
            self.api_path = chosen
            if self.on_api_path_detected:
                self.on_api_path_detected(chosen)
        return report

    async def find_endpoint(self, name: str) -> str | None:
        """Full URL for a named endpoint (Ping, Health): the saved path, or the first candidate that
        answers 200. The tried URLs and statuses are kept in endpoint_reports[name]."""
        if name in self.endpoints:
            return self.conn.url_for(self.endpoints[name])
        if name in self.unavailable:
            return None
        await self.ensure_login()
        report = []
        found = None
        for cand in self.conn.endpoint_candidates(name):
            url = self.conn.url_for(cand)
            try:
                r = await self._client.get(url, headers=self._csrf_headers())
                status: Any = r.status_code
            except httpx.HTTPError as exc:
                status = exc.__class__.__name__
            report.append({"path": cand, "url": url, "status": status})
            if status == 200:
                found = cand
                break
        self.endpoint_reports[name] = report
        if found:
            self.endpoints[name] = found
            if self.on_endpoint_detected:
                self.on_endpoint_detected(name, found)
            return self.conn.url_for(found)
        self.unavailable.add(name)
        return None

    def forget_endpoint(self, name: str) -> None:
        self.endpoints.pop(name, None)
        self.unavailable.discard(name)

    @property
    def api_root(self) -> str:
        return self.conn.api_root_for(self.api_path) if self.api_path else self.conn.api_root

    def _csrf_headers(self) -> dict[str, str]:
        """On-prem PAW wants the ba-sso-csrf cookie echoed in a header; harmless elsewhere."""
        tok = self._client.cookies.get("ba-sso-csrf")
        return {"ba-sso-authenticity": tok} if tok else {}

    # ---------------------------------------------------------------- calls
    def resolve(self, path_or_url: str) -> str:
        """Full URL from either a full URL or a path relative to the PAW API root."""
        p = path_or_url.strip()
        if p.startswith(("http://", "https://")):
            return p
        return f"{self.api_root}/{p.lstrip('/')}"

    async def request(
        self,
        method: str,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        content: bytes | str | None = None,
        headers: dict[str, str] | None = None,
        allow_write: bool = False,
        timeout: float | None = None,
    ) -> CallResult:
        method = method.upper()
        if method in WRITE_METHODS and self.conn.read_only and not allow_write:
            raise ReadOnlyError(
                f"{method} blocked: connection '{self.conn.id}' is read-only. Turn it off on the Connections page."
            )
        url = self.resolve(path_or_url)
        await self.ensure_login()
        relogged = False
        start = time.perf_counter()
        gen = self.login_count
        try:
            r = await self._send_retrying(method, url, params, json, content, headers, timeout)
            if _session_expired(r):
                xlog.info("%s session expired; signing in again", self.conn.id)
                await self._relogin(gen)
                relogged = True
                start = time.perf_counter()
                r = await self._send(method, url, params, json, content, headers, timeout)
        except Exception as exc:
            xlog.warning("%s %s %s -> %s after %.0f ms", self.conn.id, method, _short(url), type(exc).__name__,
                         (time.perf_counter() - start) * 1000)
            raise
        elapsed = (time.perf_counter() - start) * 1000
        self.last_activity = time.time()
        if xlog.isEnabledFor(logging.DEBUG) or r.status_code >= 400:
            size = len(r.content) if r.content is not None else 0
            sent = f", sent {_size(json)} items" if isinstance(json, list) else ""
            line = (f"{self.conn.id} {method} {_short(url)} -> {r.status_code} in {elapsed:.0f} ms, "
                    f"{size:,} bytes{sent}" + (" (after signing in again)" if relogged else ""))
            if r.status_code == 404 and method == "GET":  # "not on this server": an answer, not an error
                xlog.info("%s (not found)", line)
            elif r.status_code >= 400:
                xlog.warning("%s: %s", line, r.text[:500].replace("\n", " "))
            else:
                xlog.debug("%s", line)
        return CallResult(method, str(r.request.url), r.status_code, elapsed, r, relogged,
                          dict(r.request.headers))

    async def _send_retrying(self, method, url, params, json, content, headers, timeout=None) -> httpx.Response:
        """A GET that times out waiting for TM1 is sent once more with a longer wait (reads are safe to repeat).
        The exception that finally escapes carries waited_s, the seconds it waited."""
        first = timeout or self.conn.timeout_s
        try:
            return await self._send(method, url, params, json, content, headers, timeout)
        except httpx.ReadTimeout as exc:
            if method != "GET":
                exc.waited_s = first  # type: ignore[attr-defined]
                raise
            longer = max(first * 4, RETRY_MIN_TIMEOUT_S)
            log.warning("GET timed out after %.0f s, retrying with %.0f s: %s", first, longer, url)
            if self.on_retry:
                self.on_retry(f"TM1 is slow to answer; waiting up to {longer:.0f} s")
            try:
                return await self._send(method, url, params, json, content, headers, longer)
            except httpx.TimeoutException as exc2:
                exc2.waited_s = longer  # type: ignore[attr-defined]
                raise

    async def _send(self, method, url, params, json, content, headers, timeout=None) -> httpx.Response:
        extra = {"timeout": httpx.Timeout(timeout)} if timeout else {}
        return await self._client.request(method, url, params=params, json=json, content=content,
                                          headers={**self._csrf_headers(), **(headers or {})}, **extra)

    async def get_json(self, path_or_url: str, **params: Any) -> Any:
        res = await self.request("GET", path_or_url, params=params or None)
        res.response.raise_for_status()
        return _json_or_none(res.response)

    async def download(self, path_or_url: str, dest, *, chunk: int = 65536) -> tuple[int, str]:
        """Stream a GET to a file. Returns (bytes written, content-type)."""
        await self.ensure_login()
        url = self.resolve(path_or_url)
        for attempt in (1, 2):
            async with self._client.stream("GET", url, headers=self._csrf_headers()) as r:
                if _session_expired(r) and attempt == 1:
                    await r.aread()
                    await self.login()
                    continue
                r.raise_for_status()
                size = 0
                with open(dest, "wb") as fh:
                    async for part in r.aiter_bytes(chunk):
                        fh.write(part)
                        size += len(part)
                self.last_activity = time.time()
                return size, r.headers.get("content-type", "")
        raise AuthError("Session expired and re-login did not help")


def _session_expired(r: httpx.Response) -> bool:
    if r.status_code == 401:
        return True
    if r.status_code in (302, 303, 307):
        loc = r.headers.get("location", "").lower()
        return "login" in loc or "auth" in loc
    return False


def _json_or_none(r: httpx.Response) -> Any:
    try:
        return r.json()
    except ValueError:
        return None
