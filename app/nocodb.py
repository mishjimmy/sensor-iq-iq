"""NocoDB readback: live circuit status on rows that list circuits (e.g. the EIS Service Tasks table).

Reads each row's circuits column (free text such as "1218" or "2305,2306") and writes three columns
this service owns: a status summary, per-circuit detail and the last change time. No other column
is ever written, and only rows whose readback changed are sent.
"""
import logging
import re
from datetime import datetime, timezone
from typing import Any

import httpx

from .model import Circuit

log = logging.getLogger(__name__)

CIRCUIT_RE = re.compile(r"(?<!\d)(\d{4})(?!\d)")  # 4-digit PPCC ids anywhere in the text
LABEL = {"on": "On", "off": "Off", "tripped": "Tripped", "offline": "Offline", "empty": "Empty"}
PAGE = 1000
BATCH = 100


def parse_circuits(text: Any) -> list[str]:
    """'2305, 2306' -> ['2305', '2306'] (order kept, duplicates dropped)."""
    out: list[str] = []
    for cid in CIRCUIT_RE.findall(str(text or "")):
        if cid not in out:
            out.append(cid)
    return out


def readback(ids: list[str], lookup: dict[str, Circuit]) -> tuple[str | None, str | None, float | None]:
    """(summary, detail, last change) for a row's circuits; all None when the row lists none."""
    if not ids:
        return None, None, None
    known = [lookup[i] for i in ids if i in lookup]
    detail = " · ".join(f"{i} {LABEL.get(lookup[i].status, lookup[i].status) if i in lookup else 'not monitored'}"
                        for i in ids)
    if not known:
        return "Not monitored", detail, None
    statuses = {c.status for c in known}
    if "tripped" in statuses:
        summary = "Tripped"
    elif "offline" in statuses:
        summary = "Offline"
    elif statuses == {"on"}:
        summary = "On"
    elif statuses <= {"off", "empty"}:
        summary = "Off"
    else:
        summary = "Mixed"
    changes = [c.changed_at for c in known if c.changed_at]
    return summary, detail, (max(changes) if changes else None)


def _iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00") if ts else None


class NocoClient:
    def __init__(self, base_url: str, token: str, table_id: str, client: httpx.AsyncClient, *,
                 circuits_field: str, status_field: str, detail_field: str, changed_field: str):
        self.url = f"{base_url.rstrip('/')}/api/v2/tables/{table_id}/records"
        self.headers = {"xc-token": token}
        self.client = client
        self.f_circuits, self.f_status, self.f_detail, self.f_changed = (
            circuits_field, status_field, detail_field, changed_field)
        self._sent_changed: dict[Any, str | None] = {}  # row Id -> last change value we wrote

    async def fetch_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        fields = ",".join(["Id", self.f_circuits, self.f_status, self.f_detail])
        offset = 0
        while True:
            r = await self.client.get(self.url, headers=self.headers, timeout=30,
                                      params={"fields": fields, "limit": PAGE, "offset": offset})
            r.raise_for_status()
            body = r.json()
            rows += body.get("list", [])
            if (body.get("pageInfo") or {}).get("isLastPage", True) or not body.get("list"):
                return rows
            offset += PAGE

    def plan(self, rows: list[dict[str, Any]], lookup: dict[str, Circuit]) -> list[dict[str, Any]]:
        """Rows whose readback differs from what's in NocoDB (or from what we last wrote)."""
        updates = []
        for row in rows:
            status, detail, changed = readback(parse_circuits(row.get(self.f_circuits)), lookup)
            changed_iso = _iso(changed)
            rid = row["Id"]
            if (row.get(self.f_status) or None) == status and (row.get(self.f_detail) or None) == detail \
                    and (status is None or self._sent_changed.get(rid, "?") == changed_iso):
                continue
            updates.append({"Id": rid, self.f_status: status, self.f_detail: detail, self.f_changed: changed_iso})
        return updates

    async def sync(self, lookup: dict[str, Circuit]) -> int:
        updates = self.plan(await self.fetch_rows(), lookup)
        for i in range(0, len(updates), BATCH):
            chunk = updates[i:i + BATCH]
            r = await self.client.patch(self.url, headers=self.headers, json=chunk, timeout=30)
            if r.status_code >= 400:
                raise httpx.HTTPStatusError(f"NocoDB update failed: {r.status_code} {r.text[:300]}",
                                            request=r.request, response=r)
            self._sent_changed.update({u["Id"]: u[self.f_changed] for u in chunk})
        return len(updates)
