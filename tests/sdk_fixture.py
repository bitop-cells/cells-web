"""Exercise both public SDKs, each with its own launcher and journal."""
from contextlib import closing
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import time
from uuid import UUID

from compute_fixture import _Client, _hybrid, _mkdir_private
from firecracker.client import exchange


def python_call(sdk, config, op, args):
    with sdk.Client(**config, timeout=55) as client:
        def cell():
            return sdk.Cell(**{**args["cell"], "resources": sdk.Resources(**args["cell"]["resources"])})

        try:
            if op == "list":
                return [asdict(row) for row in client.list_cells(args.get("key"))]
            if op == "subscribe":
                pages = client.subscribe_events(args["after"], limit=args["limit"], max_pages=2)
                return json.loads(json.dumps([asdict(p) for p in pages]))
            methods = {
                "events": lambda: client.read_events(args["after"], limit=args["limit"]),
                "recover": lambda: client.recover(args["key"]),
                "status": lambda: client.status(args["id"]),
                "preview": client.preview,
                "create": lambda: client.create(args["key"], arch=args.get("arch", "arm64")),
                "exec": lambda: client.exec(cell(), args["command"], command_id=sdk.command_id()),
                "upload": lambda: client.upload(cell(), args["name"], args["data"], command_id=sdk.command_id()),
                "download": lambda: client.download(cell(), args["name"]),
                "stop": lambda: client.stop(cell()),
                "start": lambda: client.start(cell()),
                "delete": lambda: client.delete(cell()),
            }
            return json.loads(json.dumps(asdict(methods[op]())))
        except sdk.CellsError as exc:
            return dict(error=exc.kind, unknown=isinstance(exc, sdk.OutcomeUnknown), reference=exc.reference)


def node_call(config, op, args):
    data = json.dumps(dict(config=config, op=op, args=args)).encode()
    return json.loads(subprocess.check_output(
        ["node", Path(__file__).with_name("sdk_node.mjs")], input=data,
        env={"PATH": os.environ["PATH"]}, timeout=80,
    ))


PROBE = r"""set -euo pipefail
test "$(uname -m)" = aarch64
test "$(ls -1A /sys/class/net)" = lo
cmdline=$(</proc/cmdline)
[[ ! $cmdline =~ (^|[[:space:]])cells\.(project|packages)(=|[[:space:]]|$) ]]
cat /proc/sys/kernel/random/boot_id
"""


def _sdk(root):
    sys.path.insert(0, str(root / "cells-mcp/sdk/python"))
    try:
        import bitop_cells as sdk
        return sdk
    finally:
        sys.path.pop(0)


def verify_preview(tmp, root, api, launcher, sql):
    """Ordinary SDK preview targets AMD64. This site uses simulated inventory."""
    sdk = _sdk(root)
    before = sql("SELECT count(*) FROM operations")
    for language in ("python", "node"):
        config = dict(executable=str(launcher), address=api, runner="compute-one",
                      credentials=str(tmp / "compute-one"),
                      journal=str(_mkdir_private(tmp / ("sdk-preview-" + language))))
        end = time.monotonic() + 40
        while True:
            result = (python_call(sdk, config, "preview", {}) if language == "python"
                      else node_call(config, "preview", {}))
            if result == dict(decision="fits", reasons=[]):
                break
            assert time.monotonic() < end and (result.get("decision") == "unknown"
                                               or result.get("error") == "tool"), result
            time.sleep(0.2)
    assert sql("SELECT count(*) FROM operations") == before
    print("PASS Python and Node AMD64 previews, simulated capacity and no operations")


def _remove_unrecorded(host, runner, key):
    """If launch never reached the mirror, check only this disposable lab's exact sandbox."""
    remaining = exchange(host, ["list"], timeout=35)
    if not remaining:
        return
    assert len(remaining) == 1
    cell = remaining[0]
    digest = sha256(f"cells/compute/v1/{runner}/launch/{key}".encode()).hexdigest()
    assert cell["name"] == "sandbox-" + digest[:12] and cell["generation"] == 1
    ref = cell["id"] + "@1"
    if cell["state"] == "running":
        assert exchange(host, ["stop", ref], timeout=35)["state"] == "stopped"
    else:
        assert cell["state"] == "stopped"
    assert exchange(host, ["delete", ref], timeout=35) == dict(
        id=cell["id"], state="deleted", disk_removed=True, unit_removed=True)
    assert exchange(host, ["list"], timeout=35) == []


def verify_sdks(tmp, root, open_mcp, sql, worker, restart, api, curl, launcher):
    sdk = _sdk(root)
    runner = "compute-one"

    def ready():
        end = time.monotonic() + 45
        while time.monotonic() < end:
            code, reply = _hybrid(curl, tmp, api, runner, "POST", "/v1/placements/preview",
                                  {"class": "nano", "image": "ubuntu", "arch": "arm64", "ttl": 300},
                                  idempotency=False)
            if (code, reply) == (200, {"decision": "fits", "reasons": []}):
                return
            assert code == 503 or (code == 200 and reply["decision"] == "unknown"), (code, reply)
            time.sleep(0.2)
        raise AssertionError("ARM64 worker never became ready")

    def count(verb):
        return int(sql(f"SELECT count(*) FROM operations WHERE actor='{runner}' "
                       f"AND verb='{verb}' AND state='ok'"))

    def inventory(active):
        assert int(sql("SELECT count(*) FROM assignments")) == int(active)
        assert int(sql("SELECT count(*) FROM ownership WHERE released_at IS NULL")) == int(active)
        assert (worker.record is not None) == active
        if not active:
            assert exchange(worker.host, ["list"], timeout=35) == []

    def exercise(first, second, lost):
        ready()
        inventory(False)
        folder = _mkdir_private(tmp / ("sdk-" + sdk.request_id()))
        journals = {name: _mkdir_private(folder/name) for name in ("python", "node", "other")}
        relay = folder / "relay"
        shutil.copyfile(Path(__file__).with_name("sdk_relay.py"), relay)
        relay.chmod(0o700)
        (folder / "launcher").symlink_to(launcher)

        def call(lang, op, *, principal=runner, **args):
            program = relay if lost and op == "create" else launcher
            journal = journals[lang if principal == runner else "other"]
            cfg = dict(executable=str(program), address=api, runner=principal,
                       credentials=str(tmp / principal), journal=str(journal))
            if lang == "python":
                return python_call(sdk, cfg, op, args)
            return node_call(cfg, op, args)

        request = sdk.request_id()
        starts, runs, deletes = worker.launches, count("run"), count("delete")
        assert call(first, "list") == []
        began = int(time.time())
        launch_recorded = False
        try:
            created = call(first, "create", key=request)
            launch_recorded = worker.record is not None
            replied = int(time.time())
            if lost:
                assert created == dict(error="transport", unknown=True, reference=request), created
                assert not list(journals[second].iterdir())
            inventory(True)
            assert call(second, "list", key=sdk.request_id()) == []
            current = call(second, "recover", key=request)
            if lost:
                assert json.loads((folder / "lost").read_text()) == dict(request_id=request, cell=current)
            else:
                assert current == created, created
            cid, expiry = current["id"], current["expires_at"]
            assert began <= replied and began + 295 <= expiry <= replied + 305
            assert current == dict(id=cid, state="running", generation=1, expires_at=expiry,
                                   image="ubuntu:24.04", network="none", max_run_seconds=300,
                                   resources=dict(vcpu=1, memory_mib=512, disk_gib=1)), current
            assert worker.record["id"] == cid and worker.record["expires_at"] == expiry
            assert worker.launches == starts + 1 and count("run") == runs + 1
            assert call(first, "preview") == dict(decision="blocked", reasons=["quota_exceeded"])
            assert call(first, "list", principal="compute-two") == []
            assert call(first, "status", id=cid, principal="compute-two")["error"] == "tool"
            assert call(first, "status", id=cid) == current

            if lost:
                def probe(lang, state, extra):
                    result = call(lang, "exec", cell=state, command=PROBE+extra)
                    assert result["exit_code"] == 0 and result["truncated"] is False
                    return str(UUID(result["untrusted_output"].strip()))

                boot = probe(first, current, 'test -z "$(ls -Ab /work)"')
                marker = secrets.token_hex(16)
                data = "SDK ✓ " + marker + "\n"
                sent = call(first, "upload", cell=current, name="marker", data=data)
                assert sent["bytes"] == len(data.encode())
                received = call(second, "download", cell=current, name="marker")
                assert received == {"sha256": sent["sha256"], "untrusted_text": data}
                assert call(second, "exec", cell=current, command="printf checked; exit 17") == dict(
                    exit_code=17, untrusted_output="checked", truncated=False)
                restart(lambda roster: None)
                with closing(_Client(*open_mcp(compute=_mkdir_private(folder/"ready"), principal=runner))) as c:
                    from compute_fixture import _wait_for_status
                    assert _wait_for_status(c, cid) == current
                assert call(second, "status", id=cid) == current
                marker_check = f'test "$(cat /work/marker)" = "SDK ✓ {marker}"'
                assert probe(second, current, marker_check) == boot
                stopped = call(second, "stop", cell=current)
                assert stopped == dict(current, state="stopped")
                inventory(True)
                newer = call(first, "start", cell=stopped)
                assert newer == dict(current, generation=2)
                denied = call(second, "exec", cell=current, command="touch /work/stale")
                assert denied["error"] == "tool" and denied["unknown"] is True, denied
                assert probe(second, newer, marker_check + "\ntest ! -e /work/stale") != boot
                current = newer

            stopped = call(first, "stop", cell=current)
            assert stopped == dict(current, state="stopped")
            assert call(second, "delete", cell=stopped) == dict(cell_id=cid, disk_removed=True, unit_removed=True)
            assert call(first, "list", key=request) == [] and call(second, "list") == []
            assert call(first, "recover", key=request) == dict(
                error="no assignment", reference=request, unknown=True)
            inventory(False)
            assert count("delete") == deletes + 1 and worker.launches == starts + 1 and count("run") == runs + 1
            case = "lost launch, verified files, controller and guest restarts" if lost else "confirmed launch"
            print(f"PASS SDK {first} to {second}, {case}, one launch and verified release")
        finally:
            # A failure can occur before either client learns the Cell ID.
            record = worker.record
            if record:
                with closing(_Client(*open_mcp(compute=_mkdir_private(folder/"cleanup"), principal=runner))) as c:
                    target = dict(cell_id=record["id"], generation=record["generation"])
                    try:
                        if record["state"] == "running":
                            c.call("stop_cell", **target)
                    finally:
                        c.call("delete_cell", **target)
            elif not launch_recorded:
                _remove_unrecorded(worker.host, runner, request)
            inventory(False)

    for lost in (True, False):
        exercise("python", "node", lost)
        exercise("node", "python", lost)
