"""Isolated multi-Cell compute fixture using CELLS_COMPUTE_DIR and an in-memory multi-guest worker."""

import base64
from contextlib import ExitStack
import hashlib
import json
import os
import re
import secrets
import subprocess as sp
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
    "start_process",
    "read_process",
    "stop_process",
    "send_process",
    "upload_chunk",
    "download_chunk",
    "inspect_cell",
    "check_port",
    "list_projects",
    "set_project",
    "connect_project",
    "disconnect_project",
    "list_project_connections",
    "list_project_streams",
}
PROJECT_LABEL_RE = re.compile(r"^[a-z](?:[a-z0-9-]{0,29}[a-z0-9])?$")
PROJECT_VERBS = ("project-set", "project-delete")
KEY_RE = re.compile(r"^[0-9a-f]{32}$")
WORKER_HOST = "worker"  # The single simulated site in stack.py.
MAX_RULES = 32  # cells-core src/project/network.rs
MAX_SECONDS = 300
MAX_STREAM_KEYS = 8  # One `project-streams` batch.
CHUNK = 49152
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


def _valid_id(s):
    return (
        isinstance(s, str) and 0 < len(s) <= 63 and s[0] != "-" and s[-1] != "-"
        and all("a" <= ch <= "z" or "0" <= ch <= "9" or ch == "-" for ch in s)
    )


def _compute_label(s):
    """cells-core compute::label: owners, runners and hosts."""
    return _valid_id(s) and len(s) <= 32 and "a" <= s[0] <= "z"


def _project_label(s):
    """cells-core project::label: project and member names."""
    return _valid_id(s) and len(s) <= 31 and "a" <= s[0] <= "z"


def _uint(v, top=2**64 - 1):
    return type(v) is int and 0 <= v <= top


def _alias(cell_id):
    """The virtual source-guest address bits cells-core derives from a Cell ID."""
    if not isinstance(cell_id, str) or not CELL_ID_RE.match(cell_id):
        return None
    return int(cell_id[28:34], 16) & 0x003FFFFF


def _project_valid(project):
    if not isinstance(project, dict) or set(project) != {"name", "revision", "members"}:
        return False
    members = project["members"]
    if (
        not _project_label(project["name"])
        or not _uint(project["revision"], 2**53 - 1)
        or project["revision"] < 1
        or not isinstance(members, list)
        or len(members) > 8
    ):
        return False
    names, ids = set(), set()
    for m in members:
        if (
            not isinstance(m, dict) or set(m) != {"name", "cell_id"}
            or not _project_label(m["name"]) or not isinstance(m["cell_id"], str)
            or not CELL_ID_RE.match(m["cell_id"])
            or m["name"] in names or m["cell_id"] in ids
        ):
            return False
        names.add(m["name"])
        ids.add(m["cell_id"])
    return True


def _rules_valid(project, rules):
    """cells-core valid_rules: directed, member-named, unprivileged, unique."""
    if not _project_valid(project) or not isinstance(rules, list) or not 1 <= len(rules) <= MAX_RULES:
        return False
    names = {m["name"] for m in project["members"]}
    seen = set()
    for r in rules:
        if not isinstance(r, dict) or set(r) != {"from", "to", "port"} or not _uint(r["port"], 65535):
            return False
        rule = (r["from"], r["to"], r["port"])
        if (
            r["from"] == r["to"] or r["from"] not in names or r["to"] not in names
            or r["port"] < 1024 or r["port"] == 3128 or rule in seen
        ):
            return False
        seen.add(rule)
    return True


def _policy_valid(policy):
    """Mirror cells-core project::network::Policy::valid, including deny_unknown_fields."""
    fields = {"owner", "runner", "project", "issued_at", "expires_at", "endpoints", "rules"}
    if not isinstance(policy, dict) or set(policy) != fields:
        return False
    owner, runner, issued, expires = (policy[k] for k in ("owner", "runner", "issued_at", "expires_at"))
    endpoints, project = policy["endpoints"], policy["project"]
    if (
        not _compute_label(owner) or not _compute_label(runner)
        or owner == runner or "operator" in (owner, runner)
        or not _uint(issued) or not _uint(expires) or issued == 0
        or expires <= issued or expires - issued > MAX_SECONDS
        or not _project_valid(project) or not isinstance(endpoints, list)
        or len(endpoints) != len(project["members"])
        or not _rules_valid(project, policy["rules"])
    ):
        return False
    members = {m["cell_id"] for m in project["members"]}
    aliases = set()
    for e in endpoints:
        if not isinstance(e, dict) or set(e) != {"cell_id", "host", "generation", "expires_at"}:
            return False
        alias = _alias(e["cell_id"])
        if (
            not _compute_label(e["host"]) or not _uint(e["generation"]) or e["generation"] == 0
            or not _uint(e["expires_at"]) or e["expires_at"] < expires
            or e["cell_id"] not in members or alias is None or alias in aliases
        ):
            return False
        aliases.add(alias)
    return True


class ComputeWorker:
    """In-memory multi-guest worker substitute for simultaneous Cells.

    Networking is simulated: an "internet" or "project" guest only records the
    wire value and answers the `network-probe` command. Nothing is ever
    connected. RC26 `project-open` validates the key and the cells-core Policy
    against live project guests and records it; `project-close` withdraws it.
    RC32 `project-streams` answers one sample per open key: the SHA-256 of the
    exact policy bytes it was opened with and one simulated count per rule.
    """

    NETWORKS = ("none", "internet", "project")

    def __init__(self):
        self.launches = []
        self.guests = {}
        self.ops = []
        self.connections = {}  # open key -> {"policy": dict, "active": bool}
        self.project_calls = []  # (op, key) for every project-open/close received
        self.stream_calls = []  # The key batch of every project-streams received
        self.stream_counts = {}  # open key -> simulated counts in policy.rules order
        self.stream_fault = None  # "error", "missing", "digest" or "counts"

    def handle(self, op, args, cells):
        self.ops.append(op)
        if op == "run":
            return self._run(args, cells)
        if op in ("project-open", "project-close"):
            self.project_calls.append((op, args[1] if len(args) > 1 else None))
            return self._project(op, args, cells)
        if op == "project-streams":
            self.stream_calls.append(tuple(args[1:]))
            return self._streams(args[1:])
        if op == "status":
            cid = args[1].split("@", 1)[0]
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
            or network not in self.NETWORKS
            or (network in ("internet", "project") and image != "ubuntu:24.04")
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

    def _project(self, op, args, cells):
        key = args[1] if len(args) > 1 else None
        if not isinstance(key, str) or not KEY_RE.match(key):
            return None, "invalid project request"
        if op == "project-close":
            conn = self.connections.get(key)
            if len(args) != 2:
                return None, "project connection not active"
            if conn is not None:
                conn["active"] = False
            return {"key": key, "active": False}, None
        if len(args) != 3 or not isinstance(args[2], str):
            return None, "invalid project request"
        if key in self.connections:
            return None, "project connection key already used"
        try:
            policy = json.loads(args[2])
        except ValueError:
            return None, "invalid project policy"
        now = int(time.time())
        if not _policy_valid(policy) or policy["issued_at"] > now or policy["expires_at"] <= now:
            return None, "invalid project policy"
        busy = {e["cell_id"] for c in self.connections.values() if c["active"]
                for e in c["policy"]["endpoints"]}
        for e in policy["endpoints"]:
            guest = self.guests.get(e["cell_id"])
            record = guest and guest["record"]
            if (
                not record
                or e["cell_id"] not in cells
                or e["host"] != WORKER_HOST
                or record["network"] != "project"
                or record["state"] != "running"
                or record["expires_at"] != e["expires_at"]
                or record["generation"] != e["generation"]
            ):
                return None, "stale project endpoint"
            if e["cell_id"] in busy:
                return None, "project connection already active"
        self.connections[key] = dict(policy=policy, active=True, raw=args[2])
        return {"key": key, "active": True}, None

    def _streams(self, keys):
        """Read-only: 1..8 distinct open keys of this host, never a state change."""
        if (
            not 1 <= len(keys) <= MAX_STREAM_KEYS
            or len(set(map(str, keys))) != len(keys)
            or not all(isinstance(k, str) and KEY_RE.match(k) for k in keys)
        ):
            return None, "invalid project request"
        if not all(self.connections.get(k, {}).get("active") for k in keys):
            return None, "project connection not active"
        if self.stream_fault == "error":
            return None, "project streams unavailable"
        streams = []
        for key in keys:
            conn = self.connections[key]
            rules = len(conn["policy"]["rules"])
            counts = list(self.stream_counts.get(key, [0] * rules))
            assert len(counts) == rules and all(type(c) is int and c >= 0 for c in counts), counts
            digest = hashlib.sha256(conn["raw"].encode()).hexdigest()
            if self.stream_fault == "digest":
                digest = hashlib.sha256(digest.encode()).hexdigest()
            if self.stream_fault == "counts":
                counts.append(0)
            if self.stream_fault != "missing":
                streams.append({"key": key, "digest": digest, "counts": counts})
        return {"streams": streams}, None

    def _exec(self, cid, guest, command):
        if guest["record"]["state"] != "running":
            return None, "cell is not running"
        guest["commands"].append((guest["record"]["generation"], command))
        if "# cells-quiesce-v1." in command:
            return dict(id=cid, exit_code=0, output="quiet\n"), None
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
            if part == "network-probe":
                out.append(guest["record"]["network"] + "\n")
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


class GuestComputeWorker(ComputeWorker):
    """Each Cell is a real network-none container from project_fixture.Worker.start().

    Guest exec runs under bash in /work. put/get follow the guest helper:
    48 KiB chunks appended to .cells-upload-<sha256>, verified, then linked.
    """

    NETWORKS = ("none",)  # Real fixture containers never get a network.

    def __init__(self, docker, image, cleanup):
        super().__init__()
        self.docker, self.image, self.cleanup = docker, image, cleanup
        self.transfers = []

    def handle(self, op, args, cells):
        guest = self.guests.get(args[1].split("@")[0]) if op == "delete" else None
        value, err = super().handle(op, args, cells)
        if guest and err is None:
            sp.run([*self.docker, "stop", "-t", "1", guest["inside"][-1]], check=True, stdout=sp.DEVNULL)
            if "cleanup" in guest:
                guest["cleanup"].pop_all()  # Disarm the fallback after confirmed removal.
        return value, err

    def _run(self, args, cells):
        record, err = super()._run(args, cells)
        if err is None:
            from project_fixture import Worker

            fallback = self.cleanup.enter_context(ExitStack())
            box = Worker(self.docker, self.image, fallback)
            box.expected_ttl = record["max_run_seconds"]
            box.start(args)
            self.guests[record["id"]].update(inside=box.inside, cleanup=fallback)
        return record, err

    def _sh(self, guest, script, *argv, data=b"", stderr=sp.PIPE):
        return sp.run(
            [*guest["inside"], "bash", "-c", script, "guest", *argv],
            input=data, stdout=sp.PIPE, stderr=stderr, timeout=15,
        )

    def _exec(self, cid, guest, command):
        if guest["record"]["state"] != "running":
            return None, "cell is not running"
        guest["commands"].append((guest["record"]["generation"], command))
        p = self._sh(guest, command, stderr=sp.STDOUT)
        assert len(p.stdout) <= 65536, len(p.stdout)
        return dict(id=cid, exit_code=p.returncode, output=p.stdout.decode(errors="replace")), None

    def _put(self, cid, guest, args):
        if guest["record"]["state"] != "running":
            return None, "cell is not running"
        name, offset, size, digest = args[2], int(args[3]), int(args[4]), args[5]
        data = base64.b64decode(args[6], validate=True)
        if (
            _guest_filename(name) != name
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or len(data) > CHUNK
            or offset + len(data) > size
        ):
            return None, "invalid guest request"
        self.transfers.append(("put", name, offset, len(data)))
        tmp = ".cells-upload-" + digest
        write = 'cat >"$2"' if offset == 0 else 'test "$(wc -c <"$2" | tr -d " ")" = "$3" && cat >>"$2"'
        p = self._sh(
            guest, f'set -C; test ! -e "$1" && test ! -L "$1" && {write} && wc -c <"$2"',
            name, tmp, str(offset), data=data,
        )
        if p.returncode:
            return None, "invalid guest request"
        end = int(p.stdout)
        if end == size:
            whole = self._sh(guest, 'cat "$1"', tmp).stdout
            if hashlib.sha256(whole).hexdigest() != digest:
                return None, "invalid guest request"
            if self._sh(guest, 'ln "$1" "$2" && rm "$1"', tmp, name).returncode:
                return None, "invalid guest request"
        return dict(id=cid, offset=end, complete=end == size), None

    def _get(self, cid, guest, args):
        if guest["record"]["state"] != "running":
            return None, "cell is not running"
        name, offset = args[2], int(args[3])
        p = self._sh(guest, 'test -f "$1" && test ! -L "$1" && cat "$1"', name)
        if _guest_filename(name) != name or p.returncode or offset > len(p.stdout):
            return None, "artifact unavailable"
        data = p.stdout
        chunk = data[offset : offset + CHUNK]
        self.transfers.append(("get", name, offset, len(chunk)))
        return dict(
            id=cid,
            size=len(data),
            data=base64.b64encode(chunk).decode(),
            sha256=None if offset else hashlib.sha256(data).hexdigest(),
        ), None


NET_RUNNER = "compute-net"
NET_OWNER = "compute-net-owner"
PEER_RUNNER = "compute-peer"
PROJECT_RUNNER = "compute-group"


def prepare_compute(tmp, env, accounts, provision, *, durable):
    """Provision dedicated multi-Cell compute runners and a task-granted runner for denial tests.

    RC24: one extra dedicated runner opts into internet egress. It names its own
    member so existing member workspaces and portal expectations stay unchanged.
    RC25: a second offline runner linked to that same passive member gives the
    project tests a separate (runner, owner) namespace under one owner.
    RC26: a third runner of that member opts into project networking only.
    """
    for name in ("compute-one", "compute-two"):
        provision(name)
        accounts[name] = dict(kind="service", role="runner", quota=2)
    provision(NET_OWNER)
    accounts[NET_OWNER] = dict(kind="user", role="member", quota=0)
    provision(NET_RUNNER)
    accounts[NET_RUNNER] = dict(
        kind="service",
        role="runner",
        quota=2,
        compute_owner=NET_OWNER,
        compute_network="internet",
    )
    provision(PEER_RUNNER)
    accounts[PEER_RUNNER] = dict(kind="service", role="runner", quota=2, compute_owner=NET_OWNER)
    provision(PROJECT_RUNNER)
    accounts[PROJECT_RUNNER] = dict(
        kind="service",
        role="runner",
        quota=3,
        compute_owner=NET_OWNER,
        compute_network="project",
    )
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


def _cell_core(cell, *, network="none", image="ubuntu:24.04"):
    for field in CORE_CELL_FIELDS:
        assert field in cell, (field, cell)
    assert CELL_ID_RE.match(cell["id"]), cell
    assert isinstance(cell["generation"], int) and cell["generation"] >= 1, cell
    assert cell["state"] in ("running", "stopped"), cell
    assert cell["image"] == image, cell
    assert cell["network"] == network, cell
    assert isinstance(cell["expires_at"], int) and cell["expires_at"] > 0, cell
    assert isinstance(cell["max_run_seconds"], int) and cell["max_run_seconds"] > 0, cell
    return {field: cell[field] for field in CORE_CELL_FIELDS}


def _assert_cells_match(observed, expected, *, state=None, generation=None):
    shape = dict(network=expected.get("network"), image=expected.get("image"))
    expected_core = _cell_core(expected, **shape)
    if state is not None:
        expected_core["state"] = state
    if generation is not None:
        expected_core["generation"] = generation
    observed_core = _cell_core(observed, **shape)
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

    def wait_for_fit(self, spec, deadline):
        """Wait only on read-only placement. Never resubmit the launch."""
        busy = {"type": "text", "text": "The preview service or quota ledger is busy. Try again later."}
        while time.monotonic() < deadline:
            self.number += 1
            params = {"name": "preview_cell", "arguments": spec}
            result = self.send("tools/call", params, self.number)["result"]
            if result.get("isError"):
                assert result["content"] == [busy], "placement preview failed"
            elif result["structuredContent"]["decision"] == "fits":
                return
            time.sleep(0.2)
        raise AssertionError("worker did not register with capacity")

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


def _launched(worker, cell):
    """The wire flags the simulated worker received for one Cell."""
    (flags,) = [f for f in worker.launches if f["id"] == cell["id"]]
    return flags


def verify_compute_network(tmp, open_mcp, sql, worker):
    """RC24: controller-authorized internet egress for one opted-in dedicated runner.

    The worker is simulated. Wire values are checked on the launch flags and the
    guest only reports its recorded network through `network-probe`.
    """
    owner_ops = f"select count(*) from operations where actor='{NET_OWNER}'"
    owner_ops_before = sql(owner_ops)
    runs = (
        "select count(*) from operations where actor='{}' and verb='run' and state='ok'"
    )
    net_runs_before = int(sql(runs.format(NET_RUNNER)))
    one_runs_before = int(sql(runs.format("compute-one")))
    assert not worker.launches and not worker.guests

    # 1. The opted-in runner launches with the full multi-Cell tool set.
    net = _Client(*open_mcp(compute=_mkdir_private(tmp / "compute-net-a"), principal=NET_RUNNER))
    assert {t["name"] for t in net.tools()} >= EXPECTED_TOOLS
    assert _parse_inventory(net.call("list_cells")) == {}

    # 2. Refusals before any claim or worker launch: unknown wire values,
    #    BusyBox and arm64 never get internet.
    for value in ("private", "packages", "INTERNET", "", "bridge"):
        net.call("create_cell", deny=True, request_id=secrets.token_hex(16), ttl=300, network=value)
    net.call("create_cell", deny=True, request_id=secrets.token_hex(16), ttl=300,
             network="internet", image="busybox")
    net.call("create_cell", deny=True, request_id=secrets.token_hex(16), ttl=300,
             network="internet", arch="arm64")
    assert not worker.launches, worker.launches
    assert int(sql(runs.format(NET_RUNNER))) == net_runs_before

    # 3. Default for amd64 Ubuntu on the enabled runner is internet.
    req_online = secrets.token_hex(16)
    online = net.call("create_cell", request_id=req_online, ttl=300)
    _cell_core(online, network="internet")
    assert online["state"] == "running" and online["generation"] == 1, online
    assert _launched(worker, online)["--network"] == "internet"
    assert _launched(worker, online)["--image"] == "ubuntu:24.04"
    assert net.run(online["id"], 1, "probe-online", "network-probe") == "internet"
    _assert_cells_match(net.call("sandbox_status", cell_id=online["id"]), online)

    # 4. Explicit isolation maps to the wire value none on the same runner.
    req_isolated = secrets.token_hex(16)
    isolated = net.call("create_cell", request_id=req_isolated, ttl=300, network="isolated")
    _cell_core(isolated, network="none")
    assert _launched(worker, isolated)["--network"] == "none"
    assert net.run(isolated["id"], 1, "probe-isolated", "network-probe") == "none"
    # Quota two is full; a third launch and a replayed request are refused.
    net.call("create_cell", deny=True, request_id=secrets.token_hex(16), ttl=300)
    net.call("create_cell", deny=True, request_id=req_online, ttl=300, network="internet")
    assert len(worker.launches) == 2
    assert set(_parse_inventory(net.call("list_cells"))) == {online["id"], isolated["id"]}

    # 5. Stop and restart keep the recorded network and fence the old generation.
    stopped = net.call("stop_cell", cell_id=online["id"], generation=1)
    _assert_cells_match(stopped, online, state="stopped", generation=1)
    net.call("exec_cell", deny=True, cell_id=online["id"], generation=1,
             command_id="probe-stopped", command="network-probe")
    restarted = net.call("start_cell", cell_id=online["id"], generation=1)
    _assert_cells_match(restarted, online, state="running", generation=2)
    assert net.run(online["id"], 2, "probe-restarted", "network-probe") == "internet"
    net.call("exec_cell", deny=True, cell_id=online["id"], generation=1,
             command_id="probe-stale", command="network-probe")
    assert len(worker.launches) == 2  # Restart is not a new launch.
    net.close()

    # 6. A fresh client with an empty compute dir rediscovers both networks.
    net = _Client(*open_mcp(compute=_mkdir_private(tmp / "compute-net-b"), principal=NET_RUNNER))
    assert set(_parse_inventory(net.call("list_cells"))) == {online["id"], isolated["id"]}
    assert set(_parse_inventory(net.call("list_cells", request_id=req_online))) == {online["id"]}
    _assert_cells_match(net.call("sandbox_status", cell_id=online["id"]), online,
                        state="running", generation=2)
    _assert_cells_match(net.call("sandbox_status", cell_id=isolated["id"]), isolated)
    assert net.run(online["id"], 2, "probe-fresh", "network-probe") == "internet"
    assert net.run(isolated["id"], 1, "probe-fresh-isolated", "network-probe") == "none"
    net.call("create_cell", deny=True, request_id=req_isolated, ttl=300, network="isolated")

    # 7. Other runners cannot see or touch the internet Cell.
    other = _Client(*open_mcp(compute=_mkdir_private(tmp / "compute-one-net"), principal="compute-one"))
    assert online["id"] not in _parse_inventory(other.call("list_cells"))
    other.call("sandbox_status", deny=True, cell_id=online["id"])
    other.call("exec_cell", deny=True, cell_id=online["id"], generation=2,
               command_id="steal-net", command="network-probe")
    other.call("delete_cell", deny=True, cell_id=online["id"], generation=2)

    # 8. Delete both, then the remaining defaults: BusyBox falls back to none.
    for cell, gen in ((online, 2), (isolated, 1)):
        receipt = net.call("delete_cell", cell_id=cell["id"], generation=gen)
        assert receipt["cell_id"] == cell["id"], receipt
        assert receipt["disk_removed"] and receipt["unit_removed"], receipt
    assert _parse_inventory(net.call("list_cells")) == {}
    net.call("sandbox_status", deny=True, cell_id=online["id"])
    small = net.call("create_cell", request_id=secrets.token_hex(16), ttl=120, image="busybox")
    _cell_core(small, network="none", image="busybox")
    assert _launched(worker, small)["--network"] == "none"
    assert net.run(small["id"], 1, "probe-busybox", "network-probe") == "none"
    assert net.call("delete_cell", cell_id=small["id"], generation=1)["cell_id"] == small["id"]
    assert _parse_inventory(net.call("list_cells")) == {}
    net.close()

    # 9. Ordinary compute is unaffected: default none, isolated accepted,
    #    internet refused before any worker launch.
    launches = len(worker.launches)
    for value in ("internet", "private"):
        other.call("create_cell", deny=True, request_id=secrets.token_hex(16), ttl=300, network=value)
    assert len(worker.launches) == launches
    plain = other.call("create_cell", request_id=secrets.token_hex(16), ttl=300)
    _cell_core(plain)
    assert _launched(worker, plain)["--network"] == "none"
    assert other.run(plain["id"], 1, "probe-plain", "network-probe") == "none"
    explicit = other.call("create_cell", request_id=secrets.token_hex(16), ttl=300, network="isolated")
    _cell_core(explicit)
    assert _launched(worker, explicit)["--network"] == "none"
    for cell in (plain, explicit):
        assert other.call("delete_cell", cell_id=cell["id"], generation=1)["cell_id"] == cell["id"]
    assert _parse_inventory(other.call("list_cells")) == {}
    other.close()

    # 10. Ledger: only the opted-in runner ever produced an internet launch,
    #     its member stayed passive, and nothing is left assigned.
    internet = [f for f in worker.launches if f["--network"] != "none"]
    assert [f["id"] for f in internet] == [online["id"]], worker.launches
    assert int(sql(runs.format(NET_RUNNER))) == net_runs_before + 3
    assert int(sql(runs.format("compute-one"))) == one_runs_before + 2
    assert sql(owner_ops) == owner_ops_before
    assert sql("select count(*) from assignments") == "0"
    assert sql("select count(*) from ownership where released_at is null") == "0"
    assert not worker.guests
    print(
        "PASS: RC24 compute networking: opted-in runner defaults amd64 Ubuntu to internet, "
        "isolated maps to none, BusyBox/arm64/unknown values refused, stop/restart/fresh "
        "client keep the network, ordinary runners stay offline, verified teardown."
    )


def _drain(client, cell, pid, until=None, offsets=(0, 0)):
    """Poll read_process with both cursors until `until` (default: final and drained)."""
    until = until or (lambda out, err, f: f["state"] in ("exited", "stopped") and not f["more"])
    so, se = offsets
    out = err = ""
    frames = []
    deadline = time.time() + 30
    while True:
        f = client.call("read_process", process_id=pid, stdout_offset=so, stderr_offset=se, **cell)
        frames.append(f)
        assert f["next_stdout_offset"] == so + len(f["untrusted_stdout"].encode()), f
        assert f["next_stderr_offset"] == se + len(f["untrusted_stderr"].encode()), f
        out, err = out + f["untrusted_stdout"], err + f["untrusted_stderr"]
        so, se = f["next_stdout_offset"], f["next_stderr_offset"]
        if until(out, err, f):
            return out, err, frames
        assert time.time() < deadline, frames[-3:]
        if not f["more"]:
            time.sleep(0.2)


def verify_compute_processes(tmp, open_mcp, sql, worker):
    """RC22 process and chunk tools against a real network-none PostgreSQL container guest."""
    c = _Client(*open_mcp(compute=_mkdir_private(tmp / "compute-process-a"), principal="compute-one"))
    assert {t["name"] for t in c.tools()} == EXPECTED_TOOLS
    created = c.call("create_cell", request_id=secrets.token_hex(16), ttl=300)
    _cell_core(created)
    cid = created["id"]
    cell = dict(cell_id=cid, generation=created["generation"])
    assert worker.guests[cid]["inside"][:-1] == [*worker.docker, "exec", "-i"]

    # 1. Background command: split stdout/stderr, 1200-byte cursor blocks, exit status.
    c.call("start_process", process_id="job", command="printf 'out-1\\n'; echo err-1 >&2; "
           "head -c 3000 /dev/zero | tr '\\0' a; echo; echo err-2 >&2; exit 7", **cell)
    c.call("start_process", deny=True, process_id="job", command="true", **cell)
    out, err, frames = _drain(c, cell, "job")
    assert out == "out-1\n" + "a" * 3000 + "\n" and err == "err-1\nerr-2\n", (out, err)
    assert frames[-1]["exit_code"] == 7 and frames[-1]["state"] == "exited", frames[-1]
    assert any(f["more"] for f in frames) and len(frames) >= 3, frames
    tail = c.call("read_process", process_id="job", stdout_offset=1200, stderr_offset=6, **cell)
    assert (tail["untrusted_stdout"], tail["untrusted_stderr"]) == ("a" * 1200, "err-2\n"), tail
    assert (tail["next_stdout_offset"], tail["next_stderr_offset"], tail["more"]) == (2400, 12, True)
    c.call("read_process", deny=True, process_id="absent", **cell)
    c.call("stop_process", deny=True, process_id="job", command_id="job-stop", **cell)

    # 2. Persistent shell keeps state across an MCP reconnect with a fresh compute dir.
    c.call("start_process", process_id="sh", **cell)
    c.call("send_process", process_id="sh", command_id="sh-1", line="cd /work && x=41", **cell)
    c.call("send_process", deny=True, process_id="sh", command_id="sh-bad", line="a\nb", **cell)
    c.close()
    c = _Client(*open_mcp(compute=_mkdir_private(tmp / "compute-process-b"), principal="compute-one"))
    _assert_cells_match(c.call("sandbox_status", cell_id=cid), created)
    c.call("send_process", process_id="sh", command_id="sh-2",
           line="echo $((x+1)) $PWD; echo shell-err >&2", **cell)
    out, err, frames = _drain(c, cell, "sh", until=lambda o, e, f: o and e)
    assert (out, err, frames[-1]["state"]) == ("42 /work\n", "shell-err\n", "running"), (out, err, frames)
    c.call("send_process", process_id="sh", command_id="sh-3", line="exit 3", **cell)
    out, err, frames = _drain(c, cell, "sh", offsets=(len(out), len(err)))
    assert (out, err, frames[-1]["exit_code"]) == ("", "", 3), frames[-1]
    c.call("send_process", deny=True, process_id="sh", command_id="sh-4", line="true", **cell)

    # 3. Stop a real background PostgreSQL server in the guest.
    c.run(cid, cell["generation"], "pg-init",
          "initdb -D /work/db -A trust --no-locale --wal-segsize=1 >/dev/null && echo ok")
    c.call("start_process", process_id="pg", command="exec postgres -D /work/db -k /tmp -h 127.0.0.1", **cell)
    _drain(c, cell, "pg", until=lambda o, e, f: "ready to accept connections" in e)
    resources = c.call("inspect_cell", **cell)
    assert resources["cpus"] > 0 and resources["disk_kib"] > 0 and resources["memory_kib"] > 0
    assert " -D /work/db" not in resources["untrusted_processes"]
    c.call("check_port", port=0, deny=True, **cell)
    c.call("check_port", port=5432, host="localhost", deny=True, **cell)
    assert c.call("check_port", port=5432, **cell) == {"port": 5432, "state": "open"}
    psql = "psql -X -h 127.0.0.1 -d postgres -Atqc 'select 41+1'"
    assert c.run(cid, cell["generation"], "pg-query", psql) == "42"
    c.call("stop_process", process_id="pg", command_id="pg-stop", **cell)
    _, _, frames = _drain(c, cell, "pg")
    assert frames[-1]["state"] == "stopped" and frames[-1]["exit_code"] is None, frames[-1]
    assert c.run(cid, cell["generation"], "pg-gone", psql + " >/dev/null 2>&1 && exit 1; echo gone") == "gone"
    assert c.call("check_port", port=5432, **cell)["state"] == "closed"
    c.call("stop_process", deny=True, process_id="pg", command_id="pg-stop-2", **cell)

    # 4. Two-chunk binary round trip through controller transfer and guest put/get.
    blob = secrets.token_bytes(CHUNK + 1000) + b"\x00\xff"
    size, digest = len(blob), hashlib.sha256(blob).hexdigest()
    puts = f"select count(*) from operations where cell_id='{cid}' and verb='put' and state='ok' and put_digest is not null"
    gets = f"select count(*) from operations where cell_id='{cid}' and verb='get' and state='ok'"
    puts_before, gets_before = int(sql(puts)), int(sql(gets))
    worker.transfers.clear()

    def up(offset, **extra):
        part = blob[offset : offset + CHUNK]
        return c.call("upload_chunk", command_id="blob", name="blob.bin", offset=offset, size=size,
                      sha256=digest, data=base64.b64encode(part).decode(), **cell, **extra)

    up(CHUNK, deny=True)  # Out of order: nothing claimed or sent.
    assert not worker.transfers
    first = up(0)
    assert first == dict(offset=0, bytes=CHUNK, next_offset=CHUNK, size=size, complete=False,
                         chunk_sha256=hashlib.sha256(blob[:CHUNK]).hexdigest(), sha256=digest,
                         reconciled=False), first
    assert c.run(cid, cell["generation"], "blob-partial", "ls -A | grep -c cells-upload; test ! -e blob.bin && echo absent") == "1\nabsent"
    second = up(CHUNK)
    assert (second["offset"], second["bytes"], second["next_offset"], second["complete"]) == (CHUNK, size - CHUNK, size, True)
    up(CHUNK, deny=True)  # Confirmed chunks are never written twice.
    assert worker.transfers == [("put", "blob.bin", 0, CHUNK), ("put", "blob.bin", CHUNK, size - CHUNK)]
    assert c.run(cid, cell["generation"], "blob-check", "sha256sum blob.bin; ls -A | grep -c cells-upload || true") == f"{digest}  blob.bin\n0"
    assert int(sql(puts)) == puts_before + 2

    head = c.call("download_chunk", name="blob.bin", offset=0, **cell)
    assert (head["bytes"], head["next_offset"], head["size"], head["complete"], head["sha256"]) == (CHUNK, CHUNK, size, False, digest), head
    rest = c.call("download_chunk", name="blob.bin", offset=CHUNK, size=size, **cell)
    assert rest["complete"] and "sha256" not in rest and rest["next_offset"] == size, rest
    assert base64.b64decode(head["untrusted_base64"]) + base64.b64decode(rest["untrusted_base64"]) == blob
    assert worker.transfers[2:] == [("get", "blob.bin", 0, CHUNK), ("get", "blob.bin", CHUNK, size - CHUNK)]
    assert int(sql(gets)) == gets_before + 2
    c.call("download_chunk", deny=True, name="blob.bin", offset=CHUNK, size=size + 1, **cell)

    # A container has an unrelated PID 1 in the same root. Quiesce the
    # managed job, but refuse to halt with that extra process still present.
    c.call("start_process", process_id="linger", **cell)
    c.call("stop_cell", deny=True, **cell)
    _, _, frames = _drain(c, cell, "linger")
    assert frames[-1]["state"] == "stopped"
    assert c.call("sandbox_status", cell_id=cid)["state"] == "running"
    assert c.call("delete_cell", **cell) == {"cell_id": cid, "disk_removed": True, "unit_removed": True}
    assert _parse_inventory(c.call("list_cells")) == {} and not worker.guests
    c.close()
    assert sql("select count(*) from ownership where released_at is null") == "0"
    print("PASS: RC22 compute processes (split cursors, reconnected shell, stopped PostgreSQL) and two-chunk binary round trip in a network-none container.")


def verify_network_api(tmp, api, sql, curl):
    """Exercise the real mTLS launch policy independently of MCP validation."""
    def request(role, overrides=None):
        if overrides is None:
            status, result = _hybrid(curl, tmp, api, role, "GET", "/v1/me")
            assert status == 200, (role, status)
            return result
        key = secrets.token_hex(16)
        spec = {
            "name": "sandbox-" + key[:12], "start": True,
            "image": "ubuntu", "network": "internet", "ttl": 300,
            "class": "nano", "arch": "amd64", "trust": "private",
        }
        status, _ = _hybrid(curl, tmp, api, role, "POST", "/v1/cells", spec | overrides, key)
        assert status == 403, (role, overrides, status)

    before = sql("SELECT count(*) FROM operations")
    assert request("compute-net")["compute_network"] == "internet"
    assert request(PROJECT_RUNNER)["compute_network"] == "project"
    request(PROJECT_RUNNER, {})  # Never internet on the project runner.
    for role in ("compute-one", "compute-net-owner", "alice"):
        assert "compute_network" not in request(role)
        request(role, {})
    for change in ({"name": "other"}, {"arch": "arm64"}, {"trust": "shared"},
                   {"start": False}, {"ttl": 3601}):
        request("compute-net", change)
    assert sql("SELECT count(*) FROM operations") == before
    print("PASS: direct hybrid HTTPS network identity and pre-dispatch launch refusals")


def _hybrid(curl, tmp, api, role, method, path, body=None, key=None, *, idempotency=True):
    """One direct mTLS request as `role`; returns (status, parsed body or None).

    A body is sent with an Idempotency-Key (random unless `key`) unless
    `idempotency` is False."""
    host = "controller.cells.internal:7446"
    folder = tmp / role
    cmd = [
        curl, "-q", "--silent", "--show-error", "--noproxy", "*",
        "--proto", "=https", "--tlsv1.3", "--curves", "X25519MLKEM768",
        "--http1.1", "--cacert", tmp / "ca.crt",
        "--cert-type", "DER", "--cert", folder / "cert.der",
        "--key-type", "DER", "--key", folder / "key.der",
        "--connect-to", f"{host}:{api}", "--max-time", "8",
        "--write-out", "\n%{http_code}", "-X", method,
    ]
    if idempotency and (body is not None or key is not None):
        cmd += ["-H", "Idempotency-Key: " + (key or secrets.token_hex(16))]
    if body is not None:
        cmd += ["--json", json.dumps(body)]
    raw, status = sp.check_output(cmd + [f"https://{host}{path}"]).rsplit(b"\n", 1)
    try:
        return int(status), json.loads(raw)
    except ValueError:
        return int(status), None


def _wait_for_status(client, cell_id, *, timeout=45, interval=0.5, label="link did not reconnect"):
    """Poll sandbox_status until the worker link reconnects after a controller restart."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            return client.call("sandbox_status", cell_id=cell_id)
        except AssertionError:
            assert time.monotonic() < deadline, label
            time.sleep(interval)


def verify_network_withdrawal(tmp, api, sql, open_mcp, worker, restart_controller, curl=None):
    """RC24: a running internet Cell survives a controller restart that withdraws
    the runner's compute_network. Use is refused (exec, put, start), cleanup is
    not (status, stop, delete), and new launches default offline."""
    assert not worker.launches and not worker.guests
    net = _Client(*open_mcp(compute=_mkdir_private(tmp / "compute-net-w1"), principal=NET_RUNNER))
    online = net.call("create_cell", request_id=secrets.token_hex(16), ttl=300)
    _cell_core(online, network="internet")
    assert _launched(worker, online)["--network"] == "internet"
    assert net.run(online["id"], 1, "probe-before", "network-probe") == "internet"
    guest = worker.guests[online["id"]]
    commands = list(guest["commands"])
    if curl:
        assert _hybrid(curl, tmp, api, NET_RUNNER, "GET", "/v1/me")[1]["compute_network"] == "internet"

    # 1. Disposable controller restart with the roster opt-in withdrawn.
    restart_controller(lambda roster: roster[NET_RUNNER].pop("compute_network"))
    status = _wait_for_status(net, online["id"])
    # 2. The guest survived unchanged and stays recorded as internet.
    _assert_cells_match(status, online, state="running", generation=1)
    assert set(_parse_inventory(net.call("list_cells"))) == {online["id"]}
    assert guest["record"]["state"] == "running" and len(worker.launches) == 1
    if curl:
        assert "compute_network" not in _hybrid(curl, tmp, api, NET_RUNNER, "GET", "/v1/me")[1]

    # 3. Use is refused: exec and put, on the existing and a fresh client.
    fresh = _Client(*open_mcp(compute=_mkdir_private(tmp / "compute-net-w2"), principal=NET_RUNNER))
    for client in (net, fresh):
        client.call("exec_cell", deny=True, cell_id=online["id"], generation=1,
                    command_id="probe-" + secrets.token_hex(4), command="network-probe")
        client.call("upload_file", deny=True, cell_id=online["id"], generation=1,
                    command_id="up-" + secrets.token_hex(4), name="w.txt", data="no")
    assert guest["commands"] == commands and not guest["files"]

    # 4. Stop is allowed; restart is refused by MCP and, directly, for the manager.
    stopped = fresh.call("stop_cell", cell_id=online["id"], generation=1)
    _assert_cells_match(stopped, online, state="stopped", generation=1)
    for client in (net, fresh):
        client.call("start_cell", deny=True, cell_id=online["id"], generation=1)
    if curl:
        before = sql("SELECT count(*) FROM operations")
        code, _ = _hybrid(curl, tmp, api, "alice", "POST",
                          f"/v1/cells/{online['id']}/start", {"generation": 1})
        assert code == 403, code
        code, seen = _hybrid(curl, tmp, api, "alice", "GET", f"/v1/cells/{online['id']}")
        assert code == 200 and seen["state"] == "stopped" and seen["generation"] == 1, (code, seen)
        assert sql("SELECT count(*) FROM operations") == before
    assert guest["record"]["state"] == "stopped" and guest["record"]["generation"] == 1
    _assert_cells_match(fresh.call("sandbox_status", cell_id=online["id"]), online,
                        state="stopped", generation=1)

    # 5. Delete is allowed and verified.
    receipt = fresh.call("delete_cell", cell_id=online["id"], generation=1)
    assert receipt["cell_id"] == online["id"], receipt
    assert receipt["disk_removed"] and receipt["unit_removed"], receipt
    assert _parse_inventory(fresh.call("list_cells")) == {} and not worker.guests
    net.close()

    # 6. New launches default offline; explicit internet is refused before the worker.
    fresh.call("create_cell", deny=True, request_id=secrets.token_hex(16), ttl=300, network="internet")
    assert len(worker.launches) == 1
    plain = fresh.call("create_cell", request_id=secrets.token_hex(16), ttl=300)
    _cell_core(plain)
    assert _launched(worker, plain)["--network"] == "none"
    assert fresh.run(plain["id"], 1, "probe-after", "network-probe") == "none"
    assert fresh.call("delete_cell", cell_id=plain["id"], generation=1)["cell_id"] == plain["id"]
    assert _parse_inventory(fresh.call("list_cells")) == {}
    fresh.close()
    assert sql("select count(*) from assignments") == "0"
    assert sql("select count(*) from ownership where released_at is null") == "0"
    print(
        "PASS: RC24 withdrawal: running internet Cell survived controller restart; "
        "exec/put/start refused, status/stop/delete allowed, "
        + ("manager start denied directly, " if curl else "")
        + "new launches default offline."
    )


def _projects(result):
    """Validate a {projects:[...]} inventory; returns {name: (revision, {member: cell_id})}."""
    assert isinstance(result, dict) and set(result) == {"projects"}, result
    assert isinstance(result["projects"], list), result
    out, cells = {}, set()
    for project in result["projects"]:
        assert isinstance(project, dict) and set(project) == {"name", "revision", "members"}, project
        name, revision, rows = project["name"], project["revision"], project["members"]
        assert isinstance(name, str) and PROJECT_LABEL_RE.match(name) and name not in out, project
        assert type(revision) is int and 1 <= revision < 2**53, project
        assert isinstance(rows, list) and len(rows) <= 8, project
        members = {}
        for row in rows:
            assert isinstance(row, dict) and set(row) == {"name", "cell_id"}, row
            assert isinstance(row["name"], str) and PROJECT_LABEL_RE.match(row["name"]), row
            assert isinstance(row["cell_id"], str) and CELL_ID_RE.match(row["cell_id"]), row
            assert row["name"] not in members and row["cell_id"] not in cells, result
            members[row["name"]] = row["cell_id"]
            cells.add(row["cell_id"])
        out[name] = (revision, members)
    assert len(out) <= 8 and len(cells) <= 8, result
    return out


def _project_args(name, revision, members=None, *, delete=False, key=None):
    return dict(
        request_id=key or secrets.token_hex(16),
        name=name,
        revision=revision,
        members=[dict(name=n, cell_id=c) for n, c in (members or {}).items()],
        delete=delete,
    )


def verify_compute_projects(tmp, open_mcp, sql, worker, accounts, api=None, curl=None):
    """RC25: named groupings of a linked dedicated runner's own confirmed Cells.

    A project is ledger state only: no worker call, guest command, file,
    connectivity or DNS change. Namespaces are (runner, compute owner); each
    Cell is in at most one project and recreating a name advances its revision.
    """
    assert not worker.launches and not worker.guests
    assert accounts[NET_RUNNER].get("compute_owner") == NET_OWNER
    assert accounts[PEER_RUNNER].get("compute_owner") == NET_OWNER
    verb_count = "select count(*) from operations where actor='{}' and verb='{}' and state='ok'"
    any_verb = "select count(*) from operations where actor='{}' and verb in ('project-set','project-delete')"

    def ledger(actor):
        return tuple(int(sql(verb_count.format(actor, v))) for v in PROJECT_VERBS)

    expected = {NET_RUNNER: list(ledger(NET_RUNNER)), PEER_RUNNER: list(ledger(PEER_RUNNER))}
    unlinked = [r for r in ("compute-one", "compute-two", "compute-task")
                if r in accounts and not accounts[r].get("compute_owner")]
    linked_others = [r for r in ("compute-one", "compute-two") if accounts[r].get("compute_owner")]
    passive = {r: int(sql(any_verb.format(r))) for r in (*unlinked, *linked_others, NET_OWNER, "alice")}
    owner_ops = f"select count(*) from operations where actor='{NET_OWNER}'"
    owner_ops_before = sql(owner_ops)
    other_ops = "select count(*) from operations where verb not in ('project-set','project-delete')"

    def untouched():
        """Everything a project change must never alter."""
        return (
            len(worker.launches),
            [op for op in worker.ops if op not in ("status", "stats")],
            {cid: (len(g["commands"]), sorted(g["files"]), dict(g["record"]))
             for cid, g in worker.guests.items()},
            sql(other_ops),
        )

    def check_ledger():
        for actor, (sets, deletes) in expected.items():
            assert ledger(actor) == (sets, deletes), (actor, ledger(actor), sets, deletes)
        for actor, count in passive.items():
            assert int(sql(any_verb.format(actor))) == count, actor

    def change(client, name, revision, members=None, *, delete=False, key=None, actor=NET_RUNNER):
        args = _project_args(name, revision, members, delete=delete, key=key)
        result = _projects(client.call("set_project", **args))
        expected[actor][1 if delete else 0] += 1
        assert _projects(client.call("list_projects")) == result, result
        return result

    def refuse(client, name, revision, members=None, *, delete=False, key=None):
        before = _projects(client.call("list_projects"))
        client.call("set_project", deny=True,
                    **_project_args(name, revision, members, delete=delete, key=key))
        assert _projects(client.call("list_projects")) == before

    # 1. Every compute client lists 24 tools; list_projects is read-only and strict.
    net = _Client(*open_mcp(compute=_mkdir_private(tmp / "compute-projects-a"), principal=NET_RUNNER))
    tools = {t["name"]: t for t in net.tools()}
    assert set(tools) == EXPECTED_TOOLS and len(tools) == 24, sorted(tools)
    assert tools["list_projects"].get("annotations", {}).get("readOnlyHint") is True, tools["list_projects"]
    assert tools["set_project"].get("annotations", {}).get("readOnlyHint") is not True, tools["set_project"]
    assert _projects(net.call("list_projects")) == {}
    net.call("list_projects", deny=True, name="web")
    net.call("list_projects", deny=True, request_id=secrets.token_hex(16))

    # 2. Two confirmed Cells for the opted-in runner and one for its peer.
    cell_a = net.call("create_cell", request_id=secrets.token_hex(16), ttl=300)
    cell_b = net.call("create_cell", request_id=secrets.token_hex(16), ttl=300, network="isolated")
    _cell_core(cell_a, network="internet")
    _cell_core(cell_b)
    a, b = cell_a["id"], cell_b["id"]
    peer = _Client(*open_mcp(compute=_mkdir_private(tmp / "compute-peer-a"), principal=PEER_RUNNER))
    assert {t["name"] for t in peer.tools()} == EXPECTED_TOOLS
    assert _projects(peer.call("list_projects")) == {}
    cell_p = peer.call("create_cell", request_id=secrets.token_hex(16), ttl=300)
    _cell_core(cell_p)
    p = cell_p["id"]
    assert net.run(a, 1, "projects-mark-a", "echo alpha > /work/marker.txt && cat /work/marker.txt") == "alpha"
    calm = untouched()
    check_ledger()

    # 3. Malformed changes are refused before any ledger row.
    good = _project_args("web", 0, {"api": a})
    for bad in (
        {k: v for k, v in good.items() if k != "request_id"},
        dict(good, request_id="not-hex"),
        dict(good, request_id="A" * 32),
        dict(good, request_id="a" * 31),
        {k: v for k, v in good.items() if k != "delete"},
        {k: v for k, v in good.items() if k != "members"},
        dict(good, extra=True),
        dict(good, name=""),
        dict(good, name="Web"),
        dict(good, name="1web"),
        dict(good, name="web-"),
        dict(good, name="-web"),
        dict(good, name="w" * 32),
        dict(good, name="web_app"),
        dict(good, revision=-1),
        dict(good, revision=2**53),
        dict(good, revision="0"),
        dict(good, delete=True),  # Delete needs a positive revision and no members.
        dict(good, revision=1, delete=True),
        dict(good, members=[dict(name="api", cell_id=a), dict(name="api", cell_id=b)]),
        dict(good, members=[dict(name="api", cell_id=a), dict(name="web", cell_id=a)]),
        dict(good, members=[dict(name="api", cell_id=a.upper())]),
        dict(good, members=[dict(name="api", cell_id="c-../escape")]),
        dict(good, members=[dict(name="Api", cell_id=a)]),
        dict(good, members=[dict(name="api", cell_id=a, role="db")]),
        dict(good, members=[dict(name=f"m{i}", cell_id="c-" + secrets.token_hex(16)) for i in range(9)]),
    ):
        net.call("set_project", deny=True, **bad)
    # Well formed but not this runner's confirmed Cell: never-seen, the peer's.
    refuse(net, "web", 0, {"api": "c-" + secrets.token_hex(16)})
    refuse(net, "web", 0, {"api": p})
    refuse(net, "web", 0, {"api": a, "other": p})
    refuse(net, "web", 1, {"api": a})  # Unknown project at a positive revision.
    refuse(net, "web", 1, delete=True)
    assert _projects(net.call("list_projects")) == {}
    check_ledger()
    assert untouched() == calm

    # 4. Create at revision 0 yields revision 1; replay of the key is refused.
    key_web = secrets.token_hex(16)
    assert change(net, "web", 0, {"api": a}, key=key_web) == {"web": (1, {"api": a})}
    refuse(net, "web", 0, {"api": a}, key=key_web)
    refuse(net, "other", 0, key=key_web)
    refuse(net, "web", 0)  # The name exists.

    # 5. A Cell joins one project at a time; a refused change creates nothing.
    refuse(net, "db", 0, {"main": a})
    assert set(_projects(net.call("list_projects"))) == {"web"}
    assert change(net, "db", 0, {"main": b}) == {"web": (1, {"api": a}), "db": (1, {"main": b})}

    # 6. Update needs the exact current revision and replaces membership.
    refuse(net, "web", 1, {"api": a, "back": b})  # b already in db.
    assert change(net, "web", 1, {"front": a})["web"] == (2, {"front": a})
    refuse(net, "web", 1, {"api": a})  # Stale.
    refuse(net, "web", 3, {"api": a})  # Not yet.
    refuse(net, "web", 0, {"api": a})
    assert change(net, "db", 1)["db"] == (2, {})
    moved = change(net, "web", 2, {"front": a, "back": b})
    assert moved == {"web": (3, {"front": a, "back": b}), "db": (2, {})}, moved
    check_ledger()
    assert untouched() == calm

    # 7. A fresh client with an empty compute dir sees the same inventory;
    #    replayed keys and stale revisions stay refused.
    net.close()
    net = _Client(*open_mcp(compute=_mkdir_private(tmp / "compute-projects-b"), principal=NET_RUNNER))
    assert _projects(net.call("list_projects")) == moved
    refuse(net, "web", 0, {"api": a}, key=key_web)
    refuse(net, "web", 2, {"front": a})
    check_ledger()

    # 8. Cross identity. The peer shares the owner but not the namespace.
    assert _projects(peer.call("list_projects")) == {}
    peer.call("set_project", deny=True, **_project_args("web", 3, {"front": a}))
    peer.call("set_project", deny=True, **_project_args("db", 2, delete=True))
    peer.call("set_project", deny=True, **_project_args("mine", 0, {"stolen": a}))
    peer.call("set_project", deny=True, **_project_args("mine", 0, {"own": p, "stolen": b}))
    # Each runner derives its own key from the same MCP request ID.
    assert change(peer, "web", 0, {"own": p}, key=key_web, actor=PEER_RUNNER) == {"web": (1, {"own": p})}
    refuse(net, "web", 3, {"front": a, "back": b, "peer": p})
    assert _projects(net.call("list_projects")) == moved
    # Runners without a compute owner get the tools but no projects.
    for runner in unlinked:
        if runner == "compute-task":
            continue  # A task-granted runner never opens compute mode at all.
        other = _Client(*open_mcp(compute=_mkdir_private(tmp / f"{runner}-projects"), principal=runner))
        assert set(t["name"] for t in other.tools()) == EXPECTED_TOOLS
        other.call("list_projects", deny=True)
        other.call("set_project", deny=True, **_project_args("web", 0))
        other.call("set_project", deny=True, **_project_args("web", 3, {"front": a}))
        other.call("set_project", deny=True, **_project_args("db", 2, delete=True))
        other.close()
    # Runners linked to another owner have their own, empty namespace.
    for runner in linked_others:
        other = _Client(*open_mcp(compute=_mkdir_private(tmp / f"{runner}-projects"), principal=runner))
        assert _projects(other.call("list_projects")) == {}
        other.call("set_project", deny=True, **_project_args("web", 3, {"front": a}))
        other.call("set_project", deny=True, **_project_args("mine", 0, {"stolen": a}))
        assert _projects(other.call("list_projects")) == {}
        other.close()
    check_ledger()
    assert untouched() == calm

    # 9. A released member disappears at once, revision unchanged, and cannot return.
    assert net.call("delete_cell", cell_id=b, generation=1)["cell_id"] == b
    released = _projects(net.call("list_projects"))
    assert released == {"web": (3, {"front": a}), "db": (2, {})}, released
    refuse(net, "web", 3, {"front": a, "back": b})
    refuse(net, "db", 2, {"main": b})
    cell_c = net.call("create_cell", request_id=secrets.token_hex(16), ttl=300, network="isolated")
    c = cell_c["id"]
    assert c not in (a, b)
    calm = untouched()
    assert change(net, "web", 3, {"front": a, "back": c})["web"] == (4, {"front": a, "back": c})

    # 10. Deleting a group releases the name and leaves its Cells alone.
    refuse(net, "web", 4, {"front": a}, delete=True)
    refuse(net, "web", 3, delete=True)
    refuse(net, "web", 0, delete=True)
    key_delete = secrets.token_hex(16)
    assert change(net, "web", 4, delete=True, key=key_delete) == {"db": (2, {})}
    refuse(net, "web", 4, delete=True, key=key_delete)
    refuse(net, "web", 5, delete=True)
    refuse(net, "web", 0, key=key_web)
    refuse(net, "web", 5, {"front": a})
    # Former members are free to join another project.
    assert change(net, "db", 2, {"main": a, "aux": c})["db"] == (3, {"main": a, "aux": c})
    # The peer's same-named project is a different namespace and survives.
    assert _projects(peer.call("list_projects")) == {"web": (1, {"own": p})}
    check_ledger()
    assert untouched() == calm
    assert set(_parse_inventory(net.call("list_cells"))) == {a, c}
    _assert_cells_match(net.call("sandbox_status", cell_id=a), cell_a)
    assert net.run(a, 1, "projects-after-a", "cat /work/marker.txt") == "alpha"
    assert net.run(c, 1, "projects-after-c", "network-probe") == "none"
    calm = untouched()

    # 11. Only active groups use slots. Old updates cannot edit a recreated group.
    current = {"db": (3, {"main": a, "aux": c}), "web": (6, {})}
    assert change(net, "web", 0) == current
    refuse(net, "web", 1)
    refuse(net, "web", 4, delete=True)
    for n in range(3, 9):
        current[f"p{n}"] = (1, {})
        assert change(net, f"p{n}", 0) == current
    refuse(net, "p9", 0)
    del current["p8"]
    assert change(net, "p8", 1, delete=True) == current
    current["p9"] = (1, {})
    assert change(net, "p9", 0) == current
    refuse(net, "p8", 0)
    refuse(net, "web", 0)
    # Another namespace under the same owner keeps its own allowance.
    assert change(peer, "p9", 0, actor=PEER_RUNNER) == {"web": (1, {"own": p}), "p9": (1, {})}
    check_ledger()
    assert untouched() == calm

    # 12. Direct hybrid HTTPS returns the same inventory and enforces body, key and identity.
    if curl:
        path = "/v1/compute/projects"

        def me(role):
            status, body = _hybrid(curl, tmp, api, role, "GET", "/v1/me")
            assert status == 200, (role, status)
            return body

        assert me(NET_RUNNER).get("compute_projects") is True
        assert me(PEER_RUNNER).get("compute_projects") is True
        for role in linked_others:
            assert me(role).get("compute_projects") is True, role
        for role in ("alice", NET_OWNER, *unlinked):
            assert not me(role).get("compute_projects"), role

        status, seen = _hybrid(curl, tmp, api, NET_RUNNER, "GET", path)
        assert status == 200 and _projects(seen) == current, (status, seen)
        assert _projects(net.call("list_projects")) == _projects(seen)
        status, seen = _hybrid(curl, tmp, api, PEER_RUNNER, "GET", path)
        assert status == 200 and _projects(seen) == {"web": (1, {"own": p}), "p9": (1, {})}, seen

        body = {"name": "db", "revision": 3, "members": [{"name": "main", "cell_id": a}], "delete": False}
        before = sql("select count(*) from operations")
        for method, payload, extra in (
            ("GET", {}, {}),  # A key on a read.
            ("GET", {"name": "db"}, {"idempotency": False}),
            ("POST", body, {"idempotency": False}),  # No key.
            ("POST", body, {"key": "A" * 32}),
            ("POST", body, {"key": "a" * 31}),
            ("POST", dict(body, request_id=secrets.token_hex(16)), {}),
            ("POST", {k: v for k, v in body.items() if k != "delete"}, {}),
            ("POST", dict(body, name="Db"), {}),
            ("POST", dict(body, revision=0, delete=True), {}),
            ("POST", {}, {}),
        ):
            status, _ = _hybrid(curl, tmp, api, NET_RUNNER, method, path, payload, **extra)
            assert status == 400, (method, payload, extra, status)
        for role in ("alice", NET_OWNER, *unlinked):
            status, _ = _hybrid(curl, tmp, api, role, "GET", path)
            assert status == 403, (role, status)
            status, _ = _hybrid(curl, tmp, api, role, "POST", path, body)
            assert status == 403, (role, status)
        # Linked, but the Cell or project belongs to another namespace.
        for role, payload in ((PEER_RUNNER, body), (PEER_RUNNER, dict(body, name="mine", revision=0)),
                              (NET_RUNNER, dict(body, members=[{"name": "peer", "cell_id": p}]))):
            status, _ = _hybrid(curl, tmp, api, role, "POST", path, payload)
            assert 400 <= status < 500, (role, payload, status)
        assert sql("select count(*) from operations") == before

        key = secrets.token_hex(16)
        status, posted = _hybrid(curl, tmp, api, NET_RUNNER, "POST", path, body, key)
        current["db"] = (4, {"main": a})
        assert status == 200 and _projects(posted) == current, (status, posted)
        expected[NET_RUNNER][0] += 1
        status, _ = _hybrid(curl, tmp, api, NET_RUNNER, "POST", path, dict(body, revision=4), key)
        assert 400 <= status < 500, status  # Replayed key.
        status, _ = _hybrid(curl, tmp, api, NET_RUNNER, "POST", path, body)
        assert 400 <= status < 500, status  # Stale revision.
        status, seen = _hybrid(curl, tmp, api, NET_RUNNER, "GET", path)
        assert status == 200 and _projects(seen) == current
        assert _projects(net.call("list_projects")) == current
        # Direct requests supply the ledger key. MCP requests derive it.
        # Prove a raw replay of an MCP key conflicts even for a valid new edit.
        mcp_key = hashlib.sha256(f"cells/compute/v1/{NET_RUNNER}/project/{key_web}".encode()).hexdigest()[:32]
        status, err = _hybrid(curl, tmp, api, NET_RUNNER, "POST", path, dict(body, revision=4), mcp_key)
        assert status == 409 and err == {"error": "request already recorded"}, (status, err)
        check_ledger()
        assert untouched() == calm

    # 13. Teardown: Cells deleted normally; projects keep their names but no members.
    for client, cell in ((net, a), (net, c), (peer, p)):
        assert client.call("delete_cell", cell_id=cell, generation=1)["cell_id"] == cell
    for name in list(current):
        current[name] = (current[name][0], {})
    assert _projects(net.call("list_projects")) == current
    assert _projects(peer.call("list_projects")) == {"web": (1, {}), "p9": (1, {})}
    assert _parse_inventory(net.call("list_cells")) == {} == _parse_inventory(peer.call("list_cells"))
    net.close()
    peer.close()
    check_ledger()
    assert sql(owner_ops) == owner_ops_before
    assert sql("select count(*) from operations where verb in ('project-set','project-delete') and state<>'ok'") == "0"
    assert sql("select count(*) from operations where verb in ('project-set','project-delete') "
               "and (cell_id is not null or host is not null)") == "0"
    assert sql("select count(*) from assignments") == "0"
    assert sql("select count(*) from ownership where released_at is null") == "0"
    assert len(worker.launches) == 4 and not worker.guests
    assert not any(f["--network"] == "internet" and f["id"] != a for f in worker.launches)
    print(
        "PASS: RC25 compute projects: 24 tools, create/update/replay/stale/reconnect/delete, "
        "one project per Cell, released members dropped, name reuse and 8 active groups, "
        "peer namespace and unlinked denial"
        + (", direct hybrid 400/403 and shared inventory" if curl else "")
        + "; no guest, worker or connectivity effect."
    )


def _rule(source, target, port):
    return {"from": source, "to": target, "port": port}


def _rule_keys(rules):
    return sorted((r["from"], r["to"], r["port"]) for r in rules)


def _connect_args(name, revision, rules, seconds=60, *, key=None):
    return dict(request_id=key or secrets.token_hex(16), name=name, revision=revision,
                seconds=seconds, rules=[dict(r) for r in rules])


def _disconnect_args(name, revision, *, key=None):
    return dict(request_id=key or secrets.token_hex(16), name=name, revision=revision)


def _connection(result, name, revision, rules=None, seconds=None):
    """Validate an exact {name,revision,expires_at,rules} reply. rules=None means disconnect."""
    assert isinstance(result, dict) and set(result) == {"name", "revision", "expires_at", "rules"}, result
    assert result["name"] == name and type(result["revision"]) is int and result["revision"] == revision, result
    assert type(result["expires_at"]) is int and isinstance(result["rules"], list), result
    if rules is None:
        assert result["expires_at"] == 0 and result["rules"] == [], result
        return result
    now = int(time.time())
    assert now < result["expires_at"] <= now + seconds + 5, (result, seconds)  # Absolute, not a duration.
    for r in result["rules"]:
        assert isinstance(r, dict) and set(r) == {"from", "to", "port"}, result
    assert _rule_keys(result["rules"]) == _rule_keys(rules), result
    return result


def _connections(result):
    """Validate an exact {observed_at, connections} listing sorted by name; returns the rows."""
    assert isinstance(result, dict) and set(result) == {"observed_at", "connections"}, result
    seen, rows = result["observed_at"], result["connections"]
    assert type(seen) is int and abs(seen - time.time()) <= 5, result  # Unix DB seconds.
    assert isinstance(rows, list) and [r["name"] for r in rows] == sorted(r["name"] for r in rows), result
    for r in rows:
        assert isinstance(r, dict) and set(r) == {"name", "revision", "rules", "expires_at", "state"}, r
        assert type(r["revision"]) is int and type(r["expires_at"]) is int and r["expires_at"] > seen, r
        assert r["state"] in ("confirmed", "unconfirmed") and isinstance(r["rules"], list), r
        assert all(isinstance(x, dict) and set(x) == {"from", "to", "port"} for x in r["rules"]), r
    return rows


def _streams(result):
    """Validate an exact {observed_at, projects} stream listing sorted by name; returns the rows.

    Like the connection listing, without `state`: each rule carries `open`, a
    non-negative integer, or null on every rule of a project that has no sample.
    """
    assert isinstance(result, dict) and set(result) == {"observed_at", "projects"}, result
    seen, rows = result["observed_at"], result["projects"]
    assert type(seen) is int and abs(seen - time.time()) <= 5, result
    assert isinstance(rows, list) and [r["name"] for r in rows] == sorted(r["name"] for r in rows), result
    for r in rows:
        assert isinstance(r, dict) and set(r) == {"name", "revision", "expires_at", "rules"}, r
        assert type(r["revision"]) is int and type(r["expires_at"]) is int and r["expires_at"] > seen, r
        assert isinstance(r["rules"], list) and r["rules"], r
        assert all(isinstance(x, dict) and set(x) == {"from", "to", "port", "open"} for x in r["rules"]), r
        opens = [x["open"] for x in r["rules"]]
        assert all(o is None for o in opens) or all(type(o) is int and o >= 0 for o in opens), r
    return rows


def _stream_rows(held, opens):
    """The stream listing expected for connection rows; `opens` is None or one count per rule."""
    return [
        dict(
            name=c["name"],
            revision=c["revision"],
            expires_at=c["expires_at"],
            rules=[dict(r, open=None if opens is None else opens[i]) for i, r in enumerate(c["rules"])],
        )
        for c in held
    ]


def verify_compute_project_network(tmp, open_mcp, sql, worker, accounts, api=None, curl=None):
    """RC26: controller-issued, time-bound directed TCP between one project's Cells.

    The worker is simulated: it validates the open key and the cells-core
    Policy against its live project guests and records open/close. No guest
    TCP or DNS is exercised here.
    """
    assert not worker.launches and not worker.guests and not worker.connections
    assert accounts[PROJECT_RUNNER] == dict(kind="service", role="runner", quota=3,
                                            compute_owner=NET_OWNER, compute_network="project")
    owner_ops = f"select count(*) from operations where actor='{NET_OWNER}'"
    owner_ops_before = sql(owner_ops)

    def project_calls():
        return list(worker.project_calls)

    # 1. The project runner lists 24 tools; connection changes are not read-only.
    grp = _Client(*open_mcp(compute=_mkdir_private(tmp / "compute-group-a"), principal=PROJECT_RUNNER))
    tools = {t["name"]: t for t in grp.tools()}
    assert set(tools) == EXPECTED_TOOLS and len(tools) == 24, sorted(tools)
    for name in ("connect_project", "disconnect_project"):
        assert tools[name].get("annotations", {}).get("readOnlyHint") is not True, tools[name]
    listing = tools["list_project_connections"]
    assert listing.get("annotations", {}).get("readOnlyHint") is True, listing
    assert _connections(grp.call("list_project_connections")) == []
    assert _parse_inventory(grp.call("list_cells")) == {}
    assert _projects(grp.call("list_projects")) == {}

    # 2. Refusals before any worker launch: no internet, unknown values,
    #    and project only on private amd64 Ubuntu.
    for value in ("internet", "private", "packages", "PROJECT", "", "bridge"):
        grp.call("create_cell", deny=True, request_id=secrets.token_hex(16), ttl=300, network=value)
    grp.call("create_cell", deny=True, request_id=secrets.token_hex(16), ttl=300,
             network="project", image="busybox")
    grp.call("create_cell", deny=True, request_id=secrets.token_hex(16), ttl=300,
             network="project", arch="arm64")
    assert not worker.launches, worker.launches

    # 3. The default stays none; only explicit project launches as project.
    plain = grp.call("create_cell", request_id=secrets.token_hex(16), ttl=300)
    _cell_core(plain)
    assert _launched(worker, plain)["--network"] == "none"
    assert grp.run(plain["id"], 1, "group-probe-plain", "network-probe") == "none"
    cells = {}
    for member in ("web", "api"):
        cell = grp.call("create_cell", request_id=secrets.token_hex(16), ttl=300, network="project")
        _cell_core(cell, network="project")
        flags = _launched(worker, cell)
        assert (flags["--network"], flags["--image"]) == ("project", "ubuntu:24.04"), flags
        assert grp.run(cell["id"], 1, f"group-probe-{member}", "network-probe") == "project"
        _assert_cells_match(grp.call("sandbox_status", cell_id=cell["id"]), cell)
        cells[member] = cell
    grp.call("create_cell", deny=True, request_id=secrets.token_hex(16), ttl=300, network="project")
    assert len(worker.launches) == 3  # Quota three.

    # 4. No project network on the internet, peer or ordinary runners.
    net = _Client(*open_mcp(compute=_mkdir_private(tmp / "compute-net-group"), principal=NET_RUNNER))
    peer = _Client(*open_mcp(compute=_mkdir_private(tmp / "compute-peer-group"), principal=PEER_RUNNER))
    one = _Client(*open_mcp(compute=_mkdir_private(tmp / "compute-one-group"), principal="compute-one"))
    for client in (net, peer, one):
        client.call("create_cell", deny=True, request_id=secrets.token_hex(16), ttl=300, network="project")
    assert len(worker.launches) == 3

    # 5. A member that is not on the project network is never connected.
    w = cells["web"]["id"]
    mixed = {"web": w, "plain": plain["id"]}
    assert _projects(grp.call("set_project", **_project_args("mixed", 0, mixed))) == {"mixed": (1, mixed)}
    for rule in (_rule("web", "plain", 8000), _rule("plain", "web", 8000)):
        grp.call("connect_project", deny=True, **_connect_args("mixed", 1, [rule]))
    assert not project_calls()
    assert _projects(grp.call("set_project", **_project_args("mixed", 1, delete=True))) == {}
    assert grp.call("delete_cell", cell_id=plain["id"], generation=1)["cell_id"] == plain["id"]
    cells["db"] = grp.call("create_cell", request_id=secrets.token_hex(16), ttl=300, network="project")
    _cell_core(cells["db"], network="project")
    assert _launched(worker, cells["db"])["--network"] == "project"
    app = {m: c["id"] for m, c in cells.items()}
    assert _projects(grp.call("set_project", **_project_args("app", 0, app))) == {"app": (1, app)}

    # 6. Malformed, unknown, stale and cross-identity changes never reach the worker.
    rules = [_rule("web", "api", 8000), _rule("api", "db", 5432)]
    good = _connect_args("app", 1, rules)
    for bad in (
        {k: v for k, v in good.items() if k != "request_id"},
        {k: v for k, v in good.items() if k != "seconds"},
        {k: v for k, v in good.items() if k != "rules"},
        {k: v for k, v in good.items() if k != "revision"},
        dict(good, request_id="not-hex"),
        dict(good, request_id="A" * 32),
        dict(good, extra=True),
        dict(good, name="App"),
        dict(good, name=""),
        dict(good, revision=-1),
        dict(good, revision="1"),
        dict(good, seconds=4),
        dict(good, seconds=301),
        dict(good, seconds=0),
        dict(good, seconds="60"),
        dict(good, rules=[]),
        dict(good, rules=[_rule("web", "web", 8000)]),
        dict(good, rules=[_rule("web", "cache", 8000)]),
        dict(good, rules=[_rule("Web", "api", 8000)]),
        dict(good, rules=[_rule("web", "api", 1023)]),
        dict(good, rules=[_rule("web", "api", 3128)]),
        dict(good, rules=[_rule("web", "api", 0)]),
        dict(good, rules=[_rule("web", "api", 65536)]),
        dict(good, rules=[_rule("web", "api", "8000")]),
        dict(good, rules=[_rule("web", "api", 8000)] * 2),
        dict(good, rules=[dict(_rule("web", "api", 8000), host="worker")]),
        dict(good, rules=[{"from": "web", "port": 8000}]),
        dict(good, rules=[_rule("web", "api", 1024 + i) for i in range(MAX_RULES + 1)]),
    ):
        grp.call("connect_project", deny=True, **bad)
    for bad in (
        dict(_disconnect_args("app", 1), seconds=0),
        dict(_disconnect_args("app", 1), rules=[]),
        {k: v for k, v in _disconnect_args("app", 1).items() if k != "revision"},
        dict(_disconnect_args("app", 1), request_id="x"),
    ):
        grp.call("disconnect_project", deny=True, **bad)
    for revision in (0, 2):
        grp.call("connect_project", deny=True, **_connect_args("app", revision, rules))
    for name in ("mixed", "other"):  # Retired and never-created.
        grp.call("connect_project", deny=True, **_connect_args(name, 1, rules))
    grp.call("disconnect_project", deny=True, **_disconnect_args("app", 1))  # Nothing open.
    # Unlinked or another owner's runner, and the same owner's other runners.
    for client in (one, net, peer):
        client.call("connect_project", deny=True, **_connect_args("app", 1, rules))
        client.call("disconnect_project", deny=True, **_disconnect_args("app", 1))
    assert not project_calls() and not worker.connections

    # 7. Open: one worker call carrying the full Policy for all three endpoints.
    key_open = secrets.token_hex(16)
    opened = _connection(grp.call("connect_project", **dict(good, request_id=key_open)), "app", 1, rules, 60)
    ((op, wire_key),) = project_calls()
    assert op == "project-open" and KEY_RE.match(wire_key), wire_key
    conn = worker.connections[wire_key]
    policy = conn["policy"]
    assert conn["active"] and _policy_valid(policy), policy
    assert (policy["owner"], policy["runner"]) == (NET_OWNER, PROJECT_RUNNER), policy
    assert (policy["project"]["name"], policy["project"]["revision"]) == ("app", 1), policy
    assert {m["name"]: m["cell_id"] for m in policy["project"]["members"]} == app, policy
    assert {e["cell_id"]: (e["host"], e["generation"]) for e in policy["endpoints"]} == {
        cid: (WORKER_HOST, 1) for cid in app.values()}, policy
    assert policy["expires_at"] == opened["expires_at"], (policy, opened)
    assert 0 < policy["expires_at"] - policy["issued_at"] <= 60, policy
    assert _rule_keys(policy["rules"]) == _rule_keys(rules), policy

    # 8. While active: replay, re-open and any group change are refused.
    grp.call("connect_project", deny=True, **dict(good, request_id=key_open))
    grp.call("connect_project", deny=True, **_connect_args("app", 1, rules))
    grp.call("connect_project", deny=True, **_connect_args("app", 1, [_rule("web", "db", 5432)], 30))
    grp.call("set_project", deny=True, **_project_args("app", 1, {"web": w, "api": app["api"]}))
    grp.call("set_project", deny=True, **_project_args("app", 1, delete=True))
    for revision in (0, 2):
        grp.call("disconnect_project", deny=True, **_disconnect_args("app", revision))
    grp.call("disconnect_project", deny=True, **_disconnect_args("other", 1))
    for client in (one, net, peer):
        client.call("disconnect_project", deny=True, **_disconnect_args("app", 1))
    assert _projects(grp.call("list_projects")) == {"app": (1, app)}
    assert project_calls() == [("project-open", wire_key)] and conn["active"]
    assert grp.run(w, 1, "group-while-open", "network-probe") == "project"
    grp.close()

    # 9. A fresh client closes with the original open key; the reply is final.
    grp = _Client(*open_mcp(compute=_mkdir_private(tmp / "compute-group-b"), principal=PROJECT_RUNNER))
    assert _projects(grp.call("list_projects")) == {"app": (1, app)}
    key_close = secrets.token_hex(16)
    _connection(grp.call("disconnect_project", **_disconnect_args("app", 1, key=key_close)), "app", 1)
    assert project_calls() == [("project-open", wire_key), ("project-close", wire_key)]
    assert not conn["active"]
    grp.call("disconnect_project", deny=True, **_disconnect_args("app", 1, key=key_close))
    grp.call("connect_project", deny=True, **dict(good, request_id=key_open))
    assert len(project_calls()) == 2

    # 10. Direct hybrid HTTPS: identity, strict body, Idempotency-Key, open and close.
    if curl:
        path = "/v1/compute/connections"
        status, body = _hybrid(curl, tmp, api, PROJECT_RUNNER, "GET", "/v1/me")
        assert status == 200 and body.get("compute_network") == "project", body
        assert body.get("compute_projects") is True, body
        direct = {"name": "app", "revision": 1, "seconds": 30, "rules": rules}
        close = {"name": "app", "revision": 1, "seconds": 0, "rules": []}
        before = sql("select count(*) from operations")
        for payload, extra in (
            (direct, {"idempotency": False}),
            (direct, {"key": "A" * 32}),
            (direct, {"key": "a" * 31}),
            (dict(direct, request_id=secrets.token_hex(16)), {}),
            ({k: v for k, v in direct.items() if k != "seconds"}, {}),
            ({k: v for k, v in direct.items() if k != "rules"}, {}),
            (dict(direct, seconds=4), {}),
            (dict(direct, seconds=301), {}),
            (dict(direct, rules=[]), {}),
            (dict(close, rules=rules), {}),
            (dict(direct, rules=[_rule("api", "api", 8000)]), {}),
            (dict(direct, name="App"), {}),
            ({}, {}),
        ):
            status, _ = _hybrid(curl, tmp, api, PROJECT_RUNNER, "POST", path, payload, **extra)
            assert status == 400, (payload, extra, status)
        unlinked = [r for r in ("compute-one", "compute-two") if not accounts[r].get("compute_owner")]
        for role in ("alice", NET_OWNER, *unlinked):
            status, _ = _hybrid(curl, tmp, api, role, "POST", path, direct)
            assert status == 403, (role, status)
        for role in (NET_RUNNER, PEER_RUNNER):
            status, _ = _hybrid(curl, tmp, api, role, "POST", path, direct)
            assert 400 <= status < 500, (role, status)
        for revision in (0, 2):
            status, _ = _hybrid(curl, tmp, api, PROJECT_RUNNER, "POST", path, dict(direct, revision=revision))
            assert 400 <= status < 500, (revision, status)
        assert sql("select count(*) from operations") == before
        assert len(project_calls()) == 2

        key = secrets.token_hex(16)
        status, posted = _hybrid(curl, tmp, api, PROJECT_RUNNER, "POST", path, direct, key)
        assert status == 200, (status, posted)
        _connection(posted, "app", 1, rules, 30)
        op, direct_key = project_calls()[-1]
        assert op == "project-open" and direct_key != wire_key, project_calls()
        assert worker.connections[direct_key]["policy"]["expires_at"] == posted["expires_at"]
        status, _ = _hybrid(curl, tmp, api, PROJECT_RUNNER, "POST", path, direct, key)
        assert 400 <= status < 500, status  # Replayed key.
        status, _ = _hybrid(curl, tmp, api, PROJECT_RUNNER, "POST", path, direct)
        assert 400 <= status < 500, status  # Already active.
        status, closed = _hybrid(curl, tmp, api, PROJECT_RUNNER, "POST", path, close)
        assert status == 200, (status, closed)
        _connection(closed, "app", 1)
        assert project_calls()[-1] == ("project-close", direct_key) and len(project_calls()) == 4
        assert not worker.connections[direct_key]["active"]

    # 11. Retire the group, then delete its Cells; nothing stays open or assigned.
    assert _projects(grp.call("set_project", **_project_args("app", 1, delete=True))) == {}
    grp.call("connect_project", deny=True, **_connect_args("app", 1, rules))
    for cell in cells.values():
        assert grp.call("delete_cell", cell_id=cell["id"], generation=1)["cell_id"] == cell["id"]
    assert _parse_inventory(grp.call("list_cells")) == {}
    for client in (grp, net, peer, one):
        client.close()
    assert not worker.guests
    assert not any(c["active"] for c in worker.connections.values())
    opens = [k for op, k in worker.project_calls if op == "project-open"]
    closes = [k for op, k in worker.project_calls if op == "project-close"]
    assert opens == closes and len(set(opens)) == len(opens), worker.project_calls
    assert [f["--network"] for f in worker.launches] == ["none", "project", "project", "project"]
    assert sql(owner_ops) == owner_ops_before
    assert sql("select count(*) from assignments") == "0"
    assert sql("select count(*) from ownership where released_at is null") == "0"
    print(
        "PASS: RC26 project networking: project runner defaults none, launches explicit project "
        "on private amd64 Ubuntu only, others refused; malformed/stale/replayed/cross-runner "
        "changes refused; open sends a valid Policy for all three endpoints, group changes and "
        "re-open refused while active, close uses the open key"
        + (", direct hybrid identity/body/key checks and a second open/close" if curl else "")
        + "; retired and cleaned up."
    )


def verify_project_network_withdrawal(
    tmp, api, sql, open_mcp, worker, accounts, restart_controller, curl=None
):
    """RC26: an active project connection and its project Cells survive a
    controller restart that withdraws the runner's compute_network. New opens,
    project launches, group edits while held, guest use (exec/put/get) and
    restarts are refused while the owning runner can still disconnect the
    existing allowance (including from a fresh client), check status, stop and
    delete its Cells, and launch offline defaults."""
    assert not worker.launches and not worker.guests and not worker.connections
    assert accounts[PROJECT_RUNNER] == dict(
        kind="service",
        role="runner",
        quota=3,
        compute_owner=NET_OWNER,
        compute_network="project",
    )
    owner_ops = f"select count(*) from operations where actor='{NET_OWNER}'"
    owner_ops_before = sql(owner_ops)
    open_conns = "select count(*) from project_connections where closed_by is null"
    assert sql(open_conns) == "0"
    conn_ops = "select count(*) from operations where actor='{}' and verb='{}' and state='ok'"
    open_ops_before = int(sql(conn_ops.format(PROJECT_RUNNER, "project-open")))
    close_ops_before = int(sql(conn_ops.format(PROJECT_RUNNER, "project-close")))

    # Launch two project Cells (leaving one quota slot free to prove launch
    # denial is due to withdrawn compute_network, not quota exhaustion).
    grp = _Client(*open_mcp(compute=_mkdir_private(tmp / "compute-group-w1"), principal=PROJECT_RUNNER))
    web = grp.call("create_cell", request_id=secrets.token_hex(16), ttl=300, network="project")
    api_cell = grp.call("create_cell", request_id=secrets.token_hex(16), ttl=300, network="project")
    for cell in (web, api_cell):
        _cell_core(cell, network="project")
        assert _launched(worker, cell)["--network"] == "project"
    assert grp.run(web["id"], 1, "group-w-probe", "network-probe") == "project"
    uploaded = grp.call(
        "upload_file",
        cell_id=web["id"],
        generation=1,
        command_id="group-w-put",
        name="pre.txt",
        data="before-withdrawal",
    )
    assert uploaded == dict(
        bytes=len("before-withdrawal"),
        sha256=hashlib.sha256(b"before-withdrawal").hexdigest(),
    )
    assert grp.call(
        "download_file", cell_id=web["id"], generation=1, name="pre.txt"
    ) == dict(untrusted_text="before-withdrawal", sha256=uploaded["sha256"])
    web_guest = worker.guests[web["id"]]
    web_commands = list(web_guest["commands"])
    web_files = dict(web_guest["files"])

    members = {"web": web["id"], "api": api_cell["id"]}
    assert _projects(grp.call("set_project", **_project_args("hold", 0, members))) == {
        "hold": (1, members)
    }
    rules = [_rule("web", "api", 8000)]
    key_open = secrets.token_hex(16)
    opened = _connection(
        grp.call("connect_project", **_connect_args("hold", 1, rules, 120, key=key_open)),
        "hold",
        1,
        rules,
        120,
    )
    ((op, wire_key),) = worker.project_calls
    assert op == "project-open" and KEY_RE.match(wire_key), wire_key
    conn = worker.connections[wire_key]
    assert conn["active"] and _policy_valid(conn["policy"]), conn
    assert conn["policy"]["expires_at"] == opened["expires_at"]
    assert sql(open_conns) == "1"
    held = [dict(name="hold", revision=1, rules=rules, expires_at=opened["expires_at"], state="confirmed")]
    path = "/v1/compute/connections"

    def listed(client, expect):
        """Read-only listing over MCP (strict, no args) and, with curl, direct GET."""
        ops, calls = sql("select count(*) from operations"), len(worker.ops)
        assert _connections(client.call("list_project_connections")) == expect
        client.call("list_project_connections", deny=True, name="hold")
        client.call("list_project_connections", deny=True, request_id=secrets.token_hex(16))
        if curl:
            code, got = _hybrid(curl, tmp, api, PROJECT_RUNNER, "GET", path)
            assert code == 200 and _connections(got) == expect, (code, got)
            for role in ("alice", NET_OWNER):  # Manager and member: not runners.
                assert _hybrid(curl, tmp, api, role, "GET", path)[0] == 403, role
            for role in (NET_RUNNER, PEER_RUNNER):  # Linked to the same owner, own scope.
                code, got = _hybrid(curl, tmp, api, role, "GET", path)
                assert code == 200 and _connections(got) == [], (role, code, got)
            assert 400 <= _hybrid(curl, tmp, api, PROJECT_RUNNER, "GET", path, {}, idempotency=False)[0] < 500
            assert 400 <= _hybrid(curl, tmp, api, PROJECT_RUNNER, "GET", path, {})[0] < 500
        assert sql("select count(*) from operations") == ops and len(worker.ops) == calls

    streams_path = "/v1/compute/streams"

    def streamed(client, opens, *, sampled, expect=None):
        """RC32 read-only stream listing over MCP (strict, no args) and, with curl,
        direct GET. `sampled` says whether each successful read asks the worker
        once for exactly this grant's key; nothing reaches the ledger or changes
        the grant either way."""
        expect = _stream_rows(held, opens) if expect is None else expect
        ops, calls, before = sql("select count(*) from operations"), len(worker.ops), len(worker.stream_calls)
        grants, state = list(worker.project_calls), sql(open_conns)
        assert _streams(client.call("list_project_streams")) == expect
        reads = 1
        client.call("list_project_streams", deny=True, name="hold")
        client.call("list_project_streams", deny=True, request_id=secrets.token_hex(16))
        if curl:
            code, got = _hybrid(curl, tmp, api, PROJECT_RUNNER, "GET", streams_path)
            assert code == 200 and _streams(got) == expect, (code, got)
            reads += 1
            for role in ("alice", NET_OWNER):  # Manager and member: not runners.
                assert _hybrid(curl, tmp, api, role, "GET", streams_path)[0] == 403, role
            for role in (NET_RUNNER, PEER_RUNNER):  # Linked to the same owner, own scope.
                code, got = _hybrid(curl, tmp, api, role, "GET", streams_path)
                assert code == 200 and _streams(got) == [], (role, code, got)
            assert 400 <= _hybrid(curl, tmp, api, PROJECT_RUNNER, "GET", streams_path, {}, idempotency=False)[0] < 500
            assert 400 <= _hybrid(curl, tmp, api, PROJECT_RUNNER, "GET", streams_path, {})[0] < 500
        asked = worker.stream_calls[before:]
        assert asked == ([(wire_key,)] * reads if sampled else []), (asked, reads, sampled)
        assert len(worker.ops) == calls + len(asked) and set(worker.ops[calls:]) <= {"project-streams"}
        assert sql("select count(*) from operations") == ops and sql(open_conns) == state
        assert worker.project_calls == grants

    # RC32: the same-host grant reports simulated open counts per rule: zero,
    # then positive; a failed, missing, mismatched or malformed worker sample
    # leaves every `open` of the project null. A fresh client reads the same.
    streamed(grp, [0], sampled=True)
    worker.stream_counts[wire_key] = [3]
    streamed(grp, [3], sampled=True)
    for fault in ("error", "missing", "digest", "counts"):
        worker.stream_fault = fault
        streamed(grp, None, sampled=True)
    worker.stream_fault = None
    early = _Client(*open_mcp(compute=_mkdir_private(tmp / "compute-group-w0"), principal=PROJECT_RUNNER))
    streamed(early, [3], sampled=True)
    early.close()
    assert conn["active"] and worker.project_calls == [("project-open", wire_key)]
    listed(grp, held)  # After sampling: the connection listing stays strict and worker-free.
    if curl:
        code, me = _hybrid(curl, tmp, api, PROJECT_RUNNER, "GET", "/v1/me")
        assert code == 200 and me.get("compute_network") == "project" and me.get("compute_projects") is True, (
            code,
            me,
        )

    # 1. Disposable controller restart with PROJECT_RUNNER's compute_network withdrawn.
    restart_controller(lambda roster: roster[PROJECT_RUNNER].pop("compute_network"))
    status = _wait_for_status(grp, web["id"], label="project worker did not reconnect")

    # 2. The project connection, group and both project Cells survived unchanged,
    #    observable from both the existing client and a fresh client.
    fresh = _Client(*open_mcp(compute=_mkdir_private(tmp / "compute-group-w2"), principal=PROJECT_RUNNER))
    _assert_cells_match(status, web, state="running", generation=1)
    _assert_cells_match(fresh.call("sandbox_status", cell_id=web["id"]), web, state="running", generation=1)
    _assert_cells_match(
        fresh.call("sandbox_status", cell_id=api_cell["id"]), api_cell, state="running", generation=1
    )
    for client in (grp, fresh):
        assert set(_parse_inventory(client.call("list_cells"))) == {web["id"], api_cell["id"]}
        assert _projects(client.call("list_projects")) == {"hold": (1, members)}
        listed(client, held)  # Still listed after approval withdrawal.
        streamed(client, None, sampled=False)  # Stale approval: null, worker never asked.
    assert conn["active"] and sql(open_conns) == "1" and len(worker.launches) == 2
    assert web_guest["record"]["state"] == "running"
    assert worker.guests[api_cell["id"]]["record"]["state"] == "running"
    if curl:
        code, me = _hybrid(curl, tmp, api, PROJECT_RUNNER, "GET", "/v1/me")
        assert code == 200 and "compute_network" not in me and me.get("compute_projects") is True, (
            code,
            me,
        )

    # 3. New connection opens, project launches, group changes while held,
    #    guest use (exec/put/get) and non-owner disconnects are all blocked.
    direct = {"name": "hold", "revision": 1, "seconds": 30, "rules": rules}
    close_body = {"name": "hold", "revision": 1, "seconds": 0, "rules": []}
    for client in (grp, fresh):
        client.call("connect_project", deny=True, **_connect_args("hold", 1, rules))
        client.call("connect_project", deny=True, **_connect_args("hold", 1, [_rule("api", "web", 8080)], 30))
        client.call("set_project", deny=True, **_project_args("hold", 1, {"web": web["id"]}))
        client.call("set_project", deny=True, **_project_args("hold", 1, delete=True))
        client.call("create_cell", deny=True, request_id=secrets.token_hex(16), ttl=300, network="project")
        client.call(
            "exec_cell",
            deny=True,
            cell_id=web["id"],
            generation=1,
            command_id="w-exec-" + secrets.token_hex(4),
            command="network-probe",
        )
        client.call(
            "upload_file",
            deny=True,
            cell_id=web["id"],
            generation=1,
            command_id="w-put-" + secrets.token_hex(4),
            name="after.txt",
            data="no",
        )
        client.call("download_file", deny=True, cell_id=web["id"], generation=1, name="pre.txt")
    assert web_guest["commands"] == web_commands and web_guest["files"] == web_files
    assert len(worker.launches) == 2

    stream_reads = len(worker.stream_calls)
    for name, principal in (
        ("compute-peer-w", PEER_RUNNER),
        ("compute-net-w-proj", NET_RUNNER),
        ("compute-one-w", "compute-one"),
    ):
        other = _Client(*open_mcp(compute=_mkdir_private(tmp / name), principal=principal))
        if not accounts[principal].get("compute_owner"):
            other.call("list_project_connections", deny=True)
            other.call("list_project_streams", deny=True)
        else:
            assert _connections(other.call("list_project_connections")) == []
            assert _streams(other.call("list_project_streams")) == []
        other.call("disconnect_project", deny=True, **_disconnect_args("hold", 1))
        other.close()
    assert len(worker.stream_calls) == stream_reads  # No other identity reached the worker.

    if curl:
        before = sql("select count(*) from operations")
        code, _ = _hybrid(curl, tmp, api, PROJECT_RUNNER, "POST", path, direct)
        assert code == 403, code
        launch_key = secrets.token_hex(16)
        launch_spec = {
            "name": "sandbox-" + launch_key[:12],
            "start": True,
            "image": "ubuntu",
            "network": "project",
            "ttl": 300,
            "class": "nano",
            "arch": "amd64",
            "trust": "private",
        }
        code, _ = _hybrid(curl, tmp, api, PROJECT_RUNNER, "POST", "/v1/cells", launch_spec, launch_key)
        assert code == 403, code
        for role in ("alice", NET_OWNER):
            code, _ = _hybrid(curl, tmp, api, role, "POST", path, close_body)
            assert code == 403, (role, code)
        for role in (NET_RUNNER, PEER_RUNNER):
            code, _ = _hybrid(curl, tmp, api, role, "POST", path, close_body)
            assert 400 <= code < 500, (role, code)
        assert sql("select count(*) from operations") == before
    assert worker.project_calls == [("project-open", wire_key)] and conn["active"]
    assert sql(open_conns) == "1"

    # 4. Owning runner can still disconnect the surviving allowance from a fresh
    #    client; new open requests remain blocked even after the hold clears.
    key_close = secrets.token_hex(16)
    _connection(fresh.call("disconnect_project", **_disconnect_args("hold", 1, key=key_close)), "hold", 1)
    assert worker.project_calls == [("project-open", wire_key), ("project-close", wire_key)]
    assert not conn["active"] and sql(open_conns) == "0"
    for client in (grp, fresh):
        listed(client, [])
        streamed(client, None, sampled=False, expect=[])  # Closed grants leave the stream listing.
    fresh.call("disconnect_project", deny=True, **_disconnect_args("hold", 1, key=key_close))
    grp.call("disconnect_project", deny=True, **_disconnect_args("hold", 1))
    for client in (grp, fresh):
        client.call("connect_project", deny=True, **_connect_args("hold", 1, rules))
    if curl:
        before = sql("select count(*) from operations")
        code, _ = _hybrid(curl, tmp, api, PROJECT_RUNNER, "POST", path, direct)
        assert code == 403, code
        code, _ = _hybrid(curl, tmp, api, PROJECT_RUNNER, "POST", path, close_body)
        assert code == 409, code
        assert sql("select count(*) from operations") == before
    assert len(worker.project_calls) == 2

    # 5. Retire project; status, stop and delete stay open while start is refused
    #    for both the runner and the manager.
    assert _projects(fresh.call("set_project", **_project_args("hold", 1, delete=True))) == {}
    assert _projects(grp.call("list_projects")) == {}
    stopped = fresh.call("stop_cell", cell_id=web["id"], generation=1)
    _assert_cells_match(stopped, web, state="stopped", generation=1)
    assert web_guest["commands"] == web_commands
    _assert_cells_match(fresh.call("sandbox_status", cell_id=web["id"]), web, state="stopped", generation=1)
    _assert_cells_match(
        fresh.call("sandbox_status", cell_id=api_cell["id"]), api_cell, state="running", generation=1
    )
    for client in (grp, fresh):
        client.call("start_cell", deny=True, cell_id=web["id"], generation=1)
    if curl:
        before = sql("select count(*) from operations")
        code, _ = _hybrid(curl, tmp, api, "alice", "POST", f"/v1/cells/{web['id']}/start", {"generation": 1})
        assert code == 403, code
        code, seen = _hybrid(curl, tmp, api, "alice", "GET", f"/v1/cells/{web['id']}")
        assert (
            code == 200
            and seen["state"] == "stopped"
            and seen["generation"] == 1
            and seen["network"] == "project"
        ), (code, seen)
        assert sql("select count(*) from operations") == before
    assert web_guest["record"]["state"] == "stopped" and web_guest["record"]["generation"] == 1

    for cell in (web, api_cell):
        receipt = fresh.call("delete_cell", cell_id=cell["id"], generation=1)
        assert receipt == {"cell_id": cell["id"], "disk_removed": True, "unit_removed": True}, receipt
        fresh.call("sandbox_status", deny=True, cell_id=cell["id"])
    assert _parse_inventory(fresh.call("list_cells")) == {} and not worker.guests
    grp.close()

    # 6. New launches default offline; explicit project stays refused before the worker.
    fresh.call("create_cell", deny=True, request_id=secrets.token_hex(16), ttl=300, network="project")
    assert len(worker.launches) == 2
    plain = fresh.call("create_cell", request_id=secrets.token_hex(16), ttl=300)
    _cell_core(plain)
    assert _launched(worker, plain)["--network"] == "none"
    assert fresh.run(plain["id"], 1, "group-w-probe-after", "network-probe") == "none"
    assert fresh.call("delete_cell", cell_id=plain["id"], generation=1) == {
        "cell_id": plain["id"],
        "disk_removed": True,
        "unit_removed": True,
    }
    assert _parse_inventory(fresh.call("list_cells")) == {}
    fresh.close()

    # 7. Verified worker and ledger cleanup.
    assert not worker.guests
    assert not any(c["active"] for c in worker.connections.values())
    assert worker.project_calls == [("project-open", wire_key), ("project-close", wire_key)]
    assert len(worker.stream_calls) == stream_reads and set(worker.stream_calls) == {(wire_key,)}
    assert [f["--network"] for f in worker.launches] == ["project", "project", "none"]
    assert sql(open_conns) == "0"
    assert int(sql(conn_ops.format(PROJECT_RUNNER, "project-open"))) == open_ops_before + 1
    assert int(sql(conn_ops.format(PROJECT_RUNNER, "project-close"))) == close_ops_before + 1
    assert (
        sql("select count(*) from operations where verb in ('project-open','project-close') and state<>'ok'")
        == "0"
    )
    assert (
        sql(
            "select count(*) from operations where verb in ('project-open','project-close') "
            "and (cell_id is not null or host is not null)"
        )
        == "0"
    )
    assert (
        sql(
            "select count(*) from activity where verb in ('project-open','project-close') "
            "and (cell_id is not null or host is not null)"
        )
        == "0"
    )
    assert sql(owner_ops) == owner_ops_before
    assert sql("select count(*) from assignments") == "0"
    assert sql("select count(*) from ownership where released_at is null") == "0"
    print(
        "PASS: RC26 project withdrawal: active project connection and Cells survived controller "
        "restart with compute_network withdrawn and stayed listed (MCP and GET, own runner only) until "
        "disconnect; RC32 stream counts 0/positive, null on a failed/missing/invalid sample and "
        "after withdrawal without a worker call, own runner only, no ledger effect; "
        "new opens/launches/group edits/exec/put/get/start "
        "and non-owner disconnects refused, owner disconnected from fresh client, status/stop/delete "
        "allowed, "
        + ("direct 403/409 and manager start denial verified, " if curl else "")
        + "new launches default offline, verified cleanup."
    )
