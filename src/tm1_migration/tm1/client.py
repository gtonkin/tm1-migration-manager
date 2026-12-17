"""Read-only TM1 REST client over the PAW Workbench session.

All calls go to the TM1 database through PAW:
  PA as a Service (v12):  {host}/api/{tenant}/v0/tm1/{database}/api/v1
  PA on Cloud (v11):      {host}/api/v1/tm1/{database}/api/v1

The session blocks POST, PUT, PATCH and DELETE on read-only connections. The only POSTs this client
sends are ones that change nothing on the server: ExecuteMDX (builds a temporary cellset, deleted right
after) and tm1.CheckRules (compiles the stored rules). Those pass allow_write=True explicitly.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from ..core.session import PawSession


class Tm1Error(Exception):
    def __init__(self, status: int, url: str, body: str, sent: Any = None) -> None:
        msg = body[:300].strip()
        try:
            j = json.loads(body)
            msg = (j.get("error") or {}).get("message") or msg
        except (ValueError, AttributeError):
            pass
        super().__init__(f"HTTP {status} on {url}: {msg}")
        self.status = status
        self.url = url
        self.tm1_message = msg
        self.sent = sent
        self.elapsed: float | None = None  # seconds from sending to the error, when known


class IncompleteAnswer(Exception):
    """TM1 (or the PAW proxy in front of it) sent an answer that is not complete JSON, usually because a very
    large answer was cut off."""

    def __init__(self, url: str, size: int, detail: str) -> None:
        super().__init__(f"Incomplete answer ({size:,} bytes) from {url}: {detail}")
        self.url, self.size, self.detail = url, size, detail


def _json(response: Any, url: str) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise IncompleteAnswer(url, len(response.content or b""), str(exc)) from exc


REORDER_TIMEOUT_S = 1800  # a reorder rebuilds the cube in memory; large cubes take minutes
ODATA_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def k(name: str) -> str:
    """An OData key value: quotes doubled, then percent-encoded so #, ?, % and spaces survive."""
    return quote(name.replace("'", "''"), safe="")


@dataclass
class MdxCell:
    rows: tuple[str, ...]
    cols: tuple[str, ...]
    value: Any


class Tm1Client:
    def __init__(self, session: PawSession, base_url: str) -> None:
        self.s = session
        self.base = base_url.rstrip("/")
        self.last_status = 0  # HTTP status of the last send() (for the deploy audit log)

    # ------------------------------------------------------------------ plumbing
    def url(self, path: str) -> str:
        return f"{self.base}/{path.lstrip('/')}"

    async def _get(self, path: str, headers: dict[str, str] | None = None) -> Any:
        url = self.url(path)
        res = await self.s.request("GET", url, headers=headers)
        if res.status >= 400:
            raise Tm1Error(res.status, url, res.response.text)
        return res.response

    async def get_json(self, path: str) -> Any:
        return _json(await self._get(path), self.url(path))

    async def get_text(self, path: str) -> str:
        """Plain-text resources ($value, $count). TM1 answers 400 unless the request accepts text/plain."""
        return (await self._get(path, headers={"Accept": "text/plain"})).text

    async def get_list(self, path: str) -> list[dict[str, Any]]:
        """GET a collection, following @odata.nextLink if the server pages it."""
        data = await self.get_json(path)
        out = list(data.get("value", []))
        nxt = data.get("@odata.nextLink")
        while nxt:
            res = await self.s.request("GET", nxt if nxt.startswith("http") else self.url(nxt))
            if res.status >= 400:
                raise Tm1Error(res.status, nxt, res.response.text)
            data = _json(res.response, nxt)
            out.extend(data.get("value", []))
            nxt = data.get("@odata.nextLink")
        return out

    async def _post(self, path: str, body: Any = None, *, timeout: float | None = None) -> Any:
        url = self.url(path)
        # TM1 answers 400 to a POST without a content type, so actions with no parameters send {}.
        sent = {} if body is None else body
        res = await self.s.request("POST", url, json=sent, allow_write=True, timeout=timeout)
        if res.status >= 400:
            raise Tm1Error(res.status, url, res.response.text, sent=sent)
        return res.response.json() if res.response.content else None

    async def send(self, method: str, path: str, body: Any = None, *, timeout: float | None = None) -> Any:
        """A write (POST, PATCH, DELETE) for the deploy step only. The caller checks the connection's Allow
        deploy switch first (deploy.writer); this bypasses the session's read-only guard."""
        url = self.url(path)
        method = method.upper()
        sent = None if method == "DELETE" else ({} if body is None else body)
        res = await self.s.request(method, url, json=sent, allow_write=True, timeout=timeout)
        self.last_status = res.status
        if res.status >= 400:
            raise Tm1Error(res.status, url, res.response.text, sent=sent)
        try:
            return res.response.json() if res.response.content else None
        except ValueError:
            return None

    # ------------------------------------------------------------------ server
    async def product_version(self) -> str:
        return (await self.get_text("Configuration/ProductVersion/$value")).strip()

    async def server_name(self) -> str:
        return (await self.get_text("Configuration/ServerName/$value")).strip()

    async def active_configuration(self) -> dict[str, Any]:
        return await self.get_json("ActiveConfiguration")

    # ------------------------------------------------------------------ model objects
    async def cubes(self) -> list[dict[str, Any]]:
        return await self.get_list(
            "Cubes?$select=Name,Rules,LastDataUpdate&$expand=Dimensions($select=Name)")

    async def cube_view_storage(self) -> list[dict[str, Any]]:
        """TM1 v12: view (Stargate) caching per cube. ViewStorageMaxMemory is VMM (KB), ViewStorageMinTime is VMT (s)."""
        return await self.get_list("Cubes?$select=Name,ViewStorageMaxMemory,ViewStorageMinTime")

    async def storage_order(self, cube: str) -> list[str]:
        data = await self.get_json(f"Cubes('{k(cube)}')/tm1.DimensionsStorageOrder()?$select=Name")
        return [d["Name"] for d in data.get("value", [])]

    async def dimensions(self) -> list[dict[str, Any]]:
        return await self.get_list("Dimensions?$select=Name&$expand=Hierarchies($select=Name)")

    async def element_attributes(self, dim: str, hier: str) -> list[dict[str, Any]]:
        return await self.get_list(
            f"Dimensions('{k(dim)}')/Hierarchies('{k(hier)}')/ElementAttributes?$select=Name,Type")

    async def elements(self, dim: str, hier: str, aliases: list[str] | None = None) -> list[dict[str, Any]]:
        """Elements with Name, Type and Level, plus the alias attributes. OData only accepts plain identifiers
        in $select, so aliases such as 'Alternate Name' or '3 Digit Code' cannot be named one by one: then the
        whole Attributes object is read instead. If that is refused too, elements are read without aliases."""
        base = f"Dimensions('{k(dim)}')/Hierarchies('{k(hier)}')/Elements?$select=Name,Type,Level"
        aliases = aliases or []
        if not aliases:
            return await self.get_list(base)
        if all(ODATA_IDENT.match(a) for a in aliases):
            sel = base + "".join(f",Attributes/{a}" for a in aliases)
        else:
            sel = base + ",Attributes"
        try:
            return await self.get_list(sel)
        except Tm1Error as exc:
            if exc.status != 400:
                raise
            return await self.get_list(base)

    async def element_count(self, dim: str, hier: str) -> int:
        return int(await self.get_text(f"Dimensions('{k(dim)}')/Hierarchies('{k(hier)}')/Elements/$count"))

    async def edges(self, dim: str, hier: str) -> list[dict[str, Any]]:
        return await self.get_list(
            f"Dimensions('{k(dim)}')/Hierarchies('{k(hier)}')/Edges?$select=ParentName,ComponentName,Weight")

    async def processes(self) -> list[dict[str, Any]]:
        return await self.get_list(
            "Processes?$select=Name,PrologProcedure,MetadataProcedure,DataProcedure,EpilogProcedure,DataSource")

    async def chores(self) -> list[dict[str, Any]]:
        return await self.get_list(
            "Chores?$select=Name,StartTime,Active,ExecutionMode,Frequency"
            "&$expand=Tasks($expand=Process($select=Name))")

    async def users(self) -> list[dict[str, Any]]:
        return await self.get_list("Users?$select=Name,Type&$expand=Groups($select=Name)")

    async def groups(self) -> list[dict[str, Any]]:
        return await self.get_list("Groups?$select=Name&$expand=Users($select=Name)")

    async def views(self, cube: str) -> list[dict[str, Any]]:
        """Public views of a cube. Native views come with the name, MDX and hierarchy of each axis subset (as
        TM1py reads them); MDX views carry their MDX. If the server refuses the expand, names only."""
        sub = "Subset($select=Name,Expression;$expand=Hierarchy($select=Name;$expand=Dimension($select=Name)))"
        full = (f"Cubes('{k(cube)}')/Views?$expand=tm1.NativeView/Rows/{sub},"
                f"tm1.NativeView/Columns/{sub},tm1.NativeView/Titles/{sub}")
        # with each title's selected element (as TM1py's view service reads it): TM1 refuses a native view
        # whose title subset has none ("Selected element was not specified on Title axis subset")
        for path in (full + ",tm1.NativeView/Titles/Selected($select=Name)", full,
                     f"Cubes('{k(cube)}')/Views?$select=Name"):
            try:
                return await self.get_list(path)
            except Tm1Error as exc:
                if exc.status != 400:
                    raise
                last = exc
        raise last

    async def subsets(self, dim: str, hier: str) -> list[dict[str, Any]]:
        """Public subsets of a hierarchy, with the MDX expression of dynamic ones."""
        return await self.get_list(
            f"Dimensions('{k(dim)}')/Hierarchies('{k(hier)}')/Subsets?$select=Name,Expression")

    async def message_log(self, top: int = 5000) -> list[dict[str, Any]]:
        """The most recent message log entries, newest first."""
        return await self.get_list(
            f"MessageLogEntries?$select=TimeStamp,Level,Logger,Message&$orderby=TimeStamp desc&$top={top}")

    async def error_log_files(self) -> list[dict[str, Any]]:
        """TI error files (TM1ProcessError_*.log): names only, not their content."""
        try:
            return await self.get_list("ErrorLogFiles?$select=Filename")
        except Tm1Error as exc:
            if exc.status != 400:
                raise
            return await self.get_list("ErrorLogFiles")

    async def metrics(self) -> list[dict[str, Any]]:
        """TM1 v12 Metrics(): one row per metric with Name, Value, Unit, CubeName, ReplicaID and Timestamp.
        Tried under /api/v1 first (as TM1py does), then at the database root (as IBM's PA as a Service note shows)."""
        try:
            return await self.get_list("Metrics()")
        except Tm1Error as exc:
            if exc.status not in (400, 404):
                raise
            root = self.base[: -len("/api/v1")] if self.base.endswith("/api/v1") else self.base
            res = await self.s.request("GET", f"{root}/Metrics()")
            if res.status >= 400:
                raise Tm1Error(res.status, f"{root}/Metrics()", res.response.text) from exc
            return list(res.response.json().get("value", []))

    async def nonempty_count(self, mdx: str) -> int:
        """Run an MDX query and return how many tuples survive on the column axis (NON EMPTY). Only the axis
        cardinality is fetched, not the cells; the temporary cellset is deleted afterwards."""
        data = await self._post("ExecuteMDX?$expand=Axes($select=Ordinal,Cardinality)", {"MDX": mdx})
        cellset_id = data.get("ID")
        try:
            axes = data.get("Axes") or []
            return int(axes[0].get("Cardinality", 0)) if axes else 0
        finally:
            if cellset_id:
                try:
                    await self.s.request("DELETE", self.url(f"Cellsets('{k(cellset_id)}')"), allow_write=True)
                except Exception:  # cleanup only
                    pass

    async def nonempty_members(self, mdx: str, *, timeout: float = 1800) -> list[str]:
        """Run an MDX query and return the names on the column axis (first member of each tuple). With NON EMPTY
        on the columns, these are the elements that hold data. The temporary cellset is deleted afterwards."""
        # asynchronous, so a query that runs for minutes is not cut off by the PAW gateway (HTTP 500 after ~150 s)
        data = await self._post_async(
            "ExecuteMDX?$expand=Axes($select=Ordinal;$expand=Tuples($expand=Members($select=Name)))",
            {"MDX": mdx}, timeout=timeout) or {}
        cellset_id = data.get("ID")
        try:
            axes = data.get("Axes") or []
            ax = next((a for a in axes if a.get("Ordinal", 0) == 0), axes[0] if axes else None)
            out = []
            for t in (ax or {}).get("Tuples") or []:
                mem = t.get("Members") or []
                if mem:
                    out.append(mem[0].get("Name", ""))
            return out
        finally:
            if cellset_id:
                try:
                    await self.s.request("DELETE", self.url(f"Cellsets('{k(cellset_id)}')"), allow_write=True)
                except Exception:  # cleanup only
                    pass

    async def _post_async(self, path: str, body: Any, *, timeout: float) -> Any:
        """POST with Prefer: respond-async, as TM1py does for long operations. TM1 answers 202 with a Location
        _async('id') to poll, so no single HTTP call has to stay open longer than a gateway allows. Servers that
        ignore the header answer normally."""
        import asyncio
        import time as _t

        url = self.url(path)
        start = _t.monotonic()

        def fail(status: int, text: str) -> Tm1Error:
            e = Tm1Error(status, url, text, sent=body)
            e.elapsed = _t.monotonic() - start
            return e

        res = await self.s.request("POST", url, json=body, allow_write=True, timeout=120,
                                   headers={"Prefer": "respond-async,wait=55"})
        if res.status >= 400:
            raise fail(res.status, res.response.text)
        if res.status != 202:
            return res.response.json() if res.response.content else None
        m = re.search(r"_async\('([^']+)'\)", res.response.headers.get("Location", ""))
        if not m:
            raise fail(502, "TM1 accepted the request (202) but sent no _async location to poll")
        poll = self.url(f"_async('{m.group(1)}')")
        wait = 0.5
        while _t.monotonic() - start < timeout:
            await asyncio.sleep(wait)
            wait = min(wait * 1.5, 5.0)
            r = await self.s.request("GET", poll, timeout=120)
            if r.status == 202:
                continue
            if r.status >= 400:
                raise fail(r.status, r.response.text)
            raw = r.response.content
            status, text = r.status, r.response.text
            if raw.startswith(b"HTTP/"):  # TM1 v11 wraps the operation's response as raw HTTP
                head, _, rest = raw.partition(b"\r\n\r\n")
                status = int(head.split(b" ", 2)[1])
                if b"transfer-encoding: chunked" in head.lower():
                    rest = _dechunk(rest)
                text = rest.decode("utf-8", "replace")
            elif "asyncresult" in r.response.headers:  # TM1 v12
                status = int(r.response.headers["asyncresult"].split()[0])
            if status >= 400:
                raise fail(status, text)
            return json.loads(text) if text.strip() else None
        try:
            await self.s.request("DELETE", poll, allow_write=True)
        except Exception:  # best effort
            pass
        raise fail(504, f"no result after {timeout:.0f} s; the operation was cancelled")

    async def supports_reorder(self) -> bool:
        """True if the server's API description lists the tm1.ReorderDimensions action."""
        res = await self.s.request("GET", self.url("$metadata"), headers={"Accept": "application/xml"})
        return res.status < 400 and "ReorderDimensions" in res.response.text

    # ------------------------------------------------------------------ the one model change this app can make
    async def reorder_dimensions(self, cube: str, order: list[str], *, allowed: bool) -> float:
        """Change the cube's storage order (tm1.ReorderDimensions). Returns TM1's percent change in the cube's
        memory, e.g. -23.1. Only for connections marked "allow model changes" (non-production)."""
        if not allowed:
            raise PermissionError("This connection does not allow model changes. Tick 'Allow model changes' "
                                  "on the Connections page (non-production databases only).")
        body = {"Dimensions@odata.bind": [f"Dimensions('{d.replace(chr(39), chr(39) * 2)}')" for d in order]}
        data = await self._post_async(f"Cubes('{k(cube)}')/tm1.ReorderDimensions", body, timeout=REORDER_TIMEOUT_S)
        return float((data or {}).get("value", 0.0))

    # ------------------------------------------------------------------ actions that change nothing
    async def check_rules(self, cube: str) -> list[dict[str, Any]]:
        data = await self._post(f"Cubes('{k(cube)}')/tm1.CheckRules")
        return (data or {}).get("value", [])

    async def mdx(self, mdx: str) -> list[MdxCell]:
        """Run an MDX query and return one MdxCell per cell (row members, column members, value).

        Uses a temporary cellset, deleted afterwards."""
        data = await self._post(
            "ExecuteMDX?$expand=Axes($expand=Tuples($expand=Members($select=Name))),Cells($select=Ordinal,Value)",
            {"MDX": mdx})
        cellset_id = data.get("ID")
        try:
            axes = data.get("Axes", [])
            col_tuples = [tuple(m["Name"] for m in t["Members"]) for t in axes[0]["Tuples"]] if axes else [()]
            row_tuples = [tuple(m["Name"] for m in t["Members"]) for t in axes[1]["Tuples"]] if len(axes) > 1 \
                else [()]
            ncols = max(len(col_tuples), 1)
            out = []
            for cell in data.get("Cells", []):
                o = cell["Ordinal"]
                r, c = divmod(o, ncols)
                if r < len(row_tuples) and c < len(col_tuples):
                    out.append(MdxCell(row_tuples[r], col_tuples[c], cell.get("Value")))
            return out
        finally:
            if cellset_id:
                try:
                    await self.s.request("DELETE", self.url(f"Cellsets('{k(cellset_id)}')"), allow_write=True)
                except Exception:  # cleanup only
                    pass


def is_v12(version: str) -> bool:
    try:
        return int(version.split(".")[0]) >= 12
    except (ValueError, IndexError):
        return False


def _dechunk(body: bytes) -> bytes:
    """Undo HTTP chunked transfer encoding (TM1 v11 can return an async result this way)."""
    out, i = bytearray(), 0
    while i < len(body):
        j = body.find(b"\r\n", i)
        if j < 0:
            break
        try:
            size = int(body[i:j].split(b";")[0].strip() or b"0", 16)
        except ValueError:
            return body
        if size == 0:
            break
        out += body[j + 2:j + 2 + size]
        i = j + 2 + size + 2
    return bytes(out)
