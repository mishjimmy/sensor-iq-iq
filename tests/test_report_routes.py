import time

import httpx
import pytest
from fastapi import FastAPI

from app.history import History
from app.poller import Monitor
from app.registry import Registry
from app.routes import router
from app.settings import Settings


@pytest.fixture
def app(tmp_path):
    f = tmp_path / "panels.yaml"
    f.write_text("panels:\n  - {name: P12, ip: 10.0.0.12, grist_panel: 12}\n")
    s = Settings(_env_file=None, panels_file=str(f))
    h = History(tmp_path / "h.db")
    a = FastAPI()
    a.include_router(router)
    a.state.settings = s
    a.state.monitor = Monitor(s, Registry(f), h)
    yield a
    h.close()


@pytest.mark.asyncio
async def test_preview_is_inline_and_not_logged_download_is(app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/api/report-changes.pdf", params={"inline": 1, "since": "last"})
        assert r.status_code == 200 and r.content.startswith(b"%PDF")
        assert r.headers["content-disposition"].startswith("inline;")
        assert (await c.get("/api/reports/last")).json() == {}          # previews aren't reports

        r = await c.get("/api/report-changes.pdf", params={"tz": "America/New_York"})
        assert r.headers["content-disposition"].startswith('attachment; filename="SHLPanelChanges_')
        last = (await c.get("/api/reports/last")).json()
        assert set(last) == {"report-changes"} and abs(last["report-changes"] - time.time()) < 5


@pytest.mark.asyncio
async def test_since_last_uses_previous_download_of_same_report(app):
    h = app.state.monitor.history
    t0 = time.time() - 16 * 3600
    h.log_report("report-changelog", t0)
    seen = []
    orig = h.changes_since
    h.changes_since = lambda since: seen.append(since) or orig(since)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        await c.get("/api/report-changelog.pdf", params={"since": "last", "inline": 1})
        await c.get("/api/report-changes.pdf", params={"since": "last", "inline": 1, "hours": 6})
    assert seen[0] == t0                                   # 16 h ago: the last changelog download
    assert abs(seen[1] - (time.time() - 6 * 3600)) < 5      # no changes report yet: falls back to hours
