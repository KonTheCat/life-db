import re
import uuid
from datetime import datetime, timezone
from typing import Any

from azure.core import MatchConditions
from azure.cosmos import exceptions
from fastmcp import FastMCP

from services import cosmos as cosmos_service
from services import embeddings as embeddings_service
from services.cosmos import validate_against_schema
from services.users import current_user

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_OPERATORS = {"eq", "gt", "lt", "in", "contains"}


def _validate_identifier(name: str) -> None:
    if not _IDENTIFIER.match(name):
        raise ValueError(f"invalid field name '{name}'")


def _build_select_clause(fields: list[str] | None) -> str:
    if not fields:
        return "SELECT *"
    names = ["id"] + [f for f in fields if f != "id"]
    for name in names:
        _validate_identifier(name)
    return "SELECT " + ", ".join(f"c.{name}" for name in names)


def _build_where_clause(filters: dict[str, dict] | None) -> tuple[str, list[dict]]:
    if not filters:
        return "", []
    clauses = []
    params = []
    for i, (field, cond) in enumerate(filters.items()):
        _validate_identifier(field)
        if not isinstance(cond, dict) or len(cond) != 1:
            raise ValueError(f"filter for '{field}' must be a single-key object, e.g. {{'eq': value}}")
        (op, value), = cond.items()
        if op not in _OPERATORS:
            raise ValueError(f"unsupported filter operator '{op}' (allowed: {sorted(_OPERATORS)})")
        param_name = f"@p{i}"
        params.append({"name": param_name, "value": value})
        if op == "eq":
            clauses.append(f"c.{field} = {param_name}")
        elif op == "gt":
            clauses.append(f"c.{field} > {param_name}")
        elif op == "lt":
            clauses.append(f"c.{field} < {param_name}")
        elif op == "in":
            clauses.append(f"c.{field} IN ({param_name})")
        elif op == "contains":
            clauses.append(f"CONTAINS(c.{field}, {param_name})")
    return " AND ".join(clauses), params


MAX_QUERY_LIMIT = 500
_MAX_LISTED_ATTACHMENTS = 20


def _attachments_block_message(collection: str, doc_id: str, attachments: list[dict]) -> str:
    """The delete_document refusal: names every attachment and the call that removes it."""
    shown = [
        f"{a.get('id')} ({a.get('filename', '?')}, {a['size']} bytes)" if a.get("size") is not None
        else f"{a.get('id')} ({a.get('filename', '?')})"
        for a in attachments[:_MAX_LISTED_ATTACHMENTS]
    ]
    more = len(attachments) - len(shown)
    if more > 0:
        shown.append(f"... and {more} more (list_attachments shows all)")
    return (
        f"document '{doc_id}' in '{collection}' has {len(attachments)} attachment(s) and cannot be "
        "deleted until they are removed: " + "; ".join(shown) + ". Call delete_attachment("
        f"collection='{collection}', doc_id='{doc_id}', attachment_id=<id>) for each, then call "
        "delete_document again."
    )


def register(mcp: FastMCP) -> None:
    @mcp.tool
    def get_document(collection: str, id: str) -> dict:
        """Fetch a single document by id from a collection.

        If the collection's schema has `instructions` set, they're returned
        here as `_instructions` (not persisted).
        """
        cosmos_service.validate_doc_id(id)
        user = current_user()
        schema = cosmos_service.get_schema_doc(user, collection)  # also guards against silently creating a container for a typo'd name
        container = cosmos_service.get_or_create_collection_container(user, collection)
        try:
            doc = container.read_item(item=id, partition_key=id)
        except exceptions.CosmosResourceNotFoundError:
            raise ValueError(f"no document '{id}' in collection '{collection}'")
        if schema.get("instructions"):
            doc = dict(doc)
            doc["_instructions"] = schema["instructions"]
        return doc

    @mcp.tool
    def query_documents(
        collection: str,
        filters: dict[str, dict] | None = None,
        fields: list[str] | None = None,
        sort_by: str | None = None,
        sort_dir: str = "desc",
        limit: int = 50,
    ) -> list[dict]:
        """Query documents in a collection.

        Backed by Cosmos DB: without sort_by, result order is NOT guaranteed
        (not insertion order, not any stable order) -- limit without sort_by
        returns an arbitrary subset, not "the most recent N."

        filters: {field_name: {"eq"|"gt"|"lt"|"in"|"contains": value}}, ANDed together.
        fields: project only these field names (plus id) to keep responses lean;
                omit for full documents.
        sort_by: field to order by; required if you need a deterministic "top N"
                 (e.g. most recent).
        sort_dir: "asc" or "desc" (default "desc"), only used with sort_by.
        limit: 1-500 documents (default 50).
        """
        if not 1 <= limit <= MAX_QUERY_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_QUERY_LIMIT}")
        user = current_user()
        cosmos_service.get_schema_doc(user, collection)  # also guards against silently creating a container for a typo'd name
        container = cosmos_service.get_or_create_collection_container(user, collection)
        select_clause = _build_select_clause(fields)
        where_clause, params = _build_where_clause(filters)
        query = f"{select_clause} FROM c"
        if where_clause:
            query += f" WHERE {where_clause}"
        if sort_by:
            _validate_identifier(sort_by)
            if sort_dir not in ("asc", "desc"):
                raise ValueError(f"sort_dir must be 'asc' or 'desc', got {sort_dir!r}")
            query += f" ORDER BY c.{sort_by} {sort_dir.upper()}"
        query += f" OFFSET 0 LIMIT {limit}"
        return list(
            container.query_items(query=query, parameters=params, enable_cross_partition_query=True)
        )

    @mcp.tool
    def upsert_document(collection: str, data: dict, id: str | None = None) -> dict:
        """Create or update a document.

        Validates `data` against the collection's schema first: unknown fields are
        rejected, and required fields must be present when creating (id omitted).
        Updating an existing document (id given) is a partial merge — omitted
        fields keep their prior value. System fields (id, _schemaVersion,
        created_at, updated_at, attachments) are set by the server and ignored
        if passed in `data`. A custom `id`, if you give one, is at most 255 characters
        and may not contain slashes, backslashes, ? # % or control characters. If the collection's schema has `instructions` set,
        they're returned here as `_instructions` (not persisted) -- read them
        for formatting guidance or follow-up steps.
        """
        if id is not None:
            cosmos_service.validate_doc_id(id)
        user = current_user()
        schema = cosmos_service.get_schema_doc(user, collection)
        container = cosmos_service.get_or_create_collection_container(user, collection)

        existing: dict[str, Any] | None = None
        if id is not None:
            try:
                existing = container.read_item(item=id, partition_key=id)
            except exceptions.CosmosResourceNotFoundError:
                existing = None
        if id is None:
            id = str(uuid.uuid4())

        cleaned = validate_against_schema(schema, data, partial=existing is not None)

        now = datetime.now(timezone.utc).isoformat()
        doc = dict(existing) if existing else {}
        doc.update(cleaned)
        doc["id"] = id
        doc["_schemaVersion"] = schema["version"]
        doc.setdefault("created_at", now)
        doc["updated_at"] = now
        doc.setdefault("attachments", [])

        container.upsert_item(doc)

        snippet = embeddings_service.build_snippet(schema, doc)
        if snippet:
            embeddings_service.schedule_embedding(user, collection, id, snippet)

        if schema.get("instructions"):
            doc = dict(doc)
            doc["_instructions"] = schema["instructions"]
        return doc

    @mcp.tool
    def delete_document(collection: str, id: str) -> dict:
        """Delete a document by id.

        Refuses if the document still has attachments: the error lists them, and
        each must first be removed with delete_attachment (otherwise their files
        would be orphaned in storage with no way left to find them). Then call
        this again.
        """
        cosmos_service.validate_doc_id(id)
        user = current_user()
        schema = cosmos_service.get_schema_doc(user, collection)
        container = cosmos_service.get_or_create_collection_container(user, collection)
        try:
            doc = container.read_item(item=id, partition_key=id)
        except exceptions.CosmosResourceNotFoundError:
            raise ValueError(f"no document '{id}' in collection '{collection}'")
        attachments = doc.get("attachments") or []
        if attachments:
            raise ValueError(_attachments_block_message(collection, id, attachments))
        try:
            # Conditional on the version we just checked, so an upload finalized in the
            # meantime fails the delete instead of leaving its file orphaned.
            container.delete_item(
                item=id,
                partition_key=id,
                etag=doc["_etag"],
                match_condition=MatchConditions.IfNotModified,
            )
        except exceptions.CosmosResourceNotFoundError:
            raise ValueError(f"no document '{id}' in collection '{collection}'")
        except exceptions.CosmosAccessConditionFailedError:
            raise ValueError(
                f"document '{id}' was modified while deleting (an attachment may have just been "
                "added) -- call delete_document again to re-check its attachments"
            )
        if schema.get("embed_fields"):
            embeddings_service.schedule_deindex(user, collection, id)
        return {"deleted": id}
