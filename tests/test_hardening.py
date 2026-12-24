"""Smaller defences: secrets in errors, error masking, rate limits, record concurrency, input bounds."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import fakes
import httpx
import pytest
from azure.cosmos import exceptions as cosmos_exceptions
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from services import cosmos, notifications, telegram, user_admin, users
from services.users import UserContext
from tools.registrar import ToolRegistrar

TOKEN = "123456:SECRET-BOT-TOKEN"


# --- the Telegram bot token never reaches a caller ------------------------------------------


@pytest.fixture
def telegram_answers(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)

    def answer(status, body=None, raises=None):
        def post(url, json=None, timeout=None):
            assert TOKEN in url  # the token is in the URL, which is why errors must be cleaned
            if raises:
                raise raises
            return httpx.Response(status, json=body or {}, request=httpx.Request("POST", url))

        monkeypatch.setattr(telegram.httpx, "post", post)

    return answer


@pytest.mark.parametrize(
    "status,body",
    [
        (400, {"ok": False, "description": "Bad Request: message is too long"}),
        (403, {"ok": False, "description": "Forbidden: bot was blocked by the user"}),
        (401, {"ok": False, "description": f"Unauthorized bot{TOKEN}"}),
        (502, None),
    ],
)
def test_a_failed_send_does_not_carry_the_bot_token(telegram_answers, status, body):
    telegram_answers(status, body)
    with pytest.raises(telegram.TelegramError) as e:
        telegram.send_message("1", "hi")
    assert TOKEN not in str(e.value) and "api.telegram.org" not in str(e.value)
    assert str(status) in str(e.value)
    assert e.value.__cause__ is None and e.value.__suppress_context__


def test_a_network_failure_does_not_carry_the_bot_token(telegram_answers):
    telegram_answers(0, raises=httpx.ConnectError(f"cannot connect to https://api.telegram.org/bot{TOKEN}/sendMessage"))
    with pytest.raises(telegram.TelegramError) as e:
        telegram.send_message("1", "hi")
    assert TOKEN not in str(e.value) and "ConnectError" in str(e.value)


def test_what_send_now_and_list_notifications_return_never_includes_the_token(telegram_answers, monkeypatch):
    telegram_answers(400, {"ok": False, "description": "Bad Request: message is too long"})
    user = UserContext(user_id="a", cosmos_endpoint="", cosmos_account="", cosmos_resource_group="",
                       database="", blob_container="", telegram_chat_id="111")
    stored = []

    class Container:
        def replace_item(self, item, body, **kw):
            stored.append(body)

    monkeypatch.setattr(notifications.cosmos_service, "get_notifications_container", lambda u: Container())
    monkeypatch.setattr(notifications.servicebus_service, "schedule_wakeup", lambda *a: 1)
    result = notifications.dispatch_one(user, {"id": "n", "status": "pending", "message": "x", "attempts": 0})
    assert TOKEN not in repr(result) and TOKEN not in repr(stored)
    assert "message is too long" in result["last_error"]


# --- which errors reach the agent ------------------------------------------------------------


def test_only_caller_errors_are_turned_into_messages_for_the_agent():
    """ValueErrors (UserError, SchemaValidationError, CapacityError ...) are written for the agent and
    become ToolErrors, which FastMCP passes through even when masking. Anything else -- a Cosmos,
    ARM or storage failure, which can carry resource ids and request ids -- is left to be masked."""
    mcp = FastMCP("t", mask_error_details=True)
    reg = ToolRegistrar(mcp)
    seen = {}

    for exc in (
        ValueError("no schema for collection 'x' -- call create_collection first"),
        users.UserError("this action is restricted to the account owner"),
        cosmos.CapacityError("this storage account is full"),
        cosmos.SchemaValidationError(["unknown field 'y'"]),
        RuntimeError("https://acct.documents.azure.com/subscriptions/0000 ActivityId=abc"),
        cosmos_exceptions.CosmosHttpResponseError(status_code=400, message="Request URI: /apps/secret"),
        KeyError("_etag"),
    ):
        def fn(exc=exc):
            raise exc

        fn.__name__ = f"t_{type(exc).__name__}"
        reg.tool(fn)
        tool = asyncio.run(mcp.get_tool(fn.__name__))
        try:
            tool.fn()
        except Exception as e:  # noqa: BLE001
            seen[type(exc).__name__] = e

    for name in ("ValueError", "UserError", "CapacityError", "SchemaValidationError"):
        assert isinstance(seen[name], ToolError), name
    assert "call create_collection first" in str(seen["ValueError"])
    for name in ("RuntimeError", "CosmosHttpResponseError", "KeyError"):
        assert not isinstance(seen[name], ToolError), name  # FastMCP masks these ("Error calling tool ...")


def test_the_server_masks_error_details_and_registers_through_the_registrar():
    import main

    assert main.mcp._mask_error_details is True


# --- per-user rate limit ---------------------------------------------------------------------


def test_a_user_is_rate_limited_and_others_are_not(monkeypatch):
    import main

    middleware = main.UserLoggingMiddleware(calls_per_minute=3)
    who = {"id": "a"}
    monkeypatch.setattr(users, "current_user", lambda: SimpleNamespace(user_id=who["id"]))
    ctx = SimpleNamespace(message=SimpleNamespace(name="get_document"))

    async def next_(context):
        return "ok"

    async def run():
        results = []
        for _ in range(4):
            try:
                results.append(await middleware.on_call_tool(ctx, next_))
            except ToolError as e:
                results.append(str(e))
        who["id"] = "b"
        results.append(await middleware.on_call_tool(ctx, next_))
        return results

    results = asyncio.run(run())
    assert results[:3] == ["ok"] * 3 and "rate limit" in results[3] and results[4] == "ok"


# --- control-plane records: a user's write can't undo the owner's ---------------------------


@pytest.fixture
def control(monkeypatch):
    fakes.reset()
    users.invalidate()
    monkeypatch.setenv("COSMOS_ENDPOINT", fakes.endpoint("acct"))
    monkeypatch.setenv("CONTROL_DATABASE_NAME", "control")
    monkeypatch.setattr(cosmos, "get_client", lambda endpoint=None: fakes.FakeClient(endpoint or fakes.endpoint("acct")))
    fakes.STORE[(fakes.endpoint("acct"), "control", "users")] = {
        "a": {"id": "a", "email": "a@x.com", "status": "active", "timezone": None, "roles": []}
    }
    yield
    users.invalidate()


def test_a_stale_profile_write_cannot_re_enable_a_disabled_user(control, monkeypatch):
    """The user reads the record, the owner disables the account, the user's write lands last."""
    real_replace = fakes.FakeContainer.replace_item
    state = {"interleaved": False}

    def replace_after_the_owner_acts(self, item, body, **kwargs):
        if not state["interleaved"]:
            state["interleaved"] = True
            current = users.get_record("a")  # the owner's disable_user, landing between read and write
            current["status"] = "disabled"
            fakes.FakeContainer.replace_item = real_replace
            self.replace_item(item=item, body=current, etag=current["_etag"])
            fakes.FakeContainer.replace_item = replace_after_the_owner_acts
        return real_replace(self, item, body, **kwargs)

    monkeypatch.setattr(fakes.FakeContainer, "replace_item", replace_after_the_owner_acts)
    users.update_record("a", timezone="Europe/Berlin")  # the user's update, retried on the conflict
    record = users.get_record("a")
    assert record["status"] == "disabled" and record["timezone"] == "Europe/Berlin"


def test_a_record_that_keeps_changing_gives_up_cleanly(control, monkeypatch):
    def always_stale(self, item, body, **kwargs):
        raise cosmos_exceptions.CosmosAccessConditionFailedError(message="stale")

    monkeypatch.setattr(fakes.FakeContainer, "replace_item", always_stale)
    with pytest.raises(users.UserError, match="try again"):
        users.update_record("a", timezone="UTC")


def test_binding_an_invited_record_cannot_steal_one_that_was_just_bound(control):
    fakes.STORE[(fakes.endpoint("acct"), "control", "users")]["b"] = {
        "id": "b", "email": "b@x.com", "status": "invited", "workos_user_id": None, "roles": [],
        "cosmos_endpoint": "e", "cosmos_account": "a", "cosmos_resource_group": "r", "database": "d", "blob_container": "c",
    }
    first = users.resolve_token(SimpleNamespace(claims={"sub": "user_1", "email": "b@x.com", "email_verified": True}))
    users.invalidate()
    with pytest.raises(users.UserError, match="no life-db account"):
        users.resolve_token(SimpleNamespace(claims={"sub": "user_2", "email": "b@x.com", "email_verified": True}))
    assert first.user_id == "b" and users.get_record("b")["workos_user_id"] == "user_1"


# --- an unverified WorkOS account is never adopted ------------------------------------------


def test_an_existing_unverified_workos_account_is_refused(monkeypatch):
    calls = []

    def fake(method, path, **kw):
        calls.append((method, path))
        if method == "GET":
            return {"data": [{"id": "user_squatter", "email_verified": False}]}
        return {"id": "user_new"}

    monkeypatch.setattr(user_admin, "_workos", fake)
    with pytest.raises(users.UserError, match="not verified"):
        user_admin.workos_create_user("victim@example.com")
    assert ("POST", "/user_management/users") not in calls


# --- bounds -----------------------------------------------------------------------------------


@pytest.fixture
def a_user():
    return UserContext(user_id="a", cosmos_endpoint="e", cosmos_account="a", cosmos_resource_group="r",
                       database="d", blob_container="c", timezone="UTC", telegram_chat_id="1")


@pytest.mark.parametrize("message", ["", "x" * 4001])
def test_notification_message_length_is_bounded(a_user, message):
    due = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    with pytest.raises(ValueError, match="message must be"):
        notifications.create_notification(a_user, due, message)


@pytest.mark.parametrize("due", ["tomorrow", "", "2026-13-45", "2999-01-01T00:00:00+00:00", "9999-12-31T23:59:59+00:00"])
def test_notification_due_date_must_be_a_sane_timestamp(a_user, due):
    with pytest.raises(ValueError, match="due_at"):
        notifications.create_notification(a_user, due, "hi")


@pytest.mark.parametrize("years", [1, 5, 99])
def test_notification_due_dates_years_out_are_accepted(a_user, monkeypatch, years):
    class Container:
        def create_item(self, doc):
            pass

        def replace_item(self, item, body, **kw):
            pass

    monkeypatch.setattr(notifications.cosmos_service, "get_notifications_container", lambda u: Container())
    monkeypatch.setattr(notifications.servicebus_service, "schedule_wakeup", lambda *a: 7)
    due = (datetime.now(timezone.utc) + timedelta(days=365 * years)).isoformat()
    assert notifications.create_notification(a_user, due, "hi")["sb_sequence_number"] == 7


def test_query_and_search_limits_are_bounded(monkeypatch):
    from tools import documents, search

    mcp = FastMCP("t")
    documents.register(mcp)
    search.register(mcp)
    monkeypatch.setattr(users, "resolve_token", lambda t: SimpleNamespace(user_id="a"))
    for name, kwargs in (("query_documents", {"collection": "notes"}), ("search", {"query": "x"})):
        tool = asyncio.run(mcp.get_tool(name))
        for bad in (0, -1, 10**9):
            with pytest.raises(ValueError, match="limit must be"):
                tool.fn(limit=bad, **kwargs)


def test_download_urls_are_bounded(a_user):
    from services import storage

    with pytest.raises(ValueError, match="at most"):
        storage.get_download_urls(a_user, "notes", "d", ["a"] * (storage.MAX_DOWNLOAD_URLS + 1))
