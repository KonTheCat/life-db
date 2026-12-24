"""An in-memory stand-in for Cosmos (data plane + ARM) good enough for the tool tests."""

import copy
import re
import uuid
from types import SimpleNamespace

from azure.cosmos import exceptions

STORE: dict[tuple[str, str, str], dict[str, dict]] = {}
CREATED: list[tuple[str, str, str]] = []  # every container created through "ARM"
ARM_CALLS: list[str] = []


def reset():
    STORE.clear()
    CREATED.clear()
    ARM_CALLS.clear()


def _not_found():
    return exceptions.CosmosResourceNotFoundError(status_code=404, message="not found")


def _get_path(doc, path):
    cur = doc
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


class FakeContainer:
    def __init__(self, key):
        self.key = key

    @property
    def items(self):
        if self.key not in STORE:
            raise _not_found()
        return STORE[self.key]

    def read(self):
        return self.items and {} or {}

    def read_item(self, item, partition_key):
        try:
            doc = self.items[item]
        except KeyError:
            raise _not_found()
        doc.setdefault("_etag", uuid.uuid4().hex)  # records seeded directly into STORE get a version too
        return copy.deepcopy(doc)

    def _store(self, doc_id, body):
        body["_etag"] = uuid.uuid4().hex  # every write is a new version, as in Cosmos
        self.items[doc_id] = copy.deepcopy(body)
        return body

    def create_item(self, body):
        return self._store(body["id"], body)

    def upsert_item(self, body):
        return self._store(body["id"], body)

    def replace_item(self, item, body, etag=None, match_condition=None, **kwargs):
        doc_id = item if isinstance(item, str) else item["id"]
        if etag is not None and self.items.get(doc_id, {}).get("_etag") != etag:
            raise exceptions.CosmosAccessConditionFailedError(message="etag mismatch")
        return self._store(doc_id, body)

    def delete_item(self, item, partition_key, etag=None, match_condition=None, **kwargs):
        if item not in self.items:
            raise _not_found()
        if etag is not None and self.items[item].get("_etag") != etag:
            raise exceptions.CosmosAccessConditionFailedError(message="etag mismatch")
        del self.items[item]

    def read_all_items(self):
        return [copy.deepcopy(d) for d in self.items.values()]

    def query_items(self, query, parameters=None, enable_cross_partition_query=None, partition_key=None):
        params = {p["name"]: p["value"] for p in (parameters or [])}
        q = re.sub(r"\s+OFFSET \d+ LIMIT \d+", "", query).strip()
        docs = list(self.items.values())
        if "ARRAY_LENGTH(c.attachments) > 0" in q:
            docs = [d for d in docs if d.get("attachments")]
            if q.startswith("SELECT VALUE COUNT(1)"):
                return [len(docs)]
            top = re.match(r"SELECT TOP (\d+) VALUE c\.id", q)
            if top:
                return [d["id"] for d in docs[: int(top.group(1))]]
            raise NotImplementedError(query)
        m = re.search(r"WHERE (.*)$", q)
        if m:
            for clause in m.group(1).split(" AND "):
                lm = re.match(r"LOWER\(c\.([\w.]+)\) = (@\w+)", clause.strip())
                em = re.match(r"c\.([\w.]+) = (@\w+)", clause.strip())
                am = re.match(r"ARRAY_CONTAINS\(c\.([\w.]+), (@\w+)\)", clause.strip())
                if am:
                    docs = [d for d in docs if params[am.group(2)] in (_get_path(d, am.group(1)) or [])]
                elif lm:
                    docs = [d for d in docs if str(_get_path(d, lm.group(1)) or "").lower() == params[lm.group(2)]]
                elif em:
                    docs = [d for d in docs if _get_path(d, em.group(1)) == params[em.group(2)]]
                else:
                    raise NotImplementedError(clause)
        elif not q.startswith("SELECT * FROM c") and not q.startswith("SELECT c."):
            raise NotImplementedError(query)
        return [copy.deepcopy(d) for d in docs]


class FakeDatabase:
    def __init__(self, endpoint, name):
        self.endpoint, self.name = endpoint, name

    def get_container_client(self, name):
        return FakeContainer((self.endpoint, self.name, name))

    def list_containers(self):
        return [{"id": k[2]} for k in STORE if k[:2] == (self.endpoint, self.name)]


class FakeClient:
    def __init__(self, endpoint):
        self.endpoint = endpoint

    def get_database_client(self, name):
        return FakeDatabase(self.endpoint, name)


class _Poller:
    def __init__(self, fn):
        self.fn = fn

    def result(self):
        return self.fn()


class FakeSqlResources:
    def __init__(self):
        self.extra_databases: dict[tuple[str, str], int] = {}

    def begin_create_update_sql_database(self, rg, account, database, params):
        return _Poller(lambda: ARM_CALLS.append(f"create-db:{database}"))

    def begin_create_update_sql_container(self, rg, account, database, name, params):
        def run():
            key = (f"https://{account}.documents.azure.com:443/", database, name)
            STORE.setdefault(key, {})
            CREATED.append(key)
            ARM_CALLS.append(f"create:{name}")

        return _Poller(run)

    def begin_delete_sql_container(self, rg, account, database, name):
        def run():
            STORE.pop((f"https://{account}.documents.azure.com:443/", database, name), None)
            ARM_CALLS.append(f"delete:{name}")

        return _Poller(run)

    def list_sql_databases(self, rg, account):
        names = {k[1] for k in STORE if k[0] == f"https://{account}.documents.azure.com:443/"}
        return [SimpleNamespace(name=n) for n in sorted(names)]

    def list_sql_containers(self, rg, account, database):
        return [
            SimpleNamespace(name=k[2])
            for k in STORE
            if k[:2] == (f"https://{account}.documents.azure.com:443/", database)
        ]


class FakeMgmt:
    def __init__(self):
        self.sql_resources = FakeSqlResources()


def endpoint(account: str) -> str:
    return f"https://{account}.documents.azure.com:443/"


def make_user_db(account: str, database: str):
    """Create the three system containers for a user's database."""
    for name in ("_schemas", "_notifications", "_search_index"):
        STORE.setdefault((endpoint(account), database, name), {})
