"""Isolated multi-Cell compute fixture using CELLS_COMPUTE_DIR and an in-memory multi-guest worker."""

import base64
import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path

CELL_ID_RE = re.compile(r"^c-[0-9a-f]{32}$")
EXPECTED_TOOLS = {
    "preview_cell",
    "list_cells",
    "create_cell",
    "sandbox_status",
    "exec_cell",
    "delete_cell",
    "upload_file",
    "download_file",
    "stop_cell",
    "start_cell",
}
CORE_CELL_FIELDS = (
    "id",
    "generation",
    "state",
    "image",
    "network",
    "expires_at",
    "max_run_seconds",
)


def _guest_filename(raw):
    name = raw[6:] if raw.startswith("/work/") else raw
    if (
        not name
        or "/" in name
        or "\\" in name
        or name in (".", "..")
        or ".." in name
        or "\x00" in name
    ):
        return None
    return name


def _parse_mib(raw, suffix, scale):
    if not raw.endswith(suffix):
        raise ValueError(f"invalid resource value: {raw}")
    value = int(raw[: -len(suffix)])
    if value <= 0:
        raise ValueError(f"invalid resource value: {raw}")
    return value * scale


class ComputeWorker:
    """In-memory multi-guest worker substitute for simultaneous Cells."""

    def __init__(self):
        self.launches = []
        self.guests = {}

    def handle(self, op, args, cells):
        if op == "run":
            return self._run(args, cells)
        if op == "status":
            cid = args[1]
            if cid not in cells:
                return None, "cell not found"
            return dict(cells[cid]), None
        if op == "stats":
            return {}, None
        if op in ("exec", "put", "get", "stop", "start", "delete"):
            cid, gen_text = args[1].split("@", 1)
            gen = int(gen_text)
            guest = self.guests.get(cid)
            if guest is None or cid not in cells:
                return None, "cell not found"
            record = guest["record"]
            if record["generation"] != gen:
                return None, "stale Cell generation"
            if op == "exec":
                return self._exec(cid, guest, args[2])
            if op == "put":
                return self._put(cid, guest, args)
            if op == "get":
                return self._get(cid, guest, args)
            if op == "stop":
                if record["state"] != "running":
                    return None, "cell is not running"
                record["state"] = "stopped"
                cells[cid] = dict(record)
                return dict(record), None
            if op == "start":
                if record["state"] != "stopped":
                    return None, "cell is not stopped"
                record["generation"] += 1
                record["state"] = "running"
                cells[cid] = dict(record)
                return dict(record), None
            if op == "delete":
                del self.guests[cid]
                del cells[cid]
                receipt = dict(
                    record,
                    state="deleted",
                    disk_removed=True,
                    unit_removed=True,
                )
                return receipt, None
        raise AssertionError(f"unexpected worker op: {op}")

    def _run(self, args, cells):
        name = args[1]
        if len(args[2:]) % 2 != 0:
            return None, "invalid launch flags"
        flags = dict(zip(args[2::2], args[3::2]))
        cell_class = flags.get("--class", "micro")
        image = flags.get("--image", "ubuntu:24.04")
        network = flags.get("--network", "none")
        ttl = int(flags.get("--ttl", "0"))
        if (
            cell_class not in ("nano", "micro")
            or image not in ("ubuntu:24.04", "busybox")
            or network != "none"
            or not (15 <= ttl <= 3600)
        ):
            return None, "launch policy rejected"
        vcpu = int(flags.get("--cpu", "1"))
        memory_mib = 512 if cell_class == "nano" else 1024
        disk_mib = 1024 if cell_class == "nano" else 4096
        if "--memory" in flags:
            memory_mib = _parse_mib(flags["--memory"], "Mi", 1)
        if "--disk" in flags:
            disk_mib = _parse_mib(flags["--disk"], "Gi", 1024)
        cid = "c-" + secrets.token_hex(16)
        record = dict(
            id=cid,
            name=name,
            state="running",
            generation=1,
            network=network,
            image=image,
            vcpu=vcpu,
            memory_mib=memory_mib,
            disk_mib=disk_mib,
            max_run_seconds=ttl,
            expires_at=int(time.time()) + ttl,
        )
        self.launches.append(dict(flags, name=name, id=cid))
        self.guests[cid] = dict(record=record, files={}, commands=[])
        cells[cid] = dict(record)
        return dict(record), None

    def _exec(self, cid, guest, command):
        if guest["record"]["state"] != "running":
            return None, "cell is not running"
        guest["commands"].append((guest["record"]["generation"], command))
        out = []
        exit_code = 0
        for part in [segment.strip() for segment in command.split("&&")]:
            if not part or part == "true":
                continue
            if part == "false":
                exit_code = 1
                break
            if part in ("hostname", "cell-id"):
                out.append(cid + "\n")
                continue
            if part == "ls":
                names = sorted(guest["files"])
                if names:
                    out.append("\n".join(names) + "\n")
                continue
            if part.startswith("exit "):
                exit_code = int(part[5:].strip())
                if exit_code != 0:
                    break
                continue
            if part.startswith("echo "):
                body = part[5:]
                if " > " in body:
                    text, target = body.rsplit(" > ", 1)
                    fname = _guest_filename(target.strip())
                    if fname is None:
                        out.append(f"invalid path: {target.strip()}\n")
                        exit_code = 1
                        break
                    guest["files"][fname] = (text + "\n").encode("utf-8")
                else:
                    out.append(body + "\n")
                continue
            if part.startswith("cat "):
                target = part[4:].strip()
                fname = _guest_filename(target)
                if fname is None or fname not in guest["files"]:
                    out.append(f"cat: {target}: No such file\n")
                    exit_code = 1
                    break
                out.append(guest["files"][fname].decode("utf-8", errors="replace"))
                continue
            if part.startswith("rm "):
                target = part[3:].strip()
                fname = _guest_filename(target)
                if fname is None or fname not in guest["files"]:
                    out.append(f"rm: {target}: No such file\n")
                    exit_code = 1
                    break
                del guest["files"][fname]
                continue
            if part.startswith("test -f "):
                target = part[8:].strip()
                fname = _guest_filename(target)
                if fname is None or fname not in guest["files"]:
                    exit_code = 1
                    break
                continue
            out.append(f"unsupported simulated command: {part}\n")
            exit_code = 127
            break
        return dict(id=cid, exit_code=exit_code, output="".join(out)), None

    def _put(self, cid, guest, args):
        if guest["record"]["state"] != "running":
            return None, "cell is not running"
        name, offset, size, digest, payload = args[2], int(args[3]), int(args[4]), args[5], args[6]
        fname = _guest_filename(name)
        if fname is None or fname != name or offset != 0:
            return None, "invalid upload target"
        data = base64.b64decode(payload, validate=True)
        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            return None, "upload digest mismatch"
        if fname in guest["files"]:
            return None, "file already exists"
        guest["files"][fname] = data
        return dict(id=cid, offset=len(data), complete=True), None

    def _get(self, cid, guest, args):
        if guest["record"]["state"] != "running":
            return None, "cell is not running"
        name, offset = args[2], int(args[3])
        fname = _guest_filename(name)
        if fname is None or fname != name or offset != 0 or fname not in guest["files"]:
            return None, "artifact unavailable"
        data = guest["files"][fname]
        return dict(
            id=cid,
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            data=base64.b64encode(data).decode(),
        ), None


def prepare_compute(tmp, env, accounts, provision, *, durable):
    """Provision dedicated multi-Cell compute runners and a task-granted runner for denial tests."""
    for name in ("compute-one", "compute-two"):
        provision(name)
        accounts[name] = dict(kind="service", role="runner", quota=2)
    if durable:
        return "builder"
    provision("compute-owner")
    accounts["compute-owner"] = dict(kind="user", role="member", quota=0)
    provision("compute-agent")
    accounts["compute-agent"] = dict(kind="service", role="submitter", quota=0)
    provision("compute-task")
    accounts["compute-task"] = dict(kind="service", role="runner", quota=1)
    manifest = {
        "revision": "a" * 40,
        "sha256": "b" * 64,
        "runner": "compute-task",
        "steps": ["check.sh"],
        "artifacts": ["report.txt"],
    }
    digest = hashlib.sha256(
        json.dumps(manifest, separators=(",", ":")).encode()
    ).hexdigest()
    grant = {
        "owner": "compute-owner",
        "agent": "compute-agent",
        "expires_at": int(time.time()) + 600,
        "plan": {
            "project": "compute-deny-task",
            **manifest,
            "plan_sha256": digest,
        },
    }
    grants_path = tmp / "compute-grants.json"
    grants_path.write_text(json.dumps([grant]))
    env["CELLS_TASK_GRANTS"] = str(grants_path)
    return "compute-task"


def _cell_core(cell):
    for field in CORE_CELL_FIELDS:
        assert field in cell, (field, cell)
    assert CELL_ID_RE.match(cell["id"]), cell
    assert isinstance(cell["generation"], int) and cell["generation"] >= 1, cell
    assert cell["state"] in ("running", "stopped"), cell
    assert cell["image"] == "ubuntu:24.04", cell
    assert cell["network"] == "none", cell
    assert isinstance(cell["expires_at"], int) and cell["expires_at"] > 0, cell
    assert isinstance(cell["max_run_seconds"], int) and cell["max_run_seconds"] > 0, cell
    return {field: cell[field] for field in CORE_CELL_FIELDS}


def _assert_cells_match(observed, expected, *, state=None, generation=None):
    expected_core = _cell_core(expected)
    if state is not None:
        expected_core["state"] = state
    if generation is not None:
        expected_core["generation"] = generation
    observed_core = _cell_core(observed)
    assert observed_core == expected_core, (observed_core, expected_core)
    if "name" in observed and "name" in expected:
        assert observed["name"] == expected["name"], (observed, expected)


def _parse_inventory(result):
    assert isinstance(result, dict) and "cells" in result, result
    rows = result["cells"]
    assert isinstance(rows, list), result
    by_id = {}
    for row in rows:
        assert isinstance(row, dict) and set(row) >= {"id", "name"}, row
        assert CELL_ID_RE.match(row["id"]), row
        assert isinstance(row["name"], str) and row["name"], row
        assert row["id"] not in by_id, rows
        by_id[row["id"]] = row["name"]
    return by_id


def _mkdir_private(path):
    path.mkdir(mode=0o700)
    os.chmod(path, 0o700)
    return path


class _Client:
    def __init__(self, send, proc):
        self.send = send
        self.proc = proc
        self.number = 2

    def tools(self):
        self.number += 1
        return self.send("tools/list", {}, self.number)["result"]["tools"]

    def call(self, tool, *, deny=False, **args):
        self.number += 1
        reply = self.send("tools/call", {"name": tool, "arguments": args}, self.number)
        if deny:
            assert "error" in reply or reply["result"].get("isError"), (tool, args, reply)
            return reply
        result = reply["result"]
        assert not result.get("isError"), (tool, args, result)
        return result["structuredContent"]

    def run(self, cell_id, generation, command_id, command):
        result = self.call(
            "exec_cell",
            cell_id=cell_id,
            generation=generation,
            command_id=command_id,
            command=command,
        )
        assert result["exit_code"] == 0 and not result["truncated"], result
        return result["untrusted_output"].strip()

    def close(self):
        self.proc.stdin.close()
        assert self.proc.wait(timeout=5) == 0


def verify_compute(tmp, open_mcp, sql, worker, task_worker):
    """Exercise multi-Cell compute mode end to end over real mTLS, controller, ledger and link."""
    dir_one_a = _mkdir_private(tmp / "compute-one-a")
    dir_two_a = _mkdir_private(tmp / "compute-two-a")
    dir_conflict = _mkdir_private(tmp / "compute-sandbox-conflict")
    _mkdir_private(tmp / "relative-compute")
    dir_world = tmp / "compute-world"
    dir_world.mkdir()
    os.chmod(dir_world, 0o755)

    # 1. Launcher guardrails: deny task worker, non-runner, mixed modes, relative/non-private dirs.
    err_task = open_mcp(
        compute=dir_one_a, principal=task_worker, expect_error=True
    )
    assert "task grant" in err_task or "runner" in err_task.lower(), err_task
    open_mcp(compute=dir_one_a, principal="alice", expect_error=True)
    open_mcp(
        compute=dir_one_a,
        principal="compute-one",
        extra_env={"CELLS_SANDBOX_DIR": str(dir_conflict)},
        expect_error=True,
    )
    open_mcp(
        compute=Path("relative-compute"),
        principal="compute-one",
        expect_error=True,
    )
    open_mcp(
        compute=dir_world,
        principal="compute-one",
        expect_error=True,
    )

    # 2. Discovery & read-only initial listing for compute-one.
    c1 = _Client(*open_mcp(compute=dir_one_a, principal="compute-one"))
    tools = c1.tools()
    assert {t["name"] for t in tools} == EXPECTED_TOOLS, [t["name"] for t in tools]
    list_tool = next(t for t in tools if t["name"] == "list_cells")
    assert list_tool.get("annotations", {}).get("readOnlyHint") is True, list_tool

    ops_before = int(sql("select count(*) from operations"))
    assert _parse_inventory(c1.call("list_cells")) == {}
    c1.call("list_cells", deny=True, cell_id="c-" + "0" * 32)
    assert int(sql("select count(*) from operations")) == ops_before

    # 3. Input validation and mandatory cell_id enforcement.
    bad_req = secrets.token_hex(16)
    c1.call("create_cell", deny=True, ttl=300)
    c1.call("create_cell", deny=True, request_id="not-hex", ttl=300)
    c1.call("create_cell", deny=True, request_id="A" * 32, ttl=300)
    c1.call("create_cell", deny=True, request_id=bad_req, ttl=14)
    c1.call("create_cell", deny=True, request_id=bad_req, ttl=3601)
    c1.call("create_cell", deny=True, request_id=bad_req, ttl=300, network="private")
    assert not worker.launches

    c1.call("sandbox_status", deny=True)
    c1.call("sandbox_status", deny=True, cell_id="c-../escape")
    c1.call("sandbox_status", deny=True, cell_id="c-" + "f" * 32)
    c1.call("exec_cell", deny=True, generation=1, command_id="no-id", command="true")
    c1.call(
        "upload_file",
        deny=True,
        generation=1,
        command_id="no-id-up",
        name="a.txt",
        data="hi",
    )
    c1.call("download_file", deny=True, generation=1, name="a.txt")
    c1.call("stop_cell", deny=True, generation=1)
    c1.call("start_cell", deny=True, generation=1)
    c1.call("delete_cell", deny=True, generation=1)

    # 4. Simultaneously admit two distinct Cells under compute-one (quota=2).
    req_a = secrets.token_hex(16)
    req_b = secrets.token_hex(16)
    req_third = secrets.token_hex(16)
    cell_a = c1.call("create_cell", request_id=req_a, ttl=300)
    _cell_core(cell_a)
    assert cell_a["state"] == "running" and cell_a["generation"] == 1
    assert cell_a["max_run_seconds"] == 300

    cell_b = c1.call("create_cell", request_id=req_b, ttl=300)
    _cell_core(cell_b)
    assert cell_b["state"] == "running" and cell_b["generation"] == 1
    assert cell_b["id"] != cell_a["id"]

    listed = _parse_inventory(c1.call("list_cells"))
    assert set(listed) == {cell_a["id"], cell_b["id"]}, listed
    assert len(set(listed.values())) == 2, listed
    assert (
        sql(
            "select count(*) from ownership where released_at is null and actor='compute-one'"
        )
        == "2"
    )
    assert sql("select count(*) from assignments") == "2"

    # Quota ceiling (2) and duplicate request_id refusal.
    preview = c1.call("preview_cell", **{"class": "micro", "image": "ubuntu", "ttl": 300})
    assert preview == {"decision": "blocked", "reasons": ["quota_exceeded"]}, preview
    c1.call("create_cell", deny=True, request_id=req_third, ttl=300)
    c1.call("create_cell", deny=True, request_id=req_a, ttl=300)
    assert len(worker.launches) == 2

    # Separate guest targeting: commands, file uploads and downloads stay isolated per Cell.
    _assert_cells_match(c1.call("sandbox_status", cell_id=cell_a["id"]), cell_a)
    _assert_cells_match(c1.call("sandbox_status", cell_id=cell_b["id"]), cell_b)
    assert (
        c1.run(cell_a["id"], 1, "mark-a", "echo alpha > /work/marker.txt && hostname")
        == cell_a["id"]
    )
    assert (
        c1.run(cell_b["id"], 1, "mark-b", "echo beta > /work/marker.txt && hostname")
        == cell_b["id"]
    )
    c1.call(
        "upload_file",
        deny=True,
        cell_id=cell_a["id"],
        generation=1,
        command_id="bad-path",
        name="../note.txt",
        data="nope",
    )
    up_a = c1.call(
        "upload_file",
        cell_id=cell_a["id"],
        generation=1,
        command_id="up-a",
        name="note.txt",
        data="from-a",
    )
    assert up_a == dict(
        bytes=len("from-a"), sha256=hashlib.sha256(b"from-a").hexdigest()
    )
    up_b = c1.call(
        "upload_file",
        cell_id=cell_b["id"],
        generation=1,
        command_id="up-b",
        name="note.txt",
        data="from-b",
    )
    assert up_b == dict(
        bytes=len("from-b"), sha256=hashlib.sha256(b"from-b").hexdigest()
    )
    assert c1.call(
        "download_file", cell_id=cell_a["id"], generation=1, name="note.txt"
    ) == dict(untrusted_text="from-a", sha256=up_a["sha256"])
    assert c1.call(
        "download_file", cell_id=cell_b["id"], generation=1, name="note.txt"
    ) == dict(untrusted_text="from-b", sha256=up_b["sha256"])
    assert c1.run(cell_a["id"], 1, "check-a", "cat /work/marker.txt") == "alpha"
    assert c1.run(cell_b["id"], 1, "check-b", "cat /work/marker.txt") == "beta"
    failed = c1.call(
        "exec_cell",
        cell_id=cell_a["id"],
        generation=1,
        command_id="missing-a",
        command="cat /work/missing.txt",
    )
    assert failed["exit_code"] != 0 and "No such file" in failed["untrusted_output"]

    # Duplicate command_id and wrong generation refusals before reboot.
    c1.call(
        "exec_cell",
        deny=True,
        cell_id=cell_a["id"],
        generation=1,
        command_id="mark-a",
        command="echo duplicate",
    )
    c1.call(
        "upload_file",
        deny=True,
        cell_id=cell_a["id"],
        generation=1,
        command_id="up-a",
        name="other.txt",
        data="dup",
    )
    c1.call(
        "upload_file",
        deny=True,
        cell_id=cell_a["id"],
        generation=1,
        command_id="mark-a",
        name="other.txt",
        data="cross-verb-dup",
    )
    for bad_gen in (0, 2):
        c1.call(
            "exec_cell",
            deny=True,
            cell_id=cell_a["id"],
            generation=bad_gen,
            command_id=f"wrong-gen-{bad_gen}",
            command="true",
        )
        c1.call(
            "upload_file",
            deny=True,
            cell_id=cell_a["id"],
            generation=bad_gen,
            command_id=f"wrong-put-{bad_gen}",
            name="bad.txt",
            data="x",
        )
        c1.call(
            "download_file",
            deny=True,
            cell_id=cell_a["id"],
            generation=bad_gen,
            name="note.txt",
        )
        c1.call("stop_cell", deny=True, cell_id=cell_a["id"], generation=bad_gen)
        c1.call("delete_cell", deny=True, cell_id=cell_a["id"], generation=bad_gen)

    # 5. Cross-runner isolation & separate ownership with compute-two.
    c2 = _Client(*open_mcp(compute=dir_two_a, principal="compute-two"))
    assert _parse_inventory(c2.call("list_cells")) == {}
    assert not _parse_inventory(c2.call("list_cells", request_id=req_a))
    c2.call("sandbox_status", deny=True, cell_id=cell_a["id"])
    c2.call(
        "exec_cell",
        deny=True,
        cell_id=cell_a["id"],
        generation=1,
        command_id="steal-exec",
        command="cat /work/marker.txt",
    )
    c2.call(
        "upload_file",
        deny=True,
        cell_id=cell_a["id"],
        generation=1,
        command_id="steal-put",
        name="evil.txt",
        data="x",
    )
    c2.call(
        "download_file",
        deny=True,
        cell_id=cell_a["id"],
        generation=1,
        name="note.txt",
    )
    c2.call("stop_cell", deny=True, cell_id=cell_a["id"], generation=1)
    c2.call("start_cell", deny=True, cell_id=cell_a["id"], generation=1)
    c2.call("delete_cell", deny=True, cell_id=cell_a["id"], generation=1)

    req_c = secrets.token_hex(16)
    cell_c = c2.call("create_cell", request_id=req_c, ttl=300)
    _cell_core(cell_c)
    assert cell_c["id"] not in (cell_a["id"], cell_b["id"])
    assert set(_parse_inventory(c2.call("list_cells"))) == {cell_c["id"]}
    assert (
        c2.run(cell_c["id"], 1, "mark-c", "echo gamma > /work/marker.txt && cat /work/marker.txt")
        == "gamma"
    )
    assert sql("select count(*) from ownership where released_at is null") == "3"
    assert (
        sql(
            "select count(*) from ownership where released_at is null and actor='compute-two'"
        )
        == "1"
    )
    assert set(_parse_inventory(c1.call("list_cells"))) == {cell_a["id"], cell_b["id"]}
    c1.call("sandbox_status", deny=True, cell_id=cell_c["id"])
    c1.call(
        "exec_cell",
        deny=True,
        cell_id=cell_c["id"],
        generation=1,
        command_id="cross-c",
        command="cat /work/marker.txt",
    )
    c1.call("delete_cell", deny=True, cell_id=cell_c["id"], generation=1)

    c1.close()
    c2.close()
    assert sql("select count(*) from ownership where released_at is null") == "3"

    # 6. Reopen compute-one using a FRESH empty compute dir: list by ID, verify status, commands & ledger dedup.
    dir_one_fresh = _mkdir_private(tmp / "compute-one-fresh")
    c1_reopened = _Client(*open_mcp(compute=dir_one_fresh, principal="compute-one"))
    discovered = _parse_inventory(c1_reopened.call("list_cells"))
    assert set(_parse_inventory(c1_reopened.call("list_cells", request_id=req_a))) == {cell_a["id"]}
    assert not _parse_inventory(c1_reopened.call("list_cells", request_id=req_third))
    c1_reopened.call("list_cells", deny=True, request_id="not-a-key")
    assert set(discovered) == {cell_a["id"], cell_b["id"]}, discovered
    ids = sorted(discovered)
    for cid in ids:
        expected = cell_a if cid == cell_a["id"] else cell_b
        _assert_cells_match(c1_reopened.call("sandbox_status", cell_id=cid), expected)

    assert (
        c1_reopened.run(cell_a["id"], 1, "fresh-a", "cat /work/marker.txt")
        == "alpha"
    )
    assert (
        c1_reopened.run(cell_b["id"], 1, "fresh-b", "cat /work/marker.txt")
        == "beta"
    )
    assert c1_reopened.call(
        "download_file", cell_id=cell_a["id"], generation=1, name="note.txt"
    ) == dict(untrusted_text="from-a", sha256=up_a["sha256"])
    assert c1_reopened.call(
        "download_file", cell_id=cell_b["id"], generation=1, name="note.txt"
    ) == dict(untrusted_text="from-b", sha256=up_b["sha256"])

    # Duplicates remain rejected even in a fresh compute dir.
    c1_reopened.call("create_cell", deny=True, request_id=req_a, ttl=300)
    c1_reopened.call(
        "exec_cell",
        deny=True,
        cell_id=cell_a["id"],
        generation=1,
        command_id="mark-a",
        command="echo replay",
    )
    c1_reopened.call(
        "upload_file",
        deny=True,
        cell_id=cell_a["id"],
        generation=1,
        command_id="up-a",
        name="dup.txt",
        data="replay",
    )

    # 7. Independent stop/start lifecycle and stale-generation fencing.
    stopped_a = c1_reopened.call("stop_cell", cell_id=cell_a["id"], generation=1)
    _assert_cells_match(stopped_a, cell_a, state="stopped", generation=1)
    c1_reopened.call(
        "exec_cell",
        deny=True,
        cell_id=cell_a["id"],
        generation=1,
        command_id="stopped-a",
        command="true",
    )
    c1_reopened.call(
        "upload_file",
        deny=True,
        cell_id=cell_a["id"],
        generation=1,
        command_id="stopped-put",
        name="s.txt",
        data="x",
    )
    c1_reopened.call(
        "download_file",
        deny=True,
        cell_id=cell_a["id"],
        generation=1,
        name="note.txt",
    )
    c1_reopened.call("stop_cell", deny=True, cell_id=cell_a["id"], generation=1)
    # cell_b stays running and usable while cell_a is stopped.
    assert (
        c1_reopened.run(cell_b["id"], 1, "while-a-stopped", "cat /work/marker.txt")
        == "beta"
    )

    restarted_a = c1_reopened.call("start_cell", cell_id=cell_a["id"], generation=1)
    _assert_cells_match(restarted_a, cell_a, state="running", generation=2)
    c1_reopened.call("start_cell", deny=True, cell_id=cell_a["id"], generation=2)
    c1_reopened.close()

    # Reopen once more with another fresh compute dir to verify generation=2 discovery and stale gen=1 refusal.
    dir_one_fresh2 = _mkdir_private(tmp / "compute-one-fresh-2")
    c1_boot2 = _Client(*open_mcp(compute=dir_one_fresh2, principal="compute-one"))
    assert set(_parse_inventory(c1_boot2.call("list_cells"))) == {
        cell_a["id"],
        cell_b["id"],
    }
    _assert_cells_match(
        c1_boot2.call("sandbox_status", cell_id=cell_a["id"]),
        cell_a,
        state="running",
        generation=2,
    )
    _assert_cells_match(
        c1_boot2.call("sandbox_status", cell_id=cell_b["id"]),
        cell_b,
        state="running",
        generation=1,
    )
    # Stale generation=1 refused on cell_a; wrong generation=2 refused on cell_b.
    c1_boot2.call(
        "exec_cell",
        deny=True,
        cell_id=cell_a["id"],
        generation=1,
        command_id="stale-a",
        command="true",
    )
    c1_boot2.call(
        "upload_file",
        deny=True,
        cell_id=cell_a["id"],
        generation=1,
        command_id="stale-put-a",
        name="stale.txt",
        data="x",
    )
    c1_boot2.call(
        "download_file",
        deny=True,
        cell_id=cell_a["id"],
        generation=1,
        name="note.txt",
    )
    c1_boot2.call("stop_cell", deny=True, cell_id=cell_a["id"], generation=1)
    c1_boot2.call("delete_cell", deny=True, cell_id=cell_a["id"], generation=1)
    c1_boot2.call(
        "exec_cell",
        deny=True,
        cell_id=cell_b["id"],
        generation=2,
        command_id="wrong-b",
        command="true",
    )
    c1_boot2.call("delete_cell", deny=True, cell_id=cell_b["id"], generation=2)

    # Current generation=2 works on cell_a with retained files.
    assert (
        c1_boot2.run(cell_a["id"], 2, "boot2-a", "cat /work/marker.txt") == "alpha"
    )
    assert c1_boot2.call(
        "download_file", cell_id=cell_a["id"], generation=2, name="note.txt"
    ) == dict(untrusted_text="from-a", sha256=up_a["sha256"])

    # 8. Teardown and full ledger/ownership verification.
    assert c1_boot2.call("delete_cell", cell_id=cell_a["id"], generation=2) == {
        "cell_id": cell_a["id"],
        "disk_removed": True,
        "unit_removed": True,
    }
    assert set(_parse_inventory(c1_boot2.call("list_cells"))) == {cell_b["id"]}
    c1_boot2.call("sandbox_status", deny=True, cell_id=cell_a["id"])
    c1_boot2.call(
        "exec_cell",
        deny=True,
        cell_id=cell_a["id"],
        generation=2,
        command_id="late-a",
        command="true",
    )
    c1_boot2.call("delete_cell", deny=True, cell_id=cell_a["id"], generation=2)
    # Even with freed quota in a fresh dir, reusing req_a is still rejected by the ledger.
    c1_boot2.call("create_cell", deny=True, request_id=req_a, ttl=300)
    assert (
        sql(
            "select count(*) from ownership where released_at is null and actor='compute-one'"
        )
        == "1"
    )

    assert c1_boot2.call("delete_cell", cell_id=cell_b["id"], generation=1) == {
        "cell_id": cell_b["id"],
        "disk_removed": True,
        "unit_removed": True,
    }
    assert _parse_inventory(c1_boot2.call("list_cells")) == {}
    c1_boot2.close()

    # Reopen compute-two with a fresh compute dir and tear down cell_c.
    dir_two_fresh = _mkdir_private(tmp / "compute-two-fresh")
    c2_reopened = _Client(*open_mcp(compute=dir_two_fresh, principal="compute-two"))
    assert set(_parse_inventory(c2_reopened.call("list_cells"))) == {cell_c["id"]}
    _assert_cells_match(
        c2_reopened.call("sandbox_status", cell_id=cell_c["id"]), cell_c
    )
    assert c2_reopened.call("delete_cell", cell_id=cell_c["id"], generation=1) == {
        "cell_id": cell_c["id"],
        "disk_removed": True,
        "unit_removed": True,
    }
    assert _parse_inventory(c2_reopened.call("list_cells")) == {}
    c2_reopened.close()

    assert sql("select count(*) from assignments") == "0"
    assert sql("select count(*) from ownership where released_at is null") == "0"
    assert (
        sql(
            "select count(*) from operations where actor in ('compute-one','compute-two') and verb='run' and state='ok'"
        )
        == "3"
    )
    assert (
        sql(
            "select count(*) from operations where actor in ('compute-one','compute-two') and verb='delete' and state='ok'"
        )
        == "3"
    )
    assert len(worker.launches) == 3 and not worker.guests
    print(
        "PASS: multi-Cell compute mode, two simultaneous runner Cells + second runner isolation, fresh compute dir discovery, status/commands/files, duplicate & task-worker & wrong-generation refusals, and verified teardown."
    )
