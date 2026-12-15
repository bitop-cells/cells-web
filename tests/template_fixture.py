"""Pinned launch configuration, architecture-aware preview and recovery via ordinary MCP."""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
import secrets
import time

from compute_fixture import EXPECTED_TOOLS, _Client, _assert_cells_match, _hybrid, _mkdir_private
from firecracker.client import exchange


RUNNER = "compute-one"
TOOLS = {"list_cell_templates", "preview_cell_template", "launch_cell_template"}
LIMITS = {"vcpu": 1, "memory_mib": 512, "disk_gib": 1}
SPEC = {"class": "nano", "image": "ubuntu", "arch": "arm64", "ttl": 300, "network": "isolated"}
FITS = {"decision": "fits", "reasons": []}
FULL = {"decision": "blocked", "reasons": ["quota_exceeded"]}
NO_SITE = {"decision": "blocked", "reasons": ["no_private_site"]}


class LostResponse(Exception):
    """Only the test transport sees the successful JSON-RPC result."""


def lose_one_result(send):
    def intercepted(method, params, number):
        reply = send(method, params, number)
        if method == "tools/call" and params["name"] == "launch_cell_template":
            result = reply["result"]
            assert not result.get("isError")
            assert result["structuredContent"]["state"] == "running"
            raise LostResponse
        return reply
    return intercepted


def wait_for_placement(runner, choice):
    # Controller restarts may precede worker registration. Only retry reads.
    end = time.monotonic() + 20
    while time.monotonic() < end:
        runner.number += 1
        params = {"name": "preview_cell_template", "arguments": choice}
        result = runner.send("tools/call", params, runner.number)["result"]
        if result.get("isError"):
            assert result["content"] == [
                {"type": "text", "text": "The preview service or quota ledger is busy. Try again later."}
            ]
        else:
            review = result["structuredContent"]
            if review["placement"] == FITS:
                return review
            assert review["placement"]["decision"] == "unknown", review
        time.sleep(0.2)
    raise AssertionError("no matching template placement within the deadline")


def direct(tmp, api, curl, role=RUNNER, *, key=False, **overrides):
    body = {k: SPEC[k] for k in ("class", "image", "arch", "ttl")}
    body.update(overrides)
    return _hybrid(curl, tmp, api, role, "POST", "/v1/placements/preview", body, idempotency=key)


def verify_ordinary_preview(tmp, api, sql, curl):
    """The standard controller must reject an explicit architecture."""
    before = sql("SELECT count(*) FROM operations")
    for arch in ("amd64", "arm64"):
        assert direct(tmp, api, curl, arch=arch)[0] == 400
    assert sql("SELECT count(*) FROM operations") == before
    print("PASS standard controller rejects the experimental placement field")


def verify_templates(tmp, open_mcp, sql, worker, restart_controller, api, curl):
    path = tmp / "catalog.json"
    rows = [dict(SPEC, name="small-dev"), dict(SPEC, name="x86", arch="amd64")]

    def catalog(runner=RUNNER):
        return json.dumps({"version": 1, "runner": runner, "templates": rows}).encode()

    def settings(data):
        path.write_bytes(data)
        path.chmod(0o600)
        return {"CELLS_TEMPLATES_FILE": str(path),
                "CELLS_TEMPLATES_SHA256": sha256(data).hexdigest()}

    original = catalog()
    digest = sha256(original).hexdigest()
    choice = {"name": "small-dev", "sha256": digest}
    wrong_arch = dict(choice, name="x86")
    expected = {"templates": [dict(row, sha256=digest) for row in rows]}
    journal = _mkdir_private(tmp / "templates")
    env = settings(original)
    launch = "launch_cell_template"

    def reservations(n):
        assert sql("SELECT count(*) FROM assignments") == str(n)
        assert sql("SELECT count(*) FROM ownership WHERE released_at IS NULL") == str(n)

    def runs(n):
        assert worker.launches == n
        assert sql("SELECT count(*) FROM operations WHERE actor='compute-one' AND verb='run'") == str(n)
        assert sql("SELECT count(*) FROM operations WHERE actor='compute-one' AND verb='run' AND state='ok'") == str(n)

    def launch_client(folder, config=env):
        return open_mcp(compute=folder, principal=RUNNER, extra_env=config)

    before = sql("SELECT count(*) FROM operations")
    with closing(_Client(*launch_client(journal, {}))) as disabled:
        assert {t["name"] for t in disabled.tools()} == EXPECTED_TOOLS
        disabled.call("list_cell_templates", deny=True)
        disabled.call(launch, deny=True, request_id=secrets.token_hex(16), **choice)
    for bad in ({k: v} for k, v in env.items()):
        open_mcp(compute=journal, principal=RUNNER, extra_env=bad, expect_error=True)
    open_mcp(compute=journal, principal="compute-two", extra_env=env, expect_error=True)
    open_mcp(compute=journal, principal="compute-task",
             extra_env=settings(catalog("compute-task")), expect_error=True)
    settings(original)
    with closing(_Client(*launch_client(journal))) as runner:
        tools = runner.tools()
        assert len(tools) == 27 and {t["name"] for t in tools} == EXPECTED_TOOLS | TOOLS
        assert runner.call("list_cell_templates") == expected
        assert wait_for_placement(runner, choice) == {
            "template": expected["templates"][0], "resources": LIMITS, "placement": FITS,
        }
        assert runner.call("preview_cell_template", **wrong_arch)["placement"] == NO_SITE
        plain = {k: SPEC[k] for k in ("class", "image", "ttl")}
        assert runner.call("preview_cell", **plain) == NO_SITE
        assert direct(tmp, api, curl) == (200, FITS)
        assert direct(tmp, api, curl, arch="amd64") == (200, NO_SITE)
        for role in ("compute-task", "alice", "compute-owner"):
            assert direct(tmp, api, curl, role)[0] == 403
        for invalid in ({"key": True}, {"arch": "auto"}, {"network": "none"}, {"host": "worker"}):
            assert direct(tmp, api, curl, **invalid)[0] == 400
        for invalid in (dict(choice, name="missing"), dict(choice, sha256="0" * 64),
                        dict(choice, network="internet"), dict(choice, host="worker"),
                        dict(choice, ttl=301), dict(choice, arch="amd64")):
            runner.call("preview_cell_template", deny=True, **invalid)
            runner.call(launch, deny=True, request_id=secrets.token_hex(16), **invalid)
        runner.call(launch, deny=True, request_id=secrets.token_hex(16), **wrong_arch)
        path.write_bytes(original.replace(b"300", b"301"))
        runner.call("list_cell_templates", deny=True)
        runner.call("preview_cell_template", deny=True, **choice)
        runner.call(launch, deny=True, request_id=secrets.token_hex(16), **choice)
        settings(original)
        assert not list(journal.glob("*.json"))
        assert sql("SELECT count(*) FROM operations") == before
        runs(0)
        reservations(0)
    print("PASS catalog gates, pin drift, no field overrides, isolated ARM64 fit, AMD64 refusal and zero writes")

    @contextmanager
    def allocation(index):
        # The outer VM and database also belong to the enclosing ExitStack.
        # If recovery fails early, try normal cleanup from a separate journal.
        try:
            yield
        finally:
            if worker.record is not None:
                assert worker.launches == index
                target = worker.record["id"]
                generation = worker.record["generation"]
                folder = _mkdir_private(tmp / f"template-cleanup-{index}")
                with closing(_Client(*launch_client(folder, {}))) as client:
                    cleanup(client, target, generation)

    def cleanup(runner, target, generation):
        if worker.record["state"] == "running":
            stopped = runner.call("stop_cell", cell_id=target, generation=generation)
            _assert_cells_match(stopped, worker.record, state="stopped", generation=generation)
        reservations(1)
        assert runner.call("delete_cell", cell_id=target, generation=generation) == {
            "cell_id": target, "disk_removed": True, "unit_removed": True,
        }
        assert worker.record is None and exchange(worker.host, ["list"], timeout=35) == []
        reservations(0)

    def probe(runner, target, generation, commands):
        return runner.run(target, generation, "test-" + secrets.token_hex(8),
                          'set -eu\ntest "$(uname -m)" = aarch64\n'
                          'test "$(ls -1A /sys/class/net)" = lo\n'
                          '[[ ! $(</proc/cmdline) =~ cells\\.(project|packages)=1 ]]\n' + commands)

    first = secrets.token_hex(16)
    with allocation(1):
        send, proc = launch_client(journal)
        with closing(_Client(lose_one_result(send), proc)) as lost:
            try:
                lost.call(launch, request_id=first, **choice)
            except LostResponse:
                pass
            else:
                raise AssertionError("test did not lose the successful launch result")
        runs(1)
        reservations(1)
        restart_controller(lambda roster: None)
        # The first runner is full. Use the second runner to wait for link
        # readiness and verify that it cannot see the first runner's assignment.
        secondary = catalog("compute-two")
        second_env = settings(secondary)
        with closing(_Client(*open_mcp(compute=_mkdir_private(tmp / "other-templates"),
                                       principal="compute-two", extra_env=second_env))) as other_runner:
            wait_for_placement(other_runner, dict(choice, sha256=sha256(secondary).hexdigest()))
            assert other_runner.call("list_cells", request_id=first) == {"cells": []}
            assert other_runner.call("list_cells") == {"cells": []}
            target = {"cell_id": worker.record["id"]}
            other_runner.call("sandbox_status", deny=True, **target)
            target["generation"] = 1
            other_runner.call("exec_cell", command_id="foreign", command="true", deny=True, **target)
            for tool in ("stop_cell", "delete_cell"):
                other_runner.call(tool, deny=True, **target)
            assert sql("SELECT count(*) FROM operations WHERE actor='compute-two'") == "0"
        settings(original)
        fresh = _mkdir_private(tmp / "templates-recovery")
        with closing(_Client(*launch_client(fresh))) as runner:
            # Neither the original JSON-RPC response nor the first laptop's files
            # are available to this launcher. Resolve exclusively by request ID.
            assert not list(fresh.glob("*.json"))
            assert runner.call("list_cells", request_id=secrets.token_hex(16)) == {"cells": []}
            [row] = runner.call("list_cells", request_id=first)["cells"]
            cid = row["id"]
            assert set(row) == {"id", "name"}
            key = sha256(f"cells/compute/v1/{RUNNER}/launch/{first}".encode()).hexdigest()[:32]
            assert row["name"] == "sandbox-" + key[:12]
            assert runner.call("preview_cell_template", **choice)["placement"] == FULL
            assert direct(tmp, api, curl) == (200, FULL)
            cell = runner.call("sandbox_status", cell_id=cid)
            _assert_cells_match(cell, worker.record, state="running", generation=1)
            assert cell["resources"] == LIMITS and cell["max_run_seconds"] == SPEC["ttl"]
            assert cell["network"] == "none" and cell["image"] == "ubuntu:24.04"
            intent = json.loads((journal / f"launch-{key}.json").read_bytes())
            assert intent == {"runner": RUNNER, "key": key, "template": choice, "spec": dict(
                SPEC, name=row["name"], image="ubuntu:24.04", network="none", start=True, trust="private")}
            assert json.loads((journal / f"receipt-{key}.json").read_bytes()) == cell
            assert len(list(journal.glob("*.json"))) == 2
            runs(1)
            print("PASS successful launch result withheld, restarted controller, new launcher recovered one existing Cell")

            nonce = secrets.token_hex(16)
            for tool, args in ((launch, choice), ("create_cell", SPEC)):
                reply = runner.call(tool, request_id=first, deny=True, **args)
                assert cid in json.dumps(reply)
                runs(1)
            runner.call(launch, request_id=secrets.token_hex(16), deny=True, **choice)
            assert not list(fresh.glob("launch-*"))
            runs(1)
            boot = probe(runner, cid, 1, f"echo {nonce} > /work/marker; cat /proc/sys/kernel/random/boot_id")
            assert len(boot) == 36
            _assert_cells_match(runner.call("stop_cell", cell_id=cid, generation=1),
                                cell, state="stopped", generation=1)
            reservations(1)
            assert runner.call("preview_cell_template", **choice)["placement"] == FULL
            _assert_cells_match(runner.call("start_cell", cell_id=cid, generation=1),
                                cell, state="running", generation=2)
            next_boot, observed = probe(runner, cid, 2, "cat /proc/sys/kernel/random/boot_id /work/marker").splitlines()
            assert next_boot != boot and len(next_boot) == 36 and observed == nonce
    with closing(_Client(*launch_client(fresh))) as runner:
        print("PASS no duplicate launch, quota charged while stopped, same data and expiry in generation two")
        assert runner.call("list_cells", request_id=first) == {"cells": []}
        assert wait_for_placement(runner, choice)["placement"] == FITS
        for tool, args in ((launch, choice), ("create_cell", SPEC)):
            # Each attempt reaches the controller with the already spent key.
            folder = _mkdir_private(tmp / ("template-duplicate-" + tool))
            with closing(_Client(*launch_client(folder))) as replay:
                reply = replay.call(tool, request_id=first, deny=True, **args)
                assert "Outcome unconfirmed" in json.dumps(reply)
                assert (folder / f"launch-{key}.json").is_file()
                assert not list(folder.glob("receipt-*"))
                runs(1)
        reservations(0)
        second = secrets.token_hex(16)
        with allocation(2):
            other = runner.call(launch, request_id=second, **choice)
            runs(2)
            reservations(1)
            assert other["id"] != cid and other["resources"] == LIMITS
            _assert_cells_match(other, worker.record, state="running", generation=1)
            assert probe(runner, other["id"], 1, "test ! -e /work/marker\ntest ! -L /work/marker\necho clean") == "clean"
        runs(2)
        assert runner.call("list_cells") == {"cells": []}
        print("PASS two isolated template launches, fresh workspace, both units and disks deleted, no quota leaks")
