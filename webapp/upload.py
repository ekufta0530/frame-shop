"""Direct data uploads from an on-prem store's POS machine: the API counterpart of the Drive folder.

    curl -fsS -X POST https://<site>/api/upload/<store id> \\
         -H "Authorization: Bearer <that store's upload token>" \\
         -H "Content-Type: application/zip" --data-binary @lifesaver.zip

The body is a zip holding LifeSaver's data tables (``sqlite_extract.extract.NEEDED``; anything else in
it is ignored, but keep it to those files: Cloud Run caps a request at 32 MiB and the nine tables zip
to ~8 MB). The zip is checked here (it opens, and it has every needed table next to ``ticket.dbf``)
and then stored as-is in the store's upload inbox, next to its published data:

    gs://<bucket of the store's lifesaver.sqlite>/uploads/<store id>/<UTC time>-<sha256[:12]>.zip   (bucket root)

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
import re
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
    """Where ``store``'s uploads go: ``uploads/<id>/`` at the top of the bucket holding its published
    lifesaver.sqlite (or, for a local path, beside it). Always the bucket root, wherever the store's own
    files sit: the ingest job reads ``gs://<bucket>/uploads/<id>/`` and the site may write only there."""
    if store.data.startswith("gs://"):
        bucket = store.data[len("gs://"):].partition("/")[0]
        return f"gs://{bucket}/{INBOX}/{store.id}/"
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


# --- run logs: what the POS machine's uploader did on each run, and each store's upload status ----
#
# After every run, success or not, upload.bat sends that run's log text to
# POST /api/upload/<store>/log?status=ok|failed (same token). It lands next to the uploads:
#
#     <inbox>/logs/<UTC time>-<ok|failed>.txt
#
# The admin Uploads page and the dashboard banners read them back: a store is "ok" when its last run
# succeeded and was recent, "failed" when its last run failed, "silent" when its uploader has reported
# before but nothing arrived for SILENT_HOURS (PC off, offline, task removed), and "none" before its
# first reported run (no uploader installed yet: no banner).

LOGS = "logs"
MAX_LOG_BYTES = 256 * 1024
SILENT_HOURS = int(os.environ.get("UPLOAD_SILENT_HOURS", "36"))
_LOG_NAME = re.compile(r"^(\d{8}T\d{6}Z)-(ok|failed)\.txt$")
_ZIP_NAME = re.compile(r"^(\d{8}T\d{6}Z)-[0-9a-f]+\.zip$")


def logs_of(store: Store) -> str:
    return inbox_of(store) + LOGS + "/"


def _ts(s: str) -> datetime:
    return datetime.strptime(s, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)


class Runs:
    """Reads and writes a store's run logs, and lists its inbox (gs:// or a local directory)."""

    def __init__(self):
        self._gcs = None

    def _client(self):
        if self._gcs is None:
            from google.cloud import storage  # only needed in the cloud
            self._gcs = storage.Client()
        return self._gcs

    def _names(self, prefix: str) -> list[str]:
        """Object names directly under ``prefix`` (not in sub-folders), without the prefix."""
        if prefix.startswith("gs://"):
            bucket, _, key = prefix[len("gs://"):].partition("/")
            blobs = self._client().list_blobs(bucket, prefix=key, delimiter="/")
            return [b.name[len(key):] for b in blobs]
        p = Path(prefix)
        return [f.name for f in p.iterdir() if f.is_file()] if p.is_dir() else []

    def put(self, store: Store, text: bytes, status: str, now: datetime | None = None) -> str:
        name = f"{(now or datetime.now(timezone.utc)):%Y%m%dT%H%M%SZ}-{status}.txt"
        dest = logs_of(store) + name
        if dest.startswith("gs://"):
            bucket, _, key = dest[len("gs://"):].partition("/")
            blob = self._client().bucket(bucket).blob(key)
            try:  # create only; a second log in the same second (a rerun) is simply dropped
                blob.upload_from_string(text, content_type="text/plain; charset=utf-8", if_generation_match=0)
            except Exception as e:  # PreconditionFailed lives in google.api_core
                if "412" not in str(e) and "Precondition" not in type(e).__name__:
                    raise
        else:
            Path(dest).parent.mkdir(parents=True, exist_ok=True)
            if not Path(dest).exists():
                Path(dest).write_bytes(text)
        log.info("run log for %s: %s (%s)", store.id, dest, status)
        return name

    def read(self, store: Store, name: str) -> str:
        if not _LOG_NAME.match(name):
            raise UploadError(404, "No such log")
        src = logs_of(store) + name
        try:
            if src.startswith("gs://"):
                bucket, _, key = src[len("gs://"):].partition("/")
                raw = self._client().bucket(bucket).blob(key).download_as_bytes()
            else:
                raw = Path(src).read_bytes()
        except Exception as e:
            if "404" in str(e) or isinstance(e, FileNotFoundError):
                raise UploadError(404, "No such log") from e
            raise
        return raw.decode("utf-8", errors="replace")

    def status(self, store: Store, now: datetime | None = None, limit: int = 30) -> dict:
        now = now or datetime.now(timezone.utc)
        runs = sorted(((m[1], m[2]) for n in self._names(logs_of(store)) if (m := _LOG_NAME.match(n))),
                      reverse=True)
        zips = sorted((m[1] for n in self._names(inbox_of(store)) if (m := _ZIP_NAME.match(n))), reverse=True)
        last_ok = next((t for t, s in runs if s == "ok"), None)
        last_upload = zips[0] if zips else None
        iso = lambda t: _ts(t).isoformat() if t else None  # noqa: E731
        out = {"id": store.id, "name": store.name, "runs": [
            {"name": f"{t}-{s}.txt", "time": iso(t), "status": s} for t, s in runs[:limit]],
            "last_run": iso(runs[0][0]) if runs else None, "last_ok": iso(last_ok),
            "last_upload": iso(last_upload), "message": None}
        if not runs:
            out["state"] = "none"
            return out
        newest = max(_ts(runs[0][0]), _ts(last_upload) if last_upload else _ts(runs[0][0]))
        hours = (now - newest).total_seconds() / 3600
        if runs[0][1] == "failed":
            out["state"] = "failed"
            try:
                text = self.read(store, out["runs"][0]["name"])
                out["message"] = next((ln.split("FAILED:", 1)[1].strip() for ln in reversed(text.splitlines())
                                       if "FAILED:" in ln), None)
            except Exception:
                log.exception("store %s: could not read its last run log", store.id)
        elif hours > SILENT_HOURS:
            out["state"] = "silent"
            out["message"] = f"nothing from the shop's uploader for {hours / 24:.1f} days"
        else:
            out["state"] = "ok"
        return out


runs = Runs()


async def receive_log(store: Store, chunks, status: str) -> str:
    if status not in ("ok", "failed"):
        raise UploadError(400, "status must be ok or failed")
    body = bytearray()
    async for chunk in chunks:
        body += chunk
        if len(body) > MAX_LOG_BYTES:
            body = body[-MAX_LOG_BYTES:]  # keep the end: that's where the outcome is
    if not body:
        raise UploadError(400, "empty body: send the run's log text")
    return await run_in_threadpool(runs.put, store, bytes(body), status)
