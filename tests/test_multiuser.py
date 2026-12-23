from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import fakes
import pytest

from services import cosmos, notifications, provisioning, storage, telegram_link, users

ACCOUNT = "acct"
RG = "rg"


def record(user_id, **over):
    base = {
        "id": user_id,
        "email": f"{user_id}@example.com",
        "workos_user_id": f"user_{user_id}",
        "status": "active",
        "tier": "shared",
        "cosmos_endpoint": fakes.endpoint(ACCOUNT),
        "cosmos_account": ACCOUNT,
        "cosmos_resource_group": RG,
        "database": f"u-{user_id}",
        "blob_container": f"u-{user_id}",
        "timezone": "America/New_York",
        "telegram_chat_id": f"chat-{user_id}",
    }
    base.update(over)
    return base


def token(sub=None, owner=False, email=None, verified=True):
    claims = {}
    if sub:
        claims["sub"] = sub
    if owner:
        claims["lifedb_owner"] = True
    if email:
        claims["email"] = email
        claims["email_verified"] = verified
    return SimpleNamespace(claims=claims)


@pytest.fixture(autouse=True)
def env(monkeypatch):
    fakes.reset()
    users.invalidate()
    cosmos._container_cache.clear()
    monkeypatch.setenv("COSMOS_ENDPOINT", fakes.endpoint(ACCOUNT))
    monkeypatch.setenv("COSMOS_ACCOUNT_NAME", ACCOUNT)
    monkeypatch.setenv("COSMOS_RESOURCE_GROUP", RG)
    monkeypatch.setenv("COSMOS_SUBSCRIPTION_ID", "sub")
    monkeypatch.setenv("COSMOS_DATABASE_NAME", "owner-db")
    monkeypatch.setenv("CONTROL_DATABASE_NAME", "control")
    monkeypatch.delenv("LIFEDB_DEV_USER", raising=False)
    monkeypatch.delenv("COSMOS_KEY", raising=False)
    monkeypatch.setenv("USER_TIMEZONE", "UTC")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "owner-chat")
    monkeypatch.setattr(cosmos, "get_client", lambda endpoint=None: fakes.FakeClient(endpoint or fakes.endpoint(ACCOUNT)))
    mgmt = fakes.FakeMgmt()
    monkeypatch.setattr(cosmos, "get_mgmt_client", lambda user: mgmt)
    fakes.STORE[(fakes.endpoint(ACCOUNT), "control", "users")] = {}
    yield
    users.invalidate()
    cosmos._container_cache.clear()


def add_user(user_id, **over):
    rec = record(user_id, **over)
    fakes.STORE[(fakes.endpoint(ACCOUNT), "control", "users")][user_id] = rec
    fakes.make_user_db(ACCOUNT, rec["database"])
    return users.context_from_record(rec)


@pytest.fixture
def tools(monkeypatch):
    """The real tool functions, with the caller selectable per call."""
    from fastmcp import FastMCP

    from tools import admin, attachments, documents, export, notifications as ntools, profile, schema, time_tool

    mcp = FastMCP("t")
    for m in (schema, documents, ntools, profile, attachments, time_tool, admin, export):
        m.register(mcp)
    current = {"token": None}
    monkeypatch.setattr(users, "get_access_token", lambda: current["token"])

    class Caller:
        def as_(self, sub):
            current["token"] = token(sub)
            users.invalidate()  # per-test: don't let the 60s cache hide a status change
            return self

        def __call__(self, name, **kwargs):
            """Call the tool function directly (FastMCP's own visibility filter bypassed, so the
            checks inside the tool are what get exercised)."""
            import asyncio
            from unittest.mock import patch

            with patch("fastmcp.server.server._get_auth_context", return_value=(True, None)):
                tool = asyncio.run(mcp.get_tool(name))
            return tool.fn(**kwargs)

        def visible(self):
            """The tool names FastMCP would list for the current caller."""
            import asyncio

            async def names():
                return {t.name for t in await mcp.list_tools()}

            return asyncio.run(names())

    return Caller()


# --- resolution ----------------------------------------------------------------


def test_jwt_resolves_by_sub():
    add_user("a")
    ctx = users.resolve_token(token("user_a"))
    assert ctx.user_id == "a" and ctx.database == "u-a"


def test_static_token_resolves_to_owner_from_env():
    ctx = users.resolve_token(token(owner=True))
    assert ctx.user_id == "owner" and ctx.database == "owner-db" and ctx.telegram_chat_id == "owner-chat"


def test_owner_record_overrides_env():
    fakes.STORE[(fakes.endpoint(ACCOUNT), "control", "users")]["owner"] = record(
        "owner", database="owner-db", timezone="Europe/Berlin"
    )
    assert users.resolve_token(token(owner=True)).timezone == "Europe/Berlin"


def test_no_token_is_dev_owner_and_dev_user_override(monkeypatch):
    assert users.resolve_token(None).user_id == "owner"
    add_user("dev")
    monkeypatch.setenv("LIFEDB_DEV_USER", "dev")
    assert users.resolve_token(None).user_id == "dev"


def test_unknown_user_is_a_clean_error():
    with pytest.raises(users.UserError, match="no life-db account"):
        users.resolve_token(token("user_nobody"))


def test_disabled_user_rejected_and_cache_cut_off():
    add_user("a")
    assert users.resolve_token(token("user_a")).user_id == "a"
    users.update_record("a", status="disabled")  # invalidates the cache, as the admin script does
    with pytest.raises(users.UserError, match="disabled"):
        users.resolve_token(token("user_a"))


def test_invited_record_binds_on_first_sign_in_by_email():
    add_user("b", workos_user_id=None, status="invited")
    ctx = users.resolve_token(token("user_new", email="B@example.com"))
    assert ctx.user_id == "b" and ctx.status == "active"
    assert users.find_by_workos_id("user_new")["id"] == "b"


def test_invited_without_matching_email_is_rejected():
    add_user("b", workos_user_id=None, status="invited")
    with pytest.raises(users.UserError):
        users.resolve_token(token("user_new", email="other@example.com"))


def test_unverified_email_cannot_bind_an_invited_record():
    add_user("b", workos_user_id=None, status="invited")
    with pytest.raises(users.UserError):
        users.resolve_token(token("user_new", email="b@example.com", verified=False))
    assert users.find_by_workos_id("user_new") is None


# --- isolation, tool by tool --------------------------------------------------


def test_documents_and_collections_are_isolated(tools):
    add_user("a")
    add_user("b")
    fields = {"title": {"type": "string", "required": True}}
    tools.as_("user_a")("create_collection", collection="tasks", fields=fields)
    tools.as_("user_b")("create_collection", collection="tasks", fields=fields)  # same name, no clash
    a_doc = tools.as_("user_a")("upsert_document", collection="tasks", data={"title": "A secret"})
    tools.as_("user_b")("upsert_document", collection="tasks", data={"title": "B thing"})

    assert [d["title"] for d in tools.as_("user_a")("query_documents", collection="tasks")] == ["A secret"]
    assert [d["title"] for d in tools.as_("user_b")("query_documents", collection="tasks")] == ["B thing"]
    with pytest.raises(ValueError, match="no document"):
        tools.as_("user_b")("get_document", collection="tasks", id=a_doc["id"])
    with pytest.raises(ValueError, match="no document"):
        tools.as_("user_b")("delete_document", collection="tasks", id=a_doc["id"])

    tools.as_("user_a")("create_collection", collection="only_a", fields=fields)
    assert [c["collection"] for c in tools.as_("user_b")("list_collections")] == ["tasks"]
    with pytest.raises(ValueError, match="no schema"):
        tools.as_("user_b")("get_schema", collection="only_a")
    with pytest.raises(ValueError, match="no schema"):
        tools.as_("user_b")("update_instructions", collection="only_a", instructions="pwn")
    with pytest.raises(ValueError, match="no schema"):
        tools.as_("user_b")("delete_collection", collection="only_a", confirm=True)
    assert "only_a" in [c["collection"] for c in tools.as_("user_a")("list_collections")]


def _doc_with_attachments(tools, monkeypatch, blobs_present=True):
    """User a's `tasks` doc carrying two attachments; blob deletion is stubbed (and recorded)."""
    from azure.core.exceptions import ResourceNotFoundError

    a = add_user("a")
    tools.as_("user_a")("create_collection", collection="tasks", fields={"title": {"type": "string", "required": True}})
    doc = tools.as_("user_a")("upsert_document", collection="tasks", data={"title": "t"})
    for n in ("one", "two"):
        storage.record_attachment(
            a, "tasks", doc["id"],
            {"id": n, "filename": f"{n}.txt", "size": 5, "blob_name": f"tasks/{doc['id']}/{n}-{n}.txt"},
        )
    deleted = []

    def delete_blob(name):
        if not blobs_present:
            raise ResourceNotFoundError("gone")
        deleted.append(name)

    monkeypatch.setattr(storage, "_get_container_client", lambda user: SimpleNamespace(delete_blob=delete_blob))
    return doc["id"], deleted


def test_delete_document_refuses_while_attachments_remain_and_says_how_to_proceed(tools, monkeypatch):
    doc_id, deleted = _doc_with_attachments(tools, monkeypatch)
    with pytest.raises(ValueError) as e:
        tools.as_("user_a")("delete_document", collection="tasks", id=doc_id)
    msg = str(e.value)
    assert "2 attachment(s)" in msg and "one (one.txt, 5 bytes)" in msg and "two (two.txt, 5 bytes)" in msg
    assert "delete_attachment" in msg and f"doc_id='{doc_id}'" in msg and "delete_document again" in msg
    assert deleted == []
    tools.as_("user_a")("get_document", collection="tasks", id=doc_id)  # still there

    tools.as_("user_a")("delete_attachment", collection="tasks", doc_id=doc_id, attachment_id="one")
    with pytest.raises(ValueError, match="1 attachment"):
        tools.as_("user_a")("delete_document", collection="tasks", id=doc_id)
    tools.as_("user_a")("delete_attachment", collection="tasks", doc_id=doc_id, attachment_id="two")
    assert tools.as_("user_a")("delete_document", collection="tasks", id=doc_id) == {"deleted": doc_id}
    assert len(deleted) == 2
    with pytest.raises(ValueError, match="no document"):
        tools.as_("user_a")("get_document", collection="tasks", id=doc_id)


def test_delete_collection_refuses_with_a_bounded_message_while_attachments_remain(tools, monkeypatch):
    a = add_user("a")
    tools.as_("user_a")("create_collection", collection="tasks", fields={"title": {"type": "string", "required": True}})
    ids = []
    for i in range(12):
        d = tools.as_("user_a")("upsert_document", collection="tasks", data={"title": f"t{i}"})
        ids.append(d["id"])
        for n in range(3):
            storage.record_attachment(
                a, "tasks", d["id"],
                {"id": f"att{n}", "filename": f"long-name-{i}-{n}.txt", "size": 5, "blob_name": f"tasks/{d['id']}/att{n}"},
            )
    tools.as_("user_a")("upsert_document", collection="tasks", data={"title": "plain"})
    dropped = []
    monkeypatch.setattr(cosmos, "delete_collection_container", lambda user, c: dropped.append(c))

    with pytest.raises(ValueError) as e:
        tools.as_("user_a")("delete_collection", collection="tasks", confirm=True)
    msg = str(e.value)
    assert "12 document(s) with attachments" in msg and "delete_attachment" in msg and "delete_collection again" in msg
    assert msg.count("'") < 40 and "long-name" not in msg and "att0" not in msg  # ids sampled, no attachment records
    assert sum(1 for i in ids if f"'{i}'" in msg) == 5 and msg.count(", ...") == 1
    assert dropped == []  # refused before anything was removed, and before the confirm gate
    with pytest.raises(ValueError, match="with attachments"):
        tools.as_("user_a")("delete_collection", collection="tasks")


def test_delete_collection_proceeds_once_attachments_are_gone(tools, monkeypatch):
    doc_id, deleted = _doc_with_attachments(tools, monkeypatch)
    dropped = []
    monkeypatch.setattr(cosmos, "delete_collection_container", lambda user, c: dropped.append(c))
    with pytest.raises(ValueError, match="1 document"):
        tools.as_("user_a")("delete_collection", collection="tasks", confirm=True)
    for n in ("one", "two"):
        tools.as_("user_a")("delete_attachment", collection="tasks", doc_id=doc_id, attachment_id=n)
    with pytest.raises(ValueError, match="confirm=True"):
        tools.as_("user_a")("delete_collection", collection="tasks")
    assert tools.as_("user_a")("delete_collection", collection="tasks", confirm=True) == {"deleted_collection": "tasks"}
    assert dropped == ["tasks"]


def test_delete_document_without_attachments_still_works(tools):
    add_user("a")
    tools.as_("user_a")("create_collection", collection="tasks", fields={"title": {"type": "string", "required": True}})
    doc = tools.as_("user_a")("upsert_document", collection="tasks", data={"title": "t"})
    assert tools.as_("user_a")("delete_document", collection="tasks", id=doc["id"]) == {"deleted": doc["id"]}


def test_delete_attachment_unblocks_the_document_even_if_the_blob_is_already_gone(tools, monkeypatch):
    doc_id, _ = _doc_with_attachments(tools, monkeypatch, blobs_present=False)
    for n in ("one", "two"):
        tools.as_("user_a")("delete_attachment", collection="tasks", doc_id=doc_id, attachment_id=n)
    assert tools.as_("user_a")("delete_document", collection="tasks", id=doc_id) == {"deleted": doc_id}


def test_delete_document_loses_the_race_against_a_concurrent_attachment(tools, monkeypatch):
    """An upload finalized between the attachment check and the delete must not be orphaned."""
    from tools import documents

    add_user("a")
    tools.as_("user_a")("create_collection", collection="tasks", fields={"title": {"type": "string", "required": True}})
    doc = tools.as_("user_a")("upsert_document", collection="tasks", data={"title": "t"})
    real = cosmos.get_or_create_collection_container
    raced = []

    class Racing:
        def __init__(self, inner):
            self.inner = inner

        def read_item(self, item, partition_key):
            result = self.inner.read_item(item, partition_key)
            if not raced:  # a concurrent finalize_upload lands right after our first read
                raced.append(1)
                storage.record_attachment(users.load_user("a"), "tasks", item, {"id": "late", "filename": "late.txt"})
            return result

        def __getattr__(self, name):
            return getattr(self.inner, name)

    monkeypatch.setattr(documents.cosmos_service, "get_or_create_collection_container",
                        lambda u, c: Racing(real(u, c)))
    with pytest.raises(ValueError, match="modified while deleting"):
        tools.as_("user_a")("delete_document", collection="tasks", id=doc["id"])
    # the retry sees the new attachment and refuses cleanly
    with pytest.raises(ValueError, match="1 attachment"):
        tools.as_("user_a")("delete_document", collection="tasks", id=doc["id"])


def test_search_and_notification_containers_are_per_user():
    a, b = add_user("a"), add_user("b")
    assert cosmos.get_search_index_container(a).key != cosmos.get_search_index_container(b).key
    assert cosmos.get_notifications_container(a).key != cosmos.get_notifications_container(b).key
    cosmos.get_search_index_container(a).upsert_item({"id": "x", "collection": "c", "snippet": "s"})
    assert cosmos.get_search_index_container(b).read_all_items() == []


def test_notifications_isolated_and_routed_to_own_chat(monkeypatch):
    a, b = add_user("a"), add_user("b", telegram_chat_id="chat-b")
    sent = []
    monkeypatch.setattr(notifications.telegram_service, "send_message", lambda chat, text: sent.append((chat, text)))
    monkeypatch.setattr(notifications.servicebus_service, "schedule_wakeup", lambda uid, nid, due: 1)
    na = notifications.create_notification(a, "2030-01-01T00:00:00+00:00", "for a")
    nb = notifications.create_notification(b, "2030-01-01T00:00:00+00:00", "for b")

    assert [n["id"] for n in notifications.list_notifications(a)] == [na["id"]]
    with pytest.raises(ValueError, match="no notification"):
        notifications.cancel(b, na["id"])

    notifications.handle_wakeup("b", nb["id"])
    notifications.handle_wakeup("a", na["id"])
    assert sorted(sent) == [("chat-a", "for a"), ("chat-b", "for b")]
    assert [n["status"] for n in notifications.list_notifications(a)] == ["sent"]


def test_wakeup_for_wrong_user_cannot_see_other_notification(monkeypatch):
    a, b = add_user("a"), add_user("b")
    monkeypatch.setattr(notifications.servicebus_service, "schedule_wakeup", lambda *a: 1)
    na = notifications.create_notification(a, "2030-01-01T00:00:00+00:00", "x")
    with pytest.raises(ValueError, match="no notification"):
        notifications.handle_wakeup("b", na["id"])


def test_legacy_wakeup_without_user_id_goes_to_owner(monkeypatch):
    owner = users.owner_from_env()
    fakes.make_user_db(ACCOUNT, "owner-db")
    sent = []
    monkeypatch.setattr(notifications.telegram_service, "send_message", lambda chat, text: sent.append(chat))
    monkeypatch.setattr(notifications.servicebus_service, "schedule_wakeup", lambda *a: 1)
    n = notifications.create_notification(owner, "2030-01-01T00:00:00+00:00", "old")
    notifications.handle_wakeup(None, n["id"])
    assert sent == ["owner-chat"]


def test_wakeup_for_disabled_user_is_dropped(monkeypatch):
    a = add_user("a")
    monkeypatch.setattr(notifications.servicebus_service, "schedule_wakeup", lambda *a: 1)
    n = notifications.create_notification(a, "2030-01-01T00:00:00+00:00", "x")
    users.update_record("a", status="disabled")
    assert notifications.handle_wakeup("a", n["id"])["action"].startswith("skipped")


def test_no_telegram_marks_undeliverable(monkeypatch):
    a = add_user("a")
    monkeypatch.setattr(notifications.servicebus_service, "schedule_wakeup", lambda *a_: 1)
    n = notifications.create_notification(a, "2030-01-01T00:00:00+00:00", "x")
    users.update_record("a", telegram_chat_id=None)
    users.invalidate()
    result = notifications.handle_wakeup("a", n["id"])
    assert result["status"] == "undeliverable"
    assert notifications.list_notifications(users.load_user("a"), "undeliverable")


def test_schedule_requires_timezone_and_telegram_with_agent_readable_errors():
    no_tz = add_user("a", timezone=None)
    with pytest.raises(ValueError, match="update_profile"):
        notifications.create_notification(no_tz, "2030-01-01T00:00:00+00:00", "x")
    no_chat = add_user("b", telegram_chat_id=None)
    with pytest.raises(ValueError, match="link_telegram"):
        notifications.create_notification(no_chat, "2030-01-01T00:00:00+00:00", "x")


# --- whoami ----------------------------------------------------------------------


def test_whoami_is_owner_only(tools, monkeypatch):
    add_user("a")
    with pytest.raises(users.UserError, match="restricted to the account owner"):
        tools.as_("user_a")("whoami")
    monkeypatch.setattr(users, "get_access_token", lambda: token("user_new", email="new@example.com"))
    with pytest.raises(users.UserError, match="no life-db account"):  # unresolved callers learn nothing more
        tools("whoami")


def test_whoami_for_an_owner_role_user_flags_missing_email(tools):
    add_user("a", roles=["owner"])
    r = tools.as_("user_a")("whoami")
    assert r["resolved_user"] == {"user_id": "a", "email": "a@example.com", "roles": ["owner"]}
    assert r["auth"] == "oauth access token" and r["email_claim_present"] is False and r["claim_names"] == ["sub"]


def test_whoami_static_token_is_the_owner(tools, monkeypatch):
    monkeypatch.setattr(users, "get_access_token", lambda: token(owner=True))
    r = tools("whoami")
    assert r["auth"] == "static token (owner)" and r["resolved_user"]["user_id"] == "owner"


# --- attachments ---------------------------------------------------------------


@pytest.mark.parametrize("name", ["_schemas", "_search_index", "_notifications", "taskz_typo"])
def test_attachment_tools_reject_system_and_unknown_collections(name):
    a = add_user("a")
    before = list(fakes.CREATED)
    calls = [
        lambda: storage.create_upload(a, name, "x", "f.txt"),
        lambda: storage.finalize_upload(a, name, "x", "att"),
        lambda: storage.upload_text_attachment(a, name, "x", "f.txt", "hi"),
        lambda: storage.get_download_urls(a, name, "x", ["att"]),
        lambda: storage.list_attachments(a, name, "x"),
        lambda: storage.get_attachment_link(a, name, "x", "att"),
        lambda: storage.delete_attachment(a, name, "x", "att"),
    ]
    for call in calls:
        with pytest.raises(ValueError):
            call()
    assert fakes.CREATED == before  # no container created, and _schemas untouched
    assert fakes.STORE[(fakes.endpoint(ACCOUNT), "u-a", "_schemas")] == {}


def test_sas_uses_callers_container_and_download_expiry_is_capped(monkeypatch):
    a = add_user("a")
    fakes.STORE[(fakes.endpoint(ACCOUNT), "u-a", "_schemas")]["notes"] = {"id": "notes", "collectionName": "notes"}
    fakes.STORE[(fakes.endpoint(ACCOUNT), "u-a", "notes")] = {
        "d1": {
            "id": "d1",
            "attachments": [{"id": "att", "filename": "f.txt", "blob_name": "notes/d1/att-f.txt"}],
        }
    }
    seen = []

    def fake_sas(container_name, blob_name, permission, expiry_minutes, content_disposition=None):
        seen.append((container_name, expiry_minutes))
        return "https://x/y?sas", datetime.now(timezone.utc)

    monkeypatch.setattr(storage, "sas_url", fake_sas)
    storage.get_download_urls(a, "notes", "d1", ["att"], expiry_minutes=100000)
    storage.get_attachment_link(a, "notes", "d1", "att", expiry_minutes=100000)
    assert seen == [("u-a", storage.MAX_DOWNLOAD_MINUTES)] * 2


def test_sas_url_names_the_container(monkeypatch):
    client = MagicMock()
    client.account_name = "acct"
    client.url = "https://acct.blob.core.windows.net/"
    client.credential = SimpleNamespace(account_key="a2V5" * 11)
    monkeypatch.setattr(storage, "_get_service_client", lambda: client)
    from azure.storage.blob import BlobSasPermissions

    url, _ = storage.sas_url("u-a", "c/d/f", BlobSasPermissions(read=True), 5)
    assert url.startswith("https://acct.blob.core.windows.net/u-a/c/d/f?")


# --- profile, time, telegram ----------------------------------------------------


def test_get_current_time_without_timezone_tells_agent_what_to_do(tools):
    add_user("a", timezone=None)
    with pytest.raises(ValueError, match="update_profile"):
        tools.as_("user_a")("get_current_time")


def test_update_profile_validates_iana_and_persists(tools):
    add_user("a", timezone=None)
    with pytest.raises(ValueError, match="IANA"):
        tools.as_("user_a")("update_profile", timezone="Mars/Olympus")
    assert tools.as_("user_a")("update_profile", timezone="Europe/Berlin")["timezone"] == "Europe/Berlin"
    assert tools.as_("user_a")("get_current_time")["timezone"] == "Europe/Berlin"


def test_link_telegram_code_is_single_use_and_expires(tools, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_USERNAME", "lifedb_bot")
    add_user("a", telegram_chat_id=None)
    result = tools.as_("user_a")("link_telegram")
    assert result["link"] == f"https://t.me/lifedb_bot?start={result['code']}"
    stored = fakes.STORE[(fakes.endpoint(ACCOUNT), "control", "users")]["a"]
    assert result["code"] not in str(stored)  # only a hash is stored

    assert telegram_link.redeem(result["code"], "555") == "a"
    assert users.get_record("a")["telegram_chat_id"] == "555"
    assert telegram_link.redeem(result["code"], "666") is None  # single use

    code, _ = telegram_link.issue_code("a")
    users.update_record("a", telegram_link={"hash": telegram_link._hash(code), "expires_at": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()})
    assert telegram_link.redeem(code, "777") is None
    assert users.get_record("a")["telegram_chat_id"] == "555"


def test_rate_limiter():
    limiter = telegram_link.RateLimiter(limit=2, window_seconds=60)
    assert [limiter.allow() for _ in range(3)] == [True, True, False]


# --- capacity and provisioning ----------------------------------------------------


def test_create_collection_refuses_at_capacity(tools, monkeypatch):
    add_user("a")
    monkeypatch.setattr(cosmos, "count_account_resources", lambda user: cosmos.ACCOUNT_RESOURCE_LIMIT)
    with pytest.raises(ValueError, match="no more collections"):
        tools.as_("user_a")("create_collection", collection="x", fields={"t": {"type": "string"}})


def test_count_account_resources_counts_databases_plus_containers():
    add_user("a")
    add_user("b")
    real = cosmos.count_account_resources
    # 3 system containers + 1 database, twice, plus the control database and its container
    assert real(users.load_user("a")) == 2 * (1 + 3) + 2


def test_pick_shared_account_respects_ceiling():
    recs = [record("a"), record("b", cosmos_account="other", cosmos_endpoint="https://other")]
    assert provisioning.pick_shared_account(recs, {ACCOUNT: 10, "other": 10})["cosmos_account"] == ACCOUNT
    assert provisioning.pick_shared_account(recs, {ACCOUNT: 250, "other": 10})["cosmos_account"] == "other"
    assert provisioning.pick_shared_account(recs, {ACCOUNT: 246, "other": 10})["cosmos_account"] == ACCOUNT
    assert provisioning.pick_shared_account(recs, {ACCOUNT: 247, "other": 10})["cosmos_account"] == "other"
    assert provisioning.pick_shared_account(recs, {ACCOUNT: 250, "other": 251}) is None


def test_system_containers_match_infra():
    by_name = {c.resource.id: c.resource for c in provisioning._system_containers()}
    assert by_name["_schemas"].partition_key.paths == ["/collectionName"]
    assert by_name["_notifications"].partition_key.paths == ["/status"]
    assert by_name["_search_index"].partition_key.paths == ["/collection"]
    assert by_name["_search_index"].vector_embedding_policy.vector_embeddings[0].dimensions == 1536


def test_owner_still_resolves_when_control_database_does_not_exist_yet():
    # Prod safety: the app can be deployed with CONTROL_DATABASE_NAME set before infra/14 has run.
    del fakes.STORE[(fakes.endpoint(ACCOUNT), "control", "users")]
    ctx = users.resolve_token(token(owner=True))
    assert ctx.user_id == "owner" and ctx.database == "owner-db"


# --- owner role -----------------------------------------------------------------


def test_roles_come_from_the_record_and_default_to_none():
    assert not add_user("a").is_owner
    assert add_user("b", roles=["owner"]).is_owner


def test_pre_roles_owner_record_still_counts_as_owner():
    # The record written before roles existed has the id 'owner' and no roles field.
    assert users.context_from_record(record("owner")).is_owner
    assert not users.context_from_record(record("someone")).is_owner


def test_static_token_acts_as_whoever_holds_the_owner_role():
    add_user("zz", roles=["owner"], database="the-real-db")
    ctx = users.resolve_token(token(owner=True))
    assert ctx.user_id == "zz" and ctx.database == "the-real-db"
    assert users.resolve_token(None).user_id == "zz"  # local dev with no token too


def test_queued_messages_for_the_legacy_owner_id_still_find_the_owner():
    add_user("zz", roles=["owner"])
    assert users.load_user("owner").user_id == "zz"


ADMIN_TOOLS = {"list_users", "add_user", "disable_user", "enable_user", "delete_user", "whoami"}


def test_admin_tools_are_listed_only_for_the_owner(tools):
    add_user("a")
    add_user("o", roles=["owner"])
    assert not (ADMIN_TOOLS & tools.as_("user_a").visible())
    assert ADMIN_TOOLS <= tools.as_("user_o").visible()
    assert {"export_my_data", "list_my_exports", "get_profile"} <= tools.as_("user_a").visible()


@pytest.mark.parametrize(
    "name,args",
    [
        ("whoami", {}),
        ("list_users", {}),
        ("add_user", {"email": "x@example.com"}),
        ("disable_user", {"email": "x@example.com"}),
        ("enable_user", {"email": "x@example.com"}),
        ("delete_user", {"email": "x@example.com", "confirm_email": "x@example.com"}),
    ],
)
def test_admin_tools_refuse_a_non_owner_even_when_called_directly(tools, name, args):
    add_user("a")
    with pytest.raises(users.UserError, match="restricted to the account owner"):
        tools.as_("user_a")(name, **args)


# --- user lifecycle (owner tools) -------------------------------------------------


class FakeWorkOS:
    def __init__(self):
        self.calls = []
        self.existing = {}

    def __call__(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs.get("json") or kwargs.get("params")))
        if method == "GET" and path == "/user_management/users":
            email = kwargs["params"]["email"]
            return {"data": [{"id": self.existing[email]}] if email in self.existing else []}
        if method == "POST" and path == "/user_management/users":
            return {"id": "user_new"}
        if method == "GET" and path.endswith("/sessions"):
            return {"data": [{"id": "s1"}, {"id": "s2"}]}
        if method == "GET":
            return {"last_sign_in_at": "2026-12-01T00:00:00Z"}
        return {}

    def did(self, method, path):
        return [c for c in self.calls if c[0] == method and c[1] == path]


@pytest.fixture
def admin(monkeypatch):
    from services import user_admin

    workos = FakeWorkOS()
    monkeypatch.setattr(user_admin, "_workos", workos)
    provisioned, dropped = [], []
    monkeypatch.setattr(provisioning, "provision_user", lambda rec: provisioned.append(rec["id"]))
    monkeypatch.setattr(provisioning, "deprovision_user", lambda rec: dropped.append(rec["id"]))
    monkeypatch.setattr(cosmos, "count_account_resources", lambda ctx: 40)
    add_user("o", roles=["owner"])
    return SimpleNamespace(workos=workos, provisioned=provisioned, dropped=dropped, mod=user_admin)


def test_add_user_creates_a_verified_account_and_a_plain_record(tools, admin):
    r = tools.as_("user_o")("add_user", email="  New@Example.com ")
    assert r["email"] == "new@example.com" and r["status"] == "active" and r["roles"] == []
    assert "new@example.com" in r["onboarding"] and "/mcp" in r["onboarding"]
    assert admin.workos.did("POST", "/user_management/users")[0][2] == {"email": "new@example.com", "email_verified": True}
    rec = users.get_record(r["user_id"])
    assert rec["workos_user_id"] == "user_new" and rec["roles"] == [] and rec["database"] == f"u-{r['user_id']}"
    assert admin.provisioned == [r["user_id"]]


def test_add_user_can_send_an_invitation_instead(tools, admin):
    r = tools.as_("user_o")("add_user", email="inv@example.com", send_invitation=True)
    assert r["status"] == "invited" and users.get_record(r["user_id"])["workos_user_id"] is None
    assert admin.workos.did("POST", "/user_management/invitations")


def test_add_user_rejects_duplicates_and_bad_addresses(tools, admin):
    tools.as_("user_o")
    with pytest.raises(users.UserError, match="already exists"):
        tools("add_user", email="O@example.com")
    with pytest.raises(users.UserError, match="not a valid email"):
        tools("add_user", email="nope")
    assert not admin.workos.calls and not admin.provisioned


@pytest.mark.parametrize("used,ok", [(246, True), (247, False), (400, False)])
def test_add_user_stops_at_half_the_account_capacity(tools, admin, monkeypatch, used, ok):
    monkeypatch.setattr(cosmos, "count_account_resources", lambda ctx: used)
    tools.as_("user_o")
    if ok:
        tools("add_user", email="x@example.com")
        return
    with pytest.raises(users.UserError, match="no shared account has headroom") as e:
        tools("add_user", email="x@example.com")
    assert "250" in str(e.value) and f"{ACCOUNT}: {used}" in str(e.value)
    assert not admin.workos.calls and not admin.provisioned  # nothing was created


def test_a_failed_add_leaves_nothing_behind(tools, admin, monkeypatch):
    def boom(rec):
        raise RuntimeError("arm failed")

    monkeypatch.setattr(provisioning, "provision_user", boom)
    tools.as_("user_o")
    with pytest.raises(RuntimeError):
        tools("add_user", email="x@example.com")
    assert admin.workos.did("DELETE", "/user_management/users/user_new")  # the WorkOS user it made
    assert admin.dropped  # whatever was half-created
    assert users.find_by_email("x@example.com") is None


def test_an_existing_workos_user_is_reused_not_deleted_on_failure(tools, admin, monkeypatch):
    admin.workos.existing["x@example.com"] = "user_old"
    monkeypatch.setattr(provisioning, "provision_user", lambda rec: (_ for _ in ()).throw(RuntimeError("x")))
    tools.as_("user_o")
    with pytest.raises(RuntimeError):
        tools("add_user", email="x@example.com")
    assert not admin.workos.did("DELETE", "/user_management/users/user_old")


def test_list_users_shows_status_but_not_private_profile_fields(tools, admin):
    add_user("a")
    rows = tools.as_("user_o")("list_users")
    row = next(r for r in rows if r["email"] == "a@example.com")
    assert row["status"] == "active" and row["roles"] == [] and row["last_sign_in"]
    assert not {"telegram_chat_id", "timezone", "database", "blob_container"} & set(row)


def test_disable_blocks_the_user_and_revokes_sessions_and_enable_reverses(tools, admin):
    add_user("a")
    r = tools.as_("user_o")("disable_user", email="a@example.com")
    assert r["status"] == "disabled" and r["sessions_revoked"] == 2
    assert len(admin.workos.did("POST", "/user_management/sessions/revoke")) == 2
    with pytest.raises(users.UserError, match="disabled"):
        users.resolve_token(token("user_a"))
    assert tools.as_("user_o")("enable_user", email="a@example.com")["status"] == "active"
    assert users.resolve_token(token("user_a")).user_id == "a"


def test_the_owner_and_the_caller_are_protected(tools, admin):
    add_user("o2", roles=["owner"])
    tools.as_("user_o")
    for name in ("disable_user", "delete_user"):
        args = {"email": "o2@example.com"} | ({"confirm_email": "o2@example.com"} if name == "delete_user" else {})
        with pytest.raises(users.UserError, match="owner account cannot"):
            tools(name, **args)
    assert users.get_record("o2")["status"] == "active"


def test_delete_needs_a_disabled_account_and_the_typed_email(tools, admin):
    add_user("a")
    tools.as_("user_o")
    with pytest.raises(users.UserError, match="repeat the user's email"):
        tools("delete_user", email="a@example.com", confirm_email="wrong@example.com")
    with pytest.raises(users.UserError, match="disable the user first"):
        tools("delete_user", email="a@example.com", confirm_email="a@example.com")
    assert users.get_record("a") and not admin.dropped
    tools("disable_user", email="a@example.com")
    r = tools("delete_user", email="a@example.com", confirm_email="A@example.com")
    assert r["deleted"] == "a@example.com"
    assert users.get_record("a") is None and admin.dropped == ["a"]
    assert admin.workos.did("DELETE", "/user_management/users/user_a")


def test_owner_tool_results_never_carry_data_links(tools, admin):
    add_user("a")
    tools.as_("user_o")
    results = [
        tools("list_users"),
        tools("add_user", email="n@example.com"),
        tools("disable_user", email="a@example.com"),
        tools("enable_user", email="a@example.com"),
    ]
    assert "sig=" not in str(results) and "https://blob" not in str(results)


# --- user-side export ---------------------------------------------------------------


class FakeBlobContainer:
    def __init__(self):
        self.blobs: dict[str, bytes] = {}

    def list_blobs(self, name_starts_with=None):
        for name, data in sorted(self.blobs.items()):
            if name_starts_with is None or name.startswith(name_starts_with):
                yield SimpleNamespace(name=name, size=len(data), last_modified=datetime(2026, 1, 1, tzinfo=timezone.utc))

    def upload_blob(self, name, data, overwrite=False, content_settings=None):
        assert overwrite is False and name not in self.blobs
        self.blobs[name] = data.read()

    def delete_blob(self, name):
        del self.blobs[name]


@pytest.fixture
def blobs(monkeypatch):
    container = FakeBlobContainer()
    seen = {}
    monkeypatch.setattr(storage, "_get_container_client", lambda user: seen.setdefault(user.user_id, container))

    def fake_sas(container_name, blob_name, permission, minutes, content_disposition=None):
        return f"https://blob/{container_name}/{blob_name}?sig=x", datetime.now(timezone.utc) + timedelta(minutes=minutes)

    monkeypatch.setattr(storage, "sas_url", fake_sas)
    return container


def _read_zip(data: bytes):
    import io
    import json
    import zipfile

    z = zipfile.ZipFile(io.BytesIO(data))
    return z, json.loads(z.read("manifest.json"))


def test_export_zips_the_callers_own_documents_into_their_own_container(tools, blobs):
    add_user("a")
    add_user("b")
    ep = fakes.endpoint(ACCOUNT)
    fakes.STORE[(ep, "u-a", "tasks")] = {
        "t1": {"id": "t1", "title": "mine", "_rid": "r", "_etag": "e", "_ts": 1, "attachments": [{"blob_name": "tasks/t1/x"}]}
    }
    fakes.STORE[(ep, "u-a", "_search_index")] = {"v": {"id": "v", "vector": [0.1]}}
    fakes.STORE[(ep, "u-b", "tasks")] = {"t9": {"id": "t9", "title": "someone else's"}}
    blobs.blobs["tasks/t1/x"] = b"file"

    r = tools.as_("user_a")("export_my_data")

    assert r["name"].startswith("_exports/") and r["name"].endswith(".zip")
    assert r["url"].startswith("https://blob/u-a/_exports/") and r["documents"]["tasks"] == 1
    z, manifest = _read_zip(blobs.blobs[r["name"]])
    assert "someone else's" not in z.read("data/tasks.jsonl").decode()
    assert "data/_search_index.jsonl" not in z.namelist()
    line = z.read("data/tasks.jsonl").decode()
    assert "mine" in line and "_etag" not in line and "_rid" not in line
    assert [a["blob_name"] for a in manifest["attachments"]] == ["tasks/t1/x"]  # listed, not copied
    assert "file" not in "".join(z.read(n).decode(errors="ignore") for n in z.namelist() if n.startswith("data/"))


def test_export_keeps_only_the_newest_five(tools, blobs):
    add_user("a")
    for i in range(1, 8):
        blobs.blobs[f"_exports/2020010{i}T000000Z.zip"] = b"old"
    tools.as_("user_a")("export_my_data")
    names = [n for n in blobs.blobs if n.startswith("_exports/")]
    assert len(names) == 5 and "_exports/20200101T000000Z.zip" not in names


def test_list_my_exports_gives_fresh_links_newest_first(tools, blobs):
    add_user("a")
    blobs.blobs["_exports/20200101T000000Z.zip"] = b"1"
    blobs.blobs["_exports/20200202T000000Z.zip"] = b"22"
    rows = tools.as_("user_a")("list_my_exports")
    assert [r["name"] for r in rows] == ["_exports/20200202T000000Z.zip", "_exports/20200101T000000Z.zip"]
    assert all(r["url"].startswith("https://blob/u-a/") for r in rows)


def test_export_tools_take_no_target_user(tools):
    import asyncio

    for name in ("export_my_data", "list_my_exports"):
        tool = asyncio.run(tools_mcp_tool(tools, name))
        assert tool.parameters.get("properties", {}) == {}


async def tools_mcp_tool(tools, name):
    from unittest.mock import patch

    from tools import export

    from fastmcp import FastMCP

    m = FastMCP("x")
    export.register(m)
    with patch("fastmcp.server.server._get_auth_context", return_value=(True, None)):
        return await m.get_tool(name)


def test_provision_user_creates_the_database_system_containers_and_blob_container(monkeypatch):
    made = []
    monkeypatch.setattr(storage, "ensure_container", lambda name: made.append(name))
    provisioning.provision_user(record("newbie"))
    assert fakes.ARM_CALLS[0] == "create-db:u-newbie"
    assert sorted(c for c in fakes.ARM_CALLS if c.startswith("create:")) == [
        "create:_notifications", "create:_schemas", "create:_search_index",
    ]
    assert made == ["u-newbie"]
