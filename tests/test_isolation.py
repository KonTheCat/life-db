"""Tenant isolation through the real azure-cosmos SDK.

The in-memory fakes used elsewhere replace the SDK, so they cannot see what actually goes over
the wire. These tests run the real SDK against a local gateway that routes on the path it
receives (tests/fake_cosmos_http.py) and assert that nothing a caller supplies -- collection
names, document ids, attachment ids -- can make a request leave the caller's own database.

History: `collection="../../../../../dbs/<other>/colls/<c>"` and `id="../../../../../dbs"` used to
resolve, through the SDK's unquoted "/" and the HTTP stack's dot-segment collapsing, to another
user's container and to the account's database list.
"""

import asyncio
import json
from unittest.mock import patch

import fake_cosmos_http as gateway
import pytest
from azure.cosmos import CosmosClient
from fastmcp import FastMCP

from services import cosmos, storage, users
from services.users import UserContext
from tools import attachments, documents, schema, search

ATTACKER_DB = "u-aaaa"
ESC = "../" * 5  # from /dbs/<db>/colls/<c>/docs/ this reaches the account root
VICTIM_CONTAINER = ESC + "dbs/u-bbbb/colls/medical"
CONTROL_CONTAINER = ESC + "dbs/lifedb-control/colls/users"


def world():
    return {
        ATTACKER_DB: {
            "_schemas": {
                "pk": "/collectionName",
                "docs": {"notes": {"id": "notes", "collectionName": "notes", "version": 1,
                                   "fields": {"text": {"type": "string"}}, "embed_fields": [], "instructions": ""}},
            },
            "notes": {"pk": "/id", "docs": {"n1": {"id": "n1", "text": "mine", "attachments": []}}},
        },
        "u-bbbb": {
            "_schemas": {"pk": "/collectionName", "docs": {}},
            "medical": {"pk": "/id", "docs": {
                "m1": {"id": "m1", "diagnosis": "VICTIM", "attachments": [], "_etag": "e1"},
                "m2": {"id": "m2", "diagnosis": "VICTIM", "attachments": [], "_etag": "e2"},
            }},
        },
        "lifedb-control": {"users": {"pk": "/id", "docs": {"x": {"id": "x", "email": "someone@example.com"}}}},
    }


@pytest.fixture(scope="module")
def gateway_and_client():
    server, endpoint = gateway.start()
    yield endpoint, CosmosClient(endpoint, credential=gateway.KEY)
    server.shutdown()


@pytest.fixture(scope="module")
def tool_functions():
    """The real tool functions, looked up once (building them is the slow, loop-heavy part)."""
    mcp = FastMCP("t")
    for module in (schema, documents, search, attachments):
        module.register(mcp)

    async def lookup():
        names = [t.name for t in await mcp.list_tools()]
        return {name: await mcp.get_tool(name) for name in names}

    with patch("fastmcp.server.server._get_auth_context", return_value=(True, None)):
        tools = asyncio.run(lookup())
    return {name: tool.fn for name, tool in tools.items()}


@pytest.fixture
def sdk(gateway_and_client, tool_functions, monkeypatch):
    endpoint, client = gateway_and_client
    gateway.reset(world())
    cosmos._container_cache.clear()
    monkeypatch.setattr(cosmos, "get_client", lambda endpoint_=None: client)
    user = UserContext(
        user_id="a", cosmos_endpoint=endpoint, cosmos_account="acct", cosmos_resource_group="rg",
        database=ATTACKER_DB, blob_container="u-a", timezone="UTC", roles=(),
    )
    monkeypatch.setattr(users, "resolve_token", lambda token: user)

    def call(name, **kwargs):
        return tool_functions[name](**kwargs)

    call.user = user
    call.client = client
    yield call
    cosmos._container_cache.clear()


def outside_the_callers_database():
    """Requests that reached anything but the account root (SDK start-up) or the caller's own database."""
    return [
        (m, p) for m, p, _ in gateway.LOG if p != "/" and not p.startswith(f"/dbs/{ATTACKER_DB}/colls/")
    ]


def victim_data():
    return json.dumps(gateway.DATA["u-bbbb"], sort_keys=True), json.dumps(gateway.DATA["lifedb-control"], sort_keys=True)


def test_harness_would_see_an_escape(sdk):
    """Guard against a blind harness: the same escape through the raw SDK is visible in the log."""
    container = sdk.client.get_database_client(ATTACKER_DB).get_container_client("notes")
    listing = container.read_item(item=ESC + "dbs", partition_key="x")
    assert [d["id"] for d in listing["Databases"]] == [ATTACKER_DB, "u-bbbb", "lifedb-control"]
    assert outside_the_callers_database() == [("GET", "/dbs/")]


def test_normal_use_works_through_the_real_sdk(sdk):
    assert sdk("get_schema", collection="notes")["collectionName"] == "notes"
    assert sdk("get_document", collection="notes", id="n1")["text"] == "mine"
    assert [d["id"] for d in sdk("query_documents", collection="notes")] == ["n1"]
    assert outside_the_callers_database() == []


@pytest.mark.parametrize(
    "bad_collection",
    [
        VICTIM_CONTAINER,
        CONTROL_CONTAINER,
        "../u-bbbb/colls/medical",
        "notes/../../../u-bbbb/colls/medical",
        "notes/docs/n1",
        "..",
        ".",
        "no%2fslash",
        "notes?x=1",
        "notes#frag",
        "notes\\x",
        "notes ",
        "",
        "a" * 64,
        "_schemas",
    ],
)
@pytest.mark.parametrize(
    "tool,extra",
    [
        ("get_schema", {}),
        ("query_documents", {}),
        ("get_document", {"id": "m1"}),
        ("upsert_document", {"data": {"text": "x"}}),
        ("delete_document", {"id": "m2"}),
        ("create_collection", {"fields": {"text": {"type": "string"}}}),
        ("delete_collection", {"confirm": True}),
        ("update_schema", {"fields": {"text": {"type": "string"}}}),
        ("update_instructions", {"instructions": "x"}),
        ("migrate_schema", {"mode": "apply"}),
        ("search", {"query": "x"}),
        ("reembed_collection", {}),
        ("create_upload", {"doc_id": "m1", "filename": "f.txt"}),
        ("list_attachments", {"doc_id": "m1"}),
        ("get_download_urls", {"doc_id": "m1", "attachment_ids": ["a"]}),
        ("delete_attachment", {"doc_id": "m1", "attachment_id": "a"}),
    ],
)
def test_a_crafted_collection_never_leaves_the_callers_database(sdk, tool, extra, bad_collection):
    before = victim_data()
    with pytest.raises(ValueError):
        sdk(tool, collection=bad_collection, **extra)
    assert outside_the_callers_database() == []
    assert victim_data() == before


BAD_IDS = [
    ESC + "dbs",
    ESC + "dbs/u-bbbb/colls/medical/docs/m1",
    "../../../../dbs/u-bbbb/colls",
    "..",
    "../n1",
    "a/b",
    "n1/",
    "a%2Fb",
    "a?b",
    "a#b",
    "a\\b",
    "x" * 256,
    "",
]


@pytest.mark.parametrize("bad_id", BAD_IDS)
@pytest.mark.parametrize(
    "tool,extra",
    [
        ("get_document", {"collection": "notes"}),
        ("delete_document", {"collection": "notes"}),
        ("upsert_document", {"collection": "notes", "data": {"text": "x"}}),
        ("create_upload", {"collection": "notes", "filename": "f.txt"}),
        ("list_attachments", {"collection": "notes"}),
        ("upload_text_attachment", {"collection": "notes", "filename": "f.txt", "text": "hi"}),
    ],
)
def test_a_crafted_document_id_never_leaves_the_callers_database(sdk, tool, extra, bad_id):
    before = victim_data()
    key = "id" if tool in ("get_document", "delete_document", "upsert_document") else "doc_id"
    with pytest.raises(ValueError):
        sdk(tool, **{key: bad_id}, **extra)
    assert outside_the_callers_database() == []
    assert victim_data() == before


@pytest.mark.parametrize("bad", ["../x", "a/b", "a b", "", "x" * 65, "a%2e%2e", "a?b"])
def test_a_crafted_attachment_id_is_refused_before_any_request(sdk, bad):
    for tool, extra in (
        ("finalize_upload", {}),
        ("get_attachment_link", {}),
        ("delete_attachment", {}),
    ):
        with pytest.raises(ValueError):
            sdk(tool, collection="notes", doc_id="n1", attachment_id=bad, **extra)
    with pytest.raises(ValueError):
        sdk("get_download_urls", collection="notes", doc_id="n1", attachment_ids=[bad])
    assert gateway.LOG == [] or outside_the_callers_database() == []


def test_a_schema_lookup_must_return_that_collections_schema(sdk, monkeypatch):
    """Even if some path resolved to the wrong resource, it is not accepted as the schema."""

    class Wrong:
        def read_item(self, item, partition_key):
            return {"id": "medical", "partitionKey": {"paths": ["/id"]}}  # container metadata, not a schema

    monkeypatch.setattr(cosmos, "get_schemas_container", lambda user: Wrong())
    with pytest.raises(ValueError, match="no schema"):
        cosmos.get_schema_doc(sdk.user, "notes")


@pytest.mark.parametrize("name", ["notes", "konthecatllc_clients", "A", "a-b_c9", "x" * 63])
def test_ordinary_collection_names_are_accepted(name):
    assert cosmos.validate_collection_name(name) == name


@pytest.mark.parametrize("doc_id", ["n1", "2026-12-24", "9f1c2d3e-aaaa-bbbb-cccc-0123456789ab", "a.b", "with space", "ünïcode", "a@b+c=d:e", "x" * 255])
def test_ordinary_document_ids_are_accepted(doc_id):
    assert cosmos.validate_doc_id(doc_id) == doc_id
