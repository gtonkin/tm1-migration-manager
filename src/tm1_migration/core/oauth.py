"""OAuth 2.0 authorization-code flow for Planning Analytics on Cloud (PAW 2.1.x / TM1 v11).

IBM docs (PA 2.1.0, "Authorized applications (OAuth)" and "Authenticating REST requests"):
  * a Subscription admin registers ONE OAuth client per environment under Administration > Integrations,
    with an allow-list of redirect URLs; the client id and secret are shown there;
  * only the authorization-code grant is offered (no client-credentials), scope `v0userContext`;
  * authorize at {host}/oauth2/authorize, exchange the code at {host}/oauth2/token;
  * call the API with `Authorization: Bearer <access token>`; no tenant is needed in the path.

The app listens on the registered redirect URI (http://localhost:<port>/<path>) for one callback, opens the
system browser at the authorize URL, and swaps the code for tokens. PKCE (S256) and a random `state` are
always sent; servers that do not use PKCE ignore it. Tokens are kept in memory only, never on disk.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets as pysecrets
import time
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from .config import Connection

SCOPE = "v0userContext"
CALLBACK_TIMEOUT_S = 180


class OAuthError(Exception):
    """The OAuth flow failed (no callback, user denied, token endpoint refused, ...)."""


@dataclass
class TokenSet:
    access_token: str
    expires_at: float
    refresh_token: str | None = None
    id_token: str | None = None
    token_type: str = "Bearer"
    scope: str = ""
    claims: dict[str, Any] = field(default_factory=dict)

    def expires_soon(self, margin_s: float = 60) -> bool:
        return time.time() >= self.expires_at - margin_s

    def __repr__(self) -> str:  # never print tokens
        return f"TokenSet(expires_in={int(self.expires_at - time.time())}s, refresh={'yes' if self.refresh_token else 'no'})"


def pkce_pair() -> tuple[str, str]:
    verifier = pysecrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def authorize_url(conn: Connection, state: str, challenge: str) -> str:
    q = {
        "response_type": "code",
        "client_id": conn.client_id,
        "redirect_uri": conn.redirect_uri,
        "scope": SCOPE,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return f"{conn.authorize_url}?{urlencode(q)}"


def jwt_claims(token: str | None) -> dict[str, Any]:
    """Payload of a JWT, unverified, for display only (who signed in, expiry). {} if not a JWT."""
    if not token or token.count(".") != 2:
        return {}
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        data = json.loads(base64.urlsafe_b64decode(part))
        return data if isinstance(data, dict) else {}
    except (ValueError, json.JSONDecodeError):
        return {}


# ------------------------------------------------------------------ callback listener
_PAGE = (
    "<!doctype html><html><head><meta charset='utf-8'><title>TM1 Migration Manager</title></head>"
    "<body style='font-family:sans-serif;margin:3rem'><h2>{title}</h2><p>{text}</p></body></html>"
)


class CallbackServer:
    """Single-use HTTP listener on the redirect URI. `await wait()` returns the query parameters."""

    def __init__(self, redirect_uri: str) -> None:
        u = urlsplit(redirect_uri)
        self.host = u.hostname or "localhost"
        self.port = u.port or 80
        self.path = u.path or "/"
        self._future: asyncio.Future[dict[str, str]] | None = None
        self._server: asyncio.base_events.Server | None = None

    async def __aenter__(self) -> CallbackServer:
        self._future = asyncio.get_running_loop().create_future()
        host = "127.0.0.1" if self.host in ("localhost", "127.0.0.1") else self.host
        for attempt in range(4):  # a sign-in that just finished may still be releasing the port
            try:
                self._server = await asyncio.start_server(self._handle, host, self.port)
                break
            except OSError as exc:
                if attempt < 3:
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                raise OAuthError(f"Could not listen on {host}:{self.port} for the OAuth callback ({exc}). "
                                 "Another program is using that port: is TM1 Health Check or PAW Workbench "
                                 "signing in at the same time? Close its sign-in and try again.") from exc
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()

    async def wait(self, timeout: float = CALLBACK_TIMEOUT_S) -> dict[str, str]:
        assert self._future is not None
        try:
            return await asyncio.wait_for(self._future, timeout)
        except TimeoutError as exc:
            raise OAuthError(f"No sign-in callback within {int(timeout)} s. Finish the sign-in in the browser "
                             "window, then try again.") from exc

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = (await asyncio.wait_for(reader.readline(), 10)).decode("latin-1")
            while (await asyncio.wait_for(reader.readline(), 10)) not in (b"\r\n", b"\n", b""):
                pass  # skip headers
            parts = line.split()
            target = urlsplit(parts[1]) if len(parts) >= 2 else urlsplit("/")
            if parts[:1] != ["GET"] or target.path.rstrip("/") != self.path.rstrip("/"):
                await self._reply(writer, 404, "Not found", "This address only accepts the sign-in callback.")
                return
            params = {k: v[0] for k, v in parse_qs(target.query).items()}
            if "error" in params:
                await self._reply(writer, 200, "Sign-in failed",
                                  f"{params.get('error')}: {params.get('error_description', '')}. "
                                  "You can close this tab.")
            else:
                await self._reply(writer, 200, "Signed in",
                                  "TM1 Migration Manager received the sign-in. You can close this tab.")
            if self._future and not self._future.done():
                self._future.set_result(params)
        except (TimeoutError, ConnectionError):
            pass
        finally:
            writer.close()

    @staticmethod
    async def _reply(writer: asyncio.StreamWriter, status: int, title: str, text: str) -> None:
        import html
        body = _PAGE.format(title=html.escape(title), text=html.escape(text)).encode()
        writer.write(
            f"HTTP/1.1 {status} OK\r\nContent-Type: text/html; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
        await writer.drain()


# ------------------------------------------------------------------ token endpoint
async def _token_request(client: httpx.AsyncClient, conn: Connection, secret: str,
                         form: dict[str, str]) -> TokenSet:
    """POST to the token endpoint. Client auth: HTTP Basic first, then client_secret_post if that is refused."""
    try:
        r = await client.post(conn.token_url, data=form, auth=(conn.client_id, secret),
                              headers={"Accept": "application/json"})
        if r.status_code in (400, 401) and _error_code(r) in ("invalid_client", "unauthorized_client", None):
            r = await client.post(conn.token_url,
                                  data={**form, "client_id": conn.client_id, "client_secret": secret},
                                  headers={"Accept": "application/json"})
    except httpx.HTTPError as exc:
        raise OAuthError(f"Could not reach {conn.token_url}: {exc.__class__.__name__}: {exc}") from exc
    if r.status_code != 200:
        code = _error_code(r) or ""
        raise OAuthError(f"Token endpoint answered HTTP {r.status_code} {code}".strip())
    try:
        data = r.json()
    except ValueError as exc:
        raise OAuthError("Token endpoint did not return JSON") from exc
    if not data.get("access_token"):
        raise OAuthError("Token endpoint returned no access_token")
    expires_in = float(data.get("expires_in") or 3600)
    claims = jwt_claims(data.get("id_token")) or jwt_claims(data["access_token"])
    return TokenSet(
        access_token=data["access_token"],
        expires_at=time.time() + expires_in,
        refresh_token=data.get("refresh_token"),
        id_token=data.get("id_token"),
        token_type=data.get("token_type") or "Bearer",
        scope=data.get("scope") or "",
        claims=claims,
    )


def _error_code(r: httpx.Response) -> str | None:
    try:
        data = r.json()
        return data.get("error") if isinstance(data, dict) else None
    except ValueError:
        return None


async def refresh(client: httpx.AsyncClient, conn: Connection, secret: str, refresh_token: str) -> TokenSet:
    tok = await _token_request(client, conn, secret, {"grant_type": "refresh_token", "refresh_token": refresh_token})
    if not tok.refresh_token:
        tok.refresh_token = refresh_token  # some servers do not rotate it
    return tok


async def interactive_login(
    client: httpx.AsyncClient,
    conn: Connection,
    secret: str,
    *,
    opener: Callable[[str], Any] = webbrowser.open,
    timeout: float = CALLBACK_TIMEOUT_S,
) -> TokenSet:
    """Open the browser at the authorize URL, wait for the callback, exchange the code."""
    state = pysecrets.token_urlsafe(24)
    verifier, challenge = pkce_pair()
    async with CallbackServer(conn.redirect_uri) as cb:
        opener(authorize_url(conn, state, challenge))
        params = await cb.wait(timeout)
    if "error" in params:
        raise OAuthError(f"Sign-in refused: {params.get('error')} {params.get('error_description', '')}".strip())
    if params.get("state") != state:
        raise OAuthError("Sign-in callback had the wrong state value; ignored it")
    code = params.get("code")
    if not code:
        raise OAuthError("Sign-in callback had no code")
    return await _token_request(client, conn, secret, {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": conn.redirect_uri,
        "code_verifier": verifier,
    })
