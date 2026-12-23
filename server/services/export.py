"""A user's own data export, written into their own blob container.

The archive is built from the caller's database (and, on request, their attachments) and
stored under `_exports/` in the caller's container (underscore names are reserved, so it
cannot collide with a collection). Nothing is returned to anyone but the caller, and there
is no owner-side variant: the owner never receives another user's data.

How it is built
- The zip is streamed straight into the blob in 8 MiB blocks: no temp file, and memory
  stays flat however much data there is. A failed build leaves no blob behind (staged
  blocks are never served).
- With attachments the export can take minutes, longer than a request may live, so it runs
  in a background thread; list_my_exports reports its progress. Without attachments it is
  built before the call returns.

One export per user
- A new export replaces the old one, but only once it has succeeded.
- Only one build runs per user at a time. `_exports/.job` holds the build's status and a
  60-second lease that the build renews while it works: whoever holds the lease is the
  running build, and if the server dies mid-build the lease lapses by itself.
- Exports are tagged so a lifecycle rule on the storage account (infra/15) purges them
  after 7 days; the same limit is enforced here whenever the export tools run.
"""

from __future__ import annotations

import base64
import json
import logging
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone

from azure.core.exceptions import HttpResponseError, ResourceExistsError, ResourceNotFoundError
from azure.storage.blob import BlobBlock, BlobSasPermissions, ContentSettings

from services import cosmos as cosmos_service
from services import storage as storage_service
from services.users import UserContext

logger = logging.getLogger("personal_db.export")

EXPORT_PREFIX = "_exports/"
JOB_BLOB = EXPORT_PREFIX + ".job"
ORPHAN_DIR = "attachments/_orphaned/"
LINK_HOURS = 24
RETENTION_DAYS = 7
# The lifecycle rule in infra/15-export-lifecycle.sh selects blobs by this tag.
EXPORT_TAGS = {"lifedb-kind": "export"}
LEASE_SECONDS = 60
HEARTBEAT_SECONDS = 5
MAX_PARALLEL_BUILDS = 2
# The search index holds derived embeddings; reembed_collection rebuilds them.
SKIPPED_CONTAINERS = {"_search_index"}
_SYSTEM_FIELDS = ("_rid", "_self", "_etag", "_attachments", "_ts")

_build_slots = threading.BoundedSemaphore(MAX_PARALLEL_BUILDS)


def _clean(item: dict) -> dict:
    return {k: v for k, v in item.items() if k not in _SYSTEM_FIELDS}


def _container(user: UserContext):
    return storage_service._get_container_client(user)


def _link(user: UserContext, blob_name: str) -> tuple[str, datetime]:
    stamp = blob_name[len(EXPORT_PREFIX) :]
    return storage_service.sas_url(
        user.blob_container,
        blob_name,
        BlobSasPermissions(read=True),
        LINK_HOURS * 60,
        content_disposition=f'attachment; filename="lifedb-export-{stamp}"',
    )


def _is_export(name: str) -> bool:
    return name.startswith(EXPORT_PREFIX) and name.endswith(".zip")


# --- streaming the zip into a blob ----------------------------------------------------


class _BlobStream:
    """A write-only, unseekable file object for zipfile: it stages the bytes as blocks of a
    block blob and publishes the blob in one step on commit()."""

    BLOCK = 8 * 1024 * 1024  # 50,000 blocks allowed, so this reaches ~400 GB

    def __init__(self, blob_client):
        self._blob = blob_client
        self._buf = bytearray()
        self._blocks: list[BlobBlock] = []
        self.size = 0

    def writable(self) -> bool:
        return True

    def flush(self) -> None:
        pass

    def write(self, data) -> int:
        self._buf += data
        self.size += len(data)
        while len(self._buf) >= self.BLOCK:
            self._stage(self.BLOCK)
        return len(data)

    def _stage(self, n: int) -> None:
        chunk = bytes(self._buf[:n])
        del self._buf[:n]
        block_id = base64.b64encode(f"{len(self._blocks):08d}".encode()).decode()
        self._blob.stage_block(block_id, chunk)
        self._blocks.append(BlobBlock(block_id=block_id))

    def commit(self) -> None:
        if self._buf:
            self._stage(len(self._buf))
        settings = ContentSettings(content_type="application/zip")
        try:
            self._blob.commit_block_list(self._blocks, content_settings=settings, tags=EXPORT_TAGS)
        except HttpResponseError as e:
            if getattr(e, "status_code", None) != 403:
                raise
            # The identity may not be allowed to set blob tags yet (needs Storage Blob Data
            # Owner). The staged blocks are still there, so publish without the tag; the
            # in-code 7-day purge still applies, the lifecycle rule just won't see this one.
            logger.warning("could not tag the export blob (403); publishing it untagged")
            self._blob.commit_block_list(self._blocks, content_settings=settings)


# --- the build job: one per user, status + lease in _exports/.job ------------------------


class _Job:
    def __init__(self, blob, lease, state: dict):
        self._blob, self._lease, self._state = blob, lease, state
        self.progress: dict = {}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._beat, name="export-heartbeat", daemon=True)

    @classmethod
    def start(cls, container, include_attachments: bool) -> "_Job":
        blob = container.get_blob_client(JOB_BLOB)
        try:
            blob.upload_blob(json.dumps({"state": "idle"}).encode(), overwrite=False)
        except ResourceExistsError:
            pass
        except HttpResponseError as e:
            # Azure checks the lease before the "already exists" precondition, so a blob that
            # is leased (a build is running) fails this write with LeaseIdMissing.
            if _lease_held(e):
                raise _already_running(container)
            raise
        try:
            lease = blob.acquire_lease(lease_duration=LEASE_SECONDS)
        except HttpResponseError as e:
            if _lease_held(e):
                raise _already_running(container)
            raise
        state = {
            "state": "building",
            "started_at": datetime.now(timezone.utc).isoformat(),
            "include_attachments": include_attachments,
        }
        job = cls(blob, lease, state)
        try:
            job._write()
        except Exception:
            lease.release()
            raise
        job._thread.start()
        return job

    def _write(self) -> None:
        body = json.dumps({**self._state, "progress": dict(self.progress)})
        self._blob.upload_blob(body.encode(), overwrite=True, lease=self._lease)

    def update(self, **progress) -> None:
        """Record a change of phase and publish it now, rather than at the next heartbeat."""
        self.progress.update(progress)
        try:
            self._write()
        except Exception:
            logger.warning("could not publish export progress", exc_info=True)

    def _beat(self) -> None:
        while not self._stop.wait(HEARTBEAT_SECONDS):
            try:
                self._lease.renew()
                self._write()
            except Exception:
                logger.warning("export heartbeat failed", exc_info=True)

    def finish(self, error: Exception | None = None) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        self._state["finished_at"] = datetime.now(timezone.utc).isoformat()
        if error is None:
            self._state["state"] = "done"
        else:
            self._state["state"] = "failed"
            self._state["error"] = f"{type(error).__name__}: {error}"[:300]
        try:
            self._write()
        finally:
            self._lease.release()


def _lease_held(e: HttpResponseError) -> bool:
    """Did Azure refuse because another build holds the lease?

    The SDK's error_code is a StorageErrorCode enum, and str() of that is
    'StorageErrorCode.LEASE_ID_MISSING', so compare its value, not its text. The service's
    own message also names the code, which covers any other shape of the error.
    """
    code = getattr(e, "error_code", None)
    code = getattr(code, "value", code)
    return (
        getattr(e, "status_code", None) == 409
        or code in ("LeaseIdMissing", "LeaseAlreadyPresent")
        or "LeaseIdMissing" in str(e)
    )


def _already_running(container) -> ValueError:
    started = (_read_job(container) or {}).get("started_at", "a moment ago")
    return ValueError(f"an export is already in progress (started {started}); call list_my_exports to follow it")


def _read_job(container) -> dict | None:
    try:
        return json.loads(container.get_blob_client(JOB_BLOB).download_blob().readall())
    except ResourceNotFoundError:
        return None


# --- building ---------------------------------------------------------------------------


def _entry_name(collection: str, doc_id: str, att_id: str | None, filename: str | None, blob_name: str) -> str:
    """attachments/<collection>/<doc_id>/<attachment_id>-<filename>: unique per attachment."""
    tail = f"{att_id}-{filename}" if att_id and filename else blob_name.rsplit("/", 1)[-1]
    return f"attachments/{collection}/{doc_id}/{tail}"


def _stored_entry(name: str) -> zipfile.ZipInfo:
    """A zip entry that is not compressed again: attachments are mostly compressed already."""
    info = zipfile.ZipInfo(name, time.gmtime()[:6])
    info.compress_type = zipfile.ZIP_STORED
    return info


def _copy_blob(archive: zipfile.ZipFile, container, blob_name: str, entry: str, job: _Job) -> bool:
    """Stream one blob into the zip. False if it has disappeared."""
    try:
        download = container.download_blob(blob_name)
    except ResourceNotFoundError:
        return False
    with archive.open(_stored_entry(entry), "w", force_zip64=True) as out:
        for chunk in download.chunks():
            out.write(chunk)
            job.progress["bytes_done"] += len(chunk)
    job.progress["files_done"] += 1
    return True


def _build(user: UserContext, container, job: _Job, include_attachments: bool) -> dict:
    created = datetime.now(timezone.utc)
    blob_name = f"{EXPORT_PREFIX}{created.strftime('%Y%m%dT%H%M%SZ')}.zip"
    out = _BlobStream(container.get_blob_client(blob_name))

    counts: dict[str, int] = {}
    refs: list[tuple] = []  # (collection, doc_id, attachment_id, filename, blob_name)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        job.update(phase="documents")
        database = cosmos_service.get_database(user)
        for props in database.list_containers():
            name = props["id"]
            if name in SKIPPED_CONTAINERS:
                continue
            n = 0
            with archive.open(f"data/{name}.jsonl", "w", force_zip64=True) as w:
                for item in database.get_container_client(name).query_items(
                    query="SELECT * FROM c", enable_cross_partition_query=True
                ):
                    w.write((json.dumps(_clean(item), ensure_ascii=False) + "\n").encode("utf-8"))
                    n += 1
                    if not name.startswith("_"):
                        for a in item.get("attachments") or []:
                            if a.get("blob_name"):
                                refs.append((name, item["id"], a.get("id"), a.get("filename"), a["blob_name"]))
            counts[name] = n

        # What storage actually holds, against what the documents reference.
        present = {b.name: b.size for b in container.list_blobs() if not b.name.startswith(EXPORT_PREFIX)}
        files: list[dict] = []
        missing: list[dict] = []
        referenced: set[str] = set()
        for collection, doc_id, att_id, filename, blob in refs:
            referenced.add(blob)
            if blob in present:
                files.append(
                    {
                        "blob_name": blob,
                        "size": present[blob],
                        "_entry": _entry_name(collection, doc_id, att_id, filename, blob),
                        "_doc": f"{collection}/{doc_id}",
                    }
                )
            else:
                missing.append({"blob_name": blob, "document": f"{collection}/{doc_id}"})
        orphans = [{"blob_name": n, "size": s} for n, s in sorted(present.items()) if n not in referenced]

        if include_attachments:
            job.update(
                phase="attachments",
                files_total=len(files) + len(orphans),
                files_done=0,
                bytes_total=sum(f["size"] for f in files) + sum(o["size"] for o in orphans),
                bytes_done=0,
            )
            copied = []
            for f in files:
                if _copy_blob(archive, container, f["blob_name"], f["_entry"], job):
                    copied.append(f)
                else:  # deleted since the listing
                    missing.append({"blob_name": f["blob_name"], "document": f["_doc"]})
            files = copied
            kept = []
            for o in orphans:
                entry = ORPHAN_DIR + o["blob_name"]
                if _copy_blob(archive, container, o["blob_name"], entry, job):
                    kept.append({**o, "entry": entry})
            orphans = kept
        for f in files:
            entry = f.pop("_entry")
            f.pop("_doc")
            if include_attachments:
                f["entry"] = entry

        job.update(phase="finishing")
        archive.writestr("profile.json", json.dumps({"email": user.email, "timezone": user.timezone}, indent=2))
        archive.writestr(
            "manifest.json",
            json.dumps(
                {
                    "format": 2,
                    "created_at": created.isoformat(),
                    "documents": counts,
                    "skipped": sorted(SKIPPED_CONTAINERS),
                    "attachments": {
                        "included": include_attachments,
                        "note": (
                            "Files are in the zip under attachments/<collection>/<document id>/"
                            "<attachment id>-<filename>; 'orphaned' files, which no document "
                            "references, are under attachments/_orphaned/."
                            if include_attachments
                            else "Files are not in this zip. They stay in your storage; fetch one with "
                            "get_download_urls, or export again with include_attachments=true to get "
                            "them all, orphaned files included."
                        ),
                        "referenced": len(refs),
                        "files": files,
                        "missing": missing,
                        "orphaned": orphans,
                    },
                },
                indent=2,
            ),
        )
    out.commit()
    return {
        "name": blob_name,
        "size": out.size,
        "documents": counts,
        "attachments": {
            "included": include_attachments,
            "files": len(files),
            "missing": len(missing),
            "orphaned": len(orphans),
        },
    }


def _run(user: UserContext, container, job: _Job, include_attachments: bool) -> dict:
    """Build, replace the previous export, and record the outcome; always release the job."""
    try:
        result = _build(user, container, job, include_attachments)
    except Exception as e:
        job.finish(error=e)
        raise
    try:
        _drop_other_exports(container, keep=result["name"])
    except Exception:
        # The new export exists and is good; an old one lingering is cleaned up next time.
        logger.warning("could not remove the previous export", exc_info=True)
    job.finish()
    return result


def _run_in_background(user: UserContext, container, job: _Job) -> None:
    with _build_slots:
        try:
            _run(user, container, job, True)
        except Exception:
            logger.exception("export failed")


def _spawn(target) -> None:
    threading.Thread(target=target, name="export", daemon=True).start()


def create_export(user: UserContext, include_attachments: bool = False) -> dict:
    container = _container(user)
    _drop_expired(container)
    job = _Job.start(container, include_attachments)  # refuses if a build is already running
    if include_attachments:
        _spawn(lambda: _run_in_background(user, container, job))
        return {
            "state": "building",
            "started_at": job._state["started_at"],
            "include_attachments": True,
            "message": "The export is being built in the background; call list_my_exports to follow "
            "its progress. The download link appears there once it is ready.",
        }
    result = _run(user, container, job, False)
    url, expiry = _link(user, result["name"])
    return {"state": "ready", **result, "url": url, "expires_at": expiry.isoformat()}


# --- retention --------------------------------------------------------------------------


def _drop_other_exports(container, keep: str) -> None:
    """One export per user: the new one replaces whatever was there."""
    for b in list(container.list_blobs(name_starts_with=EXPORT_PREFIX)):
        if _is_export(b.name) and b.name != keep:
            container.delete_blob(b.name)


def _drop_expired(container) -> None:
    cutoff = datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)
    for b in list(container.list_blobs(name_starts_with=EXPORT_PREFIX)):
        if _is_export(b.name) and b.last_modified and b.last_modified < cutoff:
            container.delete_blob(b.name)


# --- listing ----------------------------------------------------------------------------


def _job_row(container) -> dict | None:
    """The running or failed build, if any (a finished one shows up as its export)."""
    job = _read_job(container)
    if not job or job.get("state") not in ("building", "failed"):
        return None
    if job["state"] == "building":
        props = container.get_blob_client(JOB_BLOB).get_blob_properties()
        if props.lease.status == "locked":
            return {
                "state": "building",
                "started_at": job.get("started_at"),
                "include_attachments": job.get("include_attachments"),
                "progress": job.get("progress") or {},
            }
        job = {**job, "state": "failed", "error": "interrupted (the server restarted); export again"}
    return {
        "state": "failed",
        "started_at": job.get("started_at"),
        "finished_at": job.get("finished_at"),
        "error": job.get("error"),
    }


def list_exports(user: UserContext) -> list[dict]:
    container = _container(user)
    _drop_expired(container)
    rows: list[dict] = []
    status = _job_row(container)
    if status:
        rows.append(status)
    blobs = [b for b in container.list_blobs(name_starts_with=EXPORT_PREFIX) if _is_export(b.name)]
    for b in sorted(blobs, key=lambda b: b.name, reverse=True):
        url, expiry = _link(user, b.name)
        rows.append(
            {
                "state": "ready",
                "name": b.name,
                "size": b.size,
                "created": b.last_modified.isoformat() if b.last_modified else None,
                "url": url,
                "expires_at": expiry.isoformat(),
            }
        )
    return rows
