"""Direct data uploads from an on-prem store's POS machine: the API counterpart of the Drive folder.

    curl -fsS -X POST https://<site>/api/upload/<store id> \\
         -H "Authorization: Bearer <that store's upload token>" \\
         -H "Content-Type: application/zip" --data-binary @lifesaver.zip

The body is a zip holding LifeSaver's data tables (``sqlite_extract.extract.NEEDED``; anything else in
it is ignored, but keep it to those files: Cloud Run caps a request at 32 MiB and the nine tables zip
to ~8 MB). The zip is checked here (it opens, and it has every needed table next to ``ticket.dbf``)
and then stored as-is in the store's upload inbox, next to its published data:

    gs://<bucket of the store's lifesaver.sqlite>/uploads/<store id>/<UTC time>-<sha256[:12]>.zip

Nothing is published here. The ingest job (``sqlite_extract/ingest.sh``, mason-ingest.yml) treats the
inbox like a second Drive folder: the newest upload from either one is rebuilt, checked against the
live data and published by the same code. So the Drive folder keeps working for manual uploads.

Auth is one token per store, separate from the website login and the MCP token: ``UPLOAD_TOKENS`` is
JSON ``{"<store id>": "<token>", ...}`` (Secret Manager ``frame-shop-upload-tokens``; mint or rotate a
store's with ``webapp/upload_token.sh``). A store without a token can't be uploaded to. A wrong token,
an unknown store and a cloud store all answer the same 401, so the endpoint doesn't reveal store ids.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import shutil
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from starlette.concurrency import run_in_threadpool

from core.stores import Store
from sqlite_extract.extract import SourceError, find_needed

log = logging.getLogger(__name__)

# Cloud Run rejects request bodies over 32 MiB before they reach us; this makes the limit explicit.
MAX_BYTES = int(os.environ.get("UPLOAD_MAX_BYTES", str(30 * 1024**2)))
INBOX = "uploads"


class UploadError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def _tokens() -> dict[str, str]:
    raw = os.environ.get("UPLOAD_TOKENS", "").strip()
    if not raw:
        return {}
    try:
        tokens = json.loads(raw)
    except json.JSONDecodeError:
        log.error("UPLOAD_TOKENS is not valid JSON; uploads are off")
        return {}
    return {k: v for k, v in tokens.items() if isinstance(v, str) and v}


def authorize(store: Store | None, header: str | None) -> None:
    """Raise 401 unless ``header`` is ``Bearer <the token for this on-prem store>``."""
    given = header[7:].strip() if header and header.startswith("Bearer ") else ""
    want = _tokens().get(store.id, "") if store is not None and store.on_prem else ""
    # compare even when there's nothing to match, so timing doesn't tell a missing store from a bad token
    ok = hmac.compare_digest(given.encode(), (want or "\0").encode())
    if not (ok and want):
        raise UploadError(401, "Bad or missing upload token")


def inbox_of(store: Store) -> str:
    """Where ``store``'s uploads go: ``uploads/<id>/`` beside its published lifesaver.sqlite."""
    head, _, _ = store.data.rpartition("/")
    return f"{head}/{INBOX}/{store.id}/" if head else f"{INBOX}/{store.id}/"


def check_zip(path: Path) -> list[str]:
    """The needed tables in the zip at ``path``; raises 400 if it isn't a usable LifeSaver upload."""
    try:
        with zipfile.ZipFile(path) as z:
            names = [i.filename for i in z.infolist() if not i.is_dir()]
            found = find_needed(names)
            if (bad := z.testzip()) is not None:
                raise UploadError(400, f"corrupt zip member: {bad}")
    except zipfile.BadZipFile as e:
        raise UploadError(400, f"not a zip file ({e})") from e
    except SourceError as e:
        raise UploadError(400, str(e)) from e
    return sorted(found)


@dataclass
class Stored:
    uri: str
    bytes: int
    sha256: str
    tables: list[str]

    def as_json(self, store: Store) -> dict:
        return {"store": store.id, "stored": self.uri, "bytes": self.bytes, "sha256": self.sha256,
                "tables": self.tables,
                "message": "Received. The next ingest run checks it against the live data and publishes it."}


class Inbox:
    """Writes accepted zips to a store's inbox (gs:// or, for local runs, a directory)."""

    def __init__(self):
        self._gcs = None

    def put(self, store: Store, src: Path, sha256: str, size: int, tables: list[str],
            now: datetime | None = None) -> Stored:
        name = f"{(now or datetime.now(timezone.utc)):%Y%m%dT%H%M%SZ}-{sha256[:12]}.zip"
        dest = inbox_of(store) + name
        if dest.startswith("gs://"):
            if self._gcs is None:
                from google.cloud import storage  # only needed in the cloud
                self._gcs = storage.Client()
            bucket, _, key = dest[len("gs://"):].partition("/")
            blob = self._gcs.bucket(bucket).blob(key)
            blob.metadata = {"sha256": sha256, "source": "api"}
            # if_generation_match=0: create only, never overwrite anything
            blob.upload_from_filename(str(src), content_type="application/zip", if_generation_match=0)
        else:
            Path(dest).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
        log.info("upload for %s: %s (%s bytes)", store.id, dest, size)
        return Stored(dest, size, sha256, tables)


inbox = Inbox()


async def receive(store: Store, chunks, tmp: Path, content_length: str | None) -> Stored:
    """Spool the request body (async iterator of bytes) to ``tmp``, check it, and store it."""
    if content_length and content_length.isdigit() and int(content_length) > MAX_BYTES:
        raise UploadError(413, f"upload is over {MAX_BYTES // 1024**2} MiB: zip only the LifeSaver "
                               "data tables, not the whole program folder")
    h, size = hashlib.sha256(), 0
    with open(tmp, "wb") as out:
        async for chunk in chunks:
            size += len(chunk)
            if size > MAX_BYTES:
                raise UploadError(413, f"upload is over {MAX_BYTES // 1024**2} MiB")
            h.update(chunk)
            out.write(chunk)
    if not size:
        raise UploadError(400, "empty body: send the zip as the request body")
    def finish() -> Stored:  # CPU (testzip) and GCS I/O: off the event loop
        return inbox.put(store, tmp, h.hexdigest(), size, check_zip(tmp))
    return await run_in_threadpool(finish)
