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

    from tools import attachments, documents, notifications as ntools, profile, schema, time_tool

    mcp = FastMCP("t")
    for m in (schema, documents, ntools, profile, attachments, time_tool):
        m.register(mcp)
    current = {"token": None}
    monkeypatch.setattr(users, "get_access_token", lambda: current["token"])

    class Caller:
        def as_(self, sub):
            current["token"] = token(sub)
            users.invalidate()  # per-test: don't let the 60s cache hide a status change
            return self

        def __call__(self, name, **kwargs):
            import asyncio

            tool = asyncio.run(mcp.get_tool(name))
            return tool.fn(**kwargs)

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


def test_whoami_reports_sub_even_without_a_record(tools, monkeypatch):
    monkeypatch.setattr(users, "get_access_token", lambda: token("user_new", email="new@example.com"))
    r = tools("whoami")
    assert r["auth"] == "oauth access token" and r["sub"] == "user_new"
    assert r["email_claim_present"] is True and r["claims"]["email"] == "new@example.com"
    assert r["resolved_user"] is None and "no life-db account" in r["resolve_error"]


def test_whoami_resolves_a_known_user_and_flags_missing_email(tools):
    add_user("a")
    r = tools.as_("user_a")("whoami")
    assert r["resolved_user"] == {"user_id": "a", "email": "a@example.com"}
    assert r["email_claim_present"] is False and r["claim_names"] == ["sub"]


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
    assert provisioning.pick_shared_account(recs, {ACCOUNT: 300, "other": 10})["cosmos_account"] == "other"
    assert provisioning.pick_shared_account(recs, {ACCOUNT: 300, "other": 301}) is None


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
