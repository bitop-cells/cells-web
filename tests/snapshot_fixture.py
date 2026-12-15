"""Recover three deliberately lost mTLS replies without replaying a write."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import secrets
import time

from compute_fixture import EXPECTED_TOOLS, _Client, _assert_cells_match, _hybrid, _mkdir_private
from executor_faults import lost_replies
from firecracker.client import exchange
from firecracker.managed import ManagedWorker
from snapshot_data import Data
from volume_fixture import ONE, TWO, SPEC, VID, TOOLS as VOLUME_TOOLS


SID = "s-" + "6" * 32
PATH = "/v1/compute/snapshot"
CONFIG = {"CELLS_VOLUME_ID": VID, "CELLS_SNAPSHOT_ID": SID}
TOOLS = {"cell_snapshot", "save_cell_snapshot", "delete_cell_snapshot", "launch_cell_snapshot"}


def install_snapshot(tmp):
    path = tmp / "state/snapshot.json"
    with path.open("x") as stream:
        json.dump(dict(version=1, snapshot_id=SID, runner=ONE, owner="compute-owner", host="worker"),
                  stream)
    path.chmod(0o600)


class SnapshotWorker(ManagedWorker):
    def __init__(self, cleanup, lab):
        super().__init__(cleanup, lab, volumes=True, snapshots=True)
        self.changes = []
        self.attempts = []
        self.reads = 0
        self.drops = []

    def handle(self, op, args, cells):
        if op != "snapshot-v1":
            return super().handle(op, args, cells)
        assert args[2:6] == [ONE, "compute-owner", "worker", SID]
        if args[1] == "status":
            self.reads += 1
        else:
            assert args[1] in ("save", "delete", "launch")
            self.attempts.append((args[1], args[7]))
        value = exchange(self.host, args, timeout=35)
        if "error" in value:
            return None, "supervisor refused snapshot"
        if args[1] != "status":
            change = (args[1], args[7])
            if args[1] == "launch":
                assert args[-2:] == ["--arch", "arm64"]
                assert not cells and self.record is None and value["request_id"] == args[7]
                self.launches += 1
                data = value["cell"]
                cells[data["id"]] = self.record = data
            else:
                assert value["snapshot"]["last_request_id"] == args[7]
            self.changes.append(change)
            if self.drops and change == self.drops[0]:
                self.drops.pop(0)
                self.lose.set()
        return value, None


def _key():
    return secrets.token_hex(16)


def _launch_key(request):
    return sha256(f"cells/compute/v1/{ONE}/launch/{request}".encode()).hexdigest()[:32]


def _empty(revision=1, last=None):
    return dict(snapshot_id=SID, revision=revision, source=None, last_request_id=last)


def verify_snapshots(tmp, open_mcp, sql, worker, restart_controller, api, curl, *, budgets=False):
    data = Data()

    def direct(actor=ONE, action=None, body=None, key=None, *, keyed=True):
        path = PATH if not action else PATH + "/" + action
        return _hybrid(curl, tmp, api, actor, "POST" if action else "GET",
                       path, body, key=key, idempotency=keyed)

    def ready():
        until = time.monotonic() + 25
        while time.monotonic() < until:
            code, result = direct()
            if code == 200:
                return result
            assert code == 503, code
            time.sleep(.2)
        raise AssertionError("worker did not reconnect")

    def connect(*, actor=ONE, settings=CONFIG, address=api, folder=None):
        # A new process and an empty private journal are the recovery boundary.
        folder = folder or _mkdir_private(tmp / ("snap-" + _key()))
        return closing(_Client(*open_mcp(compute=folder, principal=actor,
                                         extra_env=settings, address=address)))

    def charged(count):
        assert sql("SELECT count(*) FROM assignments") == str(count)
        assert sql("SELECT count(*) FROM ownership WHERE released_at IS NULL") == str(count)
        if budgets:
            assert sql("SELECT count(*) FROM team_charges JOIN ownership USING(request_id) "
                       "WHERE released_at IS NULL AND team='alpha' AND actor='compute-one' "
                       "AND vcpu=1 AND memory_mib=768 AND scratch_gib=1") == str(count)

    def recorded(key, verb, state="ok"):
        row = sql("SELECT concat_ws(',',actor,verb,state,host) FROM operations "
                  f"WHERE request_id='{key}' AND finished_at IS NOT NULL")
        assert row == f"{ONE},{verb},{state},worker", row

    receipts = {}
    clones = {}

    def check_history():
        # Compare both whole tables so a refused request cannot leave an extra row.
        stored = json.loads(sql(
            "SELECT coalesce(jsonb_object_agg(r.request_id,jsonb_build_array("
            "r.snapshot_id,r.revision,r.runner,r.member_id,r.host,r.source_launch,r.receipt::jsonb,"
            "o.actor,o.verb,o.state,o.host,o.cell_id)), '{}') "
            "FROM snapshot_receipts r LEFT JOIN operations o USING(request_id)"))
        assert stored == {
            key: [SID, slot["revision"], ONE, "compute-owner", "worker", origin, slot,
                  ONE, "snapshot-save" if origin else "snapshot-delete", "ok", "worker",
                  slot["source"]["cell_id"] if origin else None]
            for key, (slot, origin) in receipts.items()
        }, stored
        linked = json.loads(sql(
            "SELECT coalesce(jsonb_object_agg(l.request_id,jsonb_build_array("
            "l.saved_by,o.actor,o.verb,o.state,o.host,o.cell_id,o.network,o.launch_name)), '{}') "
            "FROM snapshot_launches l LEFT JOIN operations o USING(request_id)"))
        assert linked == {
            key: [save, ONE, "run", "ok", "worker", cell, "none", "sandbox-" + key[:12]]
            for key, (save, cell) in clones.items()
        }, linked

    def power(client, start=False):
        old = worker.record
        result = client.call("start_cell" if start else "stop_cell", cell_id=old["id"],
                             generation=old["generation"])
        _assert_cells_match(result, worker.record, state="running" if start else "stopped",
                            generation=old["generation"] + int(start))
        assert old["expires_at"] == result["expires_at"]
        charged(1)

    def volume(client, attach):
        v = client.call("cell_volume")
        cid = worker.record["id"]
        assert v["clean"] and v["attached_to"] == (None if attach else cid)
        changed = client.call("attach_volume" if attach else "detach_volume",
                              request_id=_key(), volume_id=VID, revision=v["revision"],
                              cell_id=cid, generation=worker.record["generation"])
        assert changed["attached_to"] == (cid if attach else None)

    @contextmanager
    def allocation():
        assert worker.record is None
        try:
            yield
        finally:
            if worker.record is not None:
                with connect(settings={}) as client:
                    if worker.record["state"] == "running":
                        power(client)
                    previous_id = worker.record["id"]
                    assert client.call("delete_cell", cell_id=previous_id,
                                       generation=worker.record["generation"]) == {
                        "cell_id": previous_id,
                        "disk_removed": True, "unit_removed": True,
                    }
            assert worker.record is None and exchange(worker.host, ["list"], timeout=35) == []
            charged(0)

    def lost(action, **args):
        request = args["request_id"]
        k = _launch_key(request) if action == "launch" else request
        pair = (action, k)
        with lost_replies(api, worker, [pair]) as address:
            with connect(address=address) as client:
                client.call(action + "_cell_snapshot", deny=True, **args)
        assert worker.changes.count(pair) == worker.attempts.count(pair) == 1
        recorded(k, "run" if action == "launch" else "snapshot-" + action)
        restart_controller(lambda roster: None)
        return ready()

    assert ready() == _empty()
    before = sql("SELECT count(*) FROM operations")
    reads = worker.reads
    with connect(settings={}) as disabled:
        assert {t["name"] for t in disabled.tools()} == EXPECTED_TOOLS
        for tool in TOOLS:
            disabled.call(tool, deny=True)
    for actor in (TWO, "compute-owner", "compute-task"):
        assert direct(actor)[0] == 403
        for action in ("launch", "save", "delete"):
            assert direct(actor, action, {})[0] == 403
    assert worker.reads == reads
    for actor, sid in [(ONE, "bad"), (ONE, "s-" + "0"*32), (TWO, SID), ("compute-task", SID)]:
        open_mcp(compute=_mkdir_private(tmp / ("denied-" + _key())), principal=actor,
                 extra_env={"CELLS_SNAPSHOT_ID": sid}, expect_error=True)
    with connect() as client:
        assert {t["name"] for t in client.tools()} == EXPECTED_TOOLS | VOLUME_TOOLS | TOOLS
        assert client.call("cell_snapshot") == _empty()
        client.call("cell_snapshot", deny=True, host="worker")
    assert before == sql("SELECT count(*) FROM operations")
    check_history()
    print("PASS default discovery, explicitly linked runner and read-only snapshot inspection")

    choice = dict(snapshot_id=SID, revision=2)
    with allocation():
        with connect() as client:
            first = client.call("create_cell", request_id=_key(), **SPEC)
            cid = first["id"]
            charged(1)
            origin, *source = json.loads(sql(
                "SELECT json_build_array(o.request_id,o.actor,o.host,o.cell_id,o.state) "
                "FROM ownership w JOIN operations o USING(request_id) WHERE w.released_at IS NULL"))
            assert source == [ONE, "worker", cid, "ok"]
            power(client)
            volume(client, True)
            power(client, start=True)
            data.seed(client, cid)
            params = dict(snapshot_id=SID, revision=1, cell_id=cid, generation=2)
            body = dict(params, expires_at=first["expires_at"])
            assert direct(ONE, "save", body)[0] == 409
            power(client)
            client.call("save_cell_snapshot", deny=True, request_id=_key(), **params)
            assert direct(ONE, "save", body)[0] == 409
            assert worker.attempts[-1][0] == "save" and not worker.changes
            recorded(worker.attempts[-1][1], "snapshot-save", "unconfirmed")
            volume(client, False)
            for extra, code in [({"host": "other"}, 400), ({"generation": 1}, 409),
                                ({"expires_at": first["expires_at"]+1}, 409),
                                ({"revision": 3}, 409), ({"network": "internet"}, 400),
                                ({"path": "/work"}, 400)]:
                assert direct(ONE, "save", dict(body, **extra))[0] == code
            assert direct(ONE, "save", body, keyed=False)[0] == 400
            assert direct(TWO, "save", body)[0] == 403
            assert client.call("cell_snapshot") == _empty()
        check_history()
        save_id = _key()
        saved = lost("save", request_id=save_id, **params)
        image = saved["source"]
        assert saved == dict(choice, source=image, last_request_id=save_id)
        assert image["cell_id"] == cid and image["generation"] == 2
        assert image["size_mib"] == 1024 and len(image["sha256"]) == 64
        assert image["created_at"] < first["expires_at"] < image["expires_at"]
        assert image["expires_at"] == image["created_at"] + 1800
        receipts[save_id] = (saved, origin)
        with connect() as client:
            assert client.call("cell_snapshot") == saved
            client.call("save_cell_snapshot", deny=True, request_id=save_id, **params)
            for selector in ({"arch": "amd64"}, {"ttl": 300}, {"network": "internet"}):
                client.call("launch_cell_snapshot", deny=True, request_id=_key(), **choice, **selector)
                assert direct(ONE, "launch", dict(choice, **selector))[0] == 400
            if budgets:
                assert _hybrid(curl, tmp, api, ONE, "GET", "/v1/me")[1]["max_cells"] == 2
            denied_key = _key()
            assert direct(ONE, "launch", choice, key=denied_key)[0] == 429
            if budgets:
                assert sql("SELECT verb FROM operations WHERE request_id='" + denied_key + "'") == "run-refused"
            assert worker.launches == 1
            charged(1)
            check_history()
    # allocation() deleted the source Cell. Its original receipt must survive.
    check_history()
    assert exchange(worker.host, ["fixture-snapshot-probe"], timeout=35) == {
        "independent": True, "sha256": image["sha256"], "bytes": 1 << 30,
    }
    print("PASS clean stopped capture, attached volume refusal, lost save, quota and changed-byte rejection")

    launch = _key()
    with allocation():
        assert lost("launch", request_id=launch, **choice) == saved
        charged(1)
        with connect() as client:
            rows = client.call("list_cells", request_id=launch)["cells"]
            assert len(rows) == 1 and rows[0]["name"] == "sandbox-" + _launch_key(launch)[:12]
            a = rows[0]["id"]
            clone = client.call("sandbox_status", cell_id=a)
            _assert_cells_match(clone, worker.record, state="running", generation=1)
            assert a != cid and clone["expires_at"] > first["expires_at"]
            assert clone["max_run_seconds"] == 300 and worker.launches == 2
            clones[_launch_key(launch)] = (save_id, a)
            check_history()
            for tool, kwargs in [("launch_cell_snapshot", choice), ("create_cell", SPEC)]:
                client.call(tool, deny=True, request_id=launch, **kwargs)
            assert worker.launches == 2
            data.clone(client, a, True)
        with connect(actor=TWO, settings={}) as other:
            assert other.call("list_cells") == {"cells": []}
            other.call("sandbox_status", deny=True, cell_id=a)
            for tool in ("stop_cell", "delete_cell"):
                other.call(tool, deny=True, cell_id=a, generation=1)
        before = sql("SELECT count(*) FROM operations")
        assert direct(TWO, "launch", choice)[0] == 403
        assert direct(TWO, "delete", choice)[0] == 403
        assert before == sql("SELECT count(*) FROM operations")
    for tool, kwargs in [("create_cell", SPEC), ("launch_cell_snapshot", choice)]:
        with connect() as actor:
            actor.call(tool, deny=True, request_id=launch, **kwargs)
    assert worker.launches == 2
    check_history()
    print("PASS lost clone, controller restart, recovery by launch ID and cross-runner denial")

    with allocation():
        second_key = _key()
        with connect() as client:
            second = client.call("launch_cell_snapshot", request_id=second_key, **choice)
            _assert_cells_match(second, worker.record, state="running", generation=1)
            b = second["id"]
            assert b not in (cid, a) and second["expires_at"] > clone["expires_at"]
            assert worker.launches == 3 and client.call("cell_snapshot") == saved
            recorded(_launch_key(second_key), "run")
            clones[_launch_key(second_key)] = (save_id, b)
            check_history()
            charged(1)
            data.clone(client, b, False)
            power(client)
            volume(client, True)
            power(client, start=True)
            data.verify_volume(client, b)
            power(client)
            volume(client, False)
        remove = _key()
        assert lost("delete", request_id=remove, **choice) == _empty(3, remove)
        charged(1)
        assert direct(ONE, "launch", choice)[0] == 409
        assert worker.launches == 3
        receipts[remove] = (_empty(3, remove), None)
        check_history()
        # The original key is no longer the latest. A fresh journal must
        # still encounter the original globally spent controller key.
        body = dict(snapshot_id=SID, revision=3, cell_id=b, generation=2,
                    expires_at=second["expires_at"])
        before = list(worker.attempts)
        assert direct(ONE, "save", body, key=save_id)[0] == 409
        assert worker.attempts == before
        keys = [_key(), _key()]
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda k: direct(ONE, "save", body, key=k), keys))
        assert sorted(status for status, _ in responses) == [200, 409], responses
        i = next(i for i, pair in enumerate(responses) if pair[0] == 200)
        recorded(keys[i], "snapshot-save")
        assert len(worker.changes) == 5 and worker.changes[-1] == ("save", keys[i])
        with connect() as client:
            slot = client.call("cell_snapshot")
            assert responses[i][1] == {"request_id": keys[i], "snapshot": slot}
            assert slot["revision"] == 4 and slot["source"]["cell_id"] == b
            assert slot["last_request_id"] == keys[i]
            assert slot["source"]["sha256"] != image["sha256"]
            receipts[keys[i]] = (slot, _launch_key(second_key))
            check_history()
            client.call("delete_cell_snapshot", deny=True, request_id=_key(), **choice)
            client.call("delete_cell_snapshot", deny=True, request_id=remove,
                        snapshot_id=SID, revision=4)
            final = _key()
            assert client.call("delete_cell_snapshot", snapshot_id=SID, revision=4,
                               request_id=final) == _empty(5, final)
            recorded(final, "snapshot-delete")
    assert len(worker.changes) == 6 and ready() == _empty(5, final)
    receipts[final] = (_empty(5, final), None)
    check_history()
    assert len(receipts) == 4 and len(clones) == 2
    if budgets:
        charged(0)
        assert sql("SELECT count(*) FROM team_charges") == "3"
        assert sql("SELECT count(*) FROM team_charges JOIN snapshot_launches USING(request_id)") == "2"
        print("PASS team scratch limit blocks a clone with spare runner quota and charges both fresh launches")
    assert sql("SELECT count(*) FROM ownership WHERE actor='compute-one' "
               "AND released_at IS NOT NULL AND cell_id IS NOT NULL") == "3"
    print("PASS independent clone disks, separate retained data, lost deletion, concurrent saves and cleanup")
