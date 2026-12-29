"""LIFEDB_ENV decides what the server calls itself, so dev is never mistaken for production."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from services import auth, environment, telegram

SERVER = Path(__file__).parent.parent / "server"


def test_defaults_to_production(monkeypatch):
    for unset in (None, ""):
        if unset is None:
            monkeypatch.delenv("LIFEDB_ENV", raising=False)
        else:
            monkeypatch.setenv("LIFEDB_ENV", unset)
        assert environment.display_name() == "LifeDB"
        assert environment.server_instructions() is None


def test_dev_names_itself_and_warns_the_model(monkeypatch):
    monkeypatch.setenv("LIFEDB_ENV", " Dev ")
    assert environment.display_name() == "LifeDB Dev"
    assert "only when the user explicitly asks" in environment.server_instructions()
    assert auth.get_auth_provider().resource_name == "LifeDB Dev"


def test_unknown_environment_is_refused(monkeypatch):
    monkeypatch.setenv("LIFEDB_ENV", "develop")
    with pytest.raises(RuntimeError, match="LIFEDB_ENV"):
        environment.display_name()


def _start_server(env_name: str) -> subprocess.CompletedProcess:
    """Import the real entrypoint in a fresh process, as a deployment does."""
    code = (
        "import asyncio, json, main; "
        "print(main.mcp.name); print(main.mcp.instructions); print(main.ping()); "
        "tools = asyncio.run(main.mcp._local_provider.list_tools()); "
        "print(json.dumps({t.name: t.description for t in tools}))"
    )
    env = {**os.environ, "LIFEDB_ENV": env_name, "AZURE_KEY_VAULT_URL": ""}
    return subprocess.run([sys.executable, "-c", code], cwd=SERVER, env=env, capture_output=True, text=True, timeout=60)


def test_server_starts_as_dev():
    result = _start_server("dev")
    assert result.returncode == 0, result.stderr
    name, instructions, ping, tools = result.stdout.strip().splitlines()
    assert name == "LifeDB Dev" and "test data only" in instructions and ping == "LifeDB Dev says: pong"
    descriptions = json.loads(tools)
    assert {"ping", "whoami", "upsert_document", "add_user"} <= set(descriptions)
    unlabelled = [n for n, d in descriptions.items() if not d.startswith("[DEV] ") or len(d) < 20]
    assert unlabelled == []


def test_production_tool_descriptions_are_unchanged():
    result = _start_server("prod")
    assert result.returncode == 0, result.stderr
    descriptions = json.loads(result.stdout.strip().splitlines()[-1])
    assert len(descriptions) > 20 and not any("[DEV]" in d for d in descriptions.values())


def test_server_refuses_to_start_with_a_mistyped_environment():
    result = _start_server("devv")
    assert result.returncode != 0 and "LIFEDB_ENV" in result.stderr


@pytest.mark.parametrize(("env_name", "expected"), [("prod", "hi"), ("dev", "[DEV] hi")])
def test_telegram_messages_say_when_they_come_from_dev(monkeypatch, env_name, expected):
    monkeypatch.setenv("LIFEDB_ENV", env_name)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    sent = []

    class Ok:
        is_success = True

    monkeypatch.setattr(telegram.httpx, "post", lambda url, json, timeout: sent.append(json["text"]) or Ok())
    telegram.send_message("1", "hi")
    assert sent == [expected]


@pytest.mark.parametrize(("env_name", "is_dev"), [("prod", False), ("dev", True)])
def test_landing_page_banner(monkeypatch, env_name, is_dev):
    import main

    monkeypatch.setenv("LIFEDB_ENV", env_name)
    with TestClient(main.mcp.http_app()) as c:
        text = c.get("/").text
    assert "{{" not in text
    assert ("Development instance" in text) is is_dev
    assert ("<code>LifeDB Dev</code>" in text) is is_dev
