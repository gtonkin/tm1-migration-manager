"""A small fake TM1 REST API (through PAW) for offline tests: enough of the OData surface that the reader uses."""

from __future__ import annotations

import json
import re
from copy import deepcopy
from typing import Any
from urllib.parse import unquote

import httpx


def model(**over: Any) -> dict[str, Any]:
    m = {
        "version": "11.8.02300.4",
        "cubes": {
            "Sales": {"dims": ["Product", "Year", "Measure"], "LastSchemaUpdate": "2026-12-01T10:00:00Z",
                      "LastDataUpdate": "2026-12-14T08:00:00Z",
                      "rules": "SKIPCHECK;\n['Revenue'] = N: ['Units'] * DB('Price', !Product, 'Price');\n"
                               "['Desc'] = S: ATTRS('Product', !Product, 'Colour');\nFEEDERS;\n"
                               "['Units'] => DB('Report', !Product, 'Revenue');\n"},
            "Price": {"dims": ["Product", "Measure"], "LastSchemaUpdate": "2026-11-01T10:00:00Z", "rules": ""},
            "Report": {"dims": ["Product", "Measure"], "LastSchemaUpdate": "2026-11-01T10:00:00Z", "rules": ""},
            "_S-Assumption": {"dims": ["Item", "Value"], "LastSchemaUpdate": "2026-11-01T10:00:00Z", "rules": ""},
            "}ElementAttributes_Product": {"dims": ["Product", "}ElementAttributes_Product"], "rules": ""},
        },
        "views": {"Sales": [{"@odata.type": "#ibm.tm1.api.v1.MDXView", "Name": "Default",
                             "MDX": "SELECT {[Measure].[Revenue]} ON 0 FROM [Sales]"},
                            {"@odata.type": "#ibm.tm1.api.v1.NativeView", "Name": "Input",
                             "Columns": [{"Subset": {"Name": "All", "Hierarchy": {
                                 "Name": "Product", "Dimension": {"Name": "Product"}}}}],
                             "Rows": [{"Subset": {"Name": None, "Expression": "{[Year].[2026]}", "Hierarchy": {
                                 "Name": "Year", "Dimension": {"Name": "Year"}}}}], "Titles": []}]},
        "dims": {
            "Product": {"Product": {"elements": {"P1": "Numeric", "P2": "Numeric", "Total": "Consolidated"},
                                    "edges": [["Total", "P1", 1], ["Total", "P2", 1]],
                                    "attrs": {"Colour": "String"}, "values": {"P1": {"Colour": "Red"}},
                                    "subsets": [{"Name": "All", "Expression": "{TM1SUBSETALL([Product])}"},
                                                {"Name": "Two", "Expression": "", "Elements": [{"Name": "P1"},
                                                                                               {"Name": "P2"}]}]}},
            "Year": {"Year": {"elements": {"2025": "Numeric", "2026": "Numeric"}, "edges": [], "attrs": {},
                              "values": {}, "subsets": []}},
            "Measure": {"Measure": {"elements": {"Units": "Numeric", "Revenue": "Numeric", "Price": "Numeric",
                                                 "Desc": "String"}, "edges": [], "attrs": {}, "values": {},
                                    "subsets": []}},
            "Item": {"Item": {"elements": {"Cube": "String"}, "edges": [], "attrs": {}, "values": {}, "subsets": []}},
            "Value": {"Value": {"elements": {"Value": "String"}, "edges": [], "attrs": {}, "values": {},
                                "subsets": []}},
            "}ElementAttributes_Product": {"}ElementAttributes_Product": {"elements": {"Colour": "String"},
                                                                          "edges": [], "attrs": {}, "values": {},
                                                                          "subsets": []}},
        },
        "processes": {
            "D-Sales Load": {"Name": "D-Sales Load", "PrologProcedure": "sCube = pCube;\r\n",
                             "MetadataProcedure": "", "DataProcedure": "CellPutN(vValue, sCube, vProduct, vYear, 'Units');",
                             "EpilogProcedure": "ExecuteProcess('E-Sales Export');",
                             "DataSource": {"Type": "ASCII", "dataSourceNameForServer": "sales.csv"},
                             "Parameters": [{"Name": "pCube", "Prompt": "", "Value": "Sales", "Type": "String"}],
                             "Variables": [{"Name": "vProduct", "Type": "String"}, {"Name": "vYear", "Type": "String"},
                                           {"Name": "vValue", "Type": "Numeric"}],
                             "UIData": "volatile", "VariablesUIData": ["x"]},
            "E-Sales Export": {"Name": "E-Sales Export",
                               "PrologProcedure": "sCube = CellGetS('_S-Assumption', 'Cube', 'Value');\n"
                                                  "ViewCreate(sCube, 'zExport', 1);",
                               "MetadataProcedure": "", "DataProcedure": "", "EpilogProcedure": "",
                               "DataSource": {"Type": "None"}, "Parameters": [], "Variables": []},
            "Z-Scratch": {"Name": "Z-Scratch", "PrologProcedure": "CellPutN(1, 'Price', 'P1', 'Price');",
                          "MetadataProcedure": "", "DataProcedure": "", "EpilogProcedure": "",
                          "DataSource": {"Type": "None"}, "Parameters": [], "Variables": []},
        },
        "chores": {"Nightly": {"Name": "Nightly", "Active": True, "StartTime": "2026-01-01T01:00:00Z",
                               "ExecutionMode": "SingleCommit", "Frequency": "P01DT00H00M00S",
                               "Tasks": [{"Process": {"Name": "D-Sales Load"}, "Parameters": []}]}},
        "cells": {("_S-Assumption", ("Cube", "Value")): "Sales"},
    }
    m.update(over)
    return deepcopy(m)


def _key(s: str) -> str:
    return unquote(s).replace("''", "'")


class FakeTm1:
    def __init__(self, m: dict[str, Any]) -> None:
        self.m = m
        self.calls: list[str] = []
        self.writes: list[tuple[str, str, Any]] = []  # (method, path, body) of every write

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        self.calls.append(f"{req.method} {url}")
        if "/rolemgmt/v1/users/me" in url:
            return httpx.Response(200, json={"name": "tester"}, headers={"set-cookie": "paSession=abc; Path=/"})
        path = req.url.raw_path.decode()
        m = re.search(r"/api/v1/(.*)$", path)
        if not m:
            return httpx.Response(404, json={"error": {"message": "no route"}})
        rest = m.group(1)
        p, _, q = rest.partition("?")
        p = unquote(p) if "(" not in p else p
        q = unquote(q)
        try:
            if req.method in ("POST", "PATCH", "DELETE") and p != "ExecuteMDX" and not p.startswith("Cellsets("):
                body = json.loads(req.content) if req.content else None
                self.writes.append((req.method, p, body))
                return self.write(req.method, p, body)
            return self.route(req.method, p, q, req)
        except KeyError as exc:
            return httpx.Response(404, json={"error": {"message": f"not found: {exc}"}})

    def route(self, method: str, p: str, q: str, req: httpx.Request) -> httpx.Response:
        m = self.m
        if p == "Configuration/ProductVersion/$value":
            return httpx.Response(200, text=m["version"])
        if p == "$metadata":
            return httpx.Response(200, text='<EntityType Name="Cube"><Property Name="Name"/>'
                                            '<Property Name="LastSchemaUpdate"/><Property Name="LastDataUpdate"/>'
                                            '</EntityType><EntityType Name="Process"><Property Name="Name"/></EntityType>')
        if p == "Cubes" and "$filter" in q:
            if not self.m.get("filter_rules"):
                return httpx.Response(400, json={"error": {"message": "filter not supported"}})
            return self.ok([{"Name": n} for n, c in m["cubes"].items() if (c.get("rules") or "").strip()])
        if p == "Cubes" and "Rules" in q:
            return self.ok([{"Name": n, "Rules": c.get("rules") or None} for n, c in m["cubes"].items()])
        if p == "Cubes":
            return self.ok([{"Name": n, "LastSchemaUpdate": c.get("LastSchemaUpdate"),
                             "LastDataUpdate": c.get("LastDataUpdate")} for n, c in m["cubes"].items()])
        if p == "Dimensions":
            return self.ok([{"Name": n} for n in m["dims"]])
        if p == "Processes":
            if "$select=Name" in q and "Procedure" not in q:
                return self.ok([{"Name": n} for n in m["processes"]])
            return self.ok(list(m["processes"].values()))
        if p == "Chores":
            return self.ok([{"Name": n} for n in m["chores"]])
        if p == "ExecuteMDX" and method == "POST":
            mdx = json.loads(req.content)["MDX"]
            if "NON EMPTY" in mdx:  # a whole small cube: every stored string value
                cube = re.search(r"FROM \[([^\]]+)\]", mdx).group(1)
                vals = [v for (cn, _), v in m["cells"].items() if cn == cube]
                return httpx.Response(201, json={"ID": "cs2", "Axes": [{"Tuples": [{"Members": [{"Name": "x"}]}]}],
                                                 "Cells": [{"Ordinal": i, "Value": v} for i, v in enumerate(vals)]})
            names = re.findall(r"\[([^\]]+)\]", mdx)
            cube = re.search(r"FROM \[([^\]]+)\]", mdx).group(1)
            members = [names[i] for i in range(2, len(names), 3) if names[i] != cube]
            val = m["cells"].get((cube, tuple(members)))
            return httpx.Response(201, json={"ID": "cs1", "Axes": [{"Tuples": [{"Members": [{"Name": members[0]}]}]}],
                                             "Cells": [{"Ordinal": 0, "Value": val}]})
        if p.startswith("Cellsets("):
            return httpx.Response(204)
        mm = re.match(r"Cubes\('(.+?)'\)/Views\('(.+?)'\)$", p)
        if mm:
            one = next(v for v in m["views"].get(_key(mm.group(1)), []) if v["Name"] == _key(mm.group(2)))
            return httpx.Response(200, json=one)
        mm = re.match(r"Cubes\('(.+?)'\)(/Views)?$", p)
        if mm:
            cname = _key(mm.group(1))
            if cname not in m["cubes"]:
                raise KeyError(cname)
            if mm.group(2):
                views = m["views"].get(cname, [])
                if q.startswith("$select=Name"):
                    return self.ok([{"Name": v["Name"]} for v in views])
                return self.ok(views)
            c = m["cubes"][cname]
            return httpx.Response(200, json={"Name": cname, "Rules": c.get("rules", ""),
                                             "LastSchemaUpdate": c.get("LastSchemaUpdate"),
                                             "LastDataUpdate": c.get("LastDataUpdate"),
                                             "Dimensions": [{"Name": d} for d in c["dims"]]})
        mm = re.match(r"Dimensions\('(.+?)'\)/Hierarchies(?:\('(.+?)'\)(/.*)?)?$", p)
        if mm:
            dname = _key(mm.group(1))
            d = m["dims"][dname]
            if mm.group(2) is None:
                return self.ok([{"Name": h} for h in d])
            h = d[_key(mm.group(2))]
            sub = mm.group(3) or ""
            if sub == "/Elements/$count":
                return httpx.Response(200, text=str(len(h["elements"])))
            if sub == "/ElementAttributes":
                return self.ok([{"Name": a, "Type": t} for a, t in h["attrs"].items()])
            if sub == "/Elements":
                return self.ok([{"Name": e, "Type": t, "Level": 0,
                                 "Attributes": h["values"].get(e, {})} for e, t in h["elements"].items()])
            if sub == "/Edges":
                return self.ok([{"ParentName": a, "ComponentName": b, "Weight": w} for a, b, w in h["edges"]])
            if sub == "/Subsets":
                return self.ok([{"Name": x["Name"], "Expression": x.get("Expression", "")} if "$expand" not in q
                                else x for x in h["subsets"]])
            ms = re.match(r"/Subsets\('(.+?)'\)(/.*)?$", sub)
            if ms:
                one = next((x for x in h["subsets"] if _key(x["Name"]) == _key(ms.group(1))), None)
                if one is None:
                    return httpx.Response(404, json={"error": {"message": "no subset"}})
                if ms.group(2) == "/Elements/$count":
                    return httpx.Response(200, text=str(len(one.get("Elements") or [])))
                if ms.group(2) == "/Elements":
                    return self.ok(one.get("Elements") or [])
                return httpx.Response(200, json={"Name": one["Name"], "Expression": one.get("Expression", "")})
        mm = re.match(r"Processes\('(.+?)'\)$", p)
        if mm:
            return httpx.Response(200, json=m["processes"][_key(mm.group(1))])
        mm = re.match(r"Chores\('(.+?)'\)$", p)
        if mm:
            return httpx.Response(200, json=m["chores"][_key(mm.group(1))])
        return httpx.Response(404, json={"error": {"message": f"no route for {p}"}})

    def write(self, method: str, p: str, b: Any) -> httpx.Response:
        """Enough of TM1's writes for the deploy tests; the model changes so a re-compare sees the result."""
        m = self.m
        exists = httpx.Response(400, json={"error": {"message": "Object already exists"}})
        done = httpx.Response(201, json={})
        if p == "Dimensions" and method == "POST":
            if b["Name"] in m["dims"]:
                return exists
            m["dims"][b["Name"]] = {h["Name"]: {"elements": {}, "edges": [], "attrs": {}, "values": {}, "subsets": []}
                                    for h in b["Hierarchies"]}
            return done
        mm = re.match(r"Dimensions\('(.+?)'\)/Hierarchies(?:\('(.+?)'\)(/.*)?)?$", p)
        if mm:
            d = m["dims"][_key(mm.group(1))]
            if mm.group(2) is None:
                d.setdefault(b["Name"], {"elements": {}, "edges": [], "attrs": {}, "values": {}, "subsets": []})
                return done
            h = d[_key(mm.group(2))]
            sub = mm.group(3) or ""
            if isinstance(b, list):  # a batch: TM1 applies all or refuses all
                if sub == "/Elements" and any(x["Name"] in h["elements"] for x in b):
                    return exists
                if sub == "/ElementAttributes" and (not h["elements"] or any(x["Name"] == "Broken" for x in b)):
                    return httpx.Response(400, json={"error": {"message": "batch refused"}})
                for x in b:
                    self.write(method, p, x)
                return done
            if sub == "/Elements":
                if b["Name"] in h["elements"]:
                    return exists
                h["elements"][b["Name"]] = b["Type"]
                return done
            if sub == "/Edges":
                h["edges"].append([b["ParentName"], b["ComponentName"], b["Weight"]])
                return done
            if sub == "/ElementAttributes":
                if not h["elements"]:
                    return httpx.Response(400, json={"error": {"message": "Cannot create element attribute for an "
                                                                          "empty dimension."}})
                if b["Name"] == "Broken":
                    return httpx.Response(400, json={"error": {"message": "bad attribute"}})
                h["attrs"][b["Name"]] = b["Type"]
                return done
            if sub == "/Subsets" and method == "POST":
                if any(x["Name"].lower() == b["Name"].lower() for x in h["subsets"]):
                    return httpx.Response(400, json={"error": {"message": f'A subset with Name "{b["Name"]}" '
                                                                          'already exists.'}})
                h["subsets"].append({"Name": b["Name"], "Expression": b.get("Expression", ""),
                                     "Elements": [{"Name": re.findall(r"Elements\('(.+?)'\)", e)[0]}
                                                  for e in b.get("Elements@odata.bind", [])]})
                return done
            ms = re.match(r"/Subsets\('(.+?)'\)(/Elements/\$ref)?$", sub)
            if ms:
                one = next(x for x in h["subsets"] if x["Name"] == _key(ms.group(1)))
                if ms.group(2):
                    one["Elements"] = []
                    return httpx.Response(204)
                if "Expression" in b:
                    one["Expression"] = b["Expression"]
                if "Elements@odata.bind" in b:
                    one["Elements"] = [{"Name": re.findall(r"Elements\('(.+?)'\)", e)[0]}
                                       for e in b["Elements@odata.bind"]]
                return httpx.Response(204)
        if p == "Cubes" and method == "POST":
            if b["Name"] in m["cubes"]:
                return exists
            m["cubes"][b["Name"]] = {"dims": [re.findall(r"'(.+)'", d)[0] for d in b["Dimensions@odata.bind"]],
                                     "rules": ""}
            return done
        mm = re.match(r"Cubes\('(.+?)'\)(?:/Views(?:\('(.+?)'\))?|/tm1\.Update)?$", p)
        if mm:
            cname = _key(mm.group(1))
            if p.endswith("tm1.Update"):
                attr_dim = cname.replace("}ElementAttributes_", "")
                if any(u["Value"] == "BAD" for u in b):
                    return httpx.Response(400, json={"error": {"message": "StringCellUpdateError"}})
                for u in b:
                    e, a = (re.findall(r"Elements\('(.+?)'\)", t)[0] for t in u["Cells"][0]["Tuple@odata.bind"])
                    m["dims"][attr_dim][attr_dim]["values"].setdefault(e, {})[a] = u["Value"]
                return httpx.Response(204)
            if "/Views" not in p:
                m["cubes"][cname]["rules"] = b["Rules"].replace("\r\n", "\n")
                return httpx.Response(204)
            views = m["views"].setdefault(cname, [])
            if any("Selected@odata.bind" not in t for t in b.get("Titles") or []):
                return httpx.Response(400, json={"error": {"message": "Selected element was not specified on "
                                                                      "Title axis subset."}})
            if mm.group(2) is None:
                views.append(b)
                return done
            vname = _key(mm.group(2))
            if method == "DELETE":
                m["views"][cname] = [v for v in views if v["Name"] != vname]
                return httpx.Response(204)
            one = next(v for v in views if v["Name"] == vname)
            one.update(b)
            return httpx.Response(204)
        if p == "Processes" and method == "POST":
            m["processes"][b["Name"]] = b
            return done
        mm = re.match(r"Processes\('(.+?)'\)(/tm1\.Compile)?$", p)
        if mm:
            if mm.group(2):
                return httpx.Response(200, json={"value": []})
            m["processes"][_key(mm.group(1))].update(b)
            return httpx.Response(204)
        if p == "Chores" and method == "POST":
            m["chores"][b["Name"]] = {**b, "Tasks": [{"Process": {"Name": re.findall(r"'(.+)'", t["Process@odata.bind"])[0]},
                                                       "Parameters": t["Parameters"]} for t in b["Tasks"]]}
            return done
        mm = re.match(r"Chores\('(.+?)'\)(/tm1\.Deactivate)?$", p)
        if mm:
            name = _key(mm.group(1))
            if name not in m["chores"]:
                return httpx.Response(404, json={"error": {"message": "no chore"}})
            if mm.group(2):
                m["chores"][name]["Active"] = False
            else:
                del m["chores"][name]
            return httpx.Response(204)
        return httpx.Response(404, json={"error": {"message": f"no write route for {method} {p}"}})

    @staticmethod
    def ok(rows: list[Any]) -> httpx.Response:
        return httpx.Response(200, json={"value": rows})
