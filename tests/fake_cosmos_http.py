"""A minimal fake Cosmos DB gateway over plain HTTP, for the real azure-cosmos SDK.

It routes ONLY on the request path it actually receives, the way the real service does,
so whatever the client SDK / HTTP stack does to a path (quoting, dot-segment collapsing)
is what decides which resource gets touched. Every request is recorded in LOG.

It is deliberately more permissive than real Cosmos (which also checks the container RID the
SDK sends): a test that passes against it proves the application never *sends* a path
outside the caller's database, rather than relying on the service to refuse it.
"""
import base64
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG: list[tuple[str, str, str | None]] = []  # (method, raw path, pk header)

# database -> container -> {"pk": "/id", "docs": {id: doc}}
DATA: dict = {}
KEY = base64.b64encode(b"0" * 32).decode()


def reset(data):
    DATA.clear()
    DATA.update(data)
    LOG.clear()


def _rid(*parts):
    return base64.b64encode("/".join(parts).encode()).decode()[:12]


def _container_props(db, name):
    return {
        "id": name,
        "indexingPolicy": {"indexingMode": "consistent"},
        "partitionKey": {"paths": [DATA[db][name]["pk"]], "kind": "Hash", "version": 2},
        "_rid": _rid(db, name),
        "_self": f"dbs/{_rid(db)}/colls/{_rid(db, name)}/",
        "_etag": '"container-etag"',
        "_ts": 1,
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # quiet
        pass

    def _send(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("x-ms-activity-id", "00000000-0000-0000-0000-000000000000")
        self.send_header("x-ms-request-charge", "1")
        self.send_header("x-ms-item-count", str(len(body.get("Documents", []))) if isinstance(body, dict) else "0")
        self.end_headers()
        self.wfile.write(raw)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def _route(self, method):
        path = self.path.split("?")[0]
        pk_header = self.headers.get("x-ms-documentdb-partitionkey")
        LOG.append((method, path, pk_header))
        seg = [s for s in path.split("/") if s]
        port = self.server.server_address[1]
        ep = f"http://127.0.0.1:{port}/"

        if not seg:  # account metadata
            return self._send(200, {
                "_self": "", "id": "fake", "_rid": "fake.local",
                "writableLocations": [{"name": "Local", "databaseAccountEndpoint": ep}],
                "readableLocations": [{"name": "Local", "databaseAccountEndpoint": ep}],
                "enableMultipleWriteLocations": False,
                "userReplicationPolicy": {"asyncReplication": False, "minReplicaSetSize": 1, "maxReplicasetSize": 4},
                "userConsistencyPolicy": {"defaultConsistencyLevel": "Session"},
                "systemReplicationPolicy": {"minReplicaSetSize": 1, "maxReplicasetSize": 4},
                "readPolicy": {"primaryReadCoefficient": 1, "secondaryReadCoefficient": 1},
                "queryEngineConfiguration": "{}",
            })
        if seg == ["dbs"] and method == "GET":
            dbs = [{"id": d, "_rid": _rid(d)} for d in DATA]
            return self._send(200, {"Databases": dbs, "_count": len(dbs), "_rid": ""})
        if seg[0] == "dbs" and len(seg) >= 2:
            db = seg[1]
            if db not in DATA:
                return self._send(404, {"code": "NotFound", "message": f"database {db} not found"})
            if len(seg) == 2:
                return self._send(200, {"id": db, "_rid": _rid(db)})
            if seg[2] == "colls":
                if len(seg) == 3 and method == "GET":
                    cs = [_container_props(db, c) for c in DATA[db]]
                    return self._send(200, {"DocumentCollections": cs, "_count": len(cs), "_rid": ""})
                c = seg[3] if len(seg) > 3 else None
                if c not in DATA[db]:
                    return self._send(404, {"code": "NotFound", "message": f"container {c} not found"})
                if len(seg) == 4:
                    return self._send(200, _container_props(db, c))
                if seg[4] == "pkranges":
                    return self._send(200, {"_rid": _rid(db, c), "_count": 1, "PartitionKeyRanges": [
                        {"id": "0", "minInclusive": "", "maxExclusive": "FF", "_rid": "r0"}]})
                if seg[4] == "docs":
                    docs = DATA[db][c]["docs"]
                    pkpath = DATA[db][c]["pk"].lstrip("/")
                    if len(seg) == 6:  # point operation: id in URL, partition key from header
                        doc = docs.get(seg[5])
                        want = json.loads(pk_header) if pk_header else None
                        if doc is None or (want is not None and [doc.get(pkpath)] != want):
                            return self._send(404, {"code": "NotFound", "message": "Entity with the specified id does not exist"})
                        if method == "GET":
                            return self._send(200, doc)
                        if method == "DELETE":
                            del docs[seg[5]]
                            return self._send(204, {})
                    if len(seg) == 5 and method == "POST":
                        body = self._body()
                        if self.headers.get("x-ms-cosmos-is-query-plan-request"):
                            return self._send(200, {
                                "partitionedQueryExecutionInfoVersion": 2,
                                "queryInfo": {"distinctType": "None", "top": None, "offset": None, "limit": None,
                                              "orderBy": [], "orderByExpressions": [], "groupByExpressions": [],
                                              "groupByAliases": [], "aggregates": [], "groupByAliasToAggregateType": {},
                                              "rewrittenQuery": "", "hasSelectValue": False, "hasNonStreamingOrderBy": False},
                                "queryRanges": [{"min": "", "max": "FF", "isMinInclusive": True, "isMaxInclusive": False}]})
                        out = list(docs.values())
                        return self._send(200, {"_rid": _rid(db, c), "Documents": out, "_count": len(out)})
                    if len(seg) == 5 and method == "GET":
                        out = list(docs.values())
                        return self._send(200, {"_rid": _rid(db, c), "Documents": out, "_count": len(out)})
        return self._send(404, {"code": "NotFound", "message": f"unrouted {method} {path}"})

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_PUT(self):
        self._route("PUT")

    def do_DELETE(self):
        self._route("DELETE")


def start():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/"
