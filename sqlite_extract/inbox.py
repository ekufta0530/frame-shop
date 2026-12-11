"""The API upload inbox: zips the website's ``POST /api/upload/<store>`` stored in GCS.

``webapp/upload.py`` writes each accepted upload to ``gs://<bucket>/uploads/<store>/<ts>-<sha>.zip``.
Here they become ``drive.Upload`` candidates like any zip in the Drive folder, so ``ingest`` picks
the newest upload from either source and handles it the same way. Objects there are only ever
created whole (never appended to), so unlike Drive there's no "may still be uploading" wait.

Auth is a bearer token for the GCS JSON API (``$GCS_TOKEN``; ``ingest.sh`` uses
``gcloud auth print-access-token``).
"""

from __future__ import annotations

import base64
from pathlib import Path
from urllib.parse import quote

import requests

from sqlite_extract.drive import Upload

API = "https://storage.googleapis.com/storage/v1"
SOURCE = "api"


def split(uri: str) -> tuple[str, str]:
    """``gs://bucket/some/prefix/`` -> (bucket, "some/prefix/")."""
    if not uri.startswith("gs://"):
        raise ValueError(f"not a gs:// URI: {uri}")
    bucket, _, prefix = uri[len("gs://"):].partition("/")
    return bucket, prefix if not prefix or prefix.endswith("/") else prefix + "/"


class Inbox:
    def __init__(self, token: str, uri: str, session: requests.Session | None = None):
        self.bucket, self.prefix = split(uri)
        self.s = session or requests.Session()
        self.s.headers["Authorization"] = f"Bearer {token}"

    def list(self) -> list[dict]:
        out, token = [], None
        while True:
            r = self.s.get(f"{API}/b/{self.bucket}/o", timeout=60, params={
                "prefix": self.prefix, "fields": "nextPageToken,items(name,md5Hash,size,timeCreated,updated)",
                **({"pageToken": token} if token else {})})
            r.raise_for_status()
            page = r.json()
            out += page.get("items", [])
            if not (token := page.get("nextPageToken")):
                return out

    def download(self, name: str, dest: Path) -> None:
        with self.s.get(f"{API}/b/{self.bucket}/o/{quote(name, safe='')}", params={"alt": "media"},
                        stream=True, timeout=300) as r:
            r.raise_for_status()
            with open(dest, "wb") as out:
                for chunk in r.iter_content(1 << 20):
                    out.write(chunk)


def _as_drive_file(o: dict) -> dict:
    """A GCS object in the shape ``drive.Upload`` keys and dates on."""
    md5 = base64.b64decode(o["md5Hash"]).hex() if o.get("md5Hash") else None  # Drive's md5 is hex
    return {"id": o["name"], "name": o["name"].rsplit("/", 1)[-1], "md5Checksum": md5,
            "modifiedTime": o["timeCreated"], "createdTime": o["timeCreated"]}


def find_uploads(inbox: Inbox) -> list[Upload]:
    """Every zip in the inbox, newest first."""
    ups = [Upload("zip", f"api upload {o['name'].rsplit('/', 1)[-1]}", {"upload.zip": _as_drive_file(o)},
                  source=SOURCE)
           for o in inbox.list() if o["name"].lower().endswith(".zip")]
    return sorted(ups, key=lambda u: u.changed_at, reverse=True)
