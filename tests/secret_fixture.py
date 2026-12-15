"""Signed owner approval, authenticated runner, real offline verifier."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import json
import secrets
from threading import Event
import time

from compute_fixture import EXPECTED_TOOLS, NET_OWNER, _Client, _assert_cells_match, _hybrid, _mkdir_private
from executor_faults import lost_replies
from firecracker.client import exchange
from firecracker.managed import ManagedWorker
from secret_guest import POLICY, VERSION

BASE = "/v1/compute/secret-check"
OWNER, RUNNER = POLICY["owner"], POLICY["runner"]
CONFIG = {"CELLS_SECRET_CHECK": POLICY["workload"]}
VERIFY, READ = "verify_cell_secret", "cell_secret_result"
SPEC = dict(image="ubuntu", network="isolated", arch="arm64", ttl=300, **{"class": "nano"})


def install(tmp):
    path = tmp / "state/secret-check.json"
    with path.open("x") as stream:
        json.dump(POLICY, stream)
    path.chmod(0o600)


def key():
    return secrets.token_hex(16)


def clean(data):
    # Detect raw, hex and Base64 copies, including whole frames where
    # the prefix can fall on any of the three Base64 input offsets.
    marker = b"V48.ephem://"
    encoded = [base64.b64encode(marker[i:i+9]) for i in range(3)]
    for token in [marker, marker.hex().encode(), marker.hex().upper().encode(), *encoded]:
        if token in data:
            raise AssertionError("synthetic test data escaped")


class SecretWorker(ManagedWorker):
    def __init__(self, cleanup, lab):
        super().__init__(cleanup, lab, secrets=True)
        self.attempts = []
        self.drops = []
        self.damage = None
        self.hold = None
        self.reached, self.release = Event(), Event()

    def handle(self, op, args, cells):
        clean(json.dumps(args).encode())
        if op == VERSION:
            assert len(args) == 6 and json.loads(args[2]) == POLICY
            if args[1] == "verify":
                self.attempts.append(args[-1])
        value, error = super().handle(op, args, cells)
        clean(json.dumps([value, error]).encode())
        if op == VERSION and args[1] == "verify" and not error:
            if self.hold == args[-1]:
                self.reached.set()
                assert self.release.wait(5), "test failed to release the held receipt"
            if self.drops and self.drops[0] == args[-1]:
                self.drops.pop(0)
                self.lose.set()
            if self.damage == args[-1]:
                self.damage = None
                value["unexpected"] = "must-never-be-projected"
        return value, error


def verify_secrets(tmp, open_mcp, sql, worker, restart_controller, api, curl):
    journal = _mkdir_private(tmp / "check-client")

    def connect(folder=journal, enabled=True, address=api):
        send, process = open_mcp(compute=folder, principal=RUNNER, address=address,
                                 extra_env=CONFIG if enabled else {})

        def observed(*args, **kwargs):
            reply = send(*args, **kwargs)
            data = json.dumps(reply).encode()
            clean(data)
            assert b"must-never-be-projected" not in data
            return reply

        return closing(_Client(observed, process))

    def direct(actor=RUNNER, suffix="", body=None, request=None, keyed=True, path=None):
        result = _hybrid(curl, tmp, api, actor, "GET" if body is None else "POST",
                         path or BASE + suffix, body, key=request, idempotency=keyed)
        clean(json.dumps(result).encode())
        return result

    def charged(n):
        assert sql("SELECT count(*) FROM assignments") == str(n)
        assert sql("SELECT count(*) FROM ownership WHERE released_at IS NULL") == str(n)

    def rejoin(cell):
        restart_controller(lambda roster: None)
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            code, value = direct(path="/v1/cells/" + cell)
            if code == 200:
                assert value["id"] == cell and value["generation"] == 1
                return
            time.sleep(0.2)
        raise AssertionError("worker did not rejoin")

    @contextmanager
    def allocation():
        with connect(_mkdir_private(tmp / ("launch-" + key())), enabled=False) as client:
            try:
                first = client.call("create_cell", request_id=key(), **SPEC)
                _assert_cells_match(worker.record, first, state="running", generation=1)
                charged(1)
                yield dict(approval_id=key(), runner=RUNNER, workload=POLICY["workload"],
                           cell_id=first["id"], generation=1, expires_at=first["expires_at"],
                           valid_until=int(time.time()) + 45)
            finally:
                if worker.record is not None:
                    cell = worker.record["id"]
                    # Only the fixed helper runs here. Ordinary MCP quiesce
                    # invokes shell code and is deliberately unavailable.
                    if worker.record["state"] == "running":
                        code, stop = direct(path=f"/v1/cells/{cell}/stop", body={"generation": 1})
                        assert code == 200 and stop["state"] == "stopped"
                    assert client.call("delete_cell", cell_id=cell, generation=1) == {
                        "cell_id": cell, "disk_removed": True, "unit_removed": True,
                    }
                assert worker.record is None and exchange(worker.host, ["list"], timeout=8) == []
                charged(0)

    def report(a, state, request=None):
        return dict(approval=a, state=state, request_id=request)

    def approve(a):
        assert direct(OWNER, "/approve", a, a["approval_id"]) == (200, report(a, "approved"))

    def inputs(a, request):
        return dict(request_id=request, **{k: v for k, v in a.items() if k not in ("runner", "workload")})

    def check(a, state, request=None):
        wanted = report(a, state, request)
        for role in (OWNER, RUNNER):
            assert direct(role, "/" + a["approval_id"]) == (200, wanted)
        with connect() as reader:
            assert reader.call(READ, approval_id=a["approval_id"]) == wanted

    before = sql("SELECT count(*) FROM operations")
    with connect(enabled=False) as client:
        assert {t["name"] for t in client.tools()} == EXPECTED_TOOLS
        for tool in (VERIFY, READ):
            client.call(tool, deny=True)
    with connect() as client:
        assert {t["name"] for t in client.tools()} == EXPECTED_TOOLS | {VERIFY, READ}
        client.call(READ, deny=True, approval_id=key(), runner=RUNNER)
    for actor, value in [(RUNNER, "other"), ("compute-two", POLICY["workload"]),
                         ("compute-task", POLICY["workload"])]:
        open_mcp(compute=journal, principal=actor, extra_env={"CELLS_SECRET_CHECK": value},
                 expect_error=True)
    assert sql("SELECT count(*) FROM operations") == before
    print("PASS ordinary 24-tool surface and separate, named check launcher")

    with allocation() as a:
        identity = a["approval_id"]
        request = key()
        for actor in (NET_OWNER, "compute-two", "compute-task", "alice"):
            for path, body in [("/approve", a), ("/revoke", a), ("", a), ("/" + identity, None)]:
                assert direct(actor, path, body, identity)[0] == 403
        assert direct(RUNNER, "/approve", a, identity)[0] == 403
        assert direct(OWNER, "", a, request)[0] == 403
        assert direct(OWNER, "/approve", a, keyed=False)[0] == 400
        assert direct(OWNER, "/approve", a, key())[0] == 400
        assert direct(body=a, request=request)[0] == 409
        for change, expected in [({"workload": "other"}, 400), ({"runner": "compute-two"}, 403),
                                 ({"generation": 2}, 400), ({"expires_at": a["expires_at"] + 1}, 409),
                                 ({"command": "true"}, 400), ({"valid_until": int(time.time()) - 5}, 409)]:
            assert direct(OWNER, "/approve", {**a, **change}, identity)[0] == expected
        approve(a)
        check(a, "approved")
        assert direct(OWNER, "/approve", a, identity)[0] == 409
        assert direct(OWNER, "/revoke", dict(a, valid_until=a["valid_until"] - 1))[0] == 409
        assert direct(body=dict(a, valid_until=a["valid_until"] - 1))[0] == 409
        with connect() as agent:
            for change in ({"secret": "invalid"}, {"command": "true"}, {"runner": RUNNER},
                           {"generation": 2}, {"request_id": identity}):
                agent.call(VERIFY, deny=True, **{**inputs(a, request), **change})
            assert worker.attempts == []
            # The supervisor has run the verifier. Withhold its receipt
            # until the same key and a late revocation have both failed.
            worker.hold = request
            with ThreadPoolExecutor(max_workers=1) as workers:
                pending = workers.submit(agent.call, VERIFY, **inputs(a, request))
                try:
                    assert worker.reached.wait(6), "missing verifier acknowledgement"
                    assert direct(body=a, request=request)[0] == 409
                    assert direct(OWNER, "/revoke", a)[0] == 409
                    assert direct(OWNER, "/" + identity) == (200, report(a, "unconfirmed", request))
                    assert sql(f"SELECT state FROM operations WHERE request_id='{request}'") == "dispatched"
                finally:
                    worker.release.set()
                result = pending.result(timeout=8)
            assert result == dict(approval=a, request_id=request, outcome="verified")
            agent.call(VERIFY, deny=True, **inputs(a, key()))
        assert direct(OWNER, "/revoke", a)[0] == 409
        assert direct(body=a, request=request)[0] == 409
        assert direct(body=a)[0] == 409 and worker.attempts == [request]
    check(a, "verified", request)
    print("PASS owner and runner isolation, exact work and lease, one verified dispatch and deletion")

    with allocation() as a:
        approve(a)
        assert direct(OWNER, "/revoke", a) == (200, report(a, "revoked"))
        assert direct(body=a)[0] == 409
        check(a, "revoked")
        new_id = key()
        assert direct(OWNER, "/approve", dict(a, approval_id=new_id), new_id)[0] == 409
    with allocation() as a:
        a["valid_until"] = int(time.time()) + 3
        approve(a)
        time.sleep(max(0, a["valid_until"] - time.time() + .05))
        assert direct(body=a)[0] == 409
        check(a, "expired")
    with allocation() as a:
        approve(a)
        rejoin(a["cell_id"])
        assert int(time.time()) < a["valid_until"]
        check(a, "expired")
        assert direct(body=a)[0] == 409 and worker.attempts == [request]
    print("PASS revocation, expiry and restart discard unused authority with no delivery")

    with allocation() as a:
        approve(a)
        lost = key()
        with lost_replies(api, worker, [lost]) as address, connect(address=address) as agent:
            refusal = agent.call(VERIFY, deny=True, **inputs(a, lost))
            assert "cell_secret_result" in json.dumps(refusal)
        rejoin(a["cell_id"])
        check(a, "verified", lost)
        with connect(_mkdir_private(tmp / "check-empty")) as fresh:
            fresh.call(VERIFY, deny=True, **inputs(a, key()))
        assert direct(body=a, request=lost)[0] == 409
        assert worker.attempts == [request, lost]
    with allocation() as a:
        approve(a)
        damaged = worker.damage = key()
        with connect() as agent:
            agent.call(VERIFY, deny=True, **inputs(a, damaged))
        assert worker.damage is None
        check(a, "unconfirmed", damaged)
        assert direct(body=a)[0] == 409 and worker.attempts == [request, lost, damaged]
    check(a, "unconfirmed", damaged)
    # An unreadable receipt is unavailable, never a reason to resubmit.
    row = f" WHERE approval_id='{a['approval_id']}'"
    sql("UPDATE secret_checks SET valid_until=valid_until+1" + row)
    try:
        assert direct(OWNER, "/" + a["approval_id"])[0] == 503
        assert direct(OWNER, "/" + key())[0] == 404
        with connect() as client:
            client.call(READ, deny=True, approval_id=a["approval_id"])
    finally:
        sql("UPDATE secret_checks SET valid_until=valid_until-1" + row)
    check(a, "unconfirmed", damaged)
    assert sql("SELECT count(*) FROM secret_checks") == "6"
    assert sql("SELECT count(*) FROM operations WHERE verb='secret-check' AND state='ok'") == "2"
    assert sql("SELECT count(*) FROM operations WHERE verb='secret-check' AND state='unconfirmed'") == "1"
    for table in ("operations", "activity", "ownership", "secret_checks"):
        clean(sql(f"SELECT row_to_json(t) FROM {table} AS t").encode())
    for root in [journal, tmp / "check-empty", *tmp.glob("launch-*")]:
        for path in root.rglob("*"):
            if path.is_file():
                clean(path.read_bytes())
    assert worker.launches == 6 and len(worker.attempts) == 3
    print("PASS lost agent reply, malformed worker receipt, no replay or test marker, all six Cells released")
