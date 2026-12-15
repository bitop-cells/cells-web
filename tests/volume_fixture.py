"""One private reservation, two independent guest disks and no live hosts."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import json
import secrets
import time

from compute_fixture import EXPECTED_TOOLS, _Client, _assert_cells_match, _hybrid, _mkdir_private
from executor_faults import lost_replies
from firecracker.client import exchange
from firecracker.managed import ManagedWorker
from volume_data import Data

VID = "v-" + "4" * 32
ONE, TWO = "compute-one", "compute-two"
CONFIG = {"CELLS_VOLUME_ID": VID}
PATH = "/v1/compute/volume"
TOOLS = {"cell_volume", "attach_volume", "detach_volume"}
SPEC = {"class": "nano", "image": "ubuntu", "arch": "arm64", "ttl": 300, "network": "isolated"}


def install(tmp):
    path = tmp / "state/volume.json"
    with path.open("x") as stream:
        json.dump(dict(version=1, volume_id=VID, runner=ONE, owner="compute-owner", host="worker"),
                  stream)
    path.chmod(0o600)


class VolumeWorker(ManagedWorker):
    def __init__(self, cleanup, lab):
        super().__init__(cleanup, lab, volumes=True)
        self.changes = []
        self.attempts = []
        self.wrong_arch = False
        self.reads = 0
        self.drops = []
        self.damage = None

    def handle(self, op, args, cells):
        if op == "volume-v1" and args[1] != "status":
            self.attempts.append((args[1], args[-1]))
        value, error = super().handle(op, args, cells)
        if self.wrong_arch and op == "status" and not error:
            self.wrong_arch = False
            value = dict(value, arch="amd64")
        if op == "volume-v1":
            assert args[2:6] == [ONE, "compute-owner", "worker", VID]
            if args[1] == "status":
                self.reads += 1
            elif not error:
                assert args[1] in ("attach", "detach")
                assert value["volume"]["last_request_id"] == args[-1]
                self.changes.append((args[1], args[-1]))
                if self.drops and self.changes[-1] == self.drops[0]:
                    self.drops.pop(0)
                    self.lose.set()
                if args[-1] == self.damage:
                    self.damage = None
                    # The change committed at the supervisor. An inconsistent
                    # reply must never become a successful ledger receipt.
                    value["volume"]["revision"] -= 1
        return value, error


def _state(revision, attached=None, key=None, *, clean=True):
    return dict(volume_id=VID, revision=revision, size_mib=64, clean=clean,
                attached_to=attached, last_request_id=key)


def verify_volumes(tmp, open_mcp, sql, worker, restart_controller, api, curl):
    journal = _mkdir_private(tmp / "volume-client")
    data = Data()

    def direct(actor=ONE, *, action=None, body=None, key=None, keyed=True):
        path = PATH if not action else PATH + "/" + action
        return _hybrid(curl, tmp, api, actor, "POST" if action else "GET",
                       path, body, key=key, idempotency=keyed)

    def ready(expected):
        # Restart replaces the worker link. Only poll a side-effect-free read.
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            code, result = direct()
            if code == 200:
                assert result == expected
                return
            assert code == 503, (code, result)
            time.sleep(.2)
        raise AssertionError("volume worker did not reconnect")

    def connect(folder=journal, *, enabled=True, address=api):
        return closing(_Client(*open_mcp(compute=folder, principal=ONE,
                                         extra_env=CONFIG if enabled else {}, address=address)))

    def charged(n):
        assert sql("SELECT count(*) FROM assignments") == str(n)
        assert sql("SELECT count(*) FROM ownership WHERE released_at IS NULL") == str(n)

    def event(key, verb, state):
        assert sql("SELECT concat_ws(',', actor, verb, state, host) FROM operations "
                   f"WHERE request_id='{key}'") == f"{ONE},volume-{verb},{state},worker"

    @contextmanager
    def allocate():
        folder = _mkdir_private(tmp / ("launch-" + secrets.token_hex(8)))
        with connect(folder, enabled=False) as client:
            try:
                first = client.call("create_cell", request_id=secrets.token_hex(16), **SPEC)
                _assert_cells_match(worker.record, first, state="running", generation=1)
                charged(1)
                yield client, first["id"], first["expires_at"]
            finally:
                if worker.record is not None:
                    target = dict(cell_id=worker.record["id"], generation=worker.record["generation"])
                    if worker.record["state"] == "running":
                        client.call("stop_cell", **target)
                    charged(1)
                    assert client.call("delete_cell", **target) == {
                        "cell_id": target["cell_id"], "disk_removed": True, "unit_removed": True,
                    }
                assert worker.record is None and exchange(worker.host, ["list"], timeout=35) == []
                charged(0)

    def power(client, cid, lease, gen, *, start=False):
        reply = client.call("start_cell" if start else "stop_cell", cell_id=cid, generation=gen)
        _assert_cells_match(reply, worker.record, state="running" if start else "stopped",
                            generation=gen + int(start))
        assert reply["expires_at"] == lease
        charged(1)

    ready(_state(1))
    before = sql("SELECT count(*) FROM operations")
    reads = worker.reads
    with connect(enabled=False) as client:
        assert {t["name"] for t in client.tools()} == EXPECTED_TOOLS
        for name in TOOLS:
            client.call(name, deny=True)
    for actor in [TWO, "compute-owner", "compute-task"]:
        assert direct(actor)[0] == 403
        assert direct(actor, action="attach", body={})[0] == 403
    assert worker.reads == reads
    for who, vid in [(ONE, "bad"), (ONE, "v-"+"0"*32), (TWO, VID), ("compute-task", VID)]:
        open_mcp(compute=journal, principal=who, extra_env={"CELLS_VOLUME_ID": vid},
                 expect_error=True)
    with connect() as client:
        assert {t["name"] for t in client.tools()} == EXPECTED_TOOLS | TOOLS
        assert client.call("cell_volume") == _state(1)
        client.call("cell_volume", host="worker", deny=True)
    assert sql("SELECT count(*) FROM operations") == before
    print("PASS only the approved linked runner can discover its disk, reads leave the ledger unchanged")

    with allocate() as (client, first, lease):
        data.ordinary(client, first, 1)
        key = secrets.token_hex(16)
        args = dict(volume_id=VID, cell_id=first, revision=1, generation=1, request_id=key)
        body = dict(volume_id=VID, cell_id=first, revision=1, generation=1, expires_at=lease)
        with connect() as actor:
            actor.call("attach_volume", deny=True, **args)
        assert direct(action="attach", body=body)[0] == 409
        power(client, first, lease, 1)
        # A denied request sharing the sandbox name keeps its immutable
        # launch evidence but must not shadow the existing stopped Cell.
        name = worker.record["name"]
        refused = name[len("sandbox-"):] + secrets.token_hex(10)
        duplicate = dict(SPEC, network="none", name=name, start=True, trust="private")
        assert _hybrid(curl, tmp, api, ONE, "POST", "/v1/cells", duplicate, refused)[0] == 429
        assert sql("SELECT concat_ws(',',verb,launch_name,network) FROM operations "
                   f"WHERE request_id='{refused}'") == f"run-refused,{name},none"
        charged(1)
        # Reject a contradictory status at both API boundaries, including
        # before the launcher commits a write-once intent.
        worker.wrong_arch = True
        with connect() as actor:
            actor.call("attach_volume", deny=True, **args)
        assert not worker.wrong_arch
        worker.wrong_arch = True
        assert direct(action="attach", body=body)[0] == 409 and not worker.wrong_arch
        assert direct(TWO, action="attach", body=body)[0] == 403
        assert direct(action="attach", body=body, keyed=False)[0] == 400
        for extra, code in [({"expires_at": lease+1}, 409), ({"generation": 2}, 409),
                            ({"revision": 2}, 409), ({"owner": "compute-owner"}, 400),
                            ({"path": "/work"}, 400), ({"host": "worker"}, 400)]:
            assert direct(action="attach", body=dict(body, **extra))[0] == code
        assert not worker.attempts and not (journal / f"volume-{key}.json").exists()
        # Drop the successful mTLS response and restart the controller.
        with lost_replies(api, worker, [("attach", key)]) as address:
            with connect(address=address) as actor:
                actor.call("attach_volume", deny=True, **args)
        assert worker.changes == [("attach", key)]
        assert json.loads((journal / f"volume-{key}.json").read_bytes()) == dict(
            request_id=key, change=body, runner=ONE, action="attach")
        event(key, "attach", "ok")
        restart_controller(lambda roster: None)
        expected = _state(2, first, key)
        ready(expected)
        with connect() as actor:
            assert actor.call("cell_volume") == expected
            actor.call("attach_volume", deny=True, **args)
            actor.call("attach_volume", deny=True, **dict(args, request_id=secrets.token_hex(16)))
        power(client, first, lease, 1, start=True)
        data.write(client, first, 2)
        assert direct() == (200, _state(3, first, key, clean=False))
        power(client, first, lease, 2)
        power(client, first, lease, 2, start=True)
        data.retained(client, first, 3)
        assert worker.changes == [("attach", key)]
    ready(_state(7, key=key))
    assert worker.attempts == worker.changes
    print("PASS lost attach, controller restart, unchanged lease, retained data and verified first deletion")

    with allocate() as (client, second, lease):
        assert second != first
        data.ordinary(client, second, 1)
        power(client, second, lease, 1)
        body = dict(body, revision=7, cell_id=second, expires_at=lease)
        # Even a fresh launcher cannot spend a previous key on another Cell.
        with connect(_mkdir_private(tmp / "new-journal")) as actor:
            actor.call("attach_volume", deny=True, **dict(args, cell_id=second, revision=7))
        assert direct(action="attach", body=body, key=key)[0] == 409
        assert len(worker.changes) == 1
        keys = [secrets.token_hex(16) for _ in range(2)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda k: direct(action="attach", body=body, key=k), keys))
        assert sorted(status for status, _ in results) == [200, 409], results
        winner = keys[next(i for i, r in enumerate(results) if r[0] == 200)]
        assert len(worker.changes) == 2 and worker.changes[-1] == ("attach", winner)
        event(winner, "attach", "ok")
        ready(_state(8, second, winner))
        power(client, second, lease, 1, start=True)
        data.fresh(client, second, 2)
        power(client, second, lease, 2)
        detach = secrets.token_hex(16)
        params = dict(args, cell_id=second, generation=2, revision=10, request_id=detach)
        # The original request is no longer last. Its old key still cannot
        # dispatch a different action, even with a fresh launcher journal.
        before = list(worker.attempts)
        with connect(_mkdir_private(tmp / "replay-journal")) as actor:
            actor.call("detach_volume", deny=True, **dict(params, request_id=key))
        assert worker.attempts == before and worker.changes[-1] == ("attach", winner)
        worker.damage = detach
        with connect() as actor:
            actor.call("detach_volume", deny=True, **params)
        assert worker.damage is None
        event(detach, "detach", "unconfirmed")
        with connect() as actor:
            assert actor.call("cell_volume") == _state(11, key=detach)
            actor.call("detach_volume", deny=True, **params)
        assert worker.changes == [("attach", key), ("attach", winner), ("detach", detach)]
        assert worker.attempts == before + [("detach", detach)]
        # New, independently requested changes, after reconciling the old
        # receipt. Exercise the normal successful MCP response path too.
        attach_ok, detach_ok = secrets.token_hex(16), secrets.token_hex(16)
        with connect() as actor:
            assert actor.call("attach_volume", **dict(params, revision=11, request_id=attach_ok)) == _state(12, second, attach_ok)
            assert actor.call("detach_volume", **dict(params, revision=12, request_id=detach_ok)) == _state(13, key=detach_ok)
        event(attach_ok, "attach", "ok")
        event(detach_ok, "detach", "ok")
        assert worker.attempts[len(before):] == [("detach", detach), ("attach", attach_ok), ("detach", detach_ok)]
        power(client, second, lease, 2, start=True)
        data.detached(client, second, 3)
    assert worker.launches == 2
    ready(_state(13, key=detach_ok))
    print("PASS incompatible placement, refused launch, superseded key and acknowledged MCP attach/detach")
    print("PASS single winner, fresh scratch, identical volume bytes, unconfirmed detach recovered without replay")
    print("PASS 6 guest boots, removed scratch disks and units, empty supervisor and zero unreleased quota")
