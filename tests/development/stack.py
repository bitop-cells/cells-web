"""Run the same MCP tools on the pinned development drive."""

from contextlib import closing, contextmanager
import secrets

from compute_fixture import EXPECTED_TOOLS, _Client, _assert_cells_match, _mkdir_private
from firecracker.client import exchange
from . import workload


def verify_development(tmp, open_mcp, sql, worker):
    session = open_mcp(compute=_mkdir_private(tmp / "development"), principal="compute-one")
    with closing(_Client(*session)) as runner:
        tools = runner.tools()
        assert len(tools) == 24 and {t["name"] for t in tools} == EXPECTED_TOOLS
        spec = {"class": "nano", "image": "ubuntu", "ttl": 300, "arch": "arm64", "network": "isolated"}
        def reservations(n):
            assert sql("SELECT count(*) FROM assignments") == str(n)
            assert sql("SELECT count(*) FROM ownership WHERE released_at IS NULL") == str(n)

        @contextmanager
        def fresh(index):
            launched = runner.call("create_cell", request_id=secrets.token_hex(16), **spec)
            cid = launched["id"]

            def check(result, state, generation):
                for row in (result, worker.record):
                    _assert_cells_match(row, launched, state=state, generation=generation)
                assert [worker.record[k] for k in ("vcpu", "memory_mib", "disk_mib")] == [1, 512, 1024]
                assert worker.record["max_run_seconds"] == 300

            try:
                assert worker.launches == index
                check(launched, "running", 1)
                reservations(1)
                yield cid, check
            finally:
                assert worker.record and worker.record["id"] == cid
                generation = worker.record["generation"]
                if worker.record["state"] == "running":
                    check(runner.call("stop_cell", cell_id=cid, generation=generation), "stopped", generation)
                assert runner.call("delete_cell", cell_id=cid, generation=generation) == {
                    "cell_id": cid, "disk_removed": True, "unit_removed": True,
                }
                assert worker.record is None and exchange(worker.host, ["list"], timeout=35) == []
                reservations(0)
                print("PASS verified disk and unit cleanup, empty supervisor, no assignments or reservations")

        with fresh(1) as (cid, check):
            marker = workload.build(runner, cid)
            print("PASS ARM64 Ubuntu development Cell, Go format, offline build, unit test and execution")
            check(runner.call("stop_cell", cell_id=cid, generation=1), "stopped", 1)
            reservations(1)
            check(runner.call("start_cell", cell_id=cid, generation=1), "running", 2)
            workload.retained(runner, cid, marker)
            print("PASS original lease, executable and random input retained on generation 2")
        with fresh(2) as (other, _):
            assert other != cid
            workload.probe(runner, other, 1)
            print("PASS fresh Cell has pinned tools and no previous project or build cache")
