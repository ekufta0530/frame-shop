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
