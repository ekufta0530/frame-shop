"""The Frame Shop website: JSON API + the built React frontend.

    uvicorn webapp.server:app --port 8765          # needs webapp/frontend/dist (npm run build)

Pages (client-side routes, all served index.html):
    /                       all-stores overview: stores side by side + the pooled dashboard (admins only)
    /stores/<id>            one store's dashboard (+ the on-prem section for on-prem stores)
    /stores/<id>/reports    report builder + SQL console (every store; cloud stores have fewer fields)
    /reports                the same over every store pooled (admins only)
    /products               product performance: sales, cost and margin per item, faceted by store
    /login
    /privacy, /terms        the public privacy policy and terms (served by the API, not the SPA)
    /mcp/<token>            the MCP server for Claude (webapp/mcp_server.py; its own token, not the login)
    POST /api/upload/<id>   an on-prem store's POS machine sends its LifeSaver data (webapp/upload.py;
                            a per-store token, not the login)
    POST /api/upload/<id>/log   ...and, after every run, that run's log (same token)

Data comes from ``webapp.data.manager`` (see there); payloads are cached until any store's data
changes. Who sees what is users.py's call: every /api/stores/<id>/... route checks it (see _visible),
and a store someone may not see answers 404 just like one that doesn't exist. Env: STORES_FILE, STORE_<ID>_DATA, USERS_URI, SESSION_SECRET, UPLOAD_TOKENS, AUTH_DISABLED=1 (local).
"""

from __future__ import annotations

import contextlib
import logging
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from core.stores import ALL_STORES
from lsreports import db as lsdb
from lsreports import presets, semantic

from . import auth
from . import users
from . import mcp_server
from . import upload
from .data import manager
from .insights import insights
from .products import store_products
from .legal import PRIVACY_HTML, TERMS_HTML
from .views import ViewConfig, overview, store_view

DIST = Path(__file__).resolve().parent / "frontend" / "dist"

log = logging.getLogger(__name__)


@contextlib.asynccontextmanager
async def lifespan(_):
    # Load every store before the first request, then refresh in the background from then on.
    try:
        manager.snapshot()
    except Exception:
        log.exception("initial data load failed; the first request will retry")
    manager.background = True
    async with mcp_server.running():
        yield


app = FastAPI(title="Frame Shop", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.middleware("http")(auth.auth_middleware)
app.add_middleware(mcp_server.McpMount)  # added last = outermost: /mcp never reaches the login check
app.include_router(auth.router)


@app.exception_handler(semantic.SpecError)
async def spec_error(_, exc):
    return JSONResponse({"detail": str(exc)}, status_code=400)


@app.get("/health")  # not /healthz: Cloud Run reserves paths ending in z
def health():
    return {"ok": True}


@app.get("/privacy", response_class=HTMLResponse)  # public: linked from the Google consent screen
def privacy():
    return PRIVACY_HTML


@app.get("/terms", response_class=HTMLResponse)
def terms():
    return TERMS_HTML


# --- payload cache: one entry per (view, store), dropped when any data changes ----------

_cache: dict[tuple, object] = {}
_cache_version = {"v": None}
_cache_lock = threading.Lock()


def _cached(key: tuple, build):
    snap = manager.snapshot()
    with _cache_lock:
        if _cache_version["v"] != snap.version:
            _cache.clear()
            _cache_version["v"] = snap.version
        if key in _cache:
            return _cache[key]
    value = build(snap)
    with _cache_lock:
        _cache[key] = value
    return value


def _visible(request: Request, store_id: str):
    """Dependency for every /api/stores/{store_id}/... route: other people's stores look missing."""
    if not users.can_see(request.state.user, store_id):
        raise HTTPException(404, f"No store {store_id!r}")


def _admin(request: Request):
    if not users.is_admin(request.state.user):
        raise HTTPException(404, "Not found")


STORE = [Depends(_visible)]


def _store_or_404(snap, store_id: str):
    sd = snap.get(store_id)
    if sd is None:
        raise HTTPException(404, f"No store {store_id!r}")
    if not sd.ok:
        raise HTTPException(503, f"{sd.store.name}: data unavailable ({sd.error})")
    return sd


def _reports_or_404(snap, store_id: str):
    """The store, if its reports DB is ready: on-prem its lifesaver.sqlite, cloud a rolled-up copy of
    its warehouse with fewer fields (sd.level says which); "all" the pooled copy of every store's."""
    if store_id == ALL_STORES:
        if snap.reports_path is None:
            raise HTTPException(503, f"All stores: report data unavailable ({snap.reports_error or 'no store has data'})")
        return SimpleNamespace(reports_path=snap.reports_path, level=semantic.POOLED)
    sd = _store_or_404(snap, store_id)
    if sd.reports_path is None:
        raise HTTPException(503, f"{sd.store.name}: report data unavailable ({sd.reports_error})")
    return sd


def _on_prem_or_404(snap, store_id: str):
    sd = _store_or_404(snap, store_id)
    if not sd.store.on_prem:
        raise HTTPException(404, f"{sd.store.name} is a cloud store: the in-store detail needs "
                                 "an on-prem store's full database")
    return sd


# --- stores, overview, dashboards ---------------------------------------------

@app.get("/api/stores")
def stores(request: Request):
    snap = manager.snapshot()
    user = request.state.user
    admin = users.is_admin(user)
    return {
        "stores": [{
            "id": s.store.id, "name": s.store.name, "tier": s.store.tier, "slot": i,
            "ok": s.ok, "error": s.error, "pending": s.pending,
            "outlier_label": (s.store.outlier_label or "one-off outlier") if s.store.outliers else "",
            "data_through": s.data_through.isoformat() if s.data_through else None,
        } for i, s in enumerate(snap.stores) if users.can_see(user, s.store.id)],  # slot stays global: same colours for everyone
        "all_stores": admin,  # the overview and pooled reports
        "combined_through": snap.combined_through.isoformat() if admin and snap.combined_through else None,
    }


@app.get("/api/connect", dependencies=[Depends(_admin)])
def connect(request: Request):
    """The MCP connector URL for the Connect page. It embeds the token, so it is admins-only."""
    if not mcp_server.TOKEN:
        return {"enabled": False, "url": None}
    return {"enabled": True, "url": f"{str(request.base_url).rstrip('/')}/mcp/{mcp_server.TOKEN}"}


@app.get("/api/overview", dependencies=[Depends(_admin)])
def get_overview():
    return _cached(("overview",), overview)


@app.get("/api/stores/{store_id}/dashboard", dependencies=STORE)
def dashboard(store_id: str):
    def build(snap):
        if store_id == ALL_STORES:
            if snap.combined_path is None:
                raise HTTPException(503, "No store has data yet")
            cfg = ViewConfig.combined([s.store for s in snap.stores if s.ok])
            return store_view(cfg, snap.combined_path, snap.combined_through)
        sd = _store_or_404(snap, store_id)
        return store_view(ViewConfig.of(sd.store), sd.warehouse_path, sd.data_through)
    return _cached(("dashboard", store_id), build)


@app.get("/api/stores/{store_id}/insights", dependencies=STORE)
def store_insights(store_id: str):
    def build(snap):
        sd = _on_prem_or_404(snap, store_id)
        return insights(sd.source_path, sd.data_through)
    return _cached(("insights", store_id), build)


# --- product performance ---------------------------------------------------------------

_ISO = r"^\d{4}-\d{2}-\d{2}$"


@app.get("/api/products")
def products(request: Request, date_from: str = Query("2000-01-01", pattern=_ISO),
             date_to: str = Query("9999-12-31", pattern=_ISO)):
    """Sales, cost and margin per item for every store this user may see (webapp/products.py).
    Rows carry their store so the page can facet by store without asking again."""
    snap = manager.snapshot()
    out = []
    for i, sd in enumerate(snap.stores):
        if not users.can_see(request.state.user, sd.store.id):
            continue
        entry = {"id": sd.store.id, "name": sd.store.name, "tier": sd.store.tier, "slot": i,
                 "on_prem": sd.store.on_prem,
                 "data_through": sd.data_through.isoformat() if sd.data_through else None}
        if not sd.ok or sd.reports_path is None:
            out.append(entry | {"error": sd.error or sd.reports_error or "data unavailable",
                                "has_costs": False, "items": [], "monthly": []})
            continue
        try:
            data = _cached(("products", sd.store.id, date_from, date_to),
                           lambda _snap, sd=sd: store_products(sd.reports_path, sd.store.on_prem, date_from, date_to))
        except Exception as e:  # one store's bad data must not hide the others
            log.exception("products for %s", sd.store.id)
            data = {"error": f"couldn't read its product data ({type(e).__name__})",
                    "has_costs": False, "items": [], "monthly": []}
        out.append(entry | {"error": None} | data)
    return {"stores": out, "date_from": date_from, "date_to": date_to}


# --- report builder ------------------------------------------------------------------

@app.get("/api/stores/{store_id}/catalog", dependencies=STORE)
def catalog(store_id: str):
    sd = _reports_or_404(manager.snapshot(), store_id)
    with lsdb.using(sd.reports_path):
        return {"datasets": semantic.catalog(sd.level), "presets": presets.for_level(sd.level),
                "limits": semantic.LEVEL_NOTES.get(sd.level), "data": lsdb.data_info()}


@app.post("/api/stores/{store_id}/report", dependencies=STORE)
def report(store_id: str, spec: dict):
    sd = _reports_or_404(manager.snapshot(), store_id)
    with lsdb.using(sd.reports_path):
        try:
            return semantic.run_report(spec, sd.level)
        except (ValueError, TypeError, AttributeError) as e:  # malformed spec values, e.g. limit="abc"
            raise semantic.SpecError(f"invalid report spec: {e}") from e


@app.get("/api/stores/{store_id}/values", dependencies=STORE)
def values(store_id: str, dataset: str, dim: str, q: str | None = None):
    sd = _reports_or_404(manager.snapshot(), store_id)
    with lsdb.using(sd.reports_path):
        return semantic.dimension_values(dataset, dim, q, level=sd.level)


@app.get("/api/stores/{store_id}/schema", dependencies=STORE)
def schema(store_id: str):
    sd = _reports_or_404(manager.snapshot(), store_id)
    with lsdb.using(sd.reports_path):
        return lsdb.schema()


class SqlIn(BaseModel):
    sql: str


@app.post("/api/stores/{store_id}/sql", dependencies=STORE)
def run_sql(store_id: str, body: SqlIn):
    sd = _reports_or_404(manager.snapshot(), store_id)
    # read-only connection with query_only and a time limit: this can't modify anything
    try:
        with lsdb.using(sd.reports_path):
            cols, rows = lsdb.query(body.sql, max_rows=5001)
    except Exception as e:
        raise HTTPException(400, str(e))
    return {"columns": cols, "rows": rows[:5000], "truncated": len(rows) > 5000}


# --- data uploads from on-prem POS machines (webapp/upload.py) ------------------------

@app.post("/api/upload/{store_id}", status_code=201)
async def upload_data(store_id: str, request: Request):
    store = next((s.store for s in manager.snapshot().stores if s.store.id == store_id), None)
    try:
        upload.authorize(store, request.headers.get("authorization"))
        with tempfile.TemporaryDirectory() as d:
            stored = await upload.receive(store, request.stream(), Path(d) / "upload.zip",
                                          request.headers.get("content-length"))
    except upload.UploadError as e:
        return JSONResponse({"detail": e.detail}, status_code=e.status)
    return stored.as_json(store)


@app.post("/api/upload/{store_id}/log", status_code=201)
async def upload_log(store_id: str, request: Request, status: str = ""):
    """The uploader's log for one run, sent after every run (upload.py, "run logs")."""
    store = next((s.store for s in manager.snapshot().stores if s.store.id == store_id), None)
    try:
        upload.authorize(store, request.headers.get("authorization"))
        name = await upload.receive_log(store, request.stream(), status)
    except upload.UploadError as e:
        return JSONResponse({"detail": e.detail}, status_code=e.status)
    _upload_status.clear()
    return {"store": store.id, "log": name}


# Upload status per on-prem store, for the admin Uploads page and the dashboard banners. Listing GCS on
# every page view would be slow, so it's kept for a minute (and dropped when a new run log arrives).
_upload_status: dict = {}
UPLOAD_STATUS_SECONDS = 60


def _upload_statuses() -> list[dict]:
    hit = _upload_status.get("v")
    if hit and time.monotonic() - hit[0] < UPLOAD_STATUS_SECONDS:
        return hit[1]
    out = []
    for s in manager.snapshot().stores:
        if not s.store.on_prem:
            continue
        try:
            out.append(upload.runs.status(s.store))
        except Exception as e:
            log.exception("upload status for %s", s.store.id)
            out.append({"id": s.store.id, "name": s.store.name, "state": "unknown", "runs": [],
                        "last_run": None, "last_ok": None, "last_upload": None,
                        "message": f"couldn't read its upload logs ({type(e).__name__})"})
    _upload_status["v"] = (time.monotonic(), out)
    return out


@app.get("/api/uploads", dependencies=[Depends(_admin)])
def uploads():
    return {"stores": _upload_statuses(), "silent_hours": upload.SILENT_HOURS}


@app.get("/api/uploads/{store_id}/logs/{name}", dependencies=[Depends(_admin)])
def upload_log_text(store_id: str, name: str):
    sd = next((s for s in manager.snapshot().stores if s.store.id == store_id and s.store.on_prem), None)
    if sd is None:
        raise HTTPException(404, f"No on-prem store {store_id!r}")
    try:
        return {"name": name, "text": upload.runs.read(sd.store, name)}
    except upload.UploadError as e:
        raise HTTPException(e.status, e.detail) from e


# --- frontend -----------------------------------------------------------------------

@app.get("/api/{rest:path}")
def api_404(rest: str):
    raise HTTPException(404, "Not found")


if (DIST / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")


@app.get("/{rest:path}")
def spa(rest: str):
    if rest.startswith("stores/"):  # a renamed store's old links: /stores/<former id>/... -> its current id
        head, _, tail = rest.removeprefix("stores/").partition("/")
        for s in manager.snapshot().stores:
            if head in s.store.former_ids:
                return RedirectResponse(f"/stores/{s.store.id}" + (f"/{tail}" if tail else ""), status_code=301)
    f = (DIST / rest).resolve()
    if rest and f.is_file() and f.is_relative_to(DIST):
        return FileResponse(f)
    index = DIST / "index.html"
    if not index.exists():
        raise HTTPException(503, "Frontend not built: cd webapp/frontend && npm install && npm run build")
    return FileResponse(index, headers={"Cache-Control": "no-cache"})
