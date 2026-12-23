"""A user's own data export, written into their own blob container.

The archive is built from the caller's database and stored under `_exports/` in the
caller's container (underscore names are reserved, so it cannot collide with a
collection). Nothing is returned to anyone but the caller, and there is no
owner-side variant: the owner never receives another user's data.

Attachments already live in that container, so they are listed in the manifest
and not copied into the archive.
"""

from __future__ import annotations

import json
import tempfile
import zipfile
from datetime import datetime, timezone

from azure.storage.blob import BlobSasPermissions, ContentSettings

from services import cosmos as cosmos_service
from services import storage as storage_service
from services.users import UserContext

EXPORT_PREFIX = "_exports/"
KEEP_EXPORTS = 5
LINK_MINUTES = 15
# The search index holds derived embeddings; reembed_collection rebuilds them.
SKIPPED_CONTAINERS = {"_search_index"}
_SYSTEM_FIELDS = ("_rid", "_self", "_etag", "_attachments", "_ts")


def _clean(item: dict) -> dict:
    return {k: v for k, v in item.items() if k not in _SYSTEM_FIELDS}


def _link(user: UserContext, blob_name: str) -> tuple[str, datetime]:
    stamp = blob_name[len(EXPORT_PREFIX) :]
    return storage_service.sas_url(
        user.blob_container,
        blob_name,
        BlobSasPermissions(read=True),
        LINK_MINUTES,
        content_disposition=f'attachment; filename="lifedb-export-{stamp}"',
    )


def create_export(user: UserContext) -> dict:
    created = datetime.now(timezone.utc)
    blob_name = f"{EXPORT_PREFIX}{created.strftime('%Y%m%dT%H%M%SZ')}.zip"
    container = storage_service._get_container_client(user)

    counts: dict[str, int] = {}
    with tempfile.TemporaryFile() as tmp:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as archive:
            database = cosmos_service.get_database(user)
            for props in database.list_containers():
                name = props["id"]
                if name in SKIPPED_CONTAINERS:
                    continue
                n = 0
                with archive.open(f"data/{name}.jsonl", "w") as out:
                    for item in database.get_container_client(name).query_items(
                        query="SELECT * FROM c", enable_cross_partition_query=True
                    ):
                        out.write((json.dumps(_clean(item), ensure_ascii=False) + "\n").encode("utf-8"))
                        n += 1
                counts[name] = n
            attachments = [
                {"blob_name": b.name, "size": b.size}
                for b in container.list_blobs()
                if not b.name.startswith(EXPORT_PREFIX)
            ]
            archive.writestr("profile.json", json.dumps({"email": user.email, "timezone": user.timezone}, indent=2))
            archive.writestr(
                "manifest.json",
                json.dumps(
                    {
                        "format": 1,
                        "created_at": created.isoformat(),
                        "documents": counts,
                        "skipped": sorted(SKIPPED_CONTAINERS),
                        "attachments_note": "Attachments stay in your storage container under these names; "
                        "download them with get_download_urls.",
                        "attachments": attachments,
                    },
                    indent=2,
                ),
            )
        size = tmp.tell()
        tmp.seek(0)
        container.upload_blob(
            blob_name, tmp, overwrite=False, content_settings=ContentSettings(content_type="application/zip")
        )

    _prune(user)
    url, expiry = _link(user, blob_name)
    return {
        "name": blob_name,
        "size": size,
        "documents": counts,
        "attachments": len(attachments),
        "url": url,
        "expires_at": expiry.isoformat(),
    }


def _prune(user: UserContext) -> None:
    container = storage_service._get_container_client(user)
    names = sorted(b.name for b in container.list_blobs(name_starts_with=EXPORT_PREFIX))
    for old in names[:-KEEP_EXPORTS]:
        container.delete_blob(old)


def list_exports(user: UserContext) -> list[dict]:
    container = storage_service._get_container_client(user)
    blobs = sorted(container.list_blobs(name_starts_with=EXPORT_PREFIX), key=lambda b: b.name, reverse=True)
    results = []
    for b in blobs:
        url, expiry = _link(user, b.name)
        results.append(
            {
                "name": b.name,
                "size": b.size,
                "created": b.last_modified.isoformat() if b.last_modified else None,
                "url": url,
                "expires_at": expiry.isoformat(),
            }
        )
    return results
