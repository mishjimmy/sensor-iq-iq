import json

import httpx
import pytest

from app.model import Circuit
from app.nocodb import NocoClient, _iso, chip_color, parse_circuits, readback


def ckt(cid, status, changed=None):
    return Circuit(slot=int(cid[2:]), circuit_no=int(cid[2:]), circuit=cid, status=status, changed_at=changed)


LOOKUP = {"2305": ckt("2305", "on", 1_800_000_000), "2306": ckt("2306", "off", 1_800_000_500),
          "1218": ckt("1218", "on", 1_700_000_000), "1201": ckt("1201", "tripped"), "1202": ckt("1202", "offline")}
FIELDS = dict(circuits_field="Circuits", status_field="Circuit Status", detail_field="Circuit Detail",
              changed_field="Circuit Last Change")


def test_parse_circuits():
    assert parse_circuits("2305,2306") == ["2305", "2306"]
    assert parse_circuits(" 2305 / 2306; 2305 ") == ["2305", "2306"]
    assert parse_circuits("") == [] and parse_circuits(None) == []
    assert parse_circuits("12345, 1218") == ["1218"]          # 5 digits isn't a circuit


def test_readback_one_chip_per_circuit():
    assert readback([], LOOKUP) == (None, [], None)
    assert readback(["1218"], LOOKUP) == ("On", ["1218 On"], 1_700_000_000)
    assert readback(["2305", "2306"], LOOKUP) == ("Mixed", ["2305 On", "2306 Off"], 1_800_000_500)
    assert readback(["2305", "1201"], LOOKUP)[0] == "Tripped"     # a trip beats everything
    assert readback(["1218", "1202"], LOOKUP)[0] == "Offline"
    assert readback(["4101"], LOOKUP) == ("Not monitored", ["4101 Not monitored"], None)
    assert readback(["2306", "4101"], LOOKUP)[:2] == ("Off", ["2306 Off", "4101 Not monitored"])
    assert chip_color("2305 On") == "#9fe8b5" and chip_color("2306 Off") == "#ffb3b3"
    assert chip_color("4101 Not monitored") == "#eeeeee"


class FakeNoco:
    """Just enough of NocoDB: v2 records, v3 field meta (or a 404 to force the v2 meta fallback)."""

    def __init__(self, rows, choices, v3=True):
        self.rows = {r["Id"]: r for r in rows}
        self.choices = list(choices)
        self.v3 = v3
        self.patches, self.meta_patches = [], []

    def handler(self, req: httpx.Request):
        assert req.headers["xc-token"] == "tok"
        path = req.url.path
        if path == "/api/v2/tables/T/records":
            if req.method == "GET":
                return httpx.Response(200, json={"list": list(self.rows.values()), "pageInfo": {"isLastPage": True}})
            body = json.loads(req.content)
            for u in body:  # NocoDB rejects values that aren't options of the select
                bad = [c for c in (u["Circuit Detail"] or "").split(",") if c and c not in self.choices]
                if bad:
                    return httpx.Response(400, json={"msg": f"Invalid option(s) {bad}"})
            self.patches.append(body)
            for u in body:
                self.rows[u["Id"]].update(u)
            return httpx.Response(200, json=[{"Id": u["Id"]} for u in body])
        if path == "/api/v3/meta/bases/B/tables/T":
            if not self.v3:
                return httpx.Response(404, json={})
            return httpx.Response(200, json={"fields": [{"id": "fd", "title": "Circuit Detail", "type": "MultiSelect",
                                                         "options": {"choices": [{"id": f"s{i}", "title": c, "color": "#eee"}
                                                                                 for i, c in enumerate(self.choices)]}}]})
        if path == "/api/v3/meta/bases/B/fields/fd":
            body = json.loads(req.content)
            self.meta_patches.append(body)
            self.choices = [c["title"] for c in body["options"]["choices"]]
            return httpx.Response(200, json={})
        if path == "/api/v2/meta/tables/T":
            return httpx.Response(200, json={"columns": [{"id": "c1", "title": "Circuit Detail", "column_name": "cd",
                                                          "uidt": "MultiSelect", "colOptions": {"options": [
                                                              {"id": f"s{i}", "title": c, "order": i + 1}
                                                              for i, c in enumerate(self.choices)]}}]})
        if path == "/api/v2/meta/columns/c1":
            body = json.loads(req.content)
            self.meta_patches.append(body)
            self.choices = [o["title"] for o in body["colOptions"]["options"]]
            return httpx.Response(200, json={})
        raise AssertionError(f"unexpected {req.method} {path}")


@pytest.mark.asyncio
@pytest.mark.parametrize("v3", [True, False])
async def test_sync_adds_chip_options_then_writes_only_changed_rows(v3):
    noco = FakeNoco([{"Id": 1, "Circuits": "2305,2306", "Circuit Status": None, "Circuit Detail": None},
                     {"Id": 2, "Circuits": "", "Circuit Status": None, "Circuit Detail": None},
                     {"Id": 3, "Circuits": "", "Circuit Status": "On", "Circuit Detail": "9999 On"}],  # circuits removed
                    choices=["9999 On", "2305 On"], v3=v3)
    lookup = dict(LOOKUP)
    async with httpx.AsyncClient(transport=httpx.MockTransport(noco.handler)) as c:
        n = NocoClient("https://noco.example/", "tok", "T", c, base_id="B", **FIELDS)
        assert await n.sync(lookup) == 2
        assert "2306 Off" in noco.choices                     # added before the write
        new = (noco.meta_patches[0]["options"]["choices"] if v3 else noco.meta_patches[0]["colOptions"]["options"])
        added = next(o for o in new if o["title"] == "2306 Off")
        assert v3 is False or added["color"] == "#ffb3b3"
        assert {o.get("id") for o in new if o["title"] == "2305 On"} != {None}   # existing options kept with ids

        sent = {u["Id"]: u for u in noco.patches[0]}
        assert set(sent) == {1, 3}
        assert set(sent[1]) == {"Id", "Circuit Status", "Circuit Detail", "Circuit Last Change"}  # never Circuits etc.
        assert sent[1]["Circuit Status"] == "Mixed" and sent[1]["Circuit Detail"] == "2305 On,2306 Off"
        assert sent[3] == {"Id": 3, "Circuit Status": None, "Circuit Detail": None, "Circuit Last Change": None}

        assert await n.sync(lookup) == 0                       # nothing changed: nothing sent, no meta calls
        meta_calls = len(noco.meta_patches)
        lookup["2306"] = ckt("2306", "on", 1_800_000_900)
        assert await n.sync(lookup) == 1
        assert noco.rows[1]["Circuit Detail"] == "2305 On,2306 On" and noco.rows[1]["Circuit Status"] == "On"
        assert len(noco.meta_patches) == meta_calls + 1       # "2306 On" was a new option


@pytest.mark.asyncio
async def test_detail_compare_ignores_chip_order_and_list_form():
    noco = FakeNoco([{"Id": 1, "Circuits": "2305,2306", "Circuit Status": "Mixed",
                      "Circuit Detail": ["2306 Off", "2305 On"]}], choices=["2305 On", "2306 Off"])
    async with httpx.AsyncClient(transport=httpx.MockTransport(noco.handler)) as c:
        n = NocoClient("https://noco.example", "tok", "T", c, base_id="B", **FIELDS)
        n._sent_changed[1] = _iso(1_800_000_500)                # what it wrote last time (2306's change)
        assert await n.sync(dict(LOOKUP)) == 0


@pytest.mark.asyncio
async def test_without_status_column_only_detail_and_change_are_read_and_written():
    noco = FakeNoco([{"Id": 1, "Circuits": "1126,1213", "Circuit Detail": None}], choices=[])
    seen = []
    inner = noco.handler

    def handler(req):
        if req.method == "GET" and req.url.path.endswith("/records"):
            seen.append(req.url.params["fields"])
        return inner(req)

    lookup = {"1126": ckt("1126", "on", 1_800_000_000), "1213": ckt("1213", "tripped", 1_800_000_100)}
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        n = NocoClient("https://noco.example", "tok", "T", c, base_id="B", **{**FIELDS, "status_field": ""})
        assert await n.sync(lookup) == 1
        assert await n.sync(lookup) == 0
    assert seen[0] == "Id,Circuits,Circuit Detail"
    assert noco.patches[0] == [{"Id": 1, "Circuit Detail": "1126 On,1213 Tripped",
                                "Circuit Last Change": _iso(1_800_000_100)}]


@pytest.mark.asyncio
async def test_api_budget_rows_cached_and_no_calls_when_nothing_changed():
    noco = FakeNoco([{"Id": 1, "Circuits": "2305", "Circuit Detail": None}], choices=["2305 On", "2305 Off"])
    lookup = {"2305": ckt("2305", "on", 1_800_000_000)}
    async with httpx.AsyncClient(transport=httpx.MockTransport(noco.handler)) as c:
        n = NocoClient("https://noco.example", "tok", "T", c, base_id="B", refresh_s=600, **{**FIELDS, "status_field": ""})
        assert await n.sync(lookup, now=1000) == 1          # read rows + meta read (options) + 1 write
        first = n.calls
        for t in range(1060, 1600, 60):                     # quiet for 9 minutes: zero calls
            assert await n.sync(lookup, now=t) == 0
        assert n.calls == first
        lookup["2305"] = ckt("2305", "off", 1_800_000_900)   # a change: just one PATCH, no re-read
        assert await n.sync(lookup, now=1590) == 1
        assert n.calls == first + 1
        assert noco.rows[1]["Circuit Detail"] == "2305 Off"
        await n.sync(lookup, now=1000 + 600)                 # refresh interval passed: one re-read
        assert n.calls == first + 2


@pytest.mark.asyncio
async def test_update_row_writes_just_that_row_in_one_call():
    noco = FakeNoco([{"Id": 7, "Circuits": "1218", "Circuit Detail": "1218 On"}], choices=["1218 On", "2305 On"])
    lookup = {"1218": ckt("1218", "on", 1_800_000_000), "2305": ckt("2305", "on", 1_800_000_200)}
    async with httpx.AsyncClient(transport=httpx.MockTransport(noco.handler)) as c:
        n = NocoClient("https://noco.example", "tok", "T", c, base_id="B", **{**FIELDS, "status_field": ""})
        await n.sync(lookup, now=0)                          # cache warm
        before = n.calls
        out = await n.update_row(7, "2305", lookup)          # Circuits edited 1218 -> 2305
        assert out["detail"] == ["2305 On"]
        assert n.calls == before + 1                         # one PATCH; options already cached
        assert noco.rows[7]["Circuit Detail"] == "2305 On"
        assert await n.sync(lookup, now=10) == 0             # cache knows: nothing more to send
        assert n.calls == before + 1


@pytest.mark.asyncio
async def test_hook_route_token_and_write(tmp_path):
    from fastapi import FastAPI

    from app.poller import Monitor
    from app.registry import Registry
    from app.routes import router
    from app.settings import Settings

    f = tmp_path / "panels.yaml"
    f.write_text("panels: []\n")
    s = Settings(_env_file=None, panels_file=str(f), nocodb_api_token="tok", nocodb_table_id="T",
                 nocodb_url="https://noco.example", nocodb_hook_token="secret")
    app = FastAPI()
    app.include_router(router)
    app.state.settings = s
    mon = Monitor(s, Registry(f))
    noco = FakeNoco([{"Id": 3, "Circuits": "", "Circuit Detail": None}], choices=["4101 Not monitored"])
    mon.nocodb.client = httpx.AsyncClient(transport=httpx.MockTransport(noco.handler))
    app.state.monitor = mon
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.post("/api/nocodb/hook", json={"id": 3, "circuits": "4101"})).status_code == 401
        assert (await c.post("/api/nocodb/hook", json={"id": 3}, headers={"X-Hook-Token": "nope"})).status_code == 401
        assert (await c.post("/api/nocodb/hook", json={"x": 1}, headers={"X-Hook-Token": "secret"})).status_code == 400
        r = await c.post("/api/nocodb/hook", json={"id": 3, "circuits": "4101"}, headers={"X-Hook-Token": "secret"})
        assert r.status_code == 200 and r.json()["detail"] == ["4101 Not monitored"]
    assert noco.rows[3]["Circuit Detail"] == "4101 Not monitored"
    await mon.nocodb.client.aclose()
    await mon.client.aclose()


@pytest.mark.asyncio
async def test_fetch_rows_pages_by_what_nocodb_returns():
    rows = [{"Id": i, "Circuits": "", "Circuit Detail": None} for i in range(1, 6)]
    offsets = []

    def handler(req: httpx.Request):
        off = int(req.url.params["offset"])
        offsets.append(off)
        if off >= len(rows):
            return httpx.Response(422, json={"msg": "Offset value exceeds the total number of records"})
        page = rows[off:off + 2]  # server caps page size at 2 whatever limit we ask for
        return httpx.Response(200, json={"list": page, "pageInfo": {
            "totalRows": len(rows), "isLastPage": off + len(page) >= len(rows)}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        n = NocoClient("https://noco.example", "tok", "T", c, **{**FIELDS, "status_field": ""})
        got = await n.fetch_rows()
    assert [r["Id"] for r in got] == [1, 2, 3, 4, 5]
    assert offsets == [0, 2, 4]
