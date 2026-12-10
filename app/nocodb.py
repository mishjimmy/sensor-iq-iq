"""NocoDB readback: live circuit status on rows that list circuits (e.g. the EIS Service Tasks table).

Reads each row's circuits column (free text such as "1218" or "2305,2306") and writes three columns
this service owns:
  - status:  optional one-word summary (SingleSelect): On / Off / Tripped / Mixed / Offline / Not monitored
  - detail:  one chip per circuit (MultiSelect), e.g. "2305 On", "2306 Off", coloured by status
  - changed: when the most recently changed of those circuits last changed (DateTime)
No other column is ever written, and only rows whose readback changed are sent.

API budget (NocoDB Cloud counts every call): the task rows are read once and kept in memory and
re-read hourly as a safety net. Writes are pushed: the monitor syncs only when a circuit's status
changes, working the changes out locally, so it's one PATCH per burst of changes. When someone edits a
task's Circuits, a NocoDB automation calls POST /api/nocodb/hook and that row is written right away. Chip options for the
detail column are added to the column (with the status colour) before they are first used.
"""
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any

import httpx

from .model import Circuit

log = logging.getLogger(__name__)

CIRCUIT_RE = re.compile(r"(?<!\d)(\d{4})(?!\d)")  # 4-digit PPCC ids anywhere in the text
LABEL = {"on": "On", "off": "Off", "tripped": "Tripped", "offline": "Offline", "empty": "Empty"}
NOT_MONITORED = "Not monitored"
# chip colours by the status word at the end of the chip ("2305 On"); same as the Circuit Status column
CHIP_COLOR = {"On": "#9fe8b5", "Off": "#ffb3b3", "Tripped": "#ff7a7a", "Offline": "#ffd98a",
              "Empty": "#eeeeee", NOT_MONITORED: "#eeeeee"}
PAGE = 1000
BATCH = 100


def parse_circuits(text: Any) -> list[str]:
    """'2305, 2306' -> ['2305', '2306'] (order kept, duplicates dropped)."""
    out: list[str] = []
    for cid in CIRCUIT_RE.findall(str(text or "")):
        if cid not in out:
            out.append(cid)
    return out


def chip(cid: str, lookup: dict[str, Circuit]) -> str:
    c = lookup.get(cid)
    return f"{cid} {LABEL.get(c.status, c.status) if c else NOT_MONITORED}"


def chip_color(title: str) -> str:
    return next((col for word, col in CHIP_COLOR.items() if title.endswith(" " + word)), "#eeeeee")


def readback(ids: list[str], lookup: dict[str, Circuit]) -> tuple[str | None, list[str], float | None]:
    """(summary, chips, last change) for a row's circuits; (None, [], None) when the row lists none."""
    if not ids:
        return None, [], None
    chips = [chip(i, lookup) for i in ids]
    known = [lookup[i] for i in ids if i in lookup]
    if not known:
        return NOT_MONITORED, chips, None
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
    return summary, chips, (max(changes) if changes else None)


def _iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00") if ts else None


def _chips_of(value: Any) -> list[str]:
    """A MultiSelect cell as returned by the API ("a,b" or a list) -> sorted chip titles."""
    if not value:
        return []
    items = value if isinstance(value, list) else str(value).split(",")
    return sorted(s.strip() for s in items if str(s).strip())


class NocoClient:
    def __init__(self, base_url: str, token: str, table_id: str, client: httpx.AsyncClient, *,
                 circuits_field: str, status_field: str, detail_field: str, changed_field: str, base_id: str = "",
                 refresh_s: float = 600):
        self.base = base_url.rstrip("/")
        self.table_id, self.base_id = table_id, base_id
        self.url = f"{self.base}/api/v2/tables/{table_id}/records"
        self.headers = {"xc-token": token}
        self.client = client
        self.f_circuits, self.f_status, self.f_detail, self.f_changed = (
            circuits_field, status_field, detail_field, changed_field)
        self._sent_changed: dict[Any, str | None] = {}  # row Id -> last change value we wrote
        self._choices: set[str] | None = None            # chip options the detail column has
        self.refresh_s = refresh_s
        self._rows: list[dict[str, Any]] | None = None   # cached task rows (Id, circuits, our columns)
        self._rows_at = 0.0
        self.calls = 0                                   # API calls made since start (shown on the dashboard)

    # ---- rows ----------------------------------------------------------
    async def fetch_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        fields = ",".join(f for f in ["Id", self.f_circuits, self.f_status, self.f_detail] if f)
        offset = 0
        while True:
            self.calls += 1
            r = await self.client.get(self.url, headers=self.headers, timeout=30,
                                      params={"fields": fields, "limit": PAGE, "offset": offset})
            r.raise_for_status()
            body = r.json()
            page = body.get("list", [])
            rows += page
            info = body.get("pageInfo") or {}
            # NocoDB caps the page size (Cloud returns fewer than `limit`), so step by what came back
            if not page or info.get("isLastPage", True) or len(rows) >= (info.get("totalRows") or float("inf")):
                return rows
            offset += len(page)

    def plan(self, rows: list[dict[str, Any]], lookup: dict[str, Circuit]) -> list[dict[str, Any]]:
        """Rows whose readback differs from what's in NocoDB (or from what we last wrote)."""
        updates = []
        for row in rows:
            status, chips, changed = readback(parse_circuits(row.get(self.f_circuits)), lookup)
            changed_iso = _iso(changed)
            rid = row["Id"]
            # the summary column is optional (blank NOCODB_STATUS_FIELD = don't read or write it)
            status_same = not self.f_status or (row.get(self.f_status) or None) == status
            if status_same and _chips_of(row.get(self.f_detail)) == sorted(chips) \
                    and (not chips or self._sent_changed.get(rid, "?") == changed_iso):
                continue
            update = {"Id": rid, self.f_detail: ",".join(chips) or None, self.f_changed: changed_iso}
            if self.f_status:
                update[self.f_status] = status
            updates.append(update)
        return updates

    # ---- chip options on the detail column ------------------------------
    # NocoDB rejects select values that aren't options of the column, so missing chips are added
    # first, coloured by status. v3 field API (needs NOCODB_BASE_ID), else the v2 column API.
    async def _options_v3(self) -> tuple[list[dict[str, Any]], Any] | None:
        if not self.base_id:
            return None
        self.calls += 1
        r = await self.client.get(f"{self.base}/api/v3/meta/bases/{self.base_id}/tables/{self.table_id}",
                                  headers=self.headers, timeout=30)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        field = next((f for f in r.json().get("fields", []) if f.get("title") == self.f_detail), None)
        if field is None:
            raise RuntimeError(f"NocoDB column {self.f_detail!r} not found")
        choices = [{k: c[k] for k in ("id", "title", "color") if k in c}
                   for c in (field.get("options") or {}).get("choices", [])]

        async def save(new: list[dict[str, Any]]) -> httpx.Response:
            self.calls += 1
            return await self.client.patch(f"{self.base}/api/v3/meta/bases/{self.base_id}/fields/{field['id']}",
                                           headers=self.headers, timeout=30,
                                           json={"title": field["title"], "type": field.get("type", "MultiSelect"),
                                                 "options": {"choices": choices + new}})
        return choices, save

    async def _options_v2(self) -> tuple[list[dict[str, Any]], Any]:
        self.calls += 1
        r = await self.client.get(f"{self.base}/api/v2/meta/tables/{self.table_id}", headers=self.headers, timeout=30)
        r.raise_for_status()
        col = next((c for c in r.json().get("columns", []) if c.get("title") == self.f_detail), None)
        if col is None:
            raise RuntimeError(f"NocoDB column {self.f_detail!r} not found")
        options = list((col.get("colOptions") or {}).get("options") or [])

        async def save(new: list[dict[str, Any]]) -> httpx.Response:
            start = max((o.get("order") or 0 for o in options), default=0)
            body = {k: v for k, v in col.items() if k in ("title", "column_name", "uidt", "dt", "meta", "description")}
            body["colOptions"] = {"options": options + [{**n, "order": start + i + 1} for i, n in enumerate(new)]}
            self.calls += 1
            return await self.client.patch(f"{self.base}/api/v2/meta/columns/{col['id']}",
                                           headers=self.headers, json=body, timeout=30)
        return options, save

    async def ensure_choices(self, titles: set[str]) -> None:
        if self._choices is not None and titles <= self._choices:
            return
        found = await self._options_v3() or await self._options_v2()
        existing, save = found
        have = {o.get("title") for o in existing}
        missing = sorted(titles - have)
        if missing:
            r = await save([{"title": m, "color": chip_color(m)} for m in missing])
            if r.status_code >= 400:
                self._choices = None
                raise httpx.HTTPStatusError(f"NocoDB: couldn't add chip options {missing[:5]}: {r.status_code} {r.text[:200]}",
                                            request=r.request, response=r)
            log.info("nocodb: added %d chip options", len(missing))
        self._choices = have | set(missing)

    async def update_row(self, row_id: int, circuits: str, lookup: dict[str, Circuit]) -> dict[str, Any]:
        """Write one row's readback right away (its Circuits was just edited): one API call,
        two if it needs new chip options. The cached copy of the row is updated too."""
        status, chips, changed = readback(parse_circuits(circuits), lookup)
        cached = next((x for x in self._rows or [] if x["Id"] == row_id), None)
        if not chips and (cached is None or not cached.get(self.f_detail)):
            return {"id": row_id, "circuits": [], "detail": [], "status": None, "skipped": True}  # nothing to write
        update = {"Id": row_id, self.f_detail: ",".join(chips) or None, self.f_changed: _iso(changed)}
        if self.f_status:
            update[self.f_status] = status
        if chips:
            await self.ensure_choices(set(chips))
        self.calls += 1
        r = await self.client.patch(self.url, headers=self.headers, json=[update], timeout=30)
        if r.status_code >= 400:
            raise httpx.HTTPStatusError(f"NocoDB update failed: {r.status_code} {r.text[:300]}",
                                        request=r.request, response=r)
        self._sent_changed[row_id] = update[self.f_changed]
        if self._rows is not None:
            row = next((x for x in self._rows if x["Id"] == row_id), None)
            if row is None:  # a new task
                row = {"Id": row_id}
                self._rows.append(row)
            row.update({self.f_circuits: circuits, **{k: v for k, v in update.items() if k != "Id"}})
        return {"id": row_id, "circuits": parse_circuits(circuits), "detail": chips, "status": status}

    async def sync(self, lookup: dict[str, Circuit], now: float | None = None) -> int:
        now = time.time() if now is None else now
        if self._rows is None or now - self._rows_at >= self.refresh_s:
            self._rows, self._rows_at = await self.fetch_rows(), now
        updates = self.plan(self._rows, lookup)
        if updates:
            await self.ensure_choices({t for u in updates for t in (u[self.f_detail] or "").split(",") if t})
        by_id = {r["Id"]: r for r in self._rows}
        for i in range(0, len(updates), BATCH):
            chunk = updates[i:i + BATCH]
            self.calls += 1
            r = await self.client.patch(self.url, headers=self.headers, json=chunk, timeout=30)
            if r.status_code >= 400:
                self._rows = None  # e.g. a row was deleted: re-read before trying again
                raise httpx.HTTPStatusError(f"NocoDB update failed: {r.status_code} {r.text[:300]}",
                                            request=r.request, response=r)
            for u in chunk:  # keep the cache in step with what NocoDB now holds
                self._sent_changed[u["Id"]] = u[self.f_changed]
                if u["Id"] in by_id:
                    by_id[u["Id"]].update({k: v for k, v in u.items() if k != "Id"})
        return len(updates)
