import json

import httpx
import pytest

from app.model import Circuit
from app.nocodb import NocoClient, parse_circuits, readback


def ckt(cid, status, changed=None):
    return Circuit(slot=int(cid[2:]), circuit_no=int(cid[2:]), circuit=cid, status=status, changed_at=changed)


LOOKUP = {"2305": ckt("2305", "on", 1_800_000_000), "2306": ckt("2306", "off", 1_800_000_500),
          "1218": ckt("1218", "on", 1_700_000_000), "1201": ckt("1201", "tripped"), "1202": ckt("1202", "offline")}


def test_parse_circuits():
    assert parse_circuits("2305,2306") == ["2305", "2306"]
    assert parse_circuits(" 2305 / 2306; 2305 ") == ["2305", "2306"]
    assert parse_circuits("") == [] and parse_circuits(None) == []
    assert parse_circuits("12345, 1218") == ["1218"]          # 5 digits isn't a circuit


def test_readback_summaries():
    assert readback([], LOOKUP) == (None, None, None)
    assert readback(["1218"], LOOKUP) == ("On", "1218 On", 1_700_000_000)
    assert readback(["2305", "2306"], LOOKUP) == ("Mixed", "2305 On · 2306 Off", 1_800_000_500)
    assert readback(["2305", "1201"], LOOKUP)[0] == "Tripped"     # a trip beats everything
    assert readback(["1218", "1202"], LOOKUP)[0] == "Offline"
    assert readback(["4101"], LOOKUP) == ("Not monitored", "4101 not monitored", None)
    assert readback(["2306", "4101"], LOOKUP)[:2] == ("Off", "2306 Off · 4101 not monitored")


@pytest.mark.asyncio
async def test_sync_writes_only_changed_rows_and_only_our_columns():
    table = {1: {"Id": 1, "Circuits": "1218", "Circuit Status": None, "Circuit Detail": None},
             2: {"Id": 2, "Circuits": "", "Circuit Status": None, "Circuit Detail": None},
             3: {"Id": 3, "Circuits": "", "Circuit Status": "On", "Circuit Detail": "9999 On"}}  # circuits removed
    patches = []
    lookup = dict(LOOKUP)

    def handler(req: httpx.Request):
        assert req.headers["xc-token"] == "tok"
        assert req.url.path == "/api/v2/tables/T/records"
        if req.method == "GET":
            return httpx.Response(200, json={"list": list(table.values()), "pageInfo": {"isLastPage": True}})
        assert req.method == "PATCH"
        body = json.loads(req.content)
        patches.append(body)
        for u in body:
            table[u["Id"]].update(u)
        return httpx.Response(200, json=[{"Id": u["Id"]} for u in body])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        n = NocoClient("https://noco.example/", "tok", "T", c, circuits_field="Circuits", status_field="Circuit Status",
                       detail_field="Circuit Detail", changed_field="Circuit Last Change")
        assert await n.sync(lookup) == 2
        sent = {u["Id"]: u for u in patches[0]}
        assert set(sent) == {1, 3}
        assert set(sent[1]) == {"Id", "Circuit Status", "Circuit Detail", "Circuit Last Change"}  # never Circuits etc.
        assert sent[1]["Circuit Status"] == "On" and sent[1]["Circuit Last Change"].startswith("2023-11-14 22:13")
        assert sent[3] == {"Id": 3, "Circuit Status": None, "Circuit Detail": None, "Circuit Last Change": None}

        assert await n.sync(lookup) == 0                       # nothing changed: nothing sent
        lookup["1218"] = ckt("1218", "off", 1_700_000_900)
        assert await n.sync(lookup) == 1
        assert patches[-1][0]["Circuit Status"] == "Off"
