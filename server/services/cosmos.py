import os
import re
import threading
from functools import lru_cache
from typing import Any

from azure.cosmos import ContainerProxy, CosmosClient, DatabaseProxy, exceptions
from azure.identity import DefaultAzureCredential
from azure.mgmt.cosmosdb import CosmosDBManagementClient
from azure.mgmt.cosmosdb.models import (
    ContainerPartitionKey,
    SqlContainerCreateUpdateParameters,
    SqlContainerResource,
)

from services.users import UserContext

SYSTEM_FIELDS = {"id", "_schemaVersion", "created_at", "updated_at", "attachments"}

# Metadata Cosmos injects into every stored document itself -- never written
# by application code, so they should never be judged against a collection's
# field schema (e.g. when migrate_schema validates raw query_items() output).
COSMOS_RESERVED_FIELDS = {"_rid", "_self", "_etag", "_attachments", "_ts"}

# Reserved: real system containers this server manages directly, plus the
# whole leading-underscore namespace so a future system container never
# collides with a user collection either. A collection named the same as
# one of these would let delete_collection target -- and destroy -- the
# real system container via its ARM name (this happened once for real:
# _schemas got wiped this way, before this guard existed).
SYSTEM_CONTAINER_NAMES = {"_schemas", "_notifications", "_search_index"}


def is_protected_collection_name(name: str) -> bool:
    return name in SYSTEM_CONTAINER_NAMES or name.startswith("_")


# Names and ids end up inside Cosmos and ARM URLs. The SDKs leave "/" unquoted and the HTTP
# stack collapses "../", so an unchecked string can address another user's database (the app's
# identity can reach every database on the account). Everything a caller supplies that becomes
# part of a path is checked here, once, before it is used.
_COLLECTION_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,62}$")
_DOC_ID_FORBIDDEN = re.compile(r"[/\\?#%\x00-\x1f\x7f]")
_ATTACHMENT_ID = re.compile(r"^[A-Za-z0-9-]{1,64}$")
MAX_DOC_ID_LENGTH = 255


def validate_collection_name(name: str) -> str:
    if not isinstance(name, str) or not _COLLECTION_NAME.fullmatch(name):
        raise ValueError(
            "a collection name starts with a letter and has at most 63 letters, digits, '_' or '-'"
        )
    return name


def validate_doc_id(doc_id: str) -> str:
    if (
        not isinstance(doc_id, str)
        or not doc_id
        or len(doc_id) > MAX_DOC_ID_LENGTH
        or _DOC_ID_FORBIDDEN.search(doc_id)
        or not doc_id.strip(".")
    ):
        raise ValueError(
            f"a document id is 1-{MAX_DOC_ID_LENGTH} characters, without / \\ ? # % or control "
            "characters, and not only dots"
        )
    return doc_id


def validate_attachment_id(attachment_id: str) -> str:
    if not isinstance(attachment_id, str) or not _ATTACHMENT_ID.fullmatch(attachment_id):
        raise ValueError("an attachment id has 1-64 letters, digits or '-'")
    return attachment_id

ALLOWED_FIELD_TYPES: dict[str, Any] = {
    "string": str,
    "number": (int, float),
    "boolean": bool,
    "array": list,
    "object": dict,
}


class SchemaValidationError(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def validate_against_schema(schema: dict, payload: dict, *, partial: bool) -> dict:
    """Validate a user-supplied payload against a `_schemas` document.

    Strict: unknown fields are rejected outright (not silently dropped), so
    typos surface immediately instead of vanishing into a write that looks
    like it succeeded.
    """
    fields = schema["fields"]
    errors: list[str] = []
    cleaned: dict[str, Any] = {}

    for key, value in payload.items():
        if key in SYSTEM_FIELDS or key in COSMOS_RESERVED_FIELDS:
            continue
        if key not in fields:
            errors.append(f"unknown field '{key}'")
            continue
        cleaned[key] = value

    if not partial:
        for name, spec in fields.items():
            if spec.get("required") and name not in cleaned:
                errors.append(f"missing required field '{name}'")

    for name, value in cleaned.items():
        expected = ALLOWED_FIELD_TYPES.get(fields[name]["type"])
        if expected is not None and not isinstance(value, expected):
            errors.append(
                f"field '{name}' expected type {fields[name]['type']}, got {type(value).__name__}"
            )

    if errors:
        raise SchemaValidationError(errors)
    return cleaned


# A Cosmos account allows 500 databases + containers combined and the limit
# cannot be raised. create_collection refuses past this many so existing users
# keep headroom; placement of new users aims well below it (see provisioning).
ACCOUNT_RESOURCE_LIMIT = 450


class CapacityError(ValueError):
    pass


_clients: dict[str, CosmosClient] = {}
_clients_lock = threading.Lock()


def get_client(endpoint: str | None = None) -> CosmosClient:
    """One client per Cosmos account endpoint, so tools never know which account they are on.

    Always AAD (DefaultAzureCredential: the managed identity in Azure, `az login` for
    the admin script); there is no key-based fallback.
    """
    endpoint = endpoint or os.environ["COSMOS_ENDPOINT"]
    with _clients_lock:
        if endpoint not in _clients:
            _clients[endpoint] = CosmosClient(endpoint, credential=DefaultAzureCredential())
        return _clients[endpoint]


def get_database(user: UserContext) -> DatabaseProxy:
    return get_client(user.cosmos_endpoint).get_database_client(user.database)


@lru_cache(maxsize=8)
def _get_mgmt_client(subscription_id: str) -> CosmosDBManagementClient:
    """ARM (control-plane) client, used only for container/database structural
    changes. Azure Cosmos DB's AAD data-plane RBAC explicitly does not cover
    create/delete of containers or databases -- only item-level operations --
    so dynamic collection creation has to go through ARM instead of the
    regular azure-cosmos SDK. See https://aka.ms/cosmos-native-rbac.
    """
    return CosmosDBManagementClient(DefaultAzureCredential(), subscription_id)


def get_mgmt_client(user: UserContext) -> CosmosDBManagementClient:
    subscription = user.subscription_id or os.environ["COSMOS_SUBSCRIPTION_ID"]
    return _get_mgmt_client(subscription)


# (endpoint, database, container) -> proxy. Keyed by database too, so two users
# with the same collection name never share a cached client.
_container_cache: dict[tuple[str, str, str], ContainerProxy] = {}


def _cached_container(user: UserContext, name: str) -> ContainerProxy:
    key = (user.cosmos_endpoint, user.database, name)
    if key not in _container_cache:
        _container_cache[key] = get_database(user).get_container_client(name)
    return _container_cache[key]


def get_schemas_container(user: UserContext) -> ContainerProxy:
    return _cached_container(user, "_schemas")


def get_notifications_container(user: UserContext) -> ContainerProxy:
    return _cached_container(user, "_notifications")


def get_search_index_container(user: UserContext) -> ContainerProxy:
    return _cached_container(user, "_search_index")


def get_schema_doc(user: UserContext, collection: str) -> dict:
    """The schema record for a collection, or a ValueError.

    Every tool that touches a collection goes through this first: it rejects
    system names (so nothing can be pointed at `_schemas` and friends) and
    unknown names (so a typo never creates a container or blob prefix).
    """
    if is_protected_collection_name(collection):
        raise ValueError(f"'{collection}' is a reserved system name, not a collection")
    validate_collection_name(collection)
    try:
        doc = get_schemas_container(user).read_item(item=collection, partition_key=collection)
    except exceptions.CosmosResourceNotFoundError:
        raise ValueError(f"no schema for collection '{collection}' -- call create_collection first")
    if doc.get("collectionName") != collection:  # whatever came back is not this collection's schema
        raise ValueError(f"no schema for collection '{collection}' -- call create_collection first")
    return doc


def count_account_resources(user: UserContext) -> int:
    """Databases plus containers on the user's account (the quantity Cosmos caps at 500)."""
    mgmt = get_mgmt_client(user)
    rg, account = user.cosmos_resource_group, user.cosmos_account
    total = 0
    for db in mgmt.sql_resources.list_sql_databases(rg, account):
        total += 1 + sum(1 for _ in mgmt.sql_resources.list_sql_containers(rg, account, db.name))
    return total


def ensure_capacity(user: UserContext) -> None:
    used = count_account_resources(user)
    if used >= ACCOUNT_RESOURCE_LIMIT:
        raise CapacityError(
            f"this storage account is at {used} of {ACCOUNT_RESOURCE_LIMIT} allowed databases and "
            "collections; no more collections can be created until some are deleted"
        )


def get_or_create_collection_container(user: UserContext, collection_name: str) -> ContainerProxy:
    if is_protected_collection_name(collection_name):
        raise ValueError(f"'{collection_name}' is a reserved system name, not a collection")
    validate_collection_name(collection_name)
    key = (user.cosmos_endpoint, user.database, collection_name)
    if key in _container_cache:
        return _container_cache[key]

    container = get_database(user).get_container_client(collection_name)
    try:
        container.read()  # cheap data-plane metadata read; AAD RBAC allows this
    except exceptions.CosmosResourceNotFoundError:
        get_mgmt_client(user).sql_resources.begin_create_update_sql_container(
            user.cosmos_resource_group,
            user.cosmos_account,
            user.database,
            collection_name,
            SqlContainerCreateUpdateParameters(
                resource=SqlContainerResource(
                    id=collection_name,
                    partition_key=ContainerPartitionKey(paths=["/id"], kind="Hash"),
                ),
                options={},
            ),
        ).result()

    _container_cache[key] = container
    return container


def delete_collection_container(user: UserContext, collection_name: str) -> None:
    """Structural delete -> ARM, same reason as creation (see get_or_create_collection_container)."""
    if is_protected_collection_name(collection_name):
        raise ValueError(f"'{collection_name}' is a reserved system name and cannot be deleted")
    validate_collection_name(collection_name)
    get_mgmt_client(user).sql_resources.begin_delete_sql_container(
        user.cosmos_resource_group,
        user.cosmos_account,
        user.database,
        collection_name,
    ).result()
    _container_cache.pop((user.cosmos_endpoint, user.database, collection_name), None)
