"""Exercise a shared scratch budget across two isolated ARM64 guests."""

from contextlib import closing, contextmanager
import secrets
import time
from uuid import UUID

from compute_fixture import (
    EXPECTED_TOOLS, _Client, _assert_cells_match, _hybrid, _mkdir_private, _wait_for_status,
)
from firecracker.client import exchange


ONE, TWO = "compute-one", "compute-two"
PREVIEW = {"class": "nano", "image": "ubuntu", "arch": "arm64", "ttl": 300}
FITS = {"decision": "fits", "reasons": []}
FULL = {"decision": "blocked", "reasons": ["quota_exceeded"]}


def _probe(client, cid, generation, nonce, *, fresh):
    command = r"""set -euo pipefail
test "$(uname -m)" = aarch64
test "$(ls -1A /sys/class/net)" = lo
[[ ! $(</proc/cmdline) =~ cells\.(project|packages)=1 ]]
"""
    if fresh:
        command += 'entries=$(ls -Ab /work)\ntest -z "$entries"\n'
        command += f"echo {nonce} > /work/marker\n"
    command += "cat /proc/sys/kernel/random/boot_id /work/marker"
    boot, observed = client.run(cid, generation, "budget-" + secrets.token_hex(8), command).splitlines()
    assert str(UUID(boot)) == boot and observed == nonce
    return boot


def verify_guest(tmp, open_mcp, sql, worker, restart_controller, api, curl):
    # The simulated phase has already left released charges and run receipts.
    charges = int(sql("SELECT count(*) FROM team_charges"))
    runs = int(sql("SELECT count(*) FROM operations WHERE verb='run'"))
    launches = worker.launches

    def ledger(n, actor=None, cid=None):
        assert worker.launches == launches + n
        live = int(actor is not None)
        counts = sql("""
            SELECT (SELECT count(*) FROM team_charges),
                   (SELECT count(*) FROM operations WHERE verb='run'),
                   (SELECT count(*) FROM assignments),
                   (SELECT count(*) FROM ownership WHERE released_at IS NULL)
        """)
        assert counts == f"{charges + n}|{runs + n}|{live}|{live}", counts
        active = sql("""
            SELECT actor, cell_id, team, vcpu, memory_mib, scratch_gib
            FROM team_charges JOIN ownership USING(request_id) WHERE released_at IS NULL
        """)
        assert active == (f"{actor}|{cid}|alpha|1|768|1" if live else ""), active

    def preview(actor):
        # Ordinary MCP preview has no architecture field. Qualify the read
        # directly on the controller without sending a launch key.
        return _hybrid(curl, tmp, api, actor, "POST", "/v1/placements/preview",
                       PREVIEW, idempotency=False)

    def wait_for_fit(actor):
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            code, result = preview(actor)
            if (code, result) == (200, FITS):
                return
            assert code == 503 or (code == 200 and result["decision"] == "unknown"), (code, result)
            time.sleep(0.2)
        raise AssertionError("ARM64 worker did not register with capacity")

    def denied(cid):
        # A second nano fits both runner quotas and all team limits except scratch.
        ledger(1, ONE, cid)
        assert preview(TWO) == (200, FULL)
        key = secrets.token_hex(16)
        body = dict(PREVIEW, name="sandbox-" + key[:12], start=True, trust="private", network="none")
        code, result = _hybrid(curl, tmp, api, TWO, "POST", "/v1/cells", body, key)
        assert code == 429, (code, result)
        event = sql(f"SELECT actor, verb FROM operations WHERE request_id='{key}'")
        assert event == f"{TWO}|run-refused", event
        ledger(1, ONE, cid)

    def connect(actor):
        journal = _mkdir_private(tmp / ("budget-guest-" + actor))
        return closing(_Client(*open_mcp(compute=journal, principal=actor)))

    def empty():
        assert worker.record is None and exchange(worker.host, ["list"], timeout=35) == []

    def check_cell(reply, original, state, generation):
        for row in (reply, worker.record):
            _assert_cells_match(row, original, state=state, generation=generation)

    @contextmanager
    def allocation(client, actor, n):
        try:
            cell = client.call("create_cell", request_id=secrets.token_hex(16),
                               network="isolated", **PREVIEW)
            check_cell(cell, cell, "running", 1)
            assert cell["network"] == "none" and cell["image"] == "ubuntu:24.04"
            assert cell["max_run_seconds"] == PREVIEW["ttl"]
            ledger(n, actor, cell["id"])
            yield cell
            assert worker.record["id"] == cell["id"]
        finally:
            # Even a failed assertion or a lost launch reply can leave a live unit.
            record = worker.record
            if record is not None:
                target = dict(cell_id=record["id"], generation=record["generation"])
                try:
                    if record["state"] == "running":
                        stopped = client.call("stop_cell", **target)
                        check_cell(stopped, record, "stopped", record["generation"])
                    ledger(n, actor, record["id"])
                finally:
                    receipt = client.call("delete_cell", **target)
                    assert receipt == {
                        "cell_id": record["id"], "disk_removed": True, "unit_removed": True,
                    }
            empty()
        ledger(n)
        assert client.call("list_cells") == {"cells": []}

    empty()
    ledger(0)
    with connect(ONE) as one, connect(TWO) as two:
        for client in (one, two):
            assert {tool["name"] for tool in client.tools()} == EXPECTED_TOOLS
        wait_for_fit(ONE)
        assert preview(TWO) == (200, FITS)
        with allocation(one, ONE, 1) as first:
            cid = first["id"]
            nonce = secrets.token_hex(16)
            boot = _probe(one, cid, 1, nonce, fresh=True)
            check_cell(one.call("stop_cell", cell_id=cid, generation=1), first, "stopped", 1)
            denied(cid)

            restart_controller(lambda roster: None)
            check_cell(_wait_for_status(one, cid), first, "stopped", 1)
            assert two.call("list_cells") == {"cells": []}
            denied(cid)
            check_cell(one.call("start_cell", cell_id=cid, generation=1), first, "running", 2)
            reboot = _probe(one, cid, 2, nonce, fresh=False)
            assert reboot != boot
            denied(cid)
            print("PASS ARM64 scratch charge and nonce survive stop, controller restart and a new boot")

        wait_for_fit(TWO)
        with allocation(two, TWO, 2) as second:
            assert second["id"] != cid
            assert one.call("list_cells") == {"cells": []}
            other = _probe(two, second["id"], 1, secrets.token_hex(16), fresh=True)
            assert other not in (boot, reboot)
        assert preview(ONE) == (200, FITS)
        print("PASS second runner blocked until verified deletion, fresh ARM64 disk and clean release")
