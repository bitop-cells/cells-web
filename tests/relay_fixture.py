"""Opt-in two-host project dispatch (CELLS_TEST_RELAY=1).

Real controller, ledger, MCP client and two pinned cells-link sessions. Only
the supervisors are simulated: each answers its own agent socket and, while a
split grant is active, the `managed-v1/r-{key}` endpoint its link bridges to.
"""

import json
import queue
import secrets
import socket
import subprocess as sp
import threading
import time
from pathlib import Path

from compute_fixture import (
    KEY_RE,
    NET_OWNER,
    PROJECT_RUNNER,
    ComputeWorker,
    _assert_cells_match,
    _cell_core,
    _Client,
    _connect_args,
    _connection,
    _connections,
    _disconnect_args,
    _mkdir_private,
    _parse_inventory,
    _policy_valid,
    _project_args,
    _projects,
    _rule,
    _stream_rows,
    _streams,
)
from stack_binary import stack_binary

FIRST = "worker"  # The link stack.py already runs.
SECOND = "worker-two"
STORE = ".local/share/bitop-cells/managed-v1"
OWNER_ACCOUNT = dict(kind="user", role="member", quota=0)
RUNNER_ACCOUNT = dict(
    kind="service", role="runner", quota=3, compute_owner=NET_OWNER, compute_network="project"
)
TRIGGER = b"\x01"  # Supervisor to source link: bridge this standby now.
ACK = b"\x01"  # Destination supervisor to source guest: accepted.
WAIT = 8


class _Endpoint:
    """One supervisor `r-{key}` socket. Keeps each peer that names this role."""

    def __init__(self, path, role):
        self.path, self.role = path, role
        self.peers = queue.Queue()
        self.refused = []
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.bind(str(path))
        self.sock.listen()
        self.sock.settimeout(0.2)
        self.open = True
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while self.open:
            try:
                peer, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            peer.settimeout(WAIT)
            try:
                hello = peer.recv(1)
            except OSError:
                hello = b""
            if hello == self.role:
                self.peers.put(peer)
            else:
                self.refused.append(hello)
                peer.close()
        self.sock.close()

    def close(self):
        """Stop listening. Accepted peers stay open so the test sees who hangs up."""
        self.open = False
        self.path.unlink(missing_ok=True)


class RelayWorker(ComputeWorker):
    """A ComputeWorker for one named host of a two-host project.

    It launches project Cells only while it advertises `project_host`, and
    accepts `project-split` for exactly one rule between its own live guest
    and a guest it does not hold on the other host.
    """

    def __init__(self, host, store):
        super().__init__()
        self.host, self.store = host, Path(store)
        self.advertise = False
        self.inspected = threading.Event()
        self.endpoints = {}

    @property
    def NETWORKS(self):
        # Both agent loops read this for every `inspect` from this host's link.
        self.inspected.set()
        return ("none", "project") if self.advertise else ("none",)

    def handle(self, op, args, cells):
        if op == "project-split":
            self.ops.append(op)
            self.project_calls.append((op, args[1] if len(args) > 1 else None))
            return self._split(args, cells)
        if op == "project-close" and len(args) == 2 and args[1] in self.endpoints:
            self.endpoints[args[1]].close()
        return super().handle(op, args, cells)

    def _split(self, args, cells):
        if len(args) != 3 or not isinstance(args[1], str) or not KEY_RE.match(args[1]):
            return None, "invalid project request"
        key = args[1]
        if key in self.connections:
            return None, "project connection key already used"
        try:
            policy = json.loads(args[2])
        except ValueError:
            return None, "invalid project policy"
        now = int(time.time())
        if (
            not _policy_valid(policy)
            or policy["issued_at"] > now
            or policy["expires_at"] <= now
            or len(policy["rules"]) != 1
            or len(policy["endpoints"]) != 2
        ):
            return None, "invalid project policy"
        local = [e for e in policy["endpoints"] if e["host"] == self.host]
        remote = [e for e in policy["endpoints"] if e["host"] != self.host]
        if len(local) != 1 or len(remote) != 1 or remote[0]["cell_id"] in self.guests:
            return None, "invalid project policy"
        (mine,) = local
        guest = self.guests.get(mine["cell_id"])
        record = guest and guest["record"]
        if (
            not record
            or mine["cell_id"] not in cells
            or record["network"] != "project"
            or record["state"] != "running"
            or record["expires_at"] != mine["expires_at"]
            or record["generation"] != mine["generation"]
        ):
            return None, "stale project endpoint"
        if any(c["active"] for c in self.connections.values()):
            return None, "project connection already active"
        members = {m["name"]: m["cell_id"] for m in policy["project"]["members"]}
        source = members[policy["rules"][0]["from"]] == mine["cell_id"]
        self.endpoints[key] = _Endpoint(self.store / f"r-{key}", b"S" if source else b"D")
        self.connections[key] = dict(policy=policy, active=True, raw=args[2])
        return {"key": key, "active": True}, None


def _serve(sock, worker):
    """The second host's agent socket: stack.py's loop for one fixed worker."""
    cells = {}
    while True:
        try:
            conn, _ = sock.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(10)
            with conn.makefile() as request:
                args = json.load(request)
            op = args[0]
            if op == "inspect":
                pool = {"vcpu": 2, "memory_mib": 6144, "scratch_gib": 48}
                value = dict(
                    pool=pool, available=pool, draining=False, accepting=True,
                    hostname="fixture", supports=["microvm"], runtime="fixture",
                )
                if "project" in worker.NETWORKS:
                    value["project_host"] = worker.host
            elif op == "list":
                value = list(cells.values())
            else:
                value, err = worker.handle(op, args, cells)
                if err is not None:
                    conn.sendall(json.dumps({"error": err}).encode())
                    continue
            conn.sendall(json.dumps({"ok": value}).encode())
            conn.shutdown(socket.SHUT_WR)


def prepare_relay(accounts, provision):
    """Reuse the compute fixture's project runner, or provision the same pair alone."""
    for name, account in ((NET_OWNER, OWNER_ACCOUNT), (PROJECT_RUNNER, RUNNER_ACCOUNT)):
        if name not in accounts:
            provision(name)
            accounts[name] = dict(account)


def enroll(tmp, ctrl, ca, issuer, now, gateway):
    """Pin a second host for the next controller start. Returns its private home."""
    from cryptography.hazmat.primitives import serialization as ser
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from schedule import make, private

    key = Ed25519PrivateKey.generate()
    cert = make(ca, issuer, key.public_key(), SECOND, now)
    (ctrl / f"{SECOND}.der").write_bytes(cert)
    (ctrl / "fleet").write_text(f"{FIRST}\n{SECOND}\n")
    sites = json.loads((tmp / "sites").read_text())
    sites[SECOND] = dict(sites[FIRST])
    (tmp / "sites").write_text(json.dumps(sites))
    # An earlier phase may have withdrawn the runner's project approval.
    roster = json.loads((ctrl / "accounts.json").read_text())
    roster[PROJECT_RUNNER] = dict(RUNNER_ACCOUNT)
    (ctrl / "accounts.json").write_text(json.dumps(roster))

    home = tmp / "w2"
    link = home / ".config/bitop-cells/link"
    link.mkdir(parents=True)
    (home / STORE).mkdir(parents=True)
    (link / "cert.der").write_bytes(cert)
    (link / "key.der").write_bytes(private(key))
    (link / "ca.der").write_bytes(ca.public_bytes(ser.Encoding.DER))
    (link / "server.der").write_bytes((ctrl / "cert.der").read_bytes())
    (link / "endpoint").write_text(gateway)
    return home


def _await_links(client, workers, timeout=45):
    """A read-only preview fans `inspect` out to every connected host."""
    for worker in workers:
        worker.inspected.clear()
    deadline, reply = time.monotonic() + timeout, None
    arguments = {"class": "nano", "image": "ubuntu", "ttl": 300}
    while not all(worker.inspected.is_set() for worker in workers):
        missing = [w.host for w in workers if not w.inspected.is_set()]
        assert time.monotonic() < deadline, ("link did not connect", missing, reply)
        client.number += 1
        reply = client.send(
            "tools/call", {"name": "preview_cell", "arguments": arguments}, client.number
        )
        time.sleep(0.25)


def _read(peer, size):
    data = b""
    while len(data) < size:
        chunk = peer.recv(size - len(data))
        assert chunk, ("relay stream closed early", len(data), size)
        data += chunk
    return data


def _closed(peer):
    """Whether the link hangs up on this supervisor stream in time."""
    try:
        return peer.recv(1) == b""
    except ConnectionError:
        return True
    except socket.timeout:
        return False


def _transfer(source, destination):
    """One guest connection, both directions, through link, controller and link."""
    down, up = secrets.token_bytes(40000), secrets.token_bytes(40000)
    standby = source.peers.get(timeout=WAIT)
    standby.sendall(TRIGGER)
    accepted = destination.peers.get(timeout=WAIT)
    accepted.sendall(ACK)
    assert _read(standby, 1) == ACK
    # Every hop is bounded, so write each payload while its far end reads.
    for writer, reader, data in ((accepted, standby, down), (standby, accepted, up)):
        sender = threading.Thread(target=writer.sendall, args=(data,), daemon=True)
        sender.start()
        assert _read(reader, len(data)) == data
        sender.join(WAIT)
        assert not sender.is_alive()
    # No framing of its own: one side's EOF ends the whole stream.
    accepted.close()
    assert _closed(standby), "source bridge survived the destination close"
    standby.close()
    # The source link re-arms exactly one standby per trigger.
    return source.peers.get(timeout=WAIT)


def verify_relay(tmp, root, env, cleanup, stop, open_mcp, sql, one, home):
    """One rule between two Cells on two hosts: connect, list, transfer, disconnect."""
    two = RelayWorker(SECOND, home / STORE)
    assert one.host == FIRST and not one.guests and not one.connections
    for worker in (one, two):
        (worker.store / "project.enabled").write_text(worker.host + "\n")
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(str(two.store / "agent.sock"))
    sock.listen()
    cleanup.callback(sock.close)
    threading.Thread(target=_serve, args=(sock, two), daemon=True).start()
    link = sp.Popen(
        [stack_binary(root, "cells-agent", "cells-link")], env=dict(env, HOME=str(home)), cwd=home
    )
    cleanup.callback(stop, link)

    grp = _Client(*open_mcp(compute=_mkdir_private(tmp / "relay-mcp"), principal=PROJECT_RUNNER))
    _await_links(grp, (one, two))
    assert _parse_inventory(grp.call("list_cells")) == {}
    assert _projects(grp.call("list_projects")) == {}
    assert _connections(grp.call("list_project_connections")) == []
    live = "select count(*) from project_connections where closed_by is null"
    assert sql(live) == "0"

    # 1. Place one guest per host: only the intended host offers project launches.
    cells = {}
    for member, worker in (("web", one), ("db", two)):
        for candidate in (one, two):
            candidate.advertise = candidate is worker
        cell = grp.call("create_cell", request_id=secrets.token_hex(16), ttl=300, network="project")
        _cell_core(cell, network="project")
        assert [f["id"] for f in worker.launches] == [cell["id"]], worker.launches
        assert sql(f"select host from assignments where id='{cell['id']}'") == worker.host
        _assert_cells_match(grp.call("sandbox_status", cell_id=cell["id"]), cell)
        cells[member] = cell
    one.advertise = two.advertise = True
    assert len(one.guests) == len(two.guests) == 1
    members = {name: cell["id"] for name, cell in cells.items()}
    assert _projects(grp.call("set_project", **_project_args("relay", 0, members))) == {
        "relay": (1, members)
    }

    # 2. More than one rule never reaches a worker. One rule splits across both.
    rules = [_rule("web", "db", 5432)]
    both = [*rules, _rule("db", "web", 5432)]
    grp.call("connect_project", deny=True, **_connect_args("relay", 1, both))
    assert not one.project_calls and not two.project_calls and sql(live) == "0"
    opened = _connection(grp.call("connect_project", **_connect_args("relay", 1, rules)), "relay", 1, rules, 60)
    ((op, key),) = one.project_calls
    assert op == "project-split" and KEY_RE.match(key), one.project_calls
    assert two.project_calls == [("project-split", key)]
    placed = {cells["web"]["id"]: (FIRST, 1), cells["db"]["id"]: (SECOND, 1)}
    for worker in (one, two):
        policy = worker.connections[key]["policy"]
        assert (policy["owner"], policy["runner"]) == (NET_OWNER, PROJECT_RUNNER), policy
        assert policy["expires_at"] == opened["expires_at"] and policy["rules"] == rules, policy
        assert {e["cell_id"]: (e["host"], e["generation"]) for e in policy["endpoints"]} == placed
    assert one.connections[key]["policy"] == two.connections[key]["policy"]
    assert (one.endpoints[key].role, two.endpoints[key].role) == (b"S", b"D")
    assert sql(f"select hosts from project_connections where request_id='{key}'") == (
        "{%s,%s}" % (FIRST, SECOND)
    )
    held = [dict(name="relay", revision=1, rules=rules, expires_at=opened["expires_at"], state="confirmed")]
    assert _connections(grp.call("list_project_connections")) == held
    assert sql(live) == "1"
    grp.call("connect_project", deny=True, **_connect_args("relay", 1, rules))

    # RC32: both hosts sample the split grant. Agreeing counts report one
    # stream once, not the sum; disagreement or one bad sample reports null.
    assert one.connections[key]["raw"] == two.connections[key]["raw"]
    ledger = sql("select count(*) from operations")
    for first, second, fault, expect in (
        ([0], [0], None, [0]),
        ([1], [1], None, [1]),
        ([1], [2], None, None),
        ([1], [0], None, None),
        ([1], [1], "missing", None),
        ([1], [1], "digest", None),
        ([1], [1], None, [1]),
    ):
        one.stream_counts[key], two.stream_counts[key], two.stream_fault = first, second, fault
        asked = len(one.stream_calls), len(two.stream_calls)
        got = _streams(grp.call("list_project_streams"))
        assert got == _stream_rows(held, expect), (first, second, fault, got)
        for worker, before in zip((one, two), asked):
            assert worker.stream_calls[before:] == [(key,)], (worker.host, worker.stream_calls)
    two.stream_fault = None
    grp.call("list_project_streams", deny=True, name="relay")
    assert one.project_calls == two.project_calls == [("project-split", key)]
    assert sql("select count(*) from operations") == ledger and sql(live) == "1"
    assert _connections(grp.call("list_project_connections")) == held

    # 3. Guest bytes cross source link -> controller data protocol -> destination link.
    source, destination = one.endpoints[key], two.endpoints[key]
    standby = _transfer(source, destination)
    assert not source.refused and not destination.refused
    assert destination.peers.empty(), "destination link connected without a ticket"

    # 4. Disconnect closes both hosts with the open key and ends the standby.
    _connection(grp.call("disconnect_project", **_disconnect_args("relay", 1)), "relay", 1)
    for worker in (one, two):
        assert worker.project_calls == [("project-split", key), ("project-close", key)]
        assert not worker.connections[key]["active"]
        assert not (worker.store / f"r-{key}").exists()
    assert _closed(standby), "source link kept its standby after the close"
    standby.close()
    assert source.peers.empty() and destination.peers.empty()
    assert _connections(grp.call("list_project_connections")) == []
    sampled = len(one.stream_calls), len(two.stream_calls)
    assert _streams(grp.call("list_project_streams")) == []
    assert (len(one.stream_calls), len(two.stream_calls)) == sampled
    assert sql(live) == "0"
    assert sql(f"select count(*) from project_connections where request_id='{key}' and closed_by is not null") == "1"
    grp.call("disconnect_project", deny=True, **_disconnect_args("relay", 1))

    # 5. Retire the project and delete both Cells; nothing stays held or assigned.
    assert _projects(grp.call("set_project", **_project_args("relay", 1, delete=True))) == {}
    for cell in cells.values():
        assert grp.call("delete_cell", cell_id=cell["id"], generation=1) == {
            "cell_id": cell["id"], "disk_removed": True, "unit_removed": True,
        }
    assert _parse_inventory(grp.call("list_cells")) == {}
    grp.close()
    assert not one.guests and not two.guests
    for worker in (one, two):
        assert len(worker.project_calls) == 2 and len(worker.launches) == 1
    assert sql(live) == "0"
    assert sql("select count(*) from assignments") == "0"
    assert sql("select count(*) from ownership where released_at is null") == "0"
    print(
        "PASS: two-host project dispatch: one Cell per pinned host, one-rule project-split on "
        "both links, confirmed listing, agreeing stream counts reported once and disagreement null, 40 kB each way over the controller data protocol, "
        "project-close on both, standby ended, 0 live holds, 0 assignments."
    )
