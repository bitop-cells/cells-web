"""Restore an approved ARM64 tool across independent disposable guest disks."""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
import secrets
import time

from compute_fixture import EXPECTED_TOOLS, _Client, _assert_cells_match, _mkdir_private
from executor_faults import lost_replies
from firecracker.client import exchange
from firecracker.managed import ManagedWorker


# /usr/bin/wc in the approved Ubuntu Base 24.04.5 arm64 tar, checked before use.
SHA = "6563a48d60c202eeca372277d01f6a6b1947503471548a2c96b85f13132179a0"
SIZE = 67960
BLOCK = 49152
CHOICE = {"dependency": "word-count", "sha256": SHA}
ENTRY = {"name": CHOICE["dependency"], "size": SIZE, "sha256": SHA}
TOOLS = {"list_dependencies", "cache_dependency", "restore_dependency", "remove_cached_dependency"}
SPEC = {"class": "nano", "image": "ubuntu", "arch": "arm64", "ttl": 300, "network": "isolated"}
ONE, TWO = "compute-one", "compute-two"


class CacheWorker(ManagedWorker):
    def __init__(self, cleanup, lab):
        super().__init__(cleanup, lab, transfers=True)
        self.transfers = []
        self.drops = []

    def handle(self, op, args, cells):
        value, error = super().handle(op, args, cells)
        if op in ("get", "put"):
            event = (op, int(args[3]))
            self.transfers.append(event)
            # Drop the opaque HTTP response only after a real successful write.
            if error is None and self.drops and event == self.drops[0]:
                self.drops.pop(0)
                self.lose.set()
        return value, error


def guest(runner, cid, commands):
    return runner.run(cid, 1, "check-" + secrets.token_hex(8),
                      'set -eu\ntest "$(uname -m)" = aarch64\n'
                      'test "$(ls -1A /sys/class/net)" = lo\n'
                      '[[ ! $(</proc/cmdline) =~ cells\\.(project|packages)=1 ]]\n' + commands)


def verify_cache(tmp, open_mcp, sql, worker, api):
    root = _mkdir_private(tmp / "dependency-store")
    path = root / "dependencies.json"
    now = int(time.time())
    scope = secrets.token_hex(16)

    def policy(who, *, expires=now + 600):
        def pin(file):
            return sha256((tmp / who / file).read_bytes()).hexdigest()
        return json.dumps(dict(version=1, runner=who, ca_sha256=pin("ca.der"),
                               identity_sha256=pin("cert.der"), scope=scope, issued_at=now-1,
                               expires_at=expires, dependencies=[ENTRY])).encode()

    def install(data):
        path.write_bytes(data)
        path.chmod(0o600)
        return {"CELLS_DEPENDENCY_DIR": str(root),
                "CELLS_DEPENDENCIES_SHA256": sha256(data).hexdigest()}

    original = policy(ONE)
    env = install(original)

    def connect(folder, who=ONE, settings=env, address=api):
        return closing(_Client(*open_mcp(compute=folder, principal=who,
                                         extra_env=settings, address=address)))

    def listed(runner, present, expires=now + 600):
        assert runner.call("list_dependencies") == {
            "expires_at": expires, "dependencies": [dict(CHOICE, size=SIZE, cached=present)]
        }

    def charged(n):
        assert sql("SELECT count(*) FROM assignments") == str(n)
        assert sql("SELECT count(*) FROM ownership WHERE released_at IS NULL") == str(n)

    @contextmanager
    def cell(who=ONE):
        # Keep lifecycle cleanup independent of the cache policy and fault proxy.
        journal = _mkdir_private(tmp / ("launch-" + secrets.token_hex(8)))
        with connect(journal, who, {}) as client:
            try:
                first = client.call("create_cell", request_id=secrets.token_hex(16), **SPEC)
                _assert_cells_match(worker.record, first, state="running", generation=1)
                charged(1)
                yield first["id"]
            finally:
                if worker.record is not None:
                    target = {"cell_id": worker.record["id"], "generation": worker.record["generation"]}
                    if worker.record["state"] == "running":
                        stopped = client.call("stop_cell", **target)
                        _assert_cells_match(stopped, worker.record, state="stopped", generation=1)
                    charged(1)
                    assert client.call("delete_cell", **target) == {
                        "cell_id": target["cell_id"], "disk_removed": True, "unit_removed": True,
                    }
                assert worker.record is None and exchange(worker.host, ["list"], timeout=35) == []
                charged(0)

    initial = _mkdir_private(tmp / "dependency-import")
    before = sql("SELECT count(*) FROM operations")
    with connect(initial, settings={}) as disabled:
        assert {t["name"] for t in disabled.tools()} == EXPECTED_TOOLS
        for name in TOOLS:
            disabled.call(name, deny=True)
    for bad in ({k: v} for k, v in env.items()):
        open_mcp(compute=initial, principal=ONE, extra_env=bad, expect_error=True)
    open_mcp(compute=initial, principal=TWO, extra_env=env, expect_error=True)
    open_mcp(compute=initial, principal="compute-task", extra_env=install(policy("compute-task")),
             expect_error=True)
    install(original)
    with connect(initial) as runner:
        assert {t["name"] for t in runner.tools()} == EXPECTED_TOOLS | TOOLS
        listed(runner, False)
        install(original + b" ")
        runner.call("list_dependencies", deny=True)
        runner.call("remove_cached_dependency", deny=True, **CHOICE)
        install(original)
        listed(runner, False)
    assert sql("SELECT count(*) FROM operations") == before
    print("PASS opt-in discovery, runner identity, task refusal and stale policy denial")

    with cell() as first, connect(initial) as runner:
        target = dict(CHOICE, cell_id=first, generation=1, filename="count")
        guest(runner, first, "test ! -e count\nhead -c 67960 /dev/zero > count")
        runner.call("cache_dependency", deny=True, **target)
        listed(runner, False)
        assert worker.transfers == [("get", 0)]
        assert not list(root.glob("blob-*"))
        assert guest(runner, first, "cp /usr/bin/wc count\nsha256sum count") == SHA + "  count"
        for edit in ({"generation": 2}, {"filename": "../count"}, {"sha256": "0" * 64},
                     {"dependency": "unknown"}, {"path": "x"}):
            runner.call("cache_dependency", deny=True, **dict(target, **edit))
        assert worker.transfers == [("get", 0)]
        hit = dict(CHOICE, size=SIZE, cached=True)
        assert runner.call("cache_dependency", **target) == hit
        assert worker.transfers[-2:] == [("get", 0), ("get", BLOCK)]
        listed(runner, True)
        with connect(_mkdir_private(tmp / "other-journal"), TWO, install(policy(TWO))) as other:
            listed(other, False)
            other.call("cache_dependency", deny=True, **target)
            other.call("restore_dependency", deny=True, target=target, command_id="foreign")
            runner.call("list_dependencies", deny=True)
        install(original)
    blob, = root.glob("blob-*")
    approved = blob.read_bytes()
    assert len(approved) == SIZE and sha256(approved).hexdigest() == SHA
    assert blob.stat().st_mode & 0o777 == 0o600 and blob.stat().st_nlink == 1
    print("PASS wrong bytes refused, two guest reads verified, source disk deleted and quota freed")

    # Deliberately reuse the storage directory, scope, name and digest with
    # another authorized identity. Only the policy's runner and leaf differ.
    @contextmanager
    def short_lived():
        expires = int(time.time()) + 8
        settings = install(policy(TWO, expires=expires))
        with connect(_mkdir_private(tmp / "peer-cache"), TWO, settings) as client:
            yield client, expires

    with cell(TWO) as second, connect(_mkdir_private(tmp / "equal-lifetime"),
                                     TWO, install(policy(TWO))) as peer:
        assert second != first
        listed(peer, False)
        target = dict(CHOICE, cell_id=second, generation=1, filename="count")
        prior = list(worker.transfers)
        peer.call("restore_dependency", deny=True, target=target, command_id="miss")
        peer.call("remove_cached_dependency", **CHOICE)
        assert worker.transfers == prior
        guest(peer, second, "test ! -e count\ncp /usr/bin/wc count")
        assert peer.call("cache_dependency", **target) == hit
        assert len(list(root.glob("blob-*"))) == 2
        listed(peer, True)
        assert blob.read_bytes() == approved
        peer.call("remove_cached_dependency", **CHOICE)
        listed(peer, False)
        assert list(root.glob("blob-*")) == [blob]
        print("PASS equal lifetime and digest, second runner cannot discover, restore, replace or remove the first copy")
        with short_lived() as (short, expires):
            assert short.call("cache_dependency", **target) == hit
            listed(short, True, expires)
            # The approved lifetime ends while this launcher and Cell stay open.
            left = expires - time.time()
            assert 0 < left <= 8
            time.sleep(left + 0.05)
            prior = list(worker.transfers)
            short.call("list_dependencies", deny=True)
            short.call("cache_dependency", deny=True, **target)
            short.call("restore_dependency", deny=True, target=dict(target, filename="expired"),
                       command_id="expired")
            assert worker.transfers == prior
            short.call("remove_cached_dependency", **CHOICE)
            guest(short, second, "test ! -e expired && test -f count")
    assert list(root.glob("blob-*")) == [blob] and blob.read_bytes() == approved
    print("PASS expiry blocked reads and writes while permitting removal of only the expired copy")

    install(original)
    fresh = _mkdir_private(tmp / "dependency-restore")
    with cell() as third:
        assert third not in (first, second)
        target = dict(CHOICE, cell_id=third, generation=1, filename="count")
        request = dict(target=target, command_id="recover")
        with connect(fresh) as runner:
            listed(runner, True)
            guest(runner, third, "test ! -e count")
            blob.write_bytes(approved[:-1] + bytes([approved[-1] ^ 1]))
            runner.call("list_dependencies", deny=True)
            runner.call("restore_dependency", deny=True, **request)
            blob.write_bytes(approved)
            listed(runner, True)
        assert all(op != "put" for op, _ in worker.transfers)

        def done(offset):
            return fresh / third / f"done-recover@{offset}.json"

        # Discard each successful PUT response. Reopen MCP between calls.
        # A confirmed offset is skipped, a pending one uses put-receipt only.
        for offset in (0, BLOCK):
            with lost_replies(api, worker, [("put", offset)]) as address:
                with connect(fresh, address=address) as runner:
                    runner.call("restore_dependency", deny=True, **request)
            assert not done(offset).exists()
            assert (fresh / third / f"put-recover@{offset}.json").is_file()
            assert [o for op, o in worker.transfers if op == "put"][-1] == offset
        with connect(fresh) as runner:
            expected = dict(cell_id=third, generation=1, filename="count", size=SIZE, sha256=SHA)
            assert runner.call("restore_dependency", **request) == expected
            for offset in (0, BLOCK):
                assert json.loads(done(offset).read_bytes())["reconciled"] is True
            assert [o for op, o in worker.transfers if op == "put"] == [0, BLOCK]
            assert sql("SELECT count(*) FROM operations WHERE verb='put' AND state='ok'") == "2"
            assert guest(runner, third, "sha256sum count") == SHA + "  count"
            assert guest(runner, third, "chmod 700 count\nprintf 'a b\\nc\\n' | ./count -w") == "3"
            print("PASS both lost PUT replies reconciled with two total writes, verified tool ran offline")
            runner.call("restore_dependency", deny=True, target=target, command_id="overwrite")
            assert guest(runner, third, "sha256sum count") == SHA + "  count"
            guest(runner, third, "printf edited > count")
            runner.call("restore_dependency", deny=True, **request)
            assert guest(runner, third, "cat count") == "edited"
            result = runner.call("remove_cached_dependency", **CHOICE)
            assert result == dict(hit, cached=False)
            listed(runner, False)
            assert not blob.exists()
            runner.call("restore_dependency", deny=True, **request)
            assert guest(runner, third, "cat count") == "edited"
            print("PASS overwrite refused, changed destination detected and explicit removal preserved guest data")

    assert worker.launches == 3 and list(root.iterdir()) == [path]
    charged(0)
    print("PASS three independent ARM64 Cells deleted with disk, unit and quota evidence")
