"""App-wide state for a single-user desktop app: connections, sessions, the Source and Target pair, inventories,
packages and settings. Taken from TM1 Health Check; holds two active connections instead of one."""

from __future__ import annotations

import fnmatch
import json
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, Field

from .. import paths
from . import config as cfgmod
from . import known_issues
from .session import PawSession


class Settings(BaseModel):
    source_conn: str | None = None
    source_db: str | None = None
    target_conn: str | None = None
    target_db: str | None = None
    control: bool = False
    dependencies: bool = True
    resolve_lookups: bool = False
    package_id: str | None = None
    exclude: list[str] = Field(default_factory=lambda: ["Z-*", "zz*", "}tp_*", "}TI_*", "*.bak", "zTest*"])
    max_age_h: float = 24.0
    group_by: str = "dependency"
    max_members: int = 100  # skip element comparison for hierarchies and static subsets with more members
    tree_width: float = 25.0  # Compare page: percent of the width given to the Source tree
    v12_issues: list[str] | None = None  # known v11-to-v12 issues, "type | name | action | note"; None = defaults


class AppState:
    def __init__(self) -> None:
        from ..packages.store import PackageStore

        self.config = cfgmod.load(paths.CONFIG_PATH)
        self.settings = self._load_settings()
        known_issues.set_active(self.settings.v12_issues)
        self._sessions: dict[str, PawSession] = {}
        self._inventories: dict[tuple[str, str], Any] = {}
        self.indexes: dict[tuple[str, str], Any] = {}
        self.packages = PackageStore(paths.PACKAGES_DIR)
        self._listeners: list[Callable[[], None]] = []
        self.last_results: dict[str, Any] = {}  # the Compare tab's latest table, by object key
        # the Compare tab's working state (picked objects, rows, ticks, status line), kept while the app runs so
        # moving to another tab and back keeps everything
        self.compare_state: dict[str, Any] = {"rows": [], "roots": [], "compared": False, "ticked": [],
                                              "status": "", "source": None, "target": None}

    # settings ----------------------------------------------------------------
    def _load_settings(self) -> Settings:
        try:
            return Settings.model_validate(json.loads(paths.SETTINGS_PATH.read_text(encoding="utf-8")))
        except Exception:
            s = Settings()
            if self.config.default:
                s.source_conn = self.config.default
            return s

    def save_settings(self) -> None:
        from ..inventory.cache import atomic_write

        atomic_write(paths.SETTINGS_PATH, json.dumps(self.settings.model_dump(), indent=1))
        known_issues.set_active(self.settings.v12_issues)

    def excluded(self, name: str) -> bool:
        return any(fnmatch.fnmatch(name.lower(), p.lower()) for p in self.settings.exclude if p.strip())

    # config ------------------------------------------------------------------
    def save_config(self) -> None:
        cfgmod.save(self.config, paths.CONFIG_PATH)

    def reload_config(self) -> None:
        self.config = cfgmod.load(paths.CONFIG_PATH)

    def conn(self, conn_id: str | None) -> cfgmod.Connection | None:
        if not conn_id:
            return None
        try:
            return self.config.get(conn_id)
        except KeyError:
            return None

    @property
    def active_id(self) -> str | None:  # the Connections page's "Use" button sets Source
        return self.settings.source_conn

    @active_id.setter
    def active_id(self, value: str | None) -> None:
        self.settings.source_conn = value
        self.save_settings()

    @property
    def active(self) -> cfgmod.Connection | None:
        return self.conn(self.settings.source_conn)

    async def switch(self, conn_id: str | None) -> None:
        self.active_id = conn_id
        self.notify()

    # sessions ----------------------------------------------------------------
    def session(self, conn_id: str | None = None) -> PawSession:
        conn_id = conn_id or self.settings.source_conn
        if not conn_id:
            raise RuntimeError("No connection selected")
        conn = self.config.get(conn_id)
        s = self._sessions.get(conn_id)
        if s is None or s.conn != conn:
            if s is not None:
                s.logout()
            s = PawSession(conn)
            s.on_api_path_detected = lambda path, cid=conn_id: self._remember(cid, api_path=path)
            s.on_endpoint_detected = lambda name, path, cid=conn_id: self._remember(cid, endpoint=(name, path))
            self._sessions[conn_id] = s
        return s

    def _remember(self, conn_id: str, *, api_path: str | None = None, endpoint: tuple[str, str] | None = None) -> None:
        conn = self.conn(conn_id)
        if conn is None:
            return
        upd: dict[str, Any] = {}
        if api_path and conn.api_path != api_path:
            upd["api_path"] = api_path
        if endpoint and conn.endpoints.get(endpoint[0]) != endpoint[1]:
            upd["endpoints"] = {**conn.endpoints, endpoint[0]: endpoint[1]}
        if not upd:
            return
        new = conn.model_copy(update=upd)
        self.config.upsert(new, replace_id=conn_id)
        self.save_config()
        s = self._sessions.get(conn_id)
        if s is not None:
            s.conn = new

    def tm1(self, conn_id: str | None = None, database: str | None = None):
        from ..tm1.client import Tm1Client

        s = self.session(conn_id)
        return Tm1Client(s, s.conn.tm1_base(database or s.conn.database))

    def inventory(self, conn_id: str, database: str):
        """One Inventory per connection and database, reading through the disk cache."""
        from ..inventory.cache import DiskCache, Inventory

        key = (conn_id, database)
        inv = self._inventories.get(key)
        if inv is None or inv.max_age_h != self.settings.max_age_h:
            inv = Inventory(self.tm1(conn_id, database), DiskCache(paths.CACHE_DIR, conn_id, database),
                            max_age_h=self.settings.max_age_h, max_members=self.settings.max_members)
            self._inventories[key] = inv
        inv.max_members = self.settings.max_members
        return inv

    def process_index(self, conn_id: str, database: str):
        from ..deps.graph import ProcessIndex

        return self.indexes.setdefault((conn_id, database), ProcessIndex())

    @property
    def source(self) -> tuple[str, str] | None:
        s = self.settings
        if s.source_conn and self.conn(s.source_conn):
            return s.source_conn, s.source_db or self.conn(s.source_conn).database
        return None

    @property
    def target(self) -> tuple[str, str] | None:
        s = self.settings
        if s.target_conn and self.conn(s.target_conn):
            return s.target_conn, s.target_db or self.conn(s.target_conn).database
        return None

    async def drop_session(self, conn_id: str) -> None:
        s = self._sessions.pop(conn_id, None)
        for key in [k for k in self._inventories if k[0] == conn_id]:
            self._inventories.pop(key, None)
        if s:
            await s.close()

    async def close_all(self) -> None:
        for cid in list(self._sessions):
            await self.drop_session(cid)

    # change notification -----------------------------------------------------
    def on_change(self, fn: Callable[[], None]) -> None:
        self._listeners.append(fn)

    def notify(self) -> None:
        for fn in list(self._listeners):
            try:
                fn()
            except Exception:
                self._listeners.remove(fn)


_state: AppState | None = None


def get_state() -> AppState:
    global _state
    if _state is None:
        _state = AppState()
    return _state
