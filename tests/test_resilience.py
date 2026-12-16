"""Slow or failing TM1 reads: discovery stays light, timeouts are retried, and one failure does not stop the rest."""

import httpx

from tm1_migration.compare import workflow
from tm1_migration.core import session as session_mod
from tm1_migration.core.errors import describe_error
from tm1_migration.deps import graph
from tm1_migration.tm1.objects import Ref

from conftest import make_inventory


async def test_discovery_reads_subsets_not_whole_dimensions(src_inv, source_fake):
    await src_inv.connect()
    source_fake.calls.clear()
    rows, res = await workflow.discover_rows(src_inv, [Ref.cube("Sales")], graph.Options(), graph.ProcessIndex())
    assert not res.errors
    keys = {r.key for r in rows}
    assert Ref.subset("Product", "Product", "All").key in keys  # used by the Input view
    assert Ref.subset("Product", "Product", "Two").key not in keys  # not used by any view of Sales
    heavy = [c for c in source_fake.calls if "/Elements" in c.split("?")[0] or "/Edges" in c]
    assert not heavy, heavy  # elements and edges are read at compare time, not while finding dependencies


class Flaky:
    """Wraps a fake server: the first request whose URL contains `match` times out (or every one, if always)."""

    def __init__(self, fake, match: str, always: bool = False):
        self.fake, self.match, self.always, self.timeouts = fake, match, always, 0

    def handle(self, req: httpx.Request) -> httpx.Response:
        if self.match in str(req.url) and (self.always or self.timeouts == 0):
            self.timeouts += 1
            raise httpx.ReadTimeout("timed out", request=req)
        return self.fake.handle(req)


def flaky_inventory(fake, tmp_path, match, always=False):
    inv = make_inventory(fake, tmp_path, "src", "SA")
    flaky = Flaky(fake, match, always)
    inv.c.s._client._transport = httpx.MockTransport(flaky.handle)
    return inv, flaky


async def test_timed_out_get_is_retried_with_a_longer_wait(source_fake, tmp_path, monkeypatch):
    inv, flaky = flaky_inventory(source_fake, tmp_path, "Subsets")
    seen = []
    inv.c.s.on_retry = seen.append
    await inv.connect()
    subsets = await inv.subsets_of("Product")
    assert flaky.timeouts == 1 and subsets
    assert seen and "waiting up to 300 s" in seen[0]


async def test_failed_read_is_reported_and_the_rest_is_kept(source_fake, tmp_path):
    inv, _ = flaky_inventory(source_fake, tmp_path, "Dimensions('Year')/Hierarchies", always=True)
    await inv.connect()
    rows, res = await workflow.discover_rows(inv, [Ref.cube("Sales"), Ref.dim("Year")], graph.Options(),
                                             graph.ProcessIndex())
    keys = {r.key for r in rows}
    assert Ref.dim("Product").key in keys and Ref.rules("Sales").key in keys
    assert len(res.errors) == 1 and res.errors[0].startswith("Year:"), res.errors
    assert "after waiting 300 s" in res.errors[0]
    assert "Request: GET Dimensions('Year')/Hierarchies" in res.errors[0]


def test_describe_error_says_where_and_how_long():
    req = httpx.Request("GET", "https://pa.example.com/api/TEN/v0/tm1/SA/api/v1/Dimensions('Customer')/"
                               "Hierarchies('Customer')/Elements?$select=Name")
    exc = httpx.ReadTimeout("", request=req)
    exc.waited_s = 120
    text = describe_error(exc)
    assert "ReadTimeout: TM1 did not answer in time after waiting 120 s." in text
    assert "Request: GET Dimensions('Customer')/Hierarchies('Customer')/Elements?$select=Name" in text
    assert "TEN" not in text and "pa.example.com" not in text


def test_retry_floor_is_sensible():
    assert session_mod.RETRY_MIN_TIMEOUT_S >= 120


async def test_member_limit_skips_large_hierarchies_and_subsets(source_fake, target_fake, tmp_path):
    src = make_inventory(source_fake, tmp_path / "s", "src", "SA")
    tgt = make_inventory(target_fake, tmp_path / "t", "tgt", "Demo")
    src.max_members = tgt.max_members = 2  # Product has 3 (Source) / 4 (Target) elements; subset Two has 2
    await src.connect()
    await tgt.connect()
    rows, _ = await workflow.discover_rows(src, [Ref.dim("Product")], graph.Options(), graph.ProcessIndex())
    source_fake.calls.clear()
    await workflow.compare_rows(rows, src, tgt)
    by = {r.ref.key: r for r in rows}
    prod = by[Ref.dim("Product").key]
    assert prod.status == "Skipped", (prod.status, prod.result.findings)
    assert any("member limit" in f.text for f in prod.result.findings)
    assert not [c for c in source_fake.calls if c.split("?")[0].endswith("Hierarchies('Product')/Elements")]
    two = by[Ref.subset("Product", "Product", "Two").key]
    assert two.status == "Same"  # 2 elements: within the limit, compared in full
    assert src.cached(Ref.subset("Product", "Product", "Two"))["body"]["Elements"] == ["P1", "P2"]

    # a higher limit makes the cached copy stale, and the dimension is read in full
    src.max_members = tgt.max_members = 100
    full = await src.get(Ref.dim("Product"))
    assert "Elements" in full["body"]["Hierarchies"]["Product"]


async def test_name_only_subset_listing_does_not_replace_a_full_read(src_inv):
    await src_inv.connect()
    two = Ref.subset("Product", "Product", "Two")
    await src_inv.subsets_of("Product")
    assert src_inv.cache.get(two)["meta"].get("partial")
    full = await src_inv.get(two)
    assert full["body"]["Elements"] == ["P1", "P2"]
    await src_inv.subsets_of("Product", fresh=True)
    assert src_inv.cache.get(two)["body"]["Elements"] == ["P1", "P2"]


async def test_cut_off_answer_is_reported_clearly(source_fake, tmp_path):
    inv = make_inventory(source_fake, tmp_path, "src", "SA")

    def cut(req):
        res = source_fake.handle(req)
        if "Hierarchies('Product')/Subsets" in str(req.url):
            return httpx.Response(200, content=res.content[: len(res.content) // 2],
                                  headers={"content-type": "application/json"})
        return res

    inv.c.s._client._transport = httpx.MockTransport(cut)
    await inv.connect()
    rows, res = await workflow.discover_rows(inv, [Ref.cube("Sales"), Ref.dim("Product")], graph.Options(),
                                             graph.ProcessIndex())
    assert len(res.errors) == 1
    assert "incomplete answer" in res.errors[0] and "Subsets" in res.errors[0]


async def test_expired_session_signs_in_once_for_concurrent_requests(source_fake, tmp_path):
    import asyncio

    inv = make_inventory(source_fake, tmp_path, "src", "SA")
    await inv.connect()
    sess = inv.c.s
    state = {"expired": True, "logins": 0}

    def handle(req):
        if "/rolemgmt/v1/users/me" in str(req.url):
            state["logins"] += 1
            state["expired"] = False
        elif state["expired"]:
            return httpx.Response(401, json={"error": {"message": "expired"}})
        return source_fake.handle(req)

    sess._client._transport = httpx.MockTransport(handle)
    before = sess.login_count
    names = ["Product", "Year", "Measure"]
    results = await asyncio.gather(*(inv.c.element_count(n, n) for n in names))
    assert results == [3, 2, 4]
    assert state["logins"] == 1 and sess.login_count == before + 1


async def test_failed_sign_in_is_not_repeated_by_every_request(source_fake, tmp_path):
    import asyncio

    from tm1_migration.core.session import AuthError

    inv = make_inventory(source_fake, tmp_path, "src", "SA")
    await inv.connect()
    sess = inv.c.s
    tries = {"n": 0}

    def handle(req):
        if "/rolemgmt/v1/users/me" in str(req.url):
            tries["n"] += 1
            return httpx.Response(403, json={})
        return httpx.Response(401, json={})

    sess._client._transport = httpx.MockTransport(handle)
    out = await asyncio.gather(*(inv.c.element_count("Year", "Year") for _ in range(5)), return_exceptions=True)
    assert all(isinstance(e, AuthError) for e in out)
    assert tries["n"] == 1


async def test_failed_row_can_be_compared_again(source_fake, target_fake, tmp_path):
    src = make_inventory(source_fake, tmp_path / "s", "src", "SA")
    tgt, flaky = flaky_inventory(target_fake, tmp_path / "t", "Dimensions('Year')", always=True)
    await src.connect()
    await tgt.connect()
    rows, _ = await workflow.discover_rows(src, [Ref.dim("Year")], graph.Options(), graph.ProcessIndex())
    await workflow.compare_rows(rows, src, tgt)
    year = next(r for r in rows if r.ref == Ref.dim("Year"))
    assert year.status == "Error" and "Request: GET Dimensions('Year')" in year.error
    flaky.always, flaky.timeouts = False, 1  # the server answers again
    await workflow.compare_rows([year], src, tgt)
    assert year.status == "Same"
