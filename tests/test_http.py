"""HTTP-level checks of what Claude's connector requires (plan requirements 1, 2, 5, 8)."""

import fakes
import pytest
from starlette.testclient import TestClient

from services import auth, cosmos, users

BASE = "https://Life-DB.Example.com/"
CANON = "https://life-db.example.com"


@pytest.fixture
def http_env(monkeypatch):
    monkeypatch.setenv("AUTHKIT_DOMAIN", "https://test-123.authkit.app")
    monkeypatch.setenv("MCP_BASE_URL", BASE)
    monkeypatch.setenv("MCP_BEARER_TOKEN", "legacy-secret")  # no longer read by anything


def make_app():
    from fastmcp import FastMCP

    mcp = FastMCP("t", auth=auth.get_auth_provider())

    @mcp.tool
    def ping() -> str:
        return "pong"

    return mcp, mcp.http_app(path="/mcp")


def test_canonical_url():
    assert auth.canonical_url(BASE) == CANON
    assert auth.canonical_url("HTTPS://Host.com/mcp/") == "https://host.com/mcp"


def test_unauthenticated_request_gets_401_with_resource_metadata(http_env):
    _, app = make_app()
    with TestClient(app) as c:
        r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code == 401
    challenge = r.headers["www-authenticate"]
    assert challenge.startswith("Bearer") and f'resource_metadata="{CANON}/.well-known/oauth-protected-resource/mcp"' in challenge


def test_protected_resource_metadata_matches_connector_url(http_env):
    _, app = make_app()
    with TestClient(app) as c:
        r = c.get("/.well-known/oauth-protected-resource/mcp")
    assert r.status_code == 200
    body = r.json()
    assert body["resource"] == f"{CANON}/mcp"
    assert body["authorization_servers"] == ["https://test-123.authkit.app/"] or body["authorization_servers"] == [
        "https://test-123.authkit.app"
    ]


def test_resource_is_named_lifedb_in_metadata(http_env):
    _, app = make_app()
    with TestClient(app) as c:
        body = c.get("/.well-known/oauth-protected-resource/mcp").json()
    assert body["resource_name"] == "LifeDB"


def test_server_identifies_itself_as_lifedb():
    import re
    from pathlib import Path

    main = (Path(__file__).parent.parent / "server" / "main.py").read_text(encoding="utf-8")
    assert re.search(r'FastMCP\(\s*"LifeDB"', main)


def test_the_old_static_token_is_not_accepted(http_env):
    import asyncio

    provider = auth.get_auth_provider()
    assert asyncio.run(provider.verify_token("legacy-secret")) is None
    _, app = make_app()
    with TestClient(app) as c:
        r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={"Authorization": "Bearer legacy-secret"})
    assert r.status_code == 401


def test_tokens_are_bound_to_this_servers_resource_url(http_env):
    _, app = make_app()  # building the app is what binds the audience
    from fastmcp.server.auth.providers.workos import AuthKitProvider

    provider = auth.get_auth_provider()
    assert isinstance(provider, AuthKitProvider)
    provider.set_mcp_path("/mcp")
    assert provider.token_verifier.audience == f"{CANON}/mcp"
    assert provider.token_verifier.issuer == "https://test-123.authkit.app"


def test_there_is_no_auth_mode_or_static_verifier_left():
    assert not hasattr(auth, "StaticBearerTokenVerifier") and not hasattr(auth, "get_auth_mode")


def test_sign_in_settings_are_required(monkeypatch):
    monkeypatch.delenv("AUTHKIT_DOMAIN", raising=False)
    with pytest.raises(KeyError):
        auth.get_auth_provider()


# --- Telegram webhook ----------------------------------------------------------


@pytest.fixture
def webhook(monkeypatch):
    fakes.reset()
    users.invalidate()
    monkeypatch.setenv("COSMOS_ENDPOINT", fakes.endpoint("acct"))
    monkeypatch.setenv("CONTROL_DATABASE_NAME", "control")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "hook-secret")
    monkeypatch.setattr(cosmos, "get_client", lambda endpoint=None: fakes.FakeClient(endpoint))
    fakes.STORE[(fakes.endpoint("acct"), "control", "users")] = {"a": {"id": "a", "email": "a@x.com", "status": "active"}}
    import main

    sent = []
    from services import telegram

    monkeypatch.setattr(telegram, "send_message", lambda chat, text: sent.append((chat, text)))
    main._webhook_limiter = None
    return main, sent


def update(code, chat=42):
    return {"message": {"text": f"/start {code}", "chat": {"id": chat}}}


def test_webhook_rejects_wrong_secret(webhook):
    main, _ = webhook
    with TestClient(main.mcp.http_app()) as c:
        assert c.post("/telegram/webhook", json=update("x")).status_code == 403
        r = c.post("/telegram/webhook", json=update("x"), headers={"x-telegram-bot-api-secret-token": "nope"})
        assert r.status_code == 403


def test_webhook_links_chat_with_valid_code_only(webhook):
    from services import telegram_link

    main, sent = webhook
    code, _ = telegram_link.issue_code("a")
    h = {"x-telegram-bot-api-secret-token": "hook-secret"}
    with TestClient(main.mcp.http_app()) as c:
        assert c.post("/telegram/webhook", json=update("bogus"), headers=h).status_code == 200
        assert users.get_record("a").get("telegram_chat_id") is None
        assert c.post("/telegram/webhook", json=update(code, chat=99), headers=h).status_code == 200
    assert users.get_record("a")["telegram_chat_id"] == "99"
    assert [chat for chat, _ in sent] == ["42", "99"]
    assert "expired" in sent[0][1] and "Linked" in sent[1][1]


def test_webhook_is_rate_limited(webhook):
    main, _ = webhook
    h = {"x-telegram-bot-api-secret-token": "hook-secret"}
    with TestClient(main.mcp.http_app()) as c:
        codes = [c.post("/telegram/webhook", json={"message": {}}, headers=h).status_code for _ in range(32)]
    assert codes.count(429) == 2


# --- Landing page --------------------------------------------------------------


@pytest.fixture
def landing(monkeypatch):
    monkeypatch.setenv("MCP_BASE_URL", "https://Life-DB.Example.com/")
    import main

    return main


def test_landing_page_is_public_and_shows_connector_url(landing):
    with TestClient(landing.mcp.http_app()) as c:
        r = c.get("/")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert f"{CANON}/mcp" in r.text
    assert "{{CONNECTOR_URL}}" not in r.text
    assert "kon@konthecat.com" in r.text
    assert "default-src 'none'" in r.headers["content-security-policy"]


def test_landing_page_falls_back_to_request_host(landing, monkeypatch):
    monkeypatch.delenv("MCP_BASE_URL")
    with TestClient(landing.mcp.http_app(), base_url="https://host.test") as c:
        assert "https://host.test/mcp" in c.get("/").text



def test_landing_page_names_the_storage_host(landing, monkeypatch):
    monkeypatch.setenv("AZURE_STORAGE_ACCOUNT_URL", "https://acct123.blob.core.windows.net/")
    with TestClient(landing.mcp.http_app()) as c:
        text = c.get("/").text
    assert "acct123.blob.core.windows.net" in text
    assert "{{STORAGE_HOST}}" not in text


def test_landing_page_storage_host_falls_back_to_wildcard(landing, monkeypatch):
    monkeypatch.delenv("AZURE_STORAGE_ACCOUNT_URL", raising=False)
    with TestClient(landing.mcp.http_app()) as c:
        text = c.get("/").text
    assert "*.blob.core.windows.net" in text and "{{STORAGE_HOST}}" not in text
