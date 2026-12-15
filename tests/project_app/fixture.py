"""An agent deploys three Cells with the ordinary signed launcher. No API shortcuts."""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess as sp
import sys

from compute_fixture import (_Client, EXPECTED_TOOLS, PEER_RUNNER,
                             PROJECT_RUNNER, _mkdir_private, _projects)
from .links import SEED, denied_routes, hold, sessions


def verify_app(tmp, root, api, sql, open_mcp, worker, binary):
    sdk = root / "cells-mcp/sdk/python"
    state = _mkdir_private(tmp / "deployment").resolve()
    journal = _mkdir_private(tmp / "app-compute").resolve()
    target = (tmp / PROJECT_RUNNER).resolve()
    folder = _mkdir_private(tmp / "app-relay").resolve()
    (folder / "launcher").symlink_to(Path(binary).resolve())
    relay = folder / "relay"
    shutil.copyfile(Path(__file__).with_name("relay.py"), relay)
    relay.chmod(0o700)
    env = dict(PYTHONPATH=str(sdk), PATH=os.environ["PATH"], CELLS_MCP=str(relay),
               CELLS_APP_BUNDLE=os.environ["CELLS_APP_BUNDLE"],
               CELLS_API_ADDRESS=api, CELLS_RUNNER_DIR=str(target),
               CELLS_RUNNER_PRINCIPAL=PROJECT_RUNNER, CELLS_COMPUTE_DIR=str(journal))

    def invoke(action, expect_error=False):
        result = sp.run([sys.executable, "-B", "-Werror", "-m", "bitop_cells.application",
                         action, "--state", str(state)], capture_output=True, env=env, cwd=tmp, timeout=120)
        if expect_error:
            assert result.returncode == 1 and not result.stdout
            return result.stderr
        if result.returncode or result.stderr:
            path = state / "state.json"
            steps = list(json.loads(path.read_bytes())["steps"]) if path.exists() else []
            raise AssertionError((action, steps, result.returncode, result.stderr[:300]))
        return json.loads(result.stdout)

    def client(role=PROJECT_RUNNER):
        directory = _mkdir_private(tmp / ("app-check-" + secrets.token_hex(8)))
        return closing(_Client(*open_mcp(compute=directory, principal=role)))

    def lose(action, tool):
        with (folder / "drop").open("x") as flag:
            flag.write(tool)
        assert b"outcome unknown" in invoke(action, expect_error=True)
        assert (folder / ("lost-" + tool)).read_text() == tool
        checkpoint = ledger()
        post = invoke("status")
        assert ledger() == checkpoint and post["unconfirmed"] == []
        return post

    def ledger():
        return tuple(int(sql(f"SELECT count(*) FROM {table}")) for table in (
            "operations", "activity", "assignments", "ownership WHERE released_at IS NULL"))

    assert ledger()[2:] == (0, 0)
    before = sql("SELECT count(*) FROM operations WHERE actor <> 'compute-group'")
    with client() as account:
        assert {t["name"] for t in account.tools()} == EXPECTED_TOOLS
        assert account.call("list_cells") == {"cells": []}
        assert not _projects(account.call("list_projects"))
        assert not account.call("list_project_connections")["connections"]
    plan = invoke("plan")
    assert not list(state.iterdir())
    assert plan["roles"] == ["db", "api", "web"]
    assert plan["rules"] == [{"from": "web", "to": "api", "port": 8000},
                             {"from": "api", "to": "db", "port": 5432}]
    assert set(lose("up", "create_cell")["cells"]) == {"db"}
    grouped = lose("up", "set_project")
    assert grouped["revision"] == 1 and grouped["connection"] is None
    with client() as account:
        probe = f"perl /work/service.pl probe {grouped['project']}"
        assert account.run(grouped["cells"]["web"]["cell_id"], 1, "p" + secrets.token_hex(10),
                           f"{probe}; test $? -eq 1") == "unavailable"
    chunks = 0
    for filename, spec in plan["binary"].items():
        size = spec["bytes"]
        expected = [("put", filename, offset, min(49152, size-offset))
                    for offset in range(0, size, 49152)]
        assert [row for row in worker.transfers if row[1] == filename] == expected
        chunks += len(expected)
    print("PASS stock Ubuntu Base AMD64, offline PostgreSQL uploads and pre-grant denial")
    assert lose("up", "connect_project")["connection"]["state"] == "confirmed"
    up = invoke("up")
    assert up["verified"] and up["plan"] == plan["plan"] and not up["unconfirmed"]
    assert up["revision"] == 1 and up["connection"]["state"] == "confirmed"
    assert up["connection"]["rules"] == plan["rules"]
    assert set(up["cells"]) == {"web", "api", "db"} and len(worker.launches) == 3
    cells = {k: v["cell_id"] for k, v in up["cells"].items()}
    page = ledger()
    assert page[2:] == (3, 3)
    assert worker.capacity({cid: w["record"] for cid, w in worker.guests.items()})[1]["vcpu"] == 0
    for row in worker.launches:
        assert row["--network"] == "project" and row["--class"] == "nano"
    assert invoke("status")["cells"] == up["cells"]
    assert invoke("up")["cells"] == up["cells"]
    assert page == ledger()
    print("PASS three isolated workloads, unchanged launcher, exact project grant and fresh-client status")

    with client(PEER_RUNNER) as peer:
        assert not _projects(peer.call("list_projects"))
        assert not peer.call("list_project_connections")["connections"]
        peer.call("sandbox_status", deny=True, cell_id=cells["web"])
        peer.call("disconnect_project", deny=True, request_id=secrets.token_hex(16),
                  name=up["project"], revision=1)
    assert page == ledger()

    with client() as account:
        assert _projects(account.call("list_projects")) == {up["project"]: (1, cells)}
        def guest(role, cmd):
            return account.run(cells[role], 1, "t" + secrets.token_hex(10), cmd)
        changed = secrets.token_hex(16)
        assert guest("db", "stat -c %u:%g /work/sample-db") == "65534:65534"
        guest("db", SEED + " -XwqAt -v ON_ERROR_STOP=1 -h /work/sample-db -U seed -d app "
              f'''-c "UPDATE public.sample SET value='{changed}' WHERE id=1"''')
        new = invoke("verify")
        assert new["verified"] and new["sample_sha256"] == sha256(json.dumps(changed).encode()).hexdigest()
        assert new["sample_sha256"] != up["sample_sha256"]
        assert changed not in (state / "state.json").read_text()
        print("PASS changed PostgreSQL row reached the frontend over two private DNS names and TCP links")
        _, db = denied_routes(guest, account, cells, up["project"])
        hold(guest, account, cells, up["project"], db)
        off = lose("disconnect", "disconnect_project")
        assert off["connection"] is None and off["withdrawal"] == "absent_before_expiry"
        sessions(guest, 0)
        probe = f"perl /work/service.pl probe {up['project']}"
        assert guest("web", f"{probe}; test $? -eq 1") == "unavailable"
    assert b"no complete confirmed" in invoke("verify", expect_error=True)
    done = invoke("down")
    assert done["cleanup_verified"] and done["retired"] and done["removed"] == plan["roles"]
    assert done["cells"] == {} and not done["unconfirmed"]
    assert ledger()[2:] == (0, 0) and len(worker.launches) == 3
    worker.assert_clean()
    assert sql("SELECT count(*) FROM operations WHERE actor <> 'compute-group'") == before
    with client() as account:
        assert not _projects(account.call("list_projects"))
        assert not account.call("list_project_connections")["connections"]
        assert account.call("list_cells") == {"cells": []}
    counts = ledger()
    assert invoke("down") == done and ledger() == counts
    calls = (folder / "calls").read_text().splitlines()
    for name, count in (("create_cell", 3), ("start_process", 3), ("upload_file", 4),
                        ("set_project", 2), ("connect_project", 1), ("disconnect_project", 1),
                        ("upload_chunk", chunks), ("delete_cell", 3)):
        assert calls.count(name) == count, name
    print("PASS four lost confirmations recovered by inspection with no repeated mutations")
    print("PASS explicit withdrawal, project retirement, three confirmed deletions and no held capacity")
