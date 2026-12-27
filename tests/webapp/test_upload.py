"""POST /api/upload/<store>: the POS machine's direct upload into an on-prem store's inbox."""
import io
import json
import zipfile

import pytest
from fastapi.testclient import TestClient

from core.stores import Store
from sqlite_extract.extract import NEEDED
from webapp import auth, server, upload
from webapp.data import DataManager

TOKEN = "s3cret-token"


def lifesaver_zip(names=NEEDED, prefix="LifeSaver/") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for n in names:
            z.writestr(prefix + n, b"x" * 100)
        z.writestr(prefix + "lifesaver.exe", b"MZ")  # junk alongside is fine
    return buf.getvalue()


@pytest.fixture
def stores(tmp_path):
    # the data files needn't exist: an upload only needs the store to be configured
    return [Store(id="shop", name="Shop", tier="cloud", data=str(tmp_path / "cloud.db")),
            Store(id="mason", name="Mason", tier="on-prem", data=str(tmp_path / "lifesaver.sqlite"))]


@pytest.fixture
def client(stores, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "manager", DataManager(stores, tmp_path / "cache"))
    monkeypatch.setattr(auth, "AUTH_DISABLED", False)  # uploads must work without a login
    monkeypatch.setenv("UPLOAD_TOKENS", json.dumps({"mason": TOKEN, "shop": TOKEN}))
    return TestClient(server.app)


def post(client, store="mason", body=None, token=TOKEN):
    headers = {"Content-Type": "application/zip"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return client.post(f"/api/upload/{store}", content=lifesaver_zip() if body is None else body,
                       headers=headers)


def test_upload_lands_in_the_store_inbox_beside_its_data(client, tmp_path):
    r = post(client)
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["store"] == "mason" and out["tables"] == sorted(NEEDED)
    stored = tmp_path / "uploads" / "mason"
    [f] = stored.iterdir()
    assert str(f) == out["stored"] and f.name.endswith(f"-{out['sha256'][:12]}.zip")
    assert f.read_bytes() == lifesaver_zip()


@pytest.mark.parametrize("store, token", [
    ("mason", "wrong"), ("mason", None), ("nope", TOKEN),
    ("shop", TOKEN),  # a cloud store never takes uploads, even with a token configured
])
def test_bad_token_unknown_or_cloud_store_all_look_the_same(client, tmp_path, store, token):
    r = post(client, store=store, token=token)
    assert r.status_code == 401 and r.json()["detail"] == "Bad or missing upload token"
    assert not (tmp_path / "uploads").exists()


def test_no_tokens_configured_means_uploads_are_off(client, monkeypatch):
    monkeypatch.delenv("UPLOAD_TOKENS")
    assert post(client).status_code == 401


@pytest.mark.parametrize("body, msg", [
    (b"not a zip", "not a zip"),
    (b"", "empty body"),
    (lifesaver_zip(names=("ticket.dbf", "ticket.fpt")), "missing from"),
    (lifesaver_zip(names=("readme.txt",)), "no ticket.dbf"),
])
def test_unusable_uploads_are_refused_with_a_reason(client, tmp_path, body, msg):
    r = post(client, body=body)
    assert r.status_code == 400 and msg in r.json()["detail"]
    assert not (tmp_path / "uploads").exists()


def test_oversized_upload_is_refused(client, monkeypatch, tmp_path):
    monkeypatch.setattr(upload, "MAX_BYTES", 100)
    r = post(client)
    assert r.status_code == 413
    assert not (tmp_path / "uploads").exists()


def test_inbox_path_follows_the_store_data_location():
    s = Store(id="w", name="W", tier="on-prem", data="gs://bkt/lifesaver.sqlite")
    assert upload.inbox_of(s) == "gs://bkt/uploads/w/"
    # a store whose files live in a sub-folder still uploads to the bucket root, where ingest looks
    s = Store(id="tc", name="TC", tier="on-prem", data="gs://bkt/stores/tc/lifesaver.sqlite")
    assert upload.inbox_of(s) == "gs://bkt/uploads/tc/"
    assert upload.logs_of(s) == "gs://bkt/uploads/tc/logs/"


# --- run logs and upload status -------------------------------------------------------------

from datetime import datetime, timedelta, timezone  # noqa: E402

RUN_OK = b"[Sat 12/27/2026 2:00:01.00] ==== start\r\n[...] OK: uploaded, HTTP 201\r\n"
RUN_FAILED = (b"[Sat 12/27/2026 2:00:01.00] ==== start\r\n"
              b"[...] FAILED: no ticket.dbf in C:\\LifeSaver. Wrong DATA_DIR, or that folder cannot be reached\r\n")


def post_log(client, status, body, store="mason", token=TOKEN):
    return client.post(f"/api/upload/{store}/log?status={status}", content=body,
                       headers={"Authorization": f"Bearer {token}", "Content-Type": "text/plain"})


@pytest.fixture
def admin(client, monkeypatch):
    monkeypatch.setattr(auth, "AUTH_DISABLED", True)  # the dev user is an admin
    server._upload_status.clear()
    return client


def test_run_log_is_stored_and_needs_the_store_token(client, tmp_path):
    assert post_log(client, "ok", RUN_OK, token="wrong").status_code == 401
    assert post_log(client, "ok", RUN_OK, store="shop").status_code == 401  # cloud store
    assert post_log(client, "maybe", RUN_OK).status_code == 400
    assert post_log(client, "ok", b"").status_code == 400
    r = post_log(client, "ok", RUN_OK)
    assert r.status_code == 201, r.text
    [f] = (tmp_path / "uploads" / "mason" / "logs").iterdir()
    assert f.name == r.json()["log"] and f.name.endswith("-ok.txt") and f.read_bytes() == RUN_OK


def test_uploads_page_shows_each_on_prem_store_and_its_logs(admin):
    assert admin.get("/api/uploads").json()["stores"][0]["state"] == "none"  # no uploader yet: no banner
    post_log(admin, "ok", RUN_OK)
    server._upload_status.clear()
    [st] = admin.get("/api/uploads").json()["stores"]
    assert st["id"] == "mason" and st["state"] == "ok" and st["last_ok"] and st["message"] is None
    text = admin.get(f"/api/uploads/mason/logs/{st['runs'][0]['name']}").json()["text"]
    assert "OK: uploaded" in text
    assert admin.get("/api/uploads/mason/logs/..%2F..%2Fsecret.txt").status_code == 404
    assert admin.get("/api/uploads/shop/logs/x-ok.txt").status_code == 404


def test_a_failed_last_run_is_reported_with_its_reason(stores, tmp_path):
    mason = stores[1]
    runs = upload.Runs()
    t0 = datetime(2026, 12, 27, 2, 0, tzinfo=timezone.utc)
    runs.put(mason, RUN_OK, "ok", now=t0)
    runs.put(mason, RUN_FAILED, "failed", now=t0 + timedelta(days=1))
    st = runs.status(mason, now=t0 + timedelta(days=1, hours=1))
    assert st["state"] == "failed" and st["message"].startswith("no ticket.dbf in C:\\LifeSaver")
    assert st["last_ok"] == t0.isoformat() and [r["status"] for r in st["runs"]] == ["failed", "ok"]
    runs.put(mason, RUN_OK, "ok", now=t0 + timedelta(days=2))  # fixed the next night
    assert runs.status(mason, now=t0 + timedelta(days=2, hours=1))["state"] == "ok"


def test_a_store_that_stops_reporting_goes_silent(stores):
    mason = stores[1]
    runs = upload.Runs()
    t0 = datetime(2026, 12, 27, 2, 0, tzinfo=timezone.utc)
    runs.put(mason, RUN_OK, "ok", now=t0)
    assert runs.status(mason, now=t0 + timedelta(hours=upload.SILENT_HOURS - 1))["state"] == "ok"
    st = runs.status(mason, now=t0 + timedelta(hours=upload.SILENT_HOURS + 12))
    assert st["state"] == "silent" and "2.0 days" in st["message"]


def test_uploads_page_is_admin_only(client):
    # signed out: the API answers 401 (login required) before any upload data is touched
    assert client.get("/api/uploads").status_code == 401
