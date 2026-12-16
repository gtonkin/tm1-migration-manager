"""Connections file: load, validate and save connections.yaml. Holds no secrets.

Taken from PAW Workbench (same format), so a PAW Workbench connections.yaml can be imported as is."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

# Where the PAW REST API (/content, /useradmin, /Ping, ...) lives under the host. On-prem PAW serves it at
# /api/v1; on SaaS the tenant is inserted (as it is for /api/{tenant}/v0/rolemgmt and /tm1). The exact SaaS path
# is not documented, so the app probes these in order after sign-in and keeps the first that answers.
API_PATH_CANDIDATES = [
    "/api/{tenant}/v1",
    "/api/{tenant}/v0/api/v1",
    "/api/v1",
    "/api/{tenant}/v0/paw/api/v1",
    "/{tenant}/api/v1",
]

# Ping and health may not sit under the same root as the content API, and their case varies by build.
# Each check tries these (relative to the host, {tenant} filled in) and keeps the first that answers 200.
ENDPOINT_CANDIDATES: dict[str, list[str]] = {
    name: [
        f"/api/{{tenant}}/v1/{name}", f"/api/{{tenant}}/v1/{name.lower()}",
        f"/api/v1/{name}", f"/api/v1/{name.lower()}",
        f"/api/{{tenant}}/v0/{name}", f"/api/{{tenant}}/v0/{name.lower()}",
        f"/api/{{tenant}}/{name.lower()}", f"/{name.lower()}", f"/{name}",
    ]
    for name in ("Ping", "Health")
}


# With OAuth, IBM says the tenant is not needed in the path, so the on-prem layout comes first.
OAUTH_API_PATH_CANDIDATES = ["/api/v1", "/api/{tenant}/v1"]

KIND_LABELS = {
    "paaas": "PA as a Service · TM1 v12 (API key)",
    "paoc": "PA on Cloud · TM1 v11 (OAuth client)",
}


class Connection(BaseModel):
    """One PAW environment.

    kind "paaas": Planning Analytics as a Service, PAW 3.1.x / TM1 v12. API key, Basic `apikey:<key>`
                  against {host}/api/{tenant}/v0/rolemgmt/v1/users/me, then the paSession cookie.
    kind "paoc":  Planning Analytics on Cloud, PAW 2.1.x / TM1 v11. OAuth 2.0 authorization-code flow
                  ({host}/oauth2/authorize and /oauth2/token, scope v0userContext), then a Bearer token.
                  The client secret is kept in the OS keychain like an API key.
    """

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$", description="Short unique id, lower case")
    name: str
    kind: Literal["paaas", "paoc"] = "paaas"
    pa_host: str = Field(description="e.g. https://eu-central-1.planninganalytics.saas.ibm.com")
    tenant_id: str = ""
    username: str = "apikey"
    client_id: str = ""
    redirect_uri: str = "http://localhost:8799/callback"
    databases: list[str] = Field(default_factory=list)
    verify_tls: bool = True
    timeout_s: float = Field(default=30, gt=0, le=600)
    read_only: bool = True
    allow_model_changes: bool = Field(default=False, description="kept for files imported from TM1 Health Check")
    role: Literal["dev", "test", "prod", "other"] = Field(default="other", description="shown on the Compare tab; "
                                                         "Phase 2 asks for extra confirmation on prod")
    allow_deploy: bool = Field(default=False, description="Phase 2: lets the Deploy tab write to this database")
    api_path: str | None = Field(default=None, description="e.g. /api/{tenant}/v1; empty = detect after sign-in")
    endpoints: dict[str, str] = Field(default_factory=dict, description="detected paths, e.g. Ping: /api/v1/ping")

    @field_validator("api_path")
    @classmethod
    def _clean_api_path(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        v = "/" + v.strip().strip("/")
        return v

    @field_validator("pa_host")
    @classmethod
    def _clean_host(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        if not v.startswith(("https://", "http://")):
            raise ValueError("must start with https://")
        return v

    @field_validator("name", "username")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("must not be empty")
        return v

    @field_validator("tenant_id", "client_id")
    @classmethod
    def _strip_optional(cls, v: str) -> str:
        return (v or "").strip()

    @field_validator("redirect_uri")
    @classmethod
    def _check_redirect(cls, v: str) -> str:
        v = v.strip()
        if not v.startswith(("http://localhost:", "http://127.0.0.1:")):
            raise ValueError("must be http://localhost:<port>/<path>, e.g. http://localhost:8799/callback")
        return v

    @model_validator(mode="after")
    def _per_kind(self) -> Connection:
        if self.kind == "paaas" and not self.tenant_id:
            raise ValueError("tenant_id is required for an API-key (PAW 3.1.x) connection")
        if self.kind == "paoc" and not self.client_id:
            raise ValueError("client_id is required for an OAuth (PAW 2.1.x) connection")
        return self

    @property
    def is_oauth(self) -> bool:
        return self.kind == "paoc"

    @property
    def secret_label(self) -> str:
        return "client secret" if self.is_oauth else "API key"

    @property
    def authorize_url(self) -> str:
        return f"{self.pa_host}/oauth2/authorize"

    @property
    def token_url(self) -> str:
        return f"{self.pa_host}/oauth2/token"

    def api_path_candidates(self) -> list[str]:
        cands = OAUTH_API_PATH_CANDIDATES if self.is_oauth else API_PATH_CANDIDATES
        return [c for c in cands if self.tenant_id or "{tenant}" not in c]

    def endpoint_candidates(self, name: str) -> list[str]:
        return [c for c in ENDPOINT_CANDIDATES.get(name, []) if self.tenant_id or "{tenant}" not in c]

    # Derived URLs -----------------------------------------------------------------
    @property
    def paw_base(self) -> str:
        """`PA-URL` in the Postman collection: {host}/api/{tenant}/v0 on SaaS, the host itself with OAuth."""
        return self.pa_host if self.is_oauth else f"{self.pa_host}/api/{self.tenant_id}/v0"

    @property
    def v0_root(self) -> str:
        """Where the collection's {{PA-URL}}/api/v0 calls go: same as paw_base on SaaS, {host}/api/v0 with OAuth."""
        return f"{self.pa_host}/api/v0" if self.is_oauth else self.paw_base

    @property
    def login_url(self) -> str:
        return self.authorize_url if self.is_oauth else f"{self.paw_base}/rolemgmt/v1/users/me"

    def url_for(self, path_template: str) -> str:
        return self.pa_host + path_template.format(tenant=self.tenant_id)

    def api_root_for(self, api_path: str) -> str:
        return self.pa_host + api_path.format(tenant=self.tenant_id)

    @property
    def api_root(self) -> str:
        """Root for PAW REST calls; the first candidate until detection or the user sets api_path."""
        return self.api_root_for(self.api_path or self.api_path_candidates()[0])

    @property
    def database(self) -> str:
        """The default database: the first in the list."""
        return self.databases[0] if self.databases else ""

    def tm1_base(self, database: str) -> str:
        if self.is_oauth:  # PAW 2.1.21+ proxies TM1 under /api/v1/tm1 (confirm on first live run)
            return f"{self.pa_host}/api/v1/tm1/{database}/api/v1"
        return f"{self.paw_base}/tm1/{database}/api/v1"


class ConnectionsFile(BaseModel):
    default: str | None = None
    connections: list[Connection] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> ConnectionsFile:
        ids = [c.id for c in self.connections]
        dupes = {i for i in ids if ids.count(i) > 1}
        if dupes:
            raise ValueError(f"duplicate connection ids: {', '.join(sorted(dupes))}")
        if self.default and self.default not in ids:
            self.default = ids[0] if ids else None
        return self

    def get(self, conn_id: str) -> Connection:
        for c in self.connections:
            if c.id == conn_id:
                return c
        raise KeyError(conn_id)

    def upsert(self, conn: Connection, *, replace_id: str | None = None) -> None:
        """Add or replace a connection. `replace_id` lets an edit rename the id."""
        target = replace_id or conn.id
        for i, c in enumerate(self.connections):
            if c.id == target:
                self.connections[i] = conn
                break
        else:
            self.connections.append(conn)
        if self.default == replace_id and replace_id != conn.id:
            self.default = conn.id
        if not self.default:
            self.default = conn.id
        ConnectionsFile.model_validate(self.model_dump())  # re-check duplicates

    def remove(self, conn_id: str) -> None:
        self.connections = [c for c in self.connections if c.id != conn_id]
        if self.default == conn_id:
            self.default = self.connections[0].id if self.connections else None


def load(path: Path) -> ConnectionsFile:
    if not path.exists():
        return ConnectionsFile()
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return ConnectionsFile.model_validate(raw)


def save(cfg: ConnectionsFile, path: Path) -> None:
    """Atomic write, keeping a short header comment."""
    data = cfg.model_dump(mode="json")
    text = (
        "# TM1 Migration Manager connections. No secrets in this file: API keys live in the OS keychain.\n"
        "# Edit here or on the Connections page in the app.\n"
        + yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".connections.", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)
