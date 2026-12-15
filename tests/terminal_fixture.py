"""RC35 isolated terminal phase. The stack supplies the guest and the two reply faults."""

import base64
from contextlib import contextmanager
import json
import os
import secrets
import tempfile
import time

from compute_fixture import (
    EXPECTED_TOOLS,
    PROJECT_RUNNER,
    _wait_for_status,
    _Client,
    _assert_cells_match,
    _cell_core,
    _hybrid,
    _mkdir_private,
    _parse_inventory,
)


def _b64(data):
    return base64.b64encode(data).decode("ascii")


# The input marker is never printed. The shell assembles the output marker
# from two arguments, so seeing its bytes proves the command actually ran.
INPUT = b"rc35_input_private_8db449c1"
OUTPUT = b"rc35_output_private_f7a53b20"


def _check_private(data, label):
    for marker in (INPUT, OUTPUT):
        assert marker not in data, (label, "terminal text persisted")
        assert marker.hex().encode() not in data, (label, "terminal bytes persisted as hex")
        # A marker can start at any of three byte offsets in a base64 frame.
        # Check both ends independently in case a read split the marker.
        for part in (marker[:14], marker[-14:]):
            for offset in range(3):
                encoded = base64.b64encode(part[offset : offset + 12])
                assert encoded not in data, (label, "encoded terminal bytes persisted")


@contextmanager
def _client(tmp, open_mcp, name, principal="compute-one"):
    directory = _mkdir_private(tmp / ("compute-terminal-" + name))
    # open_mcp pipes the protocol and leaves stderr inherited. Restore the
    # stack's descriptor as soon as this client has inherited its own log.
    with tempfile.TemporaryFile(dir=tmp) as log:
        saved = os.dup(2)
        try:
            os.dup2(log.fileno(), 2)
            client = _Client(*open_mcp(compute=directory, principal=principal))
        finally:
            os.dup2(saved, 2)
            os.close(saved)
        try:
            names = [tool["name"] for tool in client.tools()]
            assert len(names) == 25 and set(names) == EXPECTED_TOOLS | {"terminal_cell"}, names
            yield client
        finally:
            client.close()
            log.seek(0)
            _check_private(log.read(), "MCP stderr")
            for path in directory.rglob("*"):
                if not path.is_symlink() and path.is_file():
                    _check_private(path.read_bytes(), "compute journal")


def _call(client, request, *, deny=False):
    # _Client includes arguments and replies in its assertion messages.
    try:
        reply = client.call("terminal_cell", deny=deny, **request)
    except (AssertionError, KeyError):
        expected = "denial" if deny else "success"
        raise AssertionError((
            "terminal_cell", request.get("action"), "expected " + expected, sorted(request),
            request.get("sequence"), request.get("cursor"),
        )) from None
    if deny:
        _check_private(json.dumps(reply).encode(), "MCP error")
    return reply


class _Terminal:
    def __init__(self, cell, worker):
        self.target = dict(cell, terminal_id=secrets.token_hex(16))
        self.worker = worker
        self.sequence = 0
        self.cursor = 0

    def request(self, action, **fields):
        key = self.target["terminal_id"] if action == "open" else secrets.token_hex(16)
        return dict(self.target, request_id=key, action=action, **fields)

    def refuse(self, client, request):
        """A malformed, foreign or stale request must never reach the guest."""
        before = len(self.worker.tty_calls)
        _call(client, request, deny=True)
        assert len(self.worker.tty_calls) == before, request.get("action")

    def _exchange(self, client, request, *, lose=False):
        worker = self.worker
        before = len(worker.tty_calls)
        assert not worker.lose_next
        if lose:
            worker.lose_next = True
        result = _call(client, request, deny=lose)
        assert len(worker.tty_calls) == before + 1 and not worker.lose_next, request["action"]
        target = f"{request['cell_id']}@{request['generation']}"
        assert list(worker.tty_calls[-1][:2]) == ["tty", target]
        if lose:
            return
        fields = {"id", "request_id", "sequence"}
        if request["action"] == "read":
            fields.update(("cursor", "next_cursor", "data", "done"))
        assert isinstance(result, dict) and set(result) == fields, request["action"]
        assert result["id"] == request["cell_id"], "wrong Cell ID"
        assert result["request_id"] == request["request_id"], "wrong request ID"
        assert type(result["sequence"]) is int and result["sequence"] == self.sequence, (
            request["action"], "expected terminal sequence", self.sequence,
        )
        return result

    def mutate(self, client, action, *, lose=False, **fields):
        if action != "open":
            self.sequence += 1
            fields["sequence"] = self.sequence
        request = self.request(action, **fields)
        self._exchange(client, request, lose=lose)
        return request

    def read(self, client):
        """Peek at the current cursor. Only a subsequent read can acknowledge it."""
        result = self._exchange(client, self.request("read", cursor=self.cursor))
        assert type(result["cursor"]) is int and result["cursor"] == self.cursor
        assert type(result["done"]) is bool and isinstance(result["data"], str)
        data = base64.b64decode(result["data"], validate=True)
        assert len(data) <= 16 * 1024 and _b64(data) == result["data"]
        assert type(result["next_cursor"]) is int and result["next_cursor"] == self.cursor + len(data)
        return data, result["done"]

    def until(self, client, marker, *, finish=False, lose_read=False):
        output = bytearray()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            data, done = self.read(client)
            output.extend(data)
            if lose_read and marker in output:
                # Drop a reply known to contain bytes, then recover them with
                # a new request ID. A trailing prompt may have arrived too.
                assert data and not done
                self._exchange(client, self.request("read", cursor=self.cursor), lose=True)
                repeated, done = self.read(client)
                assert repeated.startswith(data)
                output.extend(repeated[len(data):])
                data = repeated
                lose_read = False
            self.cursor += len(data)
            if done:
                assert finish and marker in output, "unexpected terminal exit"
                return bytes(output)
            if not finish and marker in output:
                return bytes(output)
            if not data:
                time.sleep(0.05)
        raise AssertionError(("terminal output deadline", self.sequence, self.cursor, finish))


def _direct_denials(tmp, api, curl, sql, worker, cell, terminal):
    # Bypass MCP preflight. None of these requests may spend a request key,
    # enqueue a guest command, or change a live terminal.
    path = f"/v1/cells/{cell['cell_id']}/terminal"
    before = sql("select count(*) from operations"), len(worker.tty_calls)
    read = {"action": "read", "cursor": 0, "generation": 1, "terminal_id": terminal}
    for actor in ("compute-owner", "alice", "compute-task", "compute-two"):
        code, _ = _hybrid(curl, tmp, api, actor, "POST", path, read)
        assert code == 403, (actor, code)
    for body, key, expected in [
        (dict(read, generation=2), True, 403),
        (dict(read, actor="compute-one"), True, 400),
        (dict(read, sequence=1), True, 400),
        (dict(read, action="io"), True, 400),
        (dict(read, cursor=-1), True, 400),
        (read, False, 400),
    ]:
        code, _ = _hybrid(curl, tmp, api, "compute-one", "POST", path, body, idempotency=key)
        assert code == expected, (expected, code)
    assert before == (sql("select count(*) from operations"), len(worker.tty_calls))


def _withdraw(tmp, open_mcp, sql, worker, api, curl, restart):
    # The project approval belongs to this disposable roster. Neither
    # backend has an external NIC and no project route is created.
    with _client(tmp, open_mcp, "network", PROJECT_RUNNER) as client:
        created = client.call("create_cell", request_id=secrets.token_hex(16),
                              ttl=300, network="project", **{"class": "nano"})
        _cell_core(created, network="project")
        cid = created["id"]
        cell = dict(cell_id=cid, generation=1)
        tty = _Terminal(cell, worker)
        tty.mutate(client, "open", rows=24, cols=80)
        tty.mutate(client, "input", data=_b64(b"echo active-$((7*6))\n"))
        tty.until(client, b"active-42")
        # A control connection change must not disturb a living guest session.
        restart(lambda roster: None)
        _assert_cells_match(_wait_for_status(client, cid), created)
        tty.mutate(client, "resize", rows=41, cols=119)
        tty.mutate(client, "input", data=_b64(b"stty size\n"))
        tty.until(client, b"41 119")
        restart(lambda roster: roster[PROJECT_RUNNER].pop("compute_network"))
        _assert_cells_match(_wait_for_status(client, cid), created)
        before = sql("select count(*) from operations"), len(worker.tty_calls)
        with _client(tmp, open_mcp, "revoked", PROJECT_RUNNER) as fresh:
            for runner in (client, fresh):
                tty.refuse(runner, tty.request("read", cursor=tty.cursor))
                tty.refuse(runner, tty.request("input", sequence=4, data=_b64(b"exit\n")))
            query = dict(tty.target, action="read", cursor=tty.cursor)
            query.pop("cell_id")
            code, _ = _hybrid(curl, tmp, api, PROJECT_RUNNER, "POST",
                              f"/v1/cells/{cid}/terminal", query)
            assert code == 403, code
            assert before == (sql("select count(*) from operations"), len(worker.tty_calls))
            cmds = list(worker.guests[cid]["commands"])
            assert fresh.call("stop_cell", **cell)["state"] == "stopped"
            assert cmds == worker.guests[cid]["commands"] and cid not in worker.processes
            assert fresh.call("delete_cell", **cell)["disk_removed"]
    assert not worker.guests
    print("PASS: managed dispatch, controller restart, network approval withdrawal, "
          "denied direct and launcher calls, stop without guest exec and deletion.")


def foreground_sleep():
    # The init shell starts the helper as a background job. Prove that a
    # plain foreground process did not inherit ignored SIGINT. Observe the
    # foreground group in /proc instead of racing sleep with a fixed delay.
    return (
        b"PROMPT_COMMAND='printf \"\\nexit-status:%s!\\n\" \"$?\"'; "
        b"(for i in {1..200}; do read -r _ _ _ _ _ _ _ p _ </proc/self/stat; "
        b"if [[ $(<\"/proc/$p/stat\") == \"$p (sleep) S \"* ]]; then "
        b"printf 'running:%s!\\n' sleep; break; fi; sleep .01; done) & sleep 60\n"
    )

def _ubuntu_interrupt(tty, client):
    wait_for_sleep = foreground_sleep()
    tty.mutate(client, "input", data=_b64(wait_for_sleep))
    tty.until(client, b"running:sleep!")
    tty.mutate(client, "input", data=_b64(b"\x03"))
    tty.until(client, b"exit-status:130!")


def verify_terminal(tmp, open_mcp, sql, worker, api, curl, restart):
    """Run alone against an empty stack with a real offline guest shell."""
    started = time.monotonic()
    assert not worker.guests and not worker.launches and not worker.tty_calls
    with _client(tmp, open_mcp, "first") as first:
        assert _parse_inventory(first.call("list_cells")) == {}
        # The API can accept clients before the disposable worker registers.
        deadline = time.monotonic() + 30
        spec = {"class": "nano", "image": "ubuntu", "ttl": 300}
        while first.call("preview_cell", **spec)["decision"] != "fits":
            assert time.monotonic() < deadline, "terminal worker did not register"
            time.sleep(0.2)
        created = first.call("create_cell", request_id=secrets.token_hex(16), **spec)
        _cell_core(created)
        assert created["state"] == "running" and created["generation"] == 1
        cid = created["id"]
        cell = dict(cell_id=cid, generation=1)
        tty = _Terminal(cell, worker)

        # Malformed opens use separate keys from the real admission.
        bad = _Terminal(cell, worker)
        tty.refuse(first, dict(bad.request("open", rows=24, cols=80), request_id=secrets.token_hex(16)))
        tty.refuse(first, _Terminal(cell, worker).request("open", rows=24))
        tty.mutate(first, "open", rows=24, cols=80)
        _direct_denials(tmp, api, curl, sql, worker, cell, tty.target["terminal_id"])
        for key in ("cell_id", "generation", "terminal_id", "request_id", "action", "cursor"):
            missing = tty.request("read", cursor=0)
            del missing[key]
            tty.refuse(first, missing)
        tty.refuse(first, dict(tty.request("read", cursor=0), terminal_id="A" * 32))
        tty.refuse(first, dict(tty.request("read", cursor=0), request_id="B" * 32))
        tty.refuse(first, tty.request("unknown"))
        tty.refuse(first, tty.request("read", cursor=0, unknown=True))
        tty.refuse(first, tty.request("read", cursor=0, sequence=0))
        tty.refuse(first, tty.request("input", data=_b64(b"exit\n")))
        tty.refuse(first, tty.request("input", sequence=1, data="!"))
        tty.refuse(first, tty.request("resize", sequence=1, rows=30))
        tty.refuse(first, tty.request("close", sequence=1, cols=80))

        tty.mutate(first, "input", data=_b64(
            b"stty -echo && count=40 && printf 'ready:%s:%s!\\n' \"$PWD\" \"$(stty size)\"\n"
        ))
        tty.until(first, b"ready:/work:24 80!")
        with _client(tmp, open_mcp, "peer", "compute-two") as peer:
            assert _parse_inventory(peer.call("list_cells")) == {}
            tty.refuse(peer, _Terminal(cell, worker).request("open", rows=24, cols=80))
            tty.refuse(peer, tty.request("read", cursor=tty.cursor))
            tty.refuse(peer, tty.request("input", sequence=2, data=_b64(b"exit\n")))

        # The counter is shell state. A second execution, including one with
        # its response lost, changes the value observed by the next command.
        command = (
            b"tag=" + INPUT + b"; count=$((count+1)); "
            b"printf '%s%s:%s!\\n' rc35_output_ private_f7a53b20 \"$count\"\n"
        )
        lost = tty.mutate(first, "input", data=_b64(command), lose=True)

    with _client(tmp, open_mcp, "fresh") as fresh:
        # First terminal operation after reconnect is a read of the last
        # applied sequence. Never resend input to learn whether it ran.
        tty.until(fresh, OUTPUT + b":41!", lose_read=True)
        _assert_cells_match(fresh.call("sandbox_status", cell_id=cid), created)
        tty.refuse(fresh, lost)  # Exact request replay, across compute directories.
        _call(fresh, dict(lost, request_id=secrets.token_hex(16)), deny=True)
        tty.mutate(fresh, "resize", rows=37, cols=101)
        tty.mutate(fresh, "input", data=_b64(
            b"tag=" + INPUT + b"; printf 'once:%s:%s!\\n' \"$count\" \"$(stty size)\"\n"
        ))
        observed = tty.until(fresh, b"once:41:37 101!")
        assert OUTPUT not in observed, "acknowledged output repeated"

        # Install the foreground trap before publishing readiness. Neither
        # marker appears literally in input, even on shells that redraw it.
        tty.mutate(fresh, "input", data=_b64(
            b"sh -c 'trap \"echo caught-$((6*7)); exit 130\" INT; echo waiting-$((6*7)); read -r line'\n"
        ))
        tty.until(fresh, b"waiting-42")
        tty.mutate(fresh, "input", data=_b64(b"\x03"))
        tty.until(fresh, b"caught-42")
        if worker.host:
            _ubuntu_interrupt(tty, fresh)

        # A command in the original shell spans at least two reads and
        # includes NUL and a non-UTF-8 byte. Check the entire byte stream.
        tty.mutate(fresh, "input", data=_b64(
            b"printf 'back:%s:%017000d\\000\\377:end\\n' \"$count\" 0\n"
        ))
        stream = tty.until(fresh, b"\x00\xff:end")
        assert b"back:41:" + b"0" * 17000 + b"\x00\xff:end" in stream
        if worker.host:
            tty.mutate(fresh, "input", data=_b64(
                b"printf 'retained:%s!\\n' \"$count\" > /work/check && cat /work/check\n"))
            tty.until(fresh, b"retained:41!")
        # The guest wrote the close reply successfully. Lose it on the next hop.
        tty.mutate(fresh, "close", lose=True)
        assert tty.read(fresh) == (b"", True)
        assert tty.read(fresh) == (b"", True)
        _call(fresh, tty.request("input", sequence=tty.sequence + 1, data=_b64(b"exit\n")), deny=True)

        stopped = fresh.call("stop_cell", **cell)
        _assert_cells_match(stopped, created, state="stopped", generation=1)
        tty.refuse(fresh, _Terminal(cell, worker).request("open", rows=24, cols=80))
        restarted = fresh.call("start_cell", **cell)
        _assert_cells_match(restarted, created, state="running", generation=2)
        tty.refuse(fresh, _Terminal(cell, worker).request("open", rows=24, cols=80))
        tty.refuse(fresh, tty.request("read", cursor=tty.cursor))

        current = dict(cell_id=cid, generation=2)
        new = _Terminal(current, worker)
        new.mutate(fresh, "open", rows=24, cols=80)
        if worker.host:
            new.mutate(fresh, "input", data=_b64(b"cat /work/check\n"))
            new.until(fresh, b"retained:41!")
        new.mutate(fresh, "input", data=_b64(b"printf 'generation:%s\\n' 2; exit 0\n"))
        new.until(fresh, b"generation:2", finish=True)
        assert new.read(fresh) == (b"", True)
        assert fresh.call("delete_cell", **current) == {
            "cell_id": cid, "disk_removed": True, "unit_removed": True,
        }
        fresh.call("sandbox_status", cell_id=cid, deny=True)
        assert _parse_inventory(fresh.call("list_cells")) == {} and not worker.guests

    _withdraw(tmp, open_mcp, sql, worker, api, curl, restart)
    assert sql("select count(*) from assignments") == "0"
    assert sql("select count(*) from ownership where released_at is null") == "0"
    assert sql("select count(*) from operations where actor='compute-two' and state='ok'") == "0"
    for table in ("operations", "activity"):
        rows = sql(f"select row_to_json(t)::text from {table} t")
        assert rows, table
        _check_private(rows.encode(), table)
    # Include stack process logs when the caller has captured them in tmp.
    for path in tmp.iterdir():
        if path.suffix in (".log", ".err", ".stderr") and not path.is_symlink() and path.is_file():
            _check_private(path.read_bytes(), path.name)
    if worker.host:
        print("PASS: Ubuntu Firecracker guest, vsock, SIGINT exit status 130, retained "
              "scratch across boot, clean unmount and disposable disk removal.")
    print(
        "PASS: RC35 terminal reconnect, lost input, read and close replies, replay protection, "
        "resize, Ctrl-C, binary output, direct API, runner and generation isolation, private MCP logs and "
        f"ledger, verified cleanup in {time.monotonic() - started:.1f} s."
    )
