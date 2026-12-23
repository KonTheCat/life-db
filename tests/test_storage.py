import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import pytest
from azure.cosmos import exceptions as cosmos_exceptions
from azure.storage.blob import BlobSasPermissions, UserDelegationKey

sys.path.insert(0, str(Path(__file__).parent.parent / "server"))

from services import storage  # noqa: E402
from services.users import UserContext  # noqa: E402

USER = UserContext(
    user_id="t", cosmos_endpoint="https://x", cosmos_account="x", cosmos_resource_group="rg",
    database="u-t", blob_container="attachments",
)


@pytest.fixture(autouse=True)
def reset_state():
    storage._delegation_key = None
    storage._delegation_key_expiry = None
    storage._get_service_client.cache_clear()
    yield
    storage._get_service_client.cache_clear()


def _key_client():
    """Fake service client using user-delegation signing (no account key)."""
    client = MagicMock()
    client.account_name = "acct"
    client.url = "https://acct.blob.core.windows.net/"
    client.credential = SimpleNamespace()  # no account_key
    key = UserDelegationKey()
    key.signed_oid = "oid"
    key.signed_tid = "tid"
    key.signed_start = datetime.now(timezone.utc) - timedelta(minutes=5)
    key.signed_expiry = datetime.now(timezone.utc) + timedelta(hours=12)
    key.signed_service = "b"
    key.signed_version = "2023-11-03"
    key.value = "a2V5" * 11
    client.get_user_delegation_key.return_value = key
    return client


def test_sas_write_only_shape(monkeypatch):
    client = _key_client()
    monkeypatch.setattr(storage, "_get_service_client", lambda: client)
    url, expiry = storage.sas_url("attachments", "c/d/a-f.txt", BlobSasPermissions(create=True, write=True), 10)
    qs = parse_qs(urlparse(url).query)
    assert qs["sp"] == ["cw"]
    assert url.startswith("https://acct.blob.core.windows.net/attachments/c/d/a-f.txt?")
    assert expiry > datetime.now(timezone.utc)


def test_delegation_key_cached(monkeypatch):
    client = _key_client()
    monkeypatch.setattr(storage, "_get_service_client", lambda: client)
    for _ in range(3):
        storage.sas_url("attachments", "b", BlobSasPermissions(read=True), 15)
    assert client.get_user_delegation_key.call_count == 1


def test_delegation_key_refreshed_when_near_expiry(monkeypatch):
    client = _key_client()
    monkeypatch.setattr(storage, "_get_service_client", lambda: client)
    storage.sas_url("attachments", "b", BlobSasPermissions(read=True), 15)
    storage._delegation_key_expiry = datetime.now(timezone.utc) + timedelta(minutes=10)
    storage.sas_url("attachments", "b", BlobSasPermissions(read=True), 15)
    assert client.get_user_delegation_key.call_count == 2


def test_a_24_hour_link_gets_a_delegation_key_that_outlives_it(monkeypatch):
    client = _key_client()
    monkeypatch.setattr(storage, "_get_service_client", lambda: client)
    url, expiry = storage.sas_url("attachments", "b", BlobSasPermissions(read=True), 24 * 60)
    key_expiry = client.get_user_delegation_key.call_args.args[1]
    assert key_expiry >= expiry + timedelta(minutes=30)  # the SAS dies with its key, so the key must last longer


def test_a_cached_12_hour_key_is_replaced_for_a_longer_link_then_reused(monkeypatch):
    client = _key_client()
    monkeypatch.setattr(storage, "_get_service_client", lambda: client)
    storage.sas_url("attachments", "b", BlobSasPermissions(read=True), 15)  # mints the usual 12h key
    storage.sas_url("attachments", "b", BlobSasPermissions(read=True), 24 * 60)  # too short for this link
    assert client.get_user_delegation_key.call_count == 2
    storage.sas_url("attachments", "b", BlobSasPermissions(read=True), 24 * 60)
    storage.sas_url("attachments", "b", BlobSasPermissions(read=True), 15)
    assert client.get_user_delegation_key.call_count == 2  # the long key now serves both


def test_a_link_of_a_week_or_more_is_refused(monkeypatch):
    client = _key_client()
    monkeypatch.setattr(storage, "_get_service_client", lambda: client)
    with pytest.raises(ValueError, match="7 days"):
        storage.sas_url("attachments", "b", BlobSasPermissions(read=True), 7 * 24 * 60)


def test_content_disposition_included(monkeypatch):
    client = _key_client()
    monkeypatch.setattr(storage, "_get_service_client", lambda: client)
    url, _ = storage.sas_url("attachments", "b", BlobSasPermissions(read=True), 5, content_disposition='attachment; filename="x.pdf"')
    assert "rscd" in parse_qs(urlparse(url).query)


def _fake_container(docs: dict, conflicts: int = 0):
    container = MagicMock()
    state = {"conflicts": conflicts}

    def read_item(item, partition_key):
        if item not in docs:
            raise cosmos_exceptions.CosmosResourceNotFoundError(status_code=404, message="nf")
        return dict(docs[item], attachments=list(docs[item].get("attachments", [])))

    def replace_item(item, body, etag, match_condition):
        if state["conflicts"] > 0:
            state["conflicts"] -= 1
            raise cosmos_exceptions.CosmosAccessConditionFailedError(message="conflict")
        docs[item] = body
        return body

    container.read_item.side_effect = read_item
    container.replace_item.side_effect = replace_item
    return container


def test_record_attachment_retries_on_conflict_and_is_idempotent(monkeypatch):
    docs = {"d1": {"id": "d1", "_etag": "e", "attachments": []}}
    container = _fake_container(docs, conflicts=2)
    monkeypatch.setattr(storage.cosmos_service, "get_or_create_collection_container", lambda u, c: container)
    monkeypatch.setattr(storage.cosmos_service, "get_schema_doc", lambda u, c: {})
    storage.record_attachment(USER, "notes", "d1", {"id": "a1"})
    storage.record_attachment(USER, "notes", "d1", {"id": "a1"})
    assert [a["id"] for a in docs["d1"]["attachments"]] == ["a1"]


def test_mutate_gives_up_after_retries(monkeypatch):
    docs = {"d1": {"id": "d1", "_etag": "e"}}
    container = _fake_container(docs, conflicts=99)
    monkeypatch.setattr(storage.cosmos_service, "get_or_create_collection_container", lambda u, c: container)
    monkeypatch.setattr(storage.cosmos_service, "get_schema_doc", lambda u, c: {})
    with pytest.raises(RuntimeError):
        storage.record_attachment(USER, "notes", "d1", {"id": "a1"})


# ---- create_upload / finalize_upload ----

import hashlib  # noqa: E402


class FakeBlobs:
    """Minimal in-memory stand-in for the attachments container."""

    def __init__(self):
        self.data: dict[str, tuple[bytes, str]] = {}

    def put(self, name, content, content_type="text/plain"):
        self.data[name] = (content, content_type)

    def list_blobs(self, name_starts_with):
        return [SimpleNamespace(name=n) for n in self.data if n.startswith(name_starts_with)]

    def get_blob_client(self, name):
        outer = self

        class Client:
            def download_blob(self):
                return SimpleNamespace(chunks=lambda: iter([outer.data[name][0]]))

            def get_blob_properties(self):
                content, ctype = outer.data[name]
                return SimpleNamespace(size=len(content), content_settings=SimpleNamespace(content_type=ctype))

            def delete_blob(self):
                del outer.data[name]

        return Client()


@pytest.fixture
def env(monkeypatch):
    client = _key_client()
    monkeypatch.setattr(storage, "_get_service_client", lambda: client)
    blobs = FakeBlobs()
    monkeypatch.setattr(storage, "_get_container_client", lambda user: blobs)
    docs = {"d1": {"id": "d1", "_etag": "e", "attachments": []}}
    container = _fake_container(docs)
    monkeypatch.setattr(storage.cosmos_service, "get_or_create_collection_container", lambda u, c: container)
    monkeypatch.setattr(storage.cosmos_service, "get_schema_doc", lambda u, c: {})
    return SimpleNamespace(blobs=blobs, docs=docs)


def test_create_upload_returns_write_only_url(env):
    r = storage.create_upload(USER, "notes", "d1", "a.txt", "text/plain")
    assert parse_qs(urlparse(r["url"]).query)["sp"] == ["cw"]
    assert r["headers"] == {"x-ms-blob-type": "BlockBlob", "Content-Type": "text/plain"}
    assert f"notes/d1/{r['attachment_id']}-a.txt" in r["url"]


def test_create_upload_missing_doc(env):
    with pytest.raises(ValueError, match="no document"):
        storage.create_upload(USER, "notes", "nope", "a.txt")


def test_create_upload_curl_command_has_the_real_url_and_a_403_note(env):
    r = storage.create_upload(USER, "notes", "d1", "a.txt", "text/plain")
    assert r["url"] in r["curl_command"] and "<url>" not in r["curl_command"]
    assert "@<local_file>" in r["curl_command"]  # the only placeholder left
    assert "x-ms-blob-type: BlockBlob" in r["curl_command"]
    assert "403" in r["note"] and "10 minutes" in r["note"] and "exactly as returned" in r["note"]


def test_upload_and_download_urls_percent_encode_awkward_filenames(env):
    r = storage.create_upload(USER, "notes", "d1", "my photo #1.jpg")
    path, _, query = r["url"].partition("?")
    assert " " not in path and "#" not in r["url"] and "my%20photo%20%231.jpg" in path
    assert "sig=" in query  # the SAS survives: '#' would otherwise have cut it off as a fragment
    assert r["url"] in r["curl_command"]


@pytest.mark.parametrize("name", ["", "a/b.txt", "..", "a\b", "a\nb", "x" * 200])
def test_create_upload_rejects_bad_filenames(env, name):
    with pytest.raises(ValueError):
        storage.create_upload(USER, "notes", "d1", name)


def test_finalize_before_put_errors(env):
    with pytest.raises(ValueError, match="no uploaded file"):
        storage.finalize_upload(USER, "notes", "d1", "missing")


def test_finalize_success_and_idempotent(env):
    env.blobs.put("notes/d1/a1-a.txt", b"hello", "text/plain")
    m = storage.finalize_upload(USER, "notes", "d1", "a1", sha256=hashlib.sha256(b"hello").hexdigest(), tags=["t"])
    assert (m["filename"], m["size"], m["content_type"], m["tags"]) == ("a.txt", 5, "text/plain", ["t"])
    again = storage.finalize_upload(USER, "notes", "d1", "a1")
    assert again == m and len(env.docs["d1"]["attachments"]) == 1


def test_finalize_bad_sha_deletes_blob(env):
    env.blobs.put("notes/d1/a1-a.txt", b"hello")
    with pytest.raises(ValueError, match="sha256 mismatch"):
        storage.finalize_upload(USER, "notes", "d1", "a1", sha256="0" * 64)
    assert env.blobs.data == {} and env.docs["d1"]["attachments"] == []


def test_upload_text_attachment(env, monkeypatch):
    uploaded = {}
    monkeypatch.setattr(
        storage, "_get_container_client",
        lambda user: SimpleNamespace(upload_blob=lambda name, data, content_settings: uploaded.update({name: (data, content_settings.content_type)})),
    )
    m = storage.upload_text_attachment(USER, "notes", "d1", "n.md", "héllo", "text/markdown")
    assert m["size"] == len("héllo".encode()) and m["content_type"] == "text/markdown; charset=utf-8"
    assert uploaded[m["blob_name"]][0] == "héllo".encode()
    assert env.docs["d1"]["attachments"][0]["id"] == m["id"]


def test_upload_text_attachment_too_large(env):
    with pytest.raises(ValueError, match="create_upload"):
        storage.upload_text_attachment(USER, "notes", "d1", "n.txt", "x" * (storage.MAX_TEXT_BYTES + 1))


def test_get_download_urls(env):
    env.docs["d1"]["attachments"] = [
        {"id": "a1", "filename": 'we"ird.pdf', "blob_name": "notes/d1/a1-weird.pdf", "content_type": "application/pdf", "size": 3}
    ]
    [r] = storage.get_download_urls(USER, "notes", "d1", ["a1"])
    qs = parse_qs(urlparse(r["url"]).query)
    assert qs["sp"] == ["r"] and "weird.pdf" in qs["rscd"][0] and '"' not in qs["rscd"][0].split("filename=")[1].strip('"')
    with pytest.raises(ValueError, match="nope"):
        storage.get_download_urls(USER, "notes", "d1", ["nope"])
