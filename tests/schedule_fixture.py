"""Disconnected recurring checks on a single disposable, offline ARM guest."""
from contextlib import closing
from hashlib import sha256
import json
import os
import secrets
import time

from compute_fixture import EXPECTED_TOOLS, _Client, _assert_cells_match, _hybrid, _mkdir_private
from event_fixture import FIRST, SECOND, PEER_RUNNER
from executor_faults import lost_replies
from firecracker.managed import ManagedWorker
from schedule_data import Data

PATH = "/v1/compute/schedule"
STATUS, START, CANCEL = "cell_schedule", "start_cell_schedule", "cancel_cell_schedule"
SPEC = {"class": "nano", "image": "ubuntu", "arch": "arm64", "ttl": 300, "network": "isolated"}


def key():
    return secrets.token_hex(16)


def standard_schedules_disabled(tmp, api, sql, curl, open_mcp):
    before = sql("SELECT count(*) FROM operations")
    assert _hybrid(curl, tmp, api, FIRST, "GET", PATH)[0] in (403, 404)
    assert sql("SELECT to_regclass('runner_schedules') IS NULL") == "t"
    error = open_mcp(compute=_mkdir_private(tmp / "disabled-schedule"), principal=FIRST,
                     extra_env={"CELLS_SCHEDULE_ID": key()}, expect_error=True)
    assert "Recurring work requires" in error
    assert sql("SELECT count(*) FROM operations") == before
    print("PASS standard controller and launcher exclude recurring checks")


class ScheduledWorker(ManagedWorker):
    def __init__(self, cleanup, lab):
        super().__init__(cleanup, lab)
        self.commands = {}
        self.calls = []
        self.start_intent = None

    def handle(self, op, args, cells):
        name = self.commands.get(args[2]) if op == "exec" else None
        if name:
            assert args == ["exec", self.record["id"] + "@1", args[2]]
            self.calls.append((name, int(time.time())))
        value, error = super().handle(op, args, cells)
        if op == "status" and self.start_intent and self.start_intent.is_file():
            # The launcher has synced its intent. This is the controller's
            # start preflight, so drop only the encrypted POST response.
            self.start_intent = None
            self.drops.pop()
            self.lose.set()
        if name:
            assert error is None and value["output"].strip() == self.canary
            if name == "lost":
                # Execute in the guest, then withhold the real exit status.
                value = dict(value, exit_code=None)
        return value, error


class Checks:
    def __init__(self, lab, worker):
        self.lab, self.worker = lab, worker
        self.ledger = lab.sql("SELECT ledger_id FROM schedule_ledger")
        self.data = Data()
        self.worker.canary = self.data.canary
        self.journals = []
        self.plan = None

    def connect(self, *, scheduled=True, journal=None, address=None):
        opts = {"principal": FIRST, "compute": journal or self.lab.journal()}
        if scheduled:
            opts["extra_env"] = {"CELLS_SCHEDULE_ID": self.plan["schedule_id"]}
        if address:
            opts["address"] = address
        self.journals.append(opts["compute"])
        return closing(_Client(*self.lab.open_mcp(**opts)))

    def write_policy(self, approval):
        path = self.lab.tmp / "state" / "schedule.json"
        staged = path.with_suffix(".next")
        with os.fdopen(os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            json.dump(dict(version=1, ledger_id=self.ledger, approval=approval), f)
        staged.replace(path)

    def install(self, approval):
        self.write_policy(approval)
        self.lab.restart()
        if self.worker.record is not None:
            self.lab.ready()

    def new(self, name, interval=10, count=2):
        command = self.data.command(name)
        self.worker.commands[command] = name
        plan = dict(schedule_id=key(), workload=name, interval_seconds=interval, count=count,
                    expires_at=self.cell["expires_at"], **self.target)
        self.install(dict(plan, runner=FIRST, owner="compute-owner", host="worker", command=command))
        self.plan = dict(plan, command_sha256=sha256(command.encode()).hexdigest())
        self.start_id = key()
        self.cancel_id = None
        self.journal = self.lab.journal()
        self.origin = self.lab.tail()
        with self.connect() as agent:
            assert {t["name"] for t in agent.tools()} == EXPECTED_TOOLS | {STATUS, START, CANCEL}
            assert agent.call(STATUS) == dict(plan=self.plan, state="approved", started_at=None,
                                              runs=[], start_request_id=None, cancel_request_id=None)
        assert not self.calls(name)

    def calls(self, name):
        return [at for label, at in self.worker.calls if label == name]

    def guards(self):
        before = self.lab.sql("SELECT count(*) FROM operations")
        for who in (SECOND, PEER_RUNNER, "compute-owner", "alice", "compute-task", "compute-agent"):
            assert self.lab.http(who, "GET", PATH)[0] == 403
            assert self.lab.http(who, "POST", PATH + "/start", {"plan": self.plan})[0] == 403
        for runner, sid in [(SECOND, self.plan["schedule_id"]), (FIRST, key()), (FIRST, "invalid")]:
            self.lab.open_mcp(compute=self.lab.journal(), principal=runner, expect_error=True,
                              extra_env={"CELLS_SCHEDULE_ID": sid})
        with self.connect(journal=self.journal) as agent:
            for field, value in (("generation", 2), ("expires_at", self.cell["expires_at"]+1),
                                 ("command_sha256", key()*2), ("count", 8), ("interval_seconds", 5)):
                altered = dict(self.plan, **{field: value})
                agent.call(START, plan=altered, request_id=key(), deny=True)
                assert self.lab.http(FIRST, "POST", PATH+"/start", {"plan": altered})[0] == 409
            agent.call(START, plan=self.plan, command="true", request_id=key(), deny=True)
            agent.call(STATUS, runner=FIRST, deny=True)
            agent.call(START, plan=self.plan, request_id=self.plan["schedule_id"], deny=True)
        for body in ({"command": "true", "plan": self.plan}, {}, {"plan": list(self.plan.values())}):
            assert self.lab.http(FIRST, "POST", PATH+"/start", body)[0] == 400
        assert self.lab.http(FIRST, "POST", PATH+"/start", {"plan": self.plan}, idempotency=False)[0] == 400
        assert self.lab.sql("SELECT count(*) FROM operations") == before
        assert not list(self.journal.glob("schedule-*.json"))
        print("PASS exclusive runner discovery, peer and member denials, exact plan and no command input")

    def ledger_status(self):
        return json.loads(self.lab.sql("SELECT convert_from(receipt,'UTF8') FROM runner_schedules "
                                       "WHERE retired_at IS NULL"))

    def start(self, lose=False):
        args = dict(plan=self.plan, request_id=self.start_id)
        if lose:
            with lost_replies(self.lab.api, self.worker, [self.start_id]) as address:
                with self.connect(journal=self.journal, address=address) as agent:
                    self.worker.start_intent = self.journal / ("schedule-" + self.start_id + ".json")
                    failure = agent.call(START, **args, deny=True)
                    assert "unconfirmed" in json.dumps(failure)
            with self.connect(journal=self.journal) as reader:
                current = reader.call(STATUS)
        else:
            with self.connect(journal=self.journal) as agent:
                current = agent.call(START, **args)
        assert current == self.ledger_status()
        assert current["start_request_id"] == self.start_id and current["plan"] == self.plan
        assert current["state"] == "active" and current["cancel_request_id"] is None
        self.due = [current["started_at"] + (n+1)*self.plan["interval_seconds"]
                    for n in range(self.plan["count"])]
        for n, (r, at) in enumerate(zip(current["runs"], self.due), 1):
            assert r == dict(number=n, due_at=at, state="pending", admitted_at=None,
                             operation_id=None, exit_code=None)
        assert len(current["runs"]) == len(self.due)
        assert self.lab.http(FIRST, "POST", PATH+"/start", {"plan": self.plan}, key=self.start_id)[0] == 409
        assert self.lab.http(FIRST, "POST", PATH+"/start", {"plan": self.plan})[0] == 409
        assert time.time() < self.due[0] and not self.calls(self.plan["workload"])

    def wait(self, states):
        # All launching clients have exited. Observe only the durable ledger,
        # never a controller endpoint capable of driving the scheduled work.
        deadline = time.monotonic() + self.plan["interval_seconds"] + 12
        while time.monotonic() < deadline:
            receipt = self.ledger_status()
            actual = [r["state"] for r in receipt["runs"]]
            if actual == states:
                return receipt
            assert receipt["state"] == "active", (actual, states)
            time.sleep(.35)
        raise AssertionError(("scheduled checks did not settle", actual, states))

    def verify(self, current, state, exits):
        with self.connect() as reader:
            assert reader.call(STATUS) == current
        assert self.lab.http(FIRST, "GET", PATH) == (200, current)
        assert current["state"] == state and current["plan"] == self.plan
        assert current["start_request_id"] == self.start_id and current["cancel_request_id"] == self.cancel_id
        name = self.plan["workload"]
        times = self.calls(name)
        assert len(times) == len(exits), (name, times)
        events = self.lab.read("node", self.origin)["events"]
        assert len(events) == 2*len(exits), events
        for index, (observed, code) in enumerate(zip(times, exits)):
            r = current["runs"][index]
            assert r["exit_code"] == code and r["due_at"] == self.due[index]
            assert r["due_at"] <= r["admitted_at"] < r["due_at"]+min(self.plan["interval_seconds"], 15)
            assert abs(observed-r["admitted_at"]) <= 3
            op = r["operation_id"]
            ref = sha256(f"cells/runner-events/v1/{self.lab.feeds[FIRST]}/{op}".encode()).hexdigest()[:32]
            pending, done = events[2*index:2*index+2]
            assert [v["operation_id"] for v in (pending, done)] == [ref, ref]
            assert pending["state"] == "pending" and done["state"] == ("ok" if code is not None else "unconfirmed")
            assert all(e["action"] == "exec" and e["cell_id"] == self.cell["id"] for e in (pending, done))
        assert self.worker.launches == 1 and self.worker.record["expires_at"] == self.cell["expires_at"]
        self.lab.inventory(self.worker, True)
        assert self.lab.sql("SELECT count(*) FROM scheduled_checks WHERE schedule_id='"
                            + self.plan["schedule_id"] + "'") == str(len(exits))
        with self.connect(scheduled=False) as agent:
            _assert_cells_match(agent.call("sandbox_status", cell_id=self.cell["id"]), self.cell)
            self.data.verify(self.executor(agent), name, len(exits))

    def executor(self, agent):
        return lambda cmd: agent.run(self.cell["id"], 1, "c" + secrets.token_hex(12), cmd)

    def restart(self):
        self.lab.restart()
        self.lab.ready()

    def series(self):
        self.new("series", interval=14, count=3)
        self.guards()
        self.start(lose=True)
        self.wait(["passed", "pending", "pending"])
        self.restart()
        self.wait(["passed", "failed", "pending"])
        current = self.wait(["passed", "failed", "passed"])
        self.verify(current, "completed", [0, 7, 0])
        print("PASS lost start recovered, all clients closed, controller restart, three checks and exit 7")

    def cancelled(self):
        self.new("cancel", interval=12)
        self.start()
        first = self.wait(["passed", "pending"])["runs"][0]
        self.cancel_id = key()
        args = dict(schedule_id=self.plan["schedule_id"], start_request_id=self.start_id)
        with self.connect(journal=self.journal) as agent:
            agent.call(CANCEL, **args, request_id=first["operation_id"], deny=True)
            agent.call(CANCEL, **dict(args, start_request_id=key()), request_id=key(), deny=True)
            assert not list(self.journal.glob("schedule-cancel-*.json"))
            cancelled = agent.call(CANCEL, **args, request_id=self.cancel_id)
        assert cancelled["runs"][0] == first
        assert cancelled["runs"][1]["state"] == "cancelled"
        assert self.lab.http(FIRST, "POST", PATH+"/cancel", args, key=self.cancel_id)[0] == 409
        self.restart()
        time.sleep(max(0, self.due[1] + 1 - time.time()))
        self.verify(cancelled, "cancelled", [0])
        print("PASS cancellation preserved the first result and fenced the next check after restart")

    def lost(self):
        self.new("lost")
        # Roll back the first settlement transaction as well. Only the
        # receipt write may be retried. A sequence survives the rollback.
        self.lab.sql("""
            CREATE SEQUENCE settlement_attempt;
            CREATE FUNCTION reject_first_settlement() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
              IF convert_from(NEW.receipt,'UTF8')::jsonb #>> '{runs,0,state}' = 'unconfirmed' THEN
                IF nextval('settlement_attempt') = 1 THEN
                  RAISE EXCEPTION 'disposable settlement fault';
                END IF;
              END IF;
              RETURN NEW;
            END $$;
            CREATE TRIGGER interrupt_settlement BEFORE UPDATE OF receipt ON runner_schedules
            FOR EACH ROW EXECUTE FUNCTION reject_first_settlement()
        """)
        self.start()
        blocked = self.wait(["unconfirmed", "cancelled"])
        assert self.lab.sql("SELECT last_value FROM settlement_attempt") == "2"
        self.lab.sql("DROP TRIGGER interrupt_settlement ON runner_schedules; "
                     "DROP FUNCTION reject_first_settlement(); DROP SEQUENCE settlement_attempt")
        self.restart()
        time.sleep(max(0, self.due[1] + 1 - time.time()))
        self.verify(blocked, "blocked", [None])
        print("PASS damaged execution receipt and failed settlement, two ledger attempts and one guest write")

    def withdrawn(self):
        self.new("withdrawn")
        self.start()
        self.write_policy(None)
        blocked = self.wait(["blocked", "cancelled"])
        self.verify(blocked, "blocked", [])
        print("PASS live approval withdrawal fenced the next check before dispatch")

    def stale(self):
        self.new("stale")
        self.start()
        with self.connect(scheduled=False) as agent:
            stopped = agent.call("stop_cell", **self.target)
            _assert_cells_match(stopped, self.cell, state="stopped", generation=1)
        blocked = self.wait(["blocked", "cancelled"])
        assert not self.calls("stale") and self.worker.launches == 1
        assert all(r["operation_id"] is None for r in blocked["runs"])
        self.lab.inventory(self.worker, True)
        with self.connect(scheduled=False) as agent:
            assert agent.call("delete_cell", **self.target) == dict(
                cell_id=self.cell["id"], disk_removed=True, unit_removed=True)
        self.lab.inventory(self.worker, False)
        # Historical receipts need only the ledger, even before the
        # isolated worker has reconnected.
        self.lab.restart()
        with self.connect() as reader:
            assert reader.call(STATUS) == blocked
        assert self.lab.sql("SELECT count(*) FROM scheduled_checks") == "5"
        assert self.lab.sql("SELECT count(*) FROM operations WHERE actor='compute-one' "
                            "AND verb='run' AND state='ok'") == "1"
        print("PASS stopped generation blocked before dispatch, verified deletion and historical read")

    def no_output(self):
        metadata = self.lab.sql("SELECT string_agg(convert_from(receipt,'UTF8'),'') FROM runner_schedules")
        metadata += self.lab.sql("SELECT json_agg(o) FROM operations o")
        metadata += self.lab.sql("SELECT json_agg(a) FROM activity a")
        for journal in self.journals:
            for path in journal.glob("schedule-*.json"):
                metadata += path.read_text()
        assert self.data.canary not in metadata
        assert "/work/schedule-marker" not in metadata
        assert all(cmd not in metadata for cmd in self.worker.commands)


def verify_schedules(lab, worker, open_mcp, restart_controller):
    lab.open_mcp, lab.restart_controller = open_mcp, restart_controller
    checks = Checks(lab, worker)
    lab.ready()
    lab.inventory(worker, False)
    launch = key()
    done = False
    try:
        with checks.connect(scheduled=False) as agent:
            assert {t["name"] for t in agent.tools()} == EXPECTED_TOOLS
            agent.call(STATUS, deny=True)
            agent.call(START, deny=True)
            agent.call(CANCEL, deny=True)
            checks.cell = agent.call("create_cell", request_id=launch, **SPEC)
            checks.target = dict(cell_id=checks.cell["id"], generation=1)
            _assert_cells_match(checks.cell, worker.record, generation=1, state="running")
            checks.data.start(checks.executor(agent))
        checks.series()
        checks.cancelled()
        checks.lost()
        checks.withdrawn()
        checks.stale()
        done = True
        checks.no_output()
        checks.install(None)
        assert lab.sql("SELECT count(*) FROM runner_schedules WHERE retired_at IS NULL") == "0"
        assert lab.http(FIRST, "GET", PATH)[0] == 403
        lab.inventory(worker, False)
        print("PASS one ARM64 launch, unchanged lease, five admitted checks, no command or output retained")
    finally:
        if not done:
            try:
                if checks.plan:
                    checks.install(None)
            finally:
                lab.cleanup(worker, launch)
