"""Independent, certificate-bound project readers on the disposable controller."""
from contextlib import ExitStack, closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import secrets
import sys
import threading
import time

from compute_fixture import (
    EXPECTED_TOOLS, NET_OWNER, _Client, _hybrid, _mkdir_private, _project_args,
    _projects, _wait_for_status,
)

TOOL = "list_project_cells"
PATH = "/v1/project/cells"
ADMIN = "/v1/compute/project-readers/"
OWNER = "compute-owner"
ONE, TWO = "compute-one", "compute-two"
SPEC = {"class": "nano", "image": "ubuntu", "arch": "amd64", "network": "isolated", "ttl": 300}


def key():
    return secrets.token_hex(16)


class Readers:
    def __init__(self, tmp, api, curl, sql):
        self.tmp, self.api, self.curl, self.sql = tmp, api, curl, sql
        self.pins = {}

    def provision(self, command, deploy):
        bindings = []
        for who in ("first", "second", "stale", "short", "guest"):
            directory = self.tmp / who
            leaf = command(sys.executable, "-B", deploy / "project_reader.py",
                           self.tmp / "bundle", directory).decode().strip()
            assert leaf == hashlib.sha256((directory / "cert.der").read_bytes()).hexdigest()
            assert leaf not in self.pins.values()
            assert {f.name for f in directory.iterdir()} == {
                "cert.der", "ca.der", "server.der", "key.der", "rotation.json"
            }
            assert directory.stat().st_mode & 0o777 == 0o700
            assert all(f.stat().st_mode & 0o777 == 0o600 for f in directory.iterdir())
            self.pins[who] = leaf
            bindings.append(dict(credential_id=leaf, owner=OWNER, runner=ONE,
                                 project="field" if who == "guest" else "sample"))
        policy = self.tmp / "state/project-readers.json"
        with policy.open("x") as fp:
            json.dump(dict(version=1, readers=bindings), fp)
        policy.chmod(0o600)

    def http(self, who, path=PATH, body=None, request=None, *, method=None, **kwargs):
        verb = method or ("GET" if body is None and request is None else "POST")
        return _hybrid(self.curl, self.tmp, self.api, who, verb, path,
                       body=body, key=request, **kwargs)

    def counts(self):
        return self.sql("""SELECT (SELECT count(*) FROM operations),
          (SELECT count(*) FROM activity),(SELECT count(*) FROM project_reader_grants),
          (SELECT count(*) FROM assignments),(SELECT count(*) FROM ownership WHERE released_at IS NULL)""")

    def wait_for_link(self):
        # Never use an allocation as a probe after a controller restart.
        before = self.counts()
        preview = dict(image="ubuntu", arch="arm64", ttl=300, **{"class":"nano"})
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            code, reply = self.http(ONE, "/v1/placements/preview", preview, idempotency=False)
            if (code, reply) == (200, {"decision": "fits", "reasons": []}):
                assert self.counts() == before
                return
            assert code == 503 or (code == 200 and reply["decision"] == "unknown"), (code, reply)
            time.sleep(0.2)
        raise AssertionError("ARM64 worker did not register with capacity")

    def verify(self, open_mcp, worker, restart_controller):
        self.open_mcp = open_mcp
        with ExitStack() as stack:
            def connect(who):
                client = stack.enter_context(closing(_Client(*open_mcp(
                    compute=_mkdir_private(self.tmp / ("project-check-" + who)), principal=who))))
                assert {t["name"] for t in client.tools()} == EXPECTED_TOOLS
                return client

            def create(client):
                cell = client.call("create_cell", request_id=key(), **SPEC)
                stack.callback(client.call, "delete_cell", cell_id=cell["id"], generation=1)
                return cell["id"]

            def make(client, name, cid):
                result = client.call("set_project", **_project_args(name, 0, {"demo": cid}))
                def retire():
                    current = _projects(client.call("list_projects"))
                    if name in current:
                        client.call("set_project", **_project_args(name, current[name][0], delete=True))
                stack.callback(retire)
                return next(p for p in result["projects"] if p["name"] == name)

            one, two = connect(ONE), connect(TWO)
            allowed, sibling, other = create(one), create(one), create(two)
            project = make(one, "sample", allowed)
            decoy = make(one, "sibling", sibling)
            namesake = make(two, "sample", other)
            assert project["revision"] == namesake["revision"] == 1
            a = Reader(self, "first", project)
            b = Reader(self, "second", project)
            a.denied()
            a.cannot_start()
            count = self.counts()
            for actor in (ONE, TWO, NET_OWNER, "alice", "compute-task", "first"):
                assert self.http(actor, a.base + "/issue", a.grant, key())[0] == 403
                assert self.http(actor, a.base)[0] == 403
            assert self.http(OWNER, a.base)[0] == 404
            for body, code in [
                (dict(a.grant, project=namesake), 403),
                (dict(a.grant, project=decoy), 403),
                (dict(a.grant, credential_id=b.leaf), 403),
                (dict(a.grant, owner=OWNER), 400),
                (dict(a.grant, expires_at=int(time.time()) - 1), 403),
                (dict(a.grant, expires_at=int(time.time()) + 1800), 403),
                (dict(a.grant, project=dict(project, revision=2)), 403),
            ]:
                assert self.http(OWNER, a.base + "/issue", body, key())[0] == code
            assert self.counts() == count
            # Lose the success response. Recover only via the member receipt.
            self.http(OWNER, a.base + "/issue", a.grant, a.issued)
            a.receipt("active")
            assert self.http(OWNER, a.base + "/issue", a.grant, key())[0] == 409
            assert self.http(OWNER, a.base + "/issue", a.grant, a.issued)[0] == 409
            assert self.http(ONE)[0] == self.http(OWNER)[0] == 403
            a.cannot_start(CELLS_READER_PROJECT="sibling")
            a.cannot_start(CELLS_READER_REVISION="2")
            a.cannot_start(CELLS_RUNNER_DIR=str(self.tmp / ONE))
            with a:
                count, calls = self.counts(), list(worker.ops)
                a.visible()
                a.isolated()
                b.denied()
                assert self.counts() == count and calls == worker.ops
                assert self.http(ONE, a.base + "/revoke", request=key())[0] == 403
                a.concurrent_revoke()
                a.denied()
                b.issue()
                with b:
                    b.visible()
                    a.denied()
                    restart_controller(lambda roster: None)
                    _wait_for_status(one, allowed)
                    a.denied()
                    b.visible()
                    a.receipt("revoked")
                    assert self.http(OWNER, a.base + "/issue", a.grant, key())[0] == 409
                    one.call("set_project", **_project_args("sample", 1, {"renamed": allowed}))
                    b.denied()
                    b.receipt("changed")
                b.revoke()
            print("PASS independent reader, sibling and namesake isolation, new leaf, restart and withdrawal")

            project = next(p for p in one.call("list_projects")["projects"] if p["name"] == "sample")
            short = Reader(self, "short", project, lifetime=4)
            short.issue()
            with short:
                short.visible()
                time.sleep(max(0, short.grant["expires_at"] - time.time() + 0.2))
                short.denied()
                short.receipt("expired")
            short.cannot_start()
            short.revoke()
            retired = Reader(self, "stale", project)
            retired.issue()
            with retired:
                retired.visible()
                one.call("set_project", **_project_args("sample", 2, delete=True))
                retired.denied()
                reopened = make(one, "sample", allowed)
                assert reopened["revision"] > 2
                retired.denied()
            retired.revoke()
        assert not worker.guests
        assert self.counts().endswith("|0|0")
        print("PASS live deadline, retirement, recreation and complete reader cleanup")

    @contextmanager
    def proof(self, project, nonce):
        reader = Reader(self, "guest", project)
        reader.issue()
        try:
            with reader:
                reader.isolated(nonce)
                yield reader
        finally:
            reader.revoke()
        reader.denied()
        reader.cannot_start()
        assert self.sql("SELECT count(*) FROM project_reader_grants WHERE revoked_by IS NULL") == "0"


class Reader:
    def __init__(self, lab, who, project, lifetime=240):
        self.lab, self.who = lab, who
        self.leaf = lab.pins[who]
        self.grant = dict(project=project, expires_at=int(time.time()) + lifetime, credential_id=self.leaf)
        self.base = ADMIN + self.leaf
        self.config = dict(CELLS_READER_DIR=str(lab.tmp / who), CELLS_READER_PROJECT=project["name"],
                           CELLS_READER_REVISION=str(project["revision"]))
        self.client = self.revoked = None
        self.issued = key()

    def receipt(self, state):
        record = dict(grant=self.grant, issued_by=self.issued, revoked_by=self.revoked, state=state)
        assert self.lab.http(OWNER, self.base) == (200, record)
        return record

    def issue(self):
        response = self.lab.http(OWNER, self.base + "/issue", self.grant, self.issued)
        assert response[0] == 200, response
        assert response[1] == self.receipt("active")

    def revoke(self):
        self.revoked = key()
        answer = self.lab.http(OWNER, self.base + "/revoke", request=self.revoked)
        assert answer == (200, self.receipt("revoked"))

    def concurrent_revoke(self):
        # A concurrent read may linearize before withdrawal. Every read
        # started after the acknowledgement must be denied.
        gates = threading.Barrier(3, timeout=10)
        def race(request):
            gates.wait()
            if request is None:
                return self.lab.http(self.who)
            return self.lab.http(OWNER, self.base + "/revoke", request=request)

        keys = [key(), key()]
        with ThreadPoolExecutor(max_workers=3) as threads:
            first, second, observed = threads.map(race, [*keys, None])
        assert sorted((first[0], second[0])) == [200, 409]
        assert observed in ((200, self.grant), (403, {"error": "not authorized"}))
        # Reconcile without depending on the reply body of either change.
        self.revoked = keys[0 if first[0] == 200 else 1]
        self.receipt("revoked")
        self.denied()
        assert self.lab.http(OWNER, self.base + "/revoke", request=self.revoked)[0] == 409
        print("PASS owner receipt after lost issue reply and a single confirmed concurrent withdrawal")

    def cannot_start(self, **overrides):
        self.lab.open_mcp(reader=dict(self.config, **overrides), expect_error=True)

    def __enter__(self):
        self.client = _Client(*self.lab.open_mcp(reader=self.config))
        return self

    def __exit__(self, *_):
        self.client.close()
        self.client = None

    def visible(self):
        assert self.lab.http(self.who) == (200, self.grant)
        assert self.client.call(TOOL) == self.grant

    def denied(self):
        assert self.lab.http(self.who) == (403, {"error": "not authorized"})
        if self.client is not None:
            reply = self.client.call(TOOL, deny=True)
            assert self.grant["project"]["members"][0]["cell_id"] not in json.dumps(reply)

    def isolated(self, nonce=None):
        tools = self.client.tools()
        assert [t["name"] for t in tools] == [TOOL] and tools[0]["annotations"]["readOnlyHint"]
        assert tools[0]["inputSchema"].get("additionalProperties") is False
        for wrong in (dict(project="sibling"), dict(runner=ONE), dict(revision=1), dict(host="worker")):
            self.client.call(TOOL, deny=True, **wrong)
        for missing in ("list_cells", "list_projects", "preview_cell", "exec_cell", "set_project"):
            self.client.call(missing, deny=True)
        cid = self.grant["project"]["members"][0]["cell_id"]
        cell = "/v1/cells/" + cid
        for path in ("/v1/me", "/v1/sandboxes", "/v1/cells", cell, "/v1/hosts", "/v1/events",
                     "/v1/compute/projects", "/v1/compute/secret-check", "/v1/services",
                     "/v1/tasks", "/v1/workspace", "/v1/operations/" + self.issued, self.base):
            assert self.lab.http(self.who, path)[0] == 403, path
        for path in (PATH, self.base + "/revoke", "/v1/cells", "/v1/compute/projects",
                     "/v1/compute/connections", cell + "/start", cell + "/stop",
                     cell + "/exec", cell + "/put", cell + "/get"):
            assert self.lab.http(self.who, path, {})[0] == 403, path
        assert self.lab.http(self.who, cell, method="DELETE")[0] == 403
        assert self.lab.http(self.who, PATH + "?project=sibling")[0] == 400
        assert self.lab.http(self.who, request=key(), method="GET")[0] == 400
        assert self.lab.http(self.who, body={}, method="GET", idempotency=False)[0] == 400
        assert self.lab.http(self.who, PATH + "/")[0] == 403
        if nonce is not None:
            assert nonce not in json.dumps(self.client.call(TOOL))
