"""HTTP API. Panel devices are only ever read; /api/panels edits the local registry file."""
import asyncio
import json
import secrets
import time
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import PlainTextResponse, Response, StreamingResponse

from . import sensoriq
from .poller import Monitor, info_summary
from .report import build_changelog_report, build_changes_report, build_report, report_filename
from .registry import RegistryError

router = APIRouter(prefix="/api")


def _monitor(request: Request) -> Monitor:
    return request.app.state.monitor


def _require_admin(request: Request, token: str | None) -> None:
    expected = request.app.state.settings.admin_token
    if not expected:
        raise HTTPException(403, "Panel editing from the UI is disabled (set ADMIN_TOKEN). Edit panels.yaml instead.")
    if not token or not secrets.compare_digest(token, expected):
        raise HTTPException(401, "Invalid admin token")


@router.get("/state")
async def state(request: Request) -> dict[str, Any]:
    return _monitor(request).snapshot()


@router.get("/stream")
async def stream(request: Request) -> StreamingResponse:
    mon = _monitor(request)

    async def events():
        q = mon.subscribe()
        try:
            yield f"data: {json.dumps(mon.snapshot())}\n\n"
            while not await request.is_disconnected():
                try:
                    await asyncio.wait_for(q.get(), timeout=15)
                except TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                yield f"data: {json.dumps(mon.snapshot())}\n\n"
        finally:
            mon.unsubscribe(q)

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/history")
async def history(request: Request, range: str = "24h") -> dict[str, Any]:
    mon = _monitor(request)
    if not mon.history:
        raise HTTPException(503, "history is disabled")
    data = await asyncio.to_thread(mon.history.query, range)
    keys = {c["circuit"] for c in data["circuits"] if c["circuit"]}
    data["circuit_info"] = {k: v for k, v in mon.grist_map.items() if k in keys}
    data["panel_order"] = [p.ip for p in mon.registry.panels]  # stable colour per panel
    return data


# ---- reports -----------------------------------------------------------
# ?inline=1 is a preview: shown in the browser, not counted as a report. Anything else is a download
# and is logged, which is what "since last report" (?since=last) measures from.
REPORT_KINDS = {"report": "SHLPanelStatus", "report-changes": "SHLPanelChanges", "report-changelog": "SHLPanelChangelog"}


def _pdf_response(pdf: bytes, filename: str, inline: bool) -> Response:
    disposition = "inline" if inline else "attachment"
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'{disposition}; filename="{filename}"'})


async def _log_download(mon: Monitor, kind: str, now: float, inline: bool) -> None:
    if not inline and mon.history:
        await asyncio.to_thread(mon.history.log_report, kind, now)


@router.get("/reports/last")
async def last_reports(request: Request) -> dict[str, float]:
    """Report kind -> when it was last downloaded (previews don't count)."""
    mon = _monitor(request)
    return await asyncio.to_thread(mon.history.last_reports) if mon.history else {}


@router.get("/report.pdf")
async def report_pdf(request: Request, tz: str | None = None, inline: bool = False) -> Response:
    """Plain circuit status report for all enabled panels. tz: IANA zone for timestamps (default UTC)."""
    mon = _monitor(request)
    snap = mon.snapshot()
    now = time.time()
    pdf = await asyncio.to_thread(build_report, snap, tz, now)
    await _log_download(mon, "report", now, inline)
    return _pdf_response(pdf, report_filename(now, tz, REPORT_KINDS["report"]), inline)


async def _changes_pdf(request: Request, kind: str, build, tz: str | None, hours: int, since: str | None,
                       inline: bool) -> Response:
    mon = _monitor(request)
    if not mon.history:
        raise HTTPException(503, "history is disabled")
    now = time.time()
    hours = max(1, min(hours, 24 * 30))
    start = None
    if since == "last":
        # resolved before this download is logged; with no earlier report, fall back to `hours`
        start = (await asyncio.to_thread(mon.history.last_reports)).get(kind)
        if start is not None:
            start = max(start, now - request.app.state.settings.history_days * 86400)  # nothing older is kept
    rows = await asyncio.to_thread(mon.history.changes_since, start if start is not None else now - hours * 3600)
    order = [(p.ip, p.name) for p in mon.registry.panels]
    pdf = await asyncio.to_thread(build, rows, order, tz, now, hours, start)
    await _log_download(mon, kind, now, inline)
    return _pdf_response(pdf, report_filename(now, tz, REPORT_KINDS[kind]), inline)


@router.get("/report-changes.pdf")
async def report_changes_pdf(request: Request, tz: str | None = None, hours: int = 24,
                             since: str | None = None, inline: bool = False) -> Response:
    """Circuits whose status now differs from the start of the window (net changes).
    Window: the last `hours`, or since=last for "since this report was last downloaded"."""
    return await _changes_pdf(request, "report-changes", build_changes_report, tz, hours, since, inline)


@router.get("/report-changelog.pdf")
async def report_changelog_pdf(request: Request, tz: str | None = None, hours: int = 24,
                               since: str | None = None, inline: bool = False) -> Response:
    """Every circuit status change and panel online/offline change in the window (see above)."""
    return await _changes_pdf(request, "report-changelog", build_changelog_report, tz, hours, since, inline)


# ---- panel registry ------------------------------------------------------
@router.get("/panels")
async def list_panels(request: Request) -> dict[str, Any]:
    mon = _monitor(request)
    return {"panels": [p.to_dict() for p in mon.registry.panels],
            "registry_error": mon.registry.load_error,
            "admin_enabled": bool(request.app.state.settings.admin_token),
            "grist_panels": sorted({v["panel"] for v in mon.grist_map.values() if v.get("panel")})}


@router.post("/nocodb/hook")
async def nocodb_hook(request: Request, x_hook_token: str | None = Header(None)) -> dict[str, Any]:
    """Called by the NocoDB automation when a task's Circuits changes (or a task is created).

    Body: {"id": <row id>, "circuits": "<the Circuits text>"}. Writes that row's readback right away.
    Protected by NOCODB_HOOK_TOKEN (header X-Hook-Token). Only writes the readback columns in NocoDB;
    never touches a panel."""
    mon = _monitor(request)
    expected = request.app.state.settings.nocodb_hook_token
    if not mon.nocodb or not expected:
        raise HTTPException(503, "NocoDB hook is off (set NOCODB_API_TOKEN, NOCODB_TABLE_ID and NOCODB_HOOK_TOKEN)")
    if not x_hook_token or not secrets.compare_digest(x_hook_token, expected):
        raise HTTPException(401, "Invalid hook token")
    try:
        body = await request.json()
        row_id = int(body["id"])
    except Exception:
        raise HTTPException(400, 'Expected JSON {"id": <row id>, "circuits": "<text>"}')
    return await mon.nocodb_row_changed(row_id, str(body.get("circuits") or ""))


@router.post("/panels", status_code=201)
async def add_panel(request: Request, body: dict[str, Any], x_admin_token: str | None = Header(None)):
    _require_admin(request, x_admin_token)
    mon = _monitor(request)
    try:
        panel = mon.registry.add(body)
    except RegistryError as e:
        raise HTTPException(400, str(e)) from None
    mon.registry_changed()
    return panel.to_dict()


@router.put("/panels/{ip}")
async def update_panel(request: Request, ip: str, body: dict[str, Any], x_admin_token: str | None = Header(None)):
    _require_admin(request, x_admin_token)
    mon = _monitor(request)
    try:
        panel = mon.registry.update(ip, body)
    except KeyError:
        raise HTTPException(404, f"no panel {ip}") from None
    except RegistryError as e:
        raise HTTPException(400, str(e)) from None
    mon.registry_changed()
    return panel.to_dict()


@router.delete("/panels/{ip}", status_code=204)
async def delete_panel(request: Request, ip: str, x_admin_token: str | None = Header(None)):
    _require_admin(request, x_admin_token)
    mon = _monitor(request)
    try:
        mon.registry.remove(ip)
    except KeyError:
        raise HTTPException(404, f"no panel {ip}") from None
    except RegistryError as e:
        raise HTTPException(400, str(e)) from None
    mon.registry_changed()


@router.post("/panels/test")
async def test_panel(request: Request, body: dict[str, Any], x_admin_token: str | None = Header(None)):
    """Read /api/info from an IP before adding it (GET only)."""
    _require_admin(request, x_admin_token)
    ip = str(body.get("ip") or "").strip()
    try:
        from .registry import validate
        validate({"name": "test", "ip": ip})
        info = await sensoriq.get_info(_monitor(request).client, ip, 4)
    except RegistryError as e:
        raise HTTPException(400, str(e)) from None
    except Exception as e:
        raise HTTPException(502, f"Could not read panel at {ip}: {type(e).__name__}: {e}") from None
    return info_summary(info)


@router.get("/panels/{ip}/config", response_class=PlainTextResponse)
async def panel_config(request: Request, ip: str) -> str:
    mon = _monitor(request)
    if not mon.registry.get(ip):
        raise HTTPException(404, f"no panel {ip}")
    try:
        return await sensoriq.get_config(mon.client, ip)
    except Exception as e:
        raise HTTPException(502, f"{type(e).__name__}: {e}") from None
