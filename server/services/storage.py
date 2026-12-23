import hashlib
import os
import re
import threading
import shlex
import uuid
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from urllib.parse import quote

from azure.core import MatchConditions
from azure.core.exceptions import ResourceNotFoundError
from azure.cosmos import exceptions as cosmos_exceptions
from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobSasPermissions, ContentSettings, BlobServiceClient, generate_blob_sas

from services import cosmos as cosmos_service
from services.users import UserContext

# Longest a download link may live, whatever the caller asks for.
MAX_DOWNLOAD_MINUTES = 60


@lru_cache(maxsize=1)
def _get_service_client() -> BlobServiceClient:
    conn_str = os.environ.get("AZURE_STORAGE_CONNECTION_STRING")
    if conn_str:
        return BlobServiceClient.from_connection_string(conn_str)
    return BlobServiceClient(os.environ["AZURE_STORAGE_ACCOUNT_URL"], credential=DefaultAzureCredential())


_ready_containers: set[str] = set()


def ensure_container(name: str) -> None:
    """Create a blob container if missing. provision_user calls this; request paths only
    do it for the owner's pre-existing container (see _get_container_client)."""
    container = _get_service_client().get_container_client(name)
    if not container.exists():
        container.create_container()
    _ready_containers.add(name)


def _get_container_client(user: UserContext):
    name = user.blob_container
    container = _get_service_client().get_container_client(name)
    if name not in _ready_containers:
        if not container.exists():
            # Only the owner's legacy container may be created lazily (fresh local/Azurite
            # setups); every other user's container comes from provision_user.
            if not user.is_owner:
                raise ValueError("storage for this account has not been provisioned")
            container.create_container()
        _ready_containers.add(name)
    return container


def _clamp_minutes(minutes: int) -> int:
    return max(1, min(int(minutes), MAX_DOWNLOAD_MINUTES))


# User-delegation keys are valid up to 7 days. We cache one for 12h and refresh
# when under 30 min remain, so SAS generation doesn't call Entra on every request.
# A SAS stops working when the key that signed it expires, so a link that outlives the
# usual 12h (the 24h export links) gets a key minted to cover it.
_DELEGATION_KEY_LIFETIME = timedelta(hours=12)
_DELEGATION_KEY_MIN_REMAINING = timedelta(minutes=30)
_DELEGATION_KEY_MARGIN = timedelta(hours=1)  # a long-lived key outlasts its longest link by this much
_DELEGATION_KEY_MAX = timedelta(days=7) - timedelta(minutes=10)  # Azure's hard limit is 7 days
_delegation_lock = threading.Lock()
_delegation_key = None
_delegation_key_expiry: datetime | None = None


def _get_delegation_key(service_client: BlobServiceClient, needed_until: datetime):
    """Return a cached user-delegation key valid until at least `needed_until`."""
    global _delegation_key, _delegation_key_expiry
    with _delegation_lock:
        now = datetime.now(timezone.utc)
        if (
            _delegation_key is None
            or _delegation_key_expiry - now < _DELEGATION_KEY_MIN_REMAINING
            or _delegation_key_expiry < needed_until
        ):
            lifetime = max(_DELEGATION_KEY_LIFETIME, needed_until - now + _DELEGATION_KEY_MARGIN)
            if lifetime > _DELEGATION_KEY_MAX:
                raise ValueError("a download link cannot be valid for 7 days or more")
            # Start slightly in the past to tolerate clock skew.
            expiry = now + lifetime
            _delegation_key = service_client.get_user_delegation_key(now - timedelta(minutes=5), expiry)
            _delegation_key_expiry = expiry
        return _delegation_key


def sas_url(
    container_name: str,
    blob_name: str,
    permission: BlobSasPermissions,
    expiry_minutes: int,
    content_disposition: str | None = None,
) -> tuple[str, datetime]:
    """Build a SAS URL for one blob. Returns (url, expiry)."""
    service_client = _get_service_client()
    expiry = datetime.now(timezone.utc) + timedelta(minutes=expiry_minutes)

    kwargs: dict = {
        "account_name": service_client.account_name,
        "container_name": container_name,
        "blob_name": blob_name,
        "permission": permission,
        "expiry": expiry,
    }
    if content_disposition:
        kwargs["content_disposition"] = content_disposition

    account_key = getattr(getattr(service_client, "credential", None), "account_key", None)
    if account_key:
        # Local/Azurite path: shared-key SAS (Azurite doesn't support user-delegation SAS).
        kwargs["account_key"] = account_key
    else:
        # Production path (plan §6/§8): user-delegation SAS via the managed
        # identity's AAD token -- no long-lived account key involved.
        kwargs["user_delegation_key"] = _get_delegation_key(service_client, expiry)

    sas = generate_blob_sas(**kwargs)
    # The signature covers the raw blob name; the URL path must be percent-encoded so a
    # filename with a space or '#' still produces a URL that reaches the blob intact.
    return f"{service_client.url.rstrip('/')}/{container_name}/{quote(blob_name, safe='/')}?{sas}", expiry


def _doc_container(user: UserContext, collection: str):
    """The collection's container, after checking the collection really exists.

    Rejects reserved names and unregistered names before anything is created,
    exactly as the document tools do.
    """
    cosmos_service.get_schema_doc(user, collection)
    return cosmos_service.get_or_create_collection_container(user, collection)


def _get_doc(user: UserContext, collection: str, doc_id: str) -> dict:
    container = _doc_container(user, collection)
    try:
        return container.read_item(item=doc_id, partition_key=doc_id)
    except cosmos_exceptions.CosmosResourceNotFoundError:
        raise ValueError(f"no document '{doc_id}' in collection '{collection}'")


def _mutate_doc(user: UserContext, collection: str, doc_id: str, mutate, retries: int = 5) -> dict:
    """Read-modify-write a document with optimistic concurrency (etag), retrying on conflict."""
    container = _doc_container(user, collection)
    for _ in range(retries):
        doc = container.read_item(item=doc_id, partition_key=doc_id)
        mutate(doc)
        try:
            return container.replace_item(
                item=doc_id,
                body=doc,
                etag=doc["_etag"],
                match_condition=MatchConditions.IfNotModified,
            )
        except cosmos_exceptions.CosmosAccessConditionFailedError:
            continue
    raise RuntimeError(f"could not update {collection}/{doc_id}: too many concurrent modifications")


def record_attachment(user: UserContext, collection: str, doc_id: str, metadata: dict) -> dict:
    """Append attachment metadata to a document; idempotent on attachment id."""

    def mutate(doc: dict) -> None:
        attachments = doc.setdefault("attachments", [])
        if not any(a["id"] == metadata["id"] for a in attachments):
            attachments.append(metadata)

    _mutate_doc(user, collection, doc_id, mutate)
    return metadata


UPLOAD_URL_MINUTES = 10
MAX_TEXT_BYTES = 256 * 1024
_MAX_FILENAME_LEN = 150


def _validate_filename(filename: str) -> str:
    name = filename.strip()
    if not name or len(name) > _MAX_FILENAME_LEN:
        raise ValueError(f"filename must be 1-{_MAX_FILENAME_LEN} characters")
    if re.search(r"[/\\\x00-\x1f\x7f]", name) or name in {".", ".."}:
        raise ValueError("filename must not contain path separators or control characters")
    return name


def create_upload(user: UserContext, collection: str, doc_id: str, filename: str, content_type: str | None = None) -> dict:
    """Issue a short-lived write-only SAS URL so the client can PUT a file straight to Blob Storage.

    The bytes never pass through this server; call finalize_upload afterwards
    to verify the blob and attach it to the document.
    """
    filename = _validate_filename(filename)
    _get_doc(user, collection, doc_id)  # fail early if the document doesn't exist
    attachment_id = str(uuid.uuid4())
    blob_name = f"{collection}/{doc_id}/{attachment_id}-{filename}"
    url, expiry = sas_url(user.blob_container, blob_name, BlobSasPermissions(create=True, write=True), UPLOAD_URL_MINUTES)

    headers = {"x-ms-blob-type": "BlockBlob"}
    if content_type:
        headers["Content-Type"] = content_type
    header_args = " ".join(f"-H {shlex.quote(f'{k}: {v}')}" for k, v in headers.items())
    # The real URL is already in the command: copy it as-is, never retype it. Only the
    # local file path is left for the caller to fill in.
    curl_command = f"curl -sS -X PUT {header_args} --data-binary @<local_file> {shlex.quote(url)}"
    return {
        "attachment_id": attachment_id,
        "url": url,
        "method": "PUT",
        "headers": headers,
        "expires_at": expiry.isoformat(),
        "curl_command": curl_command,
        "note": (
            "Use the URL exactly as returned: do not retype, shorten or add parameters to it. "
            f"It expires in {UPLOAD_URL_MINUTES} minutes. A 201 response means success; a 403 "
            "almost always means the URL was altered or has expired, so retry with the unmodified "
            "URL, or call create_upload again for a fresh one."
        ),
    }


def finalize_upload(
    user: UserContext,
    collection: str,
    doc_id: str,
    attachment_id: str,
    sha256: str | None = None,
    tags: list[str] | None = None,
    ocr_text: str | None = None,
) -> dict:
    """Verify an uploaded blob and record it on the document (idempotent)."""
    for existing in list_attachments(user, collection, doc_id):
        if existing["id"] == attachment_id:
            return existing

    container = _get_container_client(user)
    prefix = f"{collection}/{doc_id}/{attachment_id}-"
    blobs = list(container.list_blobs(name_starts_with=prefix))
    if not blobs:
        raise ValueError(
            f"no uploaded file found for attachment '{attachment_id}' -- "
            "PUT the file to the URL from create_upload first (it may also have expired)"
        )
    blob_name = blobs[0].name
    blob_client = container.get_blob_client(blob_name)

    if sha256:
        digest = hashlib.sha256()
        for chunk in blob_client.download_blob().chunks():
            digest.update(chunk)
        if digest.hexdigest() != sha256.lower():
            blob_client.delete_blob()
            raise ValueError("sha256 mismatch: uploaded file was corrupted or incomplete; blob deleted, upload again")

    props = blob_client.get_blob_properties()
    metadata = {
        "id": attachment_id,
        "filename": blob_name[len(prefix):],
        "content_type": props.content_settings.content_type,
        "size": props.size,
        "blob_name": blob_name,
        "uploaded_at": datetime.now(timezone.utc).isoformat(),
    }
    if tags:
        metadata["tags"] = tags
    if ocr_text:
        metadata["ocr_text"] = ocr_text
    return record_attachment(user, collection, doc_id, metadata)


def upload_text_attachment(
    user: UserContext, collection: str, doc_id: str, filename: str, text: str, content_type: str = "text/plain"
) -> dict:
    """Store small text directly (server-side write); for anything else use create_upload."""
    filename = _validate_filename(filename)
    content = text.encode("utf-8")
    if len(content) > MAX_TEXT_BYTES:
        raise ValueError(f"text is {len(content)} bytes; max {MAX_TEXT_BYTES} -- use create_upload for larger files")
    _get_doc(user, collection, doc_id)
    attachment_id = str(uuid.uuid4())
    blob_name = f"{collection}/{doc_id}/{attachment_id}-{filename}"
    _get_container_client(user).upload_blob(
        blob_name, content, content_settings=ContentSettings(content_type=f"{content_type}; charset=utf-8")
    )
    return record_attachment(
        user,
        collection,
        doc_id,
        {
            "id": attachment_id,
            "filename": filename,
            "content_type": f"{content_type}; charset=utf-8",
            "size": len(content),
            "blob_name": blob_name,
            "uploaded_at": datetime.now(timezone.utc).isoformat(),
        },
    )


def get_download_urls(
    user: UserContext, collection: str, doc_id: str, attachment_ids: list[str], expiry_minutes: int = 15
) -> list[dict]:
    """Read-only SAS download URLs (one per attachment) that name the file on download."""
    expiry_minutes = _clamp_minutes(expiry_minutes)
    by_id = {a["id"]: a for a in list_attachments(user, collection, doc_id)}
    missing = [i for i in attachment_ids if i not in by_id]
    if missing:
        raise ValueError(f"no attachment(s) {missing} on {collection}/{doc_id}")
    results = []
    for attachment_id in attachment_ids:
        a = by_id[attachment_id]
        safe_name = a["filename"].replace('"', "")
        url, expiry = sas_url(
            user.blob_container,
            a["blob_name"],
            BlobSasPermissions(read=True),
            expiry_minutes,
            content_disposition=f'attachment; filename="{safe_name}"',
        )
        results.append(
            {
                "id": attachment_id,
                "filename": a["filename"],
                "content_type": a.get("content_type"),
                "size": a.get("size"),
                "url": url,
                "expires_at": expiry.isoformat(),
            }
        )
    return results


def list_attachments(user: UserContext, collection: str, doc_id: str) -> list[dict]:
    return _get_doc(user, collection, doc_id).get("attachments", [])


def _find_attachment(user: UserContext, collection: str, doc_id: str, attachment_id: str) -> dict:
    for a in list_attachments(user, collection, doc_id):
        if a["id"] == attachment_id:
            return a
    raise ValueError(f"no attachment '{attachment_id}' on {collection}/{doc_id}")


def get_attachment_link(
    user: UserContext, collection: str, doc_id: str, attachment_id: str, expiry_minutes: int = 15
) -> str:
    attachment = _find_attachment(user, collection, doc_id, attachment_id)
    url, _ = sas_url(
        user.blob_container, attachment["blob_name"], BlobSasPermissions(read=True), _clamp_minutes(expiry_minutes)
    )
    return url


def delete_attachment(user: UserContext, collection: str, doc_id: str, attachment_id: str) -> dict:
    attachment = _find_attachment(user, collection, doc_id, attachment_id)
    try:
        _get_container_client(user).delete_blob(attachment["blob_name"])
    except ResourceNotFoundError:
        # The file is already gone; still drop the metadata, or the document could never
        # be deleted (delete_document refuses while it has attachments).
        pass

    def mutate(doc: dict) -> None:
        doc["attachments"] = [a for a in doc.get("attachments", []) if a["id"] != attachment_id]

    _mutate_doc(user, collection, doc_id, mutate)
    return {"deleted": attachment_id}
