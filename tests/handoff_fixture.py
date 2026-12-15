"""Two independently pinned agent processes and one live, disposable guest."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import hashlib
import json
import secrets
import sys
import threading
import time

from compute_fixture import (
    _Client, _assert_cells_match, _hybrid, _mkdir_private, _wait_for_status,
    EXPECTED_TOOLS, NET_OWNER,
)
from firecracker.client import exchange
from firecracker.managed import ManagedWorker
from handoff_data import Data


OWNER, RUNNER = "compute-owner", "compute-one"
A, B = "sender", "recipient"
ADMIN, AGENT = "/v1/compute/handoff", "/v1/handoff"
STATUS, RESULT, EXEC = "cell_handoff_status", "cell_handoff_result", "exec_handoff_cell"
OFFER, CANCEL, ACCEPT = "offer_cell_handoff", "cancel_cell_handoff", "accept_cell_handoff"
SPEC = {"class": "nano", "image": "ubuntu", "arch": "arm64", "network": "isolated", "ttl": 300}


def key():
    return secrets.token_hex(16)


class HandoffWorker(ManagedWorker):
    """Gate a real response without changing the nested guest command."""

    def __init__(self, *args):
        super().__init__(*args)
        self.commands = 0
        self.held = threading.Event()
        self.resume = threading.Event()
        self.gate = None
        self.damage = False

    def handle(self, op, args, cells):
        if op == "exec":
            self.commands += 1
        value, error = super().handle(op, args, cells)
        if op == self.gate:
            self.gate = None
            self.held.set()
            assert self.resume.wait(7)
        if self.damage and op == "exec":
            self.damage = False
            value = dict(value, id="c-" + "0" * 32)
        return value, error

    def interrupt(self, operation, call, during):
        self.held.clear()
        self.resume.clear()
        self.gate = operation
        with ThreadPoolExecutor(max_workers=1) as executor:
            result = executor.submit(call)
            try:
                assert self.held.wait(5), "missing worker request"
                during()
            finally:
                self.resume.set()
            return result.result(timeout=8)


class Handoff:
    def __init__(self, tmp, api, curl, sql):
        self.tmp, self.api, self.curl, self.sql = tmp, api, curl, sql
        self.pins = {}
        self.binding = key()
        self.journals = []
        self.identities = {who: who + "-" + key() for who in (A, B)}

    def provision(self, command, deploy):
        for who in (A, B):
            directory = self.tmp / self.identities[who]
            leaf = command(sys.executable, "-B", deploy / "project_reader.py",
                           self.tmp / "bundle", directory, "--handoff").decode().strip()
            assert leaf == hashlib.sha256((directory / "cert.der").read_bytes()).hexdigest()
            assert leaf not in self.pins.values()
            assert directory.stat().st_mode & 0o777 == 0o700
            assert all(f.stat().st_mode & 0o777 == 0o600 for f in directory.iterdir())
            self.pins[who] = leaf
        assert (self.tmp / self.identities[A] / "key.der").read_bytes() != (
            self.tmp / self.identities[B] / "key.der").read_bytes()
        policy = self.tmp / "state/handoff.json"
        staged = policy.with_suffix(".next")
        with staged.open("x") as fp:
            json.dump(dict(version=1, owner=OWNER, runner=RUNNER, host="worker", **self.pins), fp)
        staged.chmod(0o600)
        staged.replace(policy)

    def http(self, who, path, body=None, request=None, **kw):
        method = kw.pop("method", "POST" if body is not None else "GET")
        return _hybrid(self.curl, self.tmp, self.api, self.identities.get(who, who),
                       method, path, body=body, key=request, **kw)

    def counts(self):
        return self.sql("""SELECT (SELECT count(*) FROM operations),
            (SELECT count(*) FROM activity),(SELECT count(*) FROM handoff_receipts),
            (SELECT count(*) FROM assignments),(SELECT count(*) FROM ownership WHERE released_at IS NULL)""")

    def ready(self):
        preview = dict(image="ubuntu", arch="arm64", ttl=300, **{"class":"nano"})
        # Repeated controller restarts can take the worker link to its
        # 30-second reconnect backoff. Match the status polling allowance.
        end = time.monotonic() + 45
        while time.monotonic() < end:
            code, reply = self.http(RUNNER, "/v1/placements/preview", preview, idempotency=False)
            if (code, reply) == (200, {"decision":"fits","reasons":[]}):
                return
            assert code == 503 or (code == 200 and reply["decision"] == "unknown"), (code, reply)
            time.sleep(0.2)
        raise AssertionError("No ARM64 worker")

    def config(self, role):
        journal = _mkdir_private(self.tmp / ("journal-" + key()))
        self.journals.append(journal)
        return dict(CELLS_HANDOFF_DIR=str(self.tmp / self.identities[role]), CELLS_HANDOFF_JOURNAL=str(journal),
                    CELLS_HANDOFF_BINDING=self.binding, CELLS_HANDOFF_ROLE=role)

    def launch(self, role):
        agent = self.stack.enter_context(closing(_Client(*self.open_mcp(handoff=self.config(role)))))
        expected = {STATUS, RESULT, EXEC} | ({OFFER, CANCEL} if role == A else {ACCEPT})
        assert {tool["name"] for tool in agent.tools()} == expected
        for name in ("preview_cell", "list_cells", "exec_cell", "create_cell", "delete_cell",
                     "download_file", "list_project_cells", ACCEPT if role == A else OFFER):
            agent.call(name, deny=True)
        return agent

    def status(self, client, who, state, rev, *, offer=None, until=None, blocked=False):
        expected = dict(self.base, role=who, state=state, revision=rev, offer_id=offer,
                        offer_until=until, blocked=blocked)
        assert client.call(STATUS) == expected
        assert self.http(who, AGENT) == (200, expected)
        return expected

    def recovery(self, client, who, request, action, rev, *, offer=None, until=None, command=None, exit_code=None,
                 outcome="confirmed"):
        digest = hashlib.sha256(command.encode()).hexdigest() if command is not None else None
        expected = dict(self.base, role="owner" if who == OWNER else who,
                        request_id=request, action=action, revision=rev,
                        outcome=outcome, offer_id=offer, offer_until=until,
                        command_sha256=digest, exit_code=exit_code)
        path = (ADMIN if who == OWNER else AGENT) + "/results/" + request
        actual = self.http(who, path)
        assert actual == (200, expected), (actual, expected)
        if client:
            assert client.call(RESULT, request_id=request) == expected
        return expected

    def run(self, client, who, rev, command):
        request = key()
        previous = self.worker.commands
        result = client.call(EXEC, request_id=request, revision=rev, command=command)
        assert self.worker.commands == previous + 1
        receipt = self.recovery(client, who, request, "exec", rev, command=command, exit_code=0)
        assert result == dict(receipt=receipt, untrusted_output=result["untrusted_output"])
        return result["untrusted_output"].strip()

    def assigned(self):
        assert self.worker.launches == 1
        _assert_cells_match(self.worker.record, self.cell, generation=1, state="running")
        assert self.counts().split("|")[-2:] == ["1","1"]
        assert self.sql("""SELECT b.actor,b.cell_id,b.host,a.name,b.request_id FROM ownership b
            JOIN assignments a ON a.host=b.host AND a.id=b.cell_id WHERE b.released_at IS NULL""") == self.original
        assert self.sql(f"""SELECT count(*) FROM operations WHERE cell_id='{self.cid}'
             AND verb IN ('run','stop','start','delete')""") == "1"

    def isolate(self):
        count = self.counts()
        for principal in (A, B):
            cell = "/v1/cells/" + self.cid
            for method, path in (("GET", "/v1/me"), ("GET", "/v1/cells"), ("GET", cell),
                                 ("POST", cell+"/exec"), ("POST", cell+"/get"), ("POST", cell+"/put"),
                                 ("POST", cell+"/stop"), ("DELETE", cell), ("GET", "/v1/project/cells"),
                                 ("GET", "/v1/compute"), ("GET", "/v1/tasks"), ("GET", ADMIN)):
                assert self.http(principal, path, method=method)[0] == 403
        for principal in (OWNER, RUNNER, "compute-two", NET_OWNER, "compute-task", "alice"):
            assert self.http(principal, AGENT)[0] == 403
            if principal != OWNER:
                assert self.http(principal, ADMIN)[0] == 403
        assert self.counts() == count
        assert self.worker.commands == 0

    def body(self, rev, **extra):
        return dict(binding_id=self.binding, revision=rev, **extra)

    def blocked(self, who, agent, rev):
        commands = self.worker.commands
        denied = dict(command="echo forbidden > /work/denied")
        agent.call(EXEC, deny=True, request_id=key(), revision=rev, **denied)
        assert self.http(who, AGENT+"/exec", self.body(rev, **denied), key())[0] in (403, 409)
        assert commands == self.worker.commands

    def interrupted_command(self):
        # Terminate only our disposable client, after a real guest write and
        # before its reply can reach the launcher. Keep the original journal.
        cfg = self.config(B)
        journal = self.journals[-1]
        sender = _Client(*self.open_mcp(handoff=cfg))
        request, code = key(), "printf transfer >> /work/resume"
        before = self.worker.commands

        def call():
            try:
                sender.call(EXEC, request_id=request, revision=5, command=code)
            except json.JSONDecodeError:
                assert sender.proc.poll() is not None
                return
            raise AssertionError("launcher unexpectedly read an interrupted response")

        def interrupt():
            assert (journal / "pending").read_text() == request
            sender.proc.terminate()
            sender.proc.wait(timeout=4)

        self.worker.interrupt("exec", call, interrupt)
        with closing(_Client(*self.open_mcp(handoff=cfg))) as restarted:
            for rejected in (request, key()):
                restarted.call(EXEC, deny=True, revision=5, request_id=rejected, command=code)
            assert (journal / "pending").read_text() == request
            end = time.monotonic()+5
            while time.monotonic()<end:
                status, receipt = self.http(B, AGENT+"/results/"+request)
                if status == 200 and receipt["outcome"] == "confirmed":
                    break
                time.sleep(.1)
            else:
                raise AssertionError("worker command did not settle")
            recorded = self.recovery(restarted, B, request, "exec", 5, command=code, exit_code=0)
            assert not (journal / "pending").exists()
            # A fresh journal asks about prior use before saving an intent.
            fresh = self.launch(B)
            for text in (code, "false"):
                fresh.call(EXEC, deny=True, request_id=request, revision=5, command=text)
            assert fresh.call(RESULT, request_id=request) == recorded
            assert self.worker.commands == before+1
            assert self.run(restarted, B, 5, "cat /work/resume") == "transfer"
        print("PASS interrupted MCP, same-journal recovery, fresh-journal replay rejection and one execution")

    def delayed_admission(self, a):
        # Delay this exact request inside the final transaction beyond the
        # worker queue deadline. The database is owned by the disposable test.
        request, code = key(), "touch /work/must-not-run"
        prior = self.worker.commands
        self.sql(f"""CREATE FUNCTION delay_admission() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN PERFORM pg_sleep(1.25); RETURN NEW; END $$;
            CREATE TRIGGER test_admission BEFORE INSERT ON operations FOR EACH ROW
              WHEN (NEW.request_id='{request}') EXECUTE FUNCTION delay_admission();""")
        try:
            a.call(EXEC, deny=True, request_id=request, revision=1, command=code)
        finally:
            self.sql("DROP TRIGGER test_admission ON operations; DROP FUNCTION delay_admission()")
        assert self.worker.commands == prior
        self.recovery(a, A, request, "exec", 1, command=code, outcome="not_sent")
        self.status(a, A, A, 1)
        assert self.sql(f"SELECT verb FROM operations WHERE request_id='{request}'") == "handoff-exec-refused"
        print("PASS proven local non-dispatch, spent request and continued admission")

    def transfer(self, a, b, restart_controller):
        self.status(a, A, A, 1)
        self.status(b, B, A, 1)
        self.blocked(B, b, 1)
        denied = self.body(1, command="true")
        for extra in (dict(host="worker"), dict(role="sender"), dict(cell_id=self.cid),
                      dict(command="a"*1025), dict(command=""), dict(command=None)):
            assert self.http(A, AGENT+"/exec", dict(denied, **extra), key())[0] == 400
        assert not self.worker.commands
        self.delayed_admission(a)
        data = Data()
        data.start(lambda code: self.run(a, A, 1, code))
        self.assigned()

        def while_running():
            reply = self.http(A, AGENT+"/offer", self.body(1, offer_until=int(time.time())+60), key())
            assert reply[0] == 409, reply
            self.status(b, B, A, 1, blocked=True)
        assert self.worker.interrupt("exec", lambda: self.run(a, A, 1, "printf waiting"),
                                     while_running) == "waiting"

        short = key()
        until = int(time.time())+4
        first = a.call(OFFER, request_id=short, revision=1, offer_until=until)
        assert first == self.recovery(a, A, short, "offer", 2, offer=short, until=until)
        self.status(b, B, "offered", 2, offer=short, until=until)
        self.blocked(A, a, 2)
        self.blocked(B, b, 2)
        b.call(ACCEPT, deny=True, request_id=key(), revision=2, offer_id=key())
        waiting = key()
        def accept_late():
            return self.http(B, AGENT+"/accept", self.body(2, offer_id=short), waiting)
        def expire():
            time.sleep(max(0, until-time.time()+0.1))
        assert self.worker.interrupt("status", accept_late, expire)[0] in (403, 409)
        assert self.http(B, AGENT+"/results/"+waiting)[0] == 404
        assert self.http(B, AGENT+"/accept", self.body(2, offer_id=short), key())[0] == 409
        cancel = key()
        reply = a.call(CANCEL, request_id=cancel, revision=2, offer_id=short)
        assert reply == self.recovery(a, A, cancel, "cancel", 3, offer=short, until=until)
        self.status(a, A, A, 3)
        print("PASS competing command, expired offer, cancellation and same-agent recovery")

        offer, accept = key(), key()
        deadline = int(time.time())+60
        sent = a.call(OFFER, request_id=offer, revision=3, offer_until=deadline)
        assert sent == self.recovery(a, A, offer, "offer", 4, offer=offer, until=deadline)
        self.status(b, B, "offered", 4, offer=offer, until=deadline)
        for collision in (offer, self.binding):
            b.call(ACCEPT, deny=True, request_id=collision, revision=4, offer_id=offer)
        self.assigned()
        # Withhold a real, successful JSON-RPC reply at the client boundary.
        send = b.send
        def lose(method, params, number):
            response = send(method, params, number)
            assert response["id"] == number and params["name"] == ACCEPT
            assert not response["result"].get("isError"), response
            raise ConnectionError("test lost acceptance")
        b.send = lose
        try:
            b.call(ACCEPT, request_id=accept, revision=4, offer_id=offer)
            raise AssertionError("expected lost reply")
        except ConnectionError as exc:
            assert str(exc) == "test lost acceptance"
        finally:
            b.send = send
        b.close()
        restart_controller(lambda roster: None)
        _assert_cells_match(_wait_for_status(self.runner, self.cid), self.cell)
        b = self.launch(B)
        self.status(b, B, B, 5)
        self.status(a, A, B, 5)
        accepted = self.recovery(b, B, accept, "accept", 5, offer=offer, until=deadline)
        b.call(EXEC, deny=True, request_id=accept, revision=5, command="false")
        assert b.call(RESULT, request_id=accept) == accepted
        a.call(RESULT, request_id=accept, deny=True)
        assert self.http(A, AGENT+"/results/"+accept)[0] == 404
        assert self.http(B, AGENT+"/accept", self.body(4, offer_id=offer), accept)[0] == 409
        assert self.http(B, AGENT+"/exec", self.body(5, command="false"), accept)[0] != 200
        self.blocked(A, a, 5)
        self.blocked(A, self.launch(A), 5)
        self.assigned()
        print("PASS independent agents, lost acceptance, restart and original sender fenced")
        data.finish(lambda code: self.run(b, B, 5, code))
        self.run(b, B, 5, "test ! -e /work/denied")
        self.interrupted_command()
        self.assigned()
        print("PASS live ARM64 job, unchanged boot, advancing heartbeat and fresh challenge")

        # Damage an actual worker reply. Neither a different local journal
        # nor an empty receipt response is permission to repeat the command.
        self.worker.damage = True
        lost, code, previous = key(), "printf x >> /work/once", self.worker.commands
        b.call(EXEC, deny=True, request_id=lost, revision=5, command=code)
        assert self.worker.commands == previous+1
        self.recovery(b, B, lost, "exec", 5, command=code, outcome="unconfirmed")
        self.status(b, B, B, 5, blocked=True)
        self.blocked(B, self.launch(B), 5)
        revoke = key()
        http, result = self.http(OWNER, ADMIN+"/revoke", self.body(5), revoke)
        assert http == 200 and result == self.recovery(None, OWNER, revoke, "revoke", 6)
        self.status(b, B, "revoked", 6, blocked=True)
        self.blocked(B, b, 6)
        self.blocked(A, a, 6)
        assert self.worker.commands == previous+1
        assert self.runner.run(self.cid, 1, "audit-once", "cat /work/once") == "x"
        assert self.sql("""SELECT count(*) FROM operations WHERE verb='handoff-accept'""") == "1"
        assert self.sql("""SELECT DISTINCT actor FROM operations WHERE verb='handoff-exec'
                           ORDER BY actor""").splitlines() == ["handoff-recipient","handoff-sender"]
        for path in self.journals:
            for entry in path.iterdir():
                assert code.encode() not in entry.read_bytes()
        self.assigned()
        print("PASS malformed worker receipt, single execution, withdrawal and original charge")
        return b, accepted

    def cleanup(self):
        current = self.worker.record
        if current is None:
            return
        with closing(_Client(*self.open_mcp(compute=_mkdir_private(self.tmp / ("cleanup-" + key())),
                                          principal=RUNNER))) as client:
            cid, gen = current["id"], current["generation"]
            try:
                if current["state"] == "running":
                    # End a bounded probe if its assertion failed mid-handoff.
                    client.run(cid, gen, "finish-probe", "echo invalid > /work/challenge")
                    client.call("stop_cell", cell_id=cid, generation=gen)
            finally:
                client.call("delete_cell", cell_id=cid, generation=gen)

    def verify(self, open_mcp, worker, restart_controller):
        self.open_mcp, self.worker = open_mcp, worker
        self.ready()
        with ExitStack() as stack:
            self.stack = stack
            client = self.runner = stack.enter_context(closing(_Client(*open_mcp(
                compute=_mkdir_private(self.tmp / "handoff-runner"), principal=RUNNER))))
            assert {t["name"] for t in client.tools()} == EXPECTED_TOOLS
            stack.callback(self.cleanup)
            self.cell = client.call("create_cell", request_id=key(), **SPEC)
            self.cid = self.cell["id"]
            self.original = self.sql("""SELECT b.actor,b.cell_id,b.host,a.name,b.request_id
                        FROM ownership b JOIN assignments a ON a.host=b.host AND a.id=b.cell_id
                        WHERE b.released_at IS NULL""")
            assert self.original.startswith(f"{RUNNER}|{self.cid}|worker|sandbox-")
            self.assigned()
            self.base = dict(binding_id=self.binding, cell_id=self.cid, generation=1,
                             expires_at=self.cell["expires_at"])
            bind = dict(self.base, **self.pins)
            del bind["binding_id"]
            self.isolate()
            assert self.http(A, AGENT)[0] == 404
            for bad in (dict(bind, generation=2), dict(bind, sender=self.pins[B]),
                        dict(bind, expires_at=bind["expires_at"]+1), dict(bind, extra=True)):
                assert self.http(OWNER, ADMIN+"/bind", bad, key())[0] in (400,403)
            http, receipt = self.http(OWNER, ADMIN+"/bind", bind, self.binding)
            assert http == 200, (http, receipt)
            assert receipt == self.recovery(None, OWNER, self.binding, "bind", 1)
            assert self.http(OWNER, ADMIN+"/bind", bind, key())[0] == 409
            cfg = self.config(A)
            for bad in (dict(CELLS_HANDOFF_ROLE=B), dict(CELLS_HANDOFF_BINDING=key()),
                        dict(CELLS_RUNNER_DIR=str(self.tmp/RUNNER)), dict(CELLS_HANDOFF_JOURNAL=cfg["CELLS_HANDOFF_DIR"])):
                open_mcp(handoff=dict(cfg, **bad), expect_error=True)
            a, b = self.launch(A), self.launch(B)
            b, accepted = self.transfer(a, b, restart_controller)
            stopped = client.call("stop_cell", cell_id=self.cid, generation=1)
            _assert_cells_match(stopped, self.cell, state="stopped")
            deleted = client.call("delete_cell", cell_id=self.cid, generation=1)
            assert deleted == dict(cell_id=self.cid, disk_removed=True, unit_removed=True)
            assert worker.record is None and exchange(worker.host, ["list"], timeout=35) == []
            assert client.call("list_cells") == {"cells":[]}
            assert self.counts().split("|")[-2:] == ["0","0"]
            assert b.call(RESULT, request_id=accepted["request_id"]) == accepted
            print("PASS historical acceptance, unit and disk removal, zero assignments and released ownership")

    def withdraw(self, open_mcp, worker, restart_controller, phase):
        """Withdraw before dispatch or while a real execution reply is in flight."""
        self.open_mcp, self.worker = open_mcp, worker
        self.ready()
        with ExitStack() as stack:
            self.stack = stack
            runner = stack.enter_context(closing(_Client(*open_mcp(
                compute=_mkdir_private(self.tmp / ("withdrawal-" + phase)), principal=RUNNER))))
            stack.callback(self.cleanup)
            cell = runner.call("create_cell", request_id=key(), **SPEC)
            self.cid = cell["id"]
            selected = dict(cell_id=self.cid, generation=1, expires_at=cell["expires_at"])
            self.base = dict(selected, binding_id=self.binding)
            assert self.http(OWNER, ADMIN+"/bind", dict(selected, **self.pins), self.binding)[0] == 200
            agent = self.launch(A)
            work, withdraw = key(), key()
            commands = worker.commands
            executed = phase != "preflight"
            damaged = phase == "damaged"
            code = "printf x >> /work/withdrawal"

            def send():
                return self.http(A, AGENT+"/exec", self.body(1, command=code), work)

            def revoke():
                assert self.http(OWNER, ADMIN+"/revoke", self.body(1), withdraw)[0] == 200
                self.status(agent, A, "revoked", 2, blocked=executed)

            worker.damage = damaged
            status, response = worker.interrupt("exec" if executed else "status", send, revoke)
            if executed:
                assert status == (503 if damaged else 200), (status, response)
                result = self.recovery(agent, A, work, "exec", 1, command=code,
                                       exit_code=None if damaged else 0,
                                       outcome="unconfirmed" if damaged else "confirmed")
                if not damaged:
                    assert response["receipt"] == result
            else:
                assert status in (403, 409, 503)
                assert self.http(A, AGENT+"/results/"+work)[0] == 404
                assert self.sql(f"SELECT count(*) FROM operations WHERE request_id='{work}'") == "0"
            restart_controller(lambda roster: None)
            _assert_cells_match(_wait_for_status(runner, self.cid), cell)
            self.status(agent, A, "revoked", 2, blocked=damaged)
            if executed:
                assert agent.call(RESULT, request_id=work) == result
            self.blocked(A, agent, 2)
            self.blocked(B, self.launch(B), 2)
            assert worker.commands == commands + int(executed)
            check = "test \"$(cat /work/withdrawal)\" = x" if executed else "test ! -e /work/withdrawal"
            runner.run(self.cid, 1, "verify-withdrawal", check)
            runner.call("stop_cell", cell_id=self.cid, generation=1)
            deleted = runner.call("delete_cell", cell_id=self.cid, generation=1)
            assert deleted == dict(cell_id=self.cid, disk_removed=True, unit_removed=True)
            assert self.counts().split("|")[-2:] == ["0", "0"]
            assert worker.record is None and exchange(worker.host, ["list"], timeout=35) == []
            print("PASS signed withdrawal", phase, "restart, exact guest command count and cleanup")


def standard_disabled(tmp, api, sql, curl, open_mcp):
    before = sql("SELECT count(*) FROM operations")
    for who, root in ((RUNNER, AGENT), (NET_OWNER, ADMIN)):
        assert _hybrid(curl, tmp, api, who, "GET", root)[0] in (403, 404)
        assert _hybrid(curl, tmp, api, who, "POST", root+"/exec", body={})[0] in (403, 404)
    assert sql("SELECT count(*) FROM operations") == before
    assert sql("SELECT to_regclass('agent_handoffs') IS NULL") == "t"
    error = open_mcp(compute=_mkdir_private(tmp / "disabled-handoff"), principal=RUNNER,
                     extra_env={"CELLS_HANDOFF_BINDING": key()}, expect_error=True)
    assert "Handoff settings require" in error
    print("PASS standard controller and launcher exclude handoff")
