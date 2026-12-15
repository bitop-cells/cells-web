"""Exercise a project reader across the lifetime of one isolated ARM64 Cell."""

from contextlib import ExitStack, closing
import secrets
from uuid import UUID

from compute_fixture import (
    EXPECTED_TOOLS, _Client, _assert_cells_match, _mkdir_private, _project_args,
    _projects, _wait_for_status,
)
from firecracker.client import exchange


SPEC = {"class": "nano", "image": "ubuntu", "arch": "arm64", "network": "isolated", "ttl": 300}


def _probe(client, cid, generation, nonce, *, fresh=False):
    command = r"""set -euo pipefail
test "$(uname -m)" = aarch64
test "$(ls -1A /sys/class/net)" = lo
cmdline=$(</proc/cmdline)
[[ ! $cmdline =~ (^|[[:space:]])cells\.(project|packages)(=|[[:space:]]|$) ]]
"""
    if fresh:
        command += 'entries=$(ls -Ab /work)\ntest -z "$entries"\n'
        command += f"echo {nonce} > /work/marker\n"
    command += "cat /proc/sys/kernel/random/boot_id /work/marker"
    boot, marker = client.run(cid, generation, "reader-" + secrets.token_hex(8), command).splitlines()
    assert str(UUID(boot)) == boot and marker == nonce
    return boot


def verify_guest(tmp, open_mcp, sql, worker, restart_controller, proof):
    launches = worker.launches

    def connect(folder):
        journal = _mkdir_private(tmp / folder)
        return closing(_Client(*open_mcp(compute=journal, principal="compute-one")))

    def reservations(count):
        assert sql("SELECT count(*) FROM assignments") == str(count)
        assert sql("SELECT count(*) FROM ownership WHERE released_at IS NULL") == str(count)

    def empty(client):
        assert worker.record is None
        assert exchange(worker.host, ["list"], timeout=35) == []
        assert client.call("list_cells") == {"cells": []}
        reservations(0)

    def check_cell(reply, state, generation):
        for row in (reply, worker.record):
            _assert_cells_match(row, cell, state=state, generation=generation)
        assert worker.launches == launches + 1
        reservations(1)

    def delete(client, cid, generation):
        receipt = client.call("delete_cell", cell_id=cid, generation=generation)
        assert receipt == {"cell_id": cid, "disk_removed": True, "unit_removed": True}

    def retire(client, revision):
        result = client.call("set_project", **_project_args("field", revision, delete=True))
        assert _projects(result) == before

    def cleanup():
        # A lost reply can leave a live Cell or project and an unusable MCP stream.
        with connect("reader-guest-cleanup") as client:
            record = worker.record
            try:
                if record is not None:
                    cid, generation = record["id"], record["generation"]
                    try:
                        if record["state"] == "running":
                            client.call("stop_cell", cell_id=cid, generation=generation)
                    finally:
                        delete(client, cid, generation)
            finally:
                projects = _projects(client.call("list_projects"))
                if "field" in projects:
                    retire(client, projects["field"][0])

    with connect("reader-guest") as client, ExitStack() as fallback:
        assert {tool["name"] for tool in client.tools()} == EXPECTED_TOOLS
        empty(client)
        before = _projects(client.call("list_projects"))
        assert "field" not in before
        fallback.callback(cleanup)

        cell = client.call("create_cell", request_id=secrets.token_hex(16), **SPEC)
        check_cell(cell, "running", 1)
        assert cell["network"] == "none" and cell["image"] == "ubuntu:24.04"
        assert cell["max_run_seconds"] == SPEC["ttl"]
        cid, nonce = cell["id"], secrets.token_hex(16)
        boot = _probe(client, cid, 1, nonce, fresh=True)

        members = {"demo": cid}
        result = client.call("set_project", **_project_args("field", 0, members))
        current = client.call("list_projects")
        listed = _projects(current)
        assert listed == _projects(result)
        project, = (row for row in current["projects"] if row["name"] == "field")
        revision = project["revision"]
        assert listed == {**before, "field": (revision, members)}

        with proof(project, nonce) as reader:
            reader.visible()
            restart_controller(lambda roster: None)
            check_cell(_wait_for_status(client, cid), "running", 1)
            assert _probe(client, cid, 1, nonce) == boot
            reader.visible()

            check_cell(client.call("stop_cell", cell_id=cid, generation=1), "stopped", 1)
            reader.visible()
            check_cell(client.call("start_cell", cell_id=cid, generation=1), "running", 2)
            assert _probe(client, cid, 2, nonce) != boot
            reader.visible()

            check_cell(client.call("stop_cell", cell_id=cid, generation=2), "stopped", 2)
            delete(client, cid, 2)
            empty(client)
            # Release alone must invalidate the reader at the original revision.
            assert _projects(client.call("list_projects")) == {**before, "field": (revision, {})}
            reader.denied()

        retire(client, revision)
        assert _projects(client.call("list_projects")) == before
        empty(client)
        assert worker.launches == launches + 1
        fallback.pop_all()
    print("PASS isolated ARM64 project reader survives controller and guest restarts, denied on release")
