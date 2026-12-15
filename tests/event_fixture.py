"""Verify opt-in delivery against the immutable activity log, independent of its feed index."""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import shutil
import time

from compute_fixture import _Client, _hybrid, _mkdir_private, NET_OWNER, PEER_RUNNER
from firecracker.client import exchange
from sdk_fixture import _remove_unrecorded, _sdk, node_call, python_call

FIRST, SECOND = "compute-one", "compute-two"
OWNERS = {FIRST: "compute-owner", SECOND: "compute-owner", PEER_RUNNER: NET_OWNER}
TOOL = "read_runner_events"
PREFIX = "/v1/compute/events/"


def standard_events_disabled(tmp, api, sql, curl, open_mcp):
    feed = secrets.token_hex(16)
    before = sql("SELECT count(*) FROM operations")
    assert _hybrid(curl, tmp, api, FIRST, "GET", PREFIX + feed + ".0/1")[0] in (403, 404)
    assert sql("SELECT to_regclass('runner_event_feeds') IS NULL") == "t"
    error = open_mcp(compute=_mkdir_private(tmp / "disabled-events"), principal=FIRST,
                     extra_env={"CELLS_EVENT_FEED_ID": feed}, expect_error=True)
    assert "Event delivery requires" in error
    assert sql("SELECT count(*) FROM operations") == before
    print("PASS standard controller and launcher exclude runner event delivery")


class Events:
    def __init__(self, tmp, root, api, curl, sql, launcher):
        self.tmp, self.api, self.curl, self.sql = tmp, api, curl, sql
        self.sdk, self.launcher = _sdk(root), launcher
        self.feeds = {who: secrets.token_hex(16) for who in OWNERS}
        self.ledger = sql("SELECT ledger_id FROM runner_event_ledger")
        assert len(self.ledger) == 32
        self.install(self.feeds)

    def install(self, feeds):
        path = self.tmp / "state" / "runner-events.json"
        staged = path.with_suffix(".next")
        entries = [dict(feed_id=feed, runner=who, owner=OWNERS[who]) for who, feed in feeds.items()]
        with os.fdopen(os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            json.dump(dict(version=1, ledger_id=self.ledger, feeds=entries), f)
        staged.replace(path)

    def verify_startup(self, binary, env):
        from budget_fixture import rejected
        rejected(self.tmp, binary, {k: v for k, v in env.items() if k != "CELLS_API"},
                 "runner events require an events build")
        ledger = self.ledger
        self.ledger = secrets.token_hex(16)
        self.install(self.feeds)
        rejected(self.tmp, binary, env, "runner event policy belongs to another ledger")
        assert self.sql("SELECT count(*) FROM runner_event_feeds") == "0"
        self.ledger = ledger
        self.install(self.feeds)

    def restart(self):
        self.restart_controller(lambda roster: None)

    def http(self, who, method, path, *args, **kwargs):
        return _hybrid(self.curl, self.tmp, self.api, who, method, path, *args, **kwargs)

    def ready(self, arch="arm64"):
        # This separate runner has room even during the quota-one guest check.
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            code, reply = self.http(SECOND, "POST", "/v1/placements/preview",
                                    {"class": "nano", "image": "ubuntu", "arch": arch, "ttl": 300},
                                    idempotency=False)
            if (code, reply) == (200, {"decision": "fits", "reasons": []}):
                return
            assert code == 503 or (code == 200 and reply["decision"] == "unknown"), (code, reply)
            time.sleep(.2)
        raise AssertionError("isolated worker did not register")

    def journal(self):
        return _mkdir_private(self.tmp / ("subscriber-" + secrets.token_hex(16)))

    def config(self, lang, runner, subscribe, launcher=None):
        cfg = dict(executable=str(launcher or self.launcher), address=self.api, runner=runner,
                   credentials=str(self.tmp / runner), journal=str(self.journal()))
        if subscribe:
            cfg["event_feed_id" if lang == "python" else "eventFeedId"] = self.feeds[runner]
        return cfg

    def call(self, lang, op, *, runner=FIRST, launcher=None, **args):
        cfg = self.config(lang, runner, op in ("events", "subscribe"), launcher)
        if lang == "python":
            return python_call(self.sdk, cfg, op, args)
        assert lang == "node"
        return node_call(cfg, op, args)

    def history(self, runner):
        # All test runners start enrolled on an empty disposable ledger.
        assert runner in OWNERS
        raw = self.sql(f"""
            SELECT coalesce(json_agg(json_build_array(floor(extract(epoch FROM recorded_at))::bigint,
                request_id,verb,state,cell_id) ORDER BY cursor),'[]')
            FROM activity WHERE actor='{runner}'
              AND verb IN ('run','create','exec','put','get','stop','start','delete',
                  'run-refused','create-refused','delete-refused','stop-unsent','start-unsent')""")
        feed = self.feeds[runner]
        result = []
        for at, key, verb, state, cid in json.loads(raw):
            ref = sha256(f"cells/runner-events/v1/{feed}/{key}".encode()).hexdigest()[:32]
            if "-" in verb:
                assert state == "unconfirmed"
                state = "refused"
            elif state == "dispatched":
                state = "pending"
            result.append(dict(at=at, cursor=f"{feed}.{len(result)+1}", cell_id=cid,
                               action=verb.split("-")[0], state=state, operation_id=ref))
        return result

    def tail(self, runner=FIRST):
        return f"{self.feeds[runner]}.{len(self.history(runner))}"

    def read(self, lang, after, limit=16, runner=FIRST):
        feed, offset = after.split(".")
        assert feed == self.feeds[runner]
        page = self.call(lang, "events", runner=runner, after=after, limit=limit)
        rows = self.history(runner)
        first = int(offset)
        selected = rows[first:first+limit]
        end = first + len(selected)
        expected = dict(events=selected, cursor=f"{feed}.{end}", more=end < len(rows))
        assert page == expected, (page, expected)
        return page

    def inventory(self, worker, active):
        assert int(self.sql("SELECT count(*) FROM assignments")) == int(active)
        assert int(self.sql("SELECT count(*) FROM ownership WHERE released_at IS NULL")) == int(active)
        assert (worker.record is not None) == active
        if not active:
            assert exchange(worker.host, ["list"], timeout=35) == []

    def cleanup(self, worker, key):
        record = worker.record
        if record:
            with closing(_Client(*self.open_mcp(compute=self.journal(), principal=FIRST))) as client:
                target = dict(cell_id=record["id"], generation=record["generation"])
                try:
                    if record["state"] == "running":
                        client.call("stop_cell", **target)
                finally:
                    client.call("delete_cell", **target)
        else:
            _remove_unrecorded(worker.host, FIRST, key)
        self.inventory(worker, False)

    def effects(self, worker):
        counts = self.sql("""SELECT (SELECT count(*) FROM operations),(SELECT count(*) FROM activity),
            (SELECT count(*) FROM assignments),(SELECT count(*) FROM ownership),
            (SELECT count(*) FROM runner_event_items)""")
        return counts, tuple(worker.ops), worker.budget_inspections

    def lost(self, first, second, after):
        folder = self.journal()
        relay = folder / "relay"
        shutil.copyfile(Path(__file__).with_name("sdk_relay.py"), relay)
        relay.chmod(0o700)
        (folder / "launcher").symlink_to(self.launcher)
        error = self.call(first, "events", after=after, limit=2, launcher=relay)
        assert error["error"] == "transport" and error["unknown"] is False, error
        withheld = json.loads((folder / "lost").read_text())
        assert self.read(second, after, limit=2) == withheld
        return withheld["cursor"]

    def permissions(self):
        feed = self.feeds[FIRST]
        origin = feed + ".0"
        path = PREFIX + origin + "/1"
        for who in (SECOND, PEER_RUNNER, "compute-owner", "alice", "compute-task", "compute-agent"):
            assert self.http(who, "GET", path)[0] == 403, who
        assert self.http(FIRST, "GET", "/v1/events")[0] == 403
        assert self.http(FIRST, "GET", PREFIX + feed + ".9007199254740991/1")[0] == 403
        for suffix in (".01/1", ".0/0", ".0/33", ".0/01", ".0/1?runner=compute-two"):
            assert self.http(FIRST, "GET", PREFIX + feed + suffix)[0] == 400, suffix
        assert self.http(FIRST, "GET", path, key=secrets.token_hex(16))[0] == 400
        assert self.http(FIRST, "POST", path, {}, idempotency=False)[0] == 400
        with closing(_Client(*self.open_mcp(compute=self.journal()))) as normal:
            tools = normal.tools()
            assert len(tools) == 24 and TOOL not in {t["name"] for t in tools}
            normal.call(TOOL, after=origin, limit=1, deny=True)
        for value in ("invalid", self.feeds[SECOND]):
            self.open_mcp(compute=self.journal(), extra_env={"CELLS_EVENT_FEED_ID": value}, expect_error=True)
        with closing(_Client(*self.open_mcp(compute=self.journal(),
                                            extra_env={"CELLS_EVENT_FEED_ID": feed}))) as client:
            tools = client.tools()
            assert len(tools) == 25 and sum(t["name"] == TOOL for t in tools) == 1
            for extra in ({"runner": SECOND}, {"limit": 33}, {"after": self.feeds[SECOND]+".0"}):
                client.call(TOOL, deny=True, **(dict(after=origin, limit=1) | extra))

    def verify(self, open_mcp, worker, restart_controller):
        self.open_mcp, self.restart_controller = open_mcp, restart_controller
        self.ready("amd64")
        worker.budget_inspections = 0
        before = self.effects(worker)
        self.permissions()
        origin = self.feeds[FIRST] + ".0"
        for lang in ("python", "node"):
            assert self.read(lang, origin) == dict(cursor=origin, events=[], more=False)
        assert self.effects(worker) == before
        print("PASS signed runner-only discovery, private feed boundaries and empty checkpoints")

        # Interleave two runners of one member and a runner belonging to another.
        cells = {}
        for who in OWNERS:
            cells[who] = self.call("python", "create", runner=who, key=secrets.token_hex(16), arch="amd64")
            assert cells[who]["state"] == "running", cells[who]
        denied_key = secrets.token_hex(16)
        body = {"name": "sandbox-" + denied_key[:12], "start": True, "image": "ubuntu:24.04",
                "class": "nano", "network": "none", "ttl": 300, "arch": "amd64", "trust": "private"}
        assert self.http(FIRST, "POST", "/v1/cells", body, denied_key)[0] == 429
        assert self.history(FIRST)[-1]["state"] == "refused"
        assert len(worker.launches) == 3
        # Exercise the separate transfer admission path. Neither plain text
        # nor its name or digest belongs in the projected event.
        contents = secrets.token_hex(24)
        self.call("node", "upload", runner=SECOND, cell=cells[SECOND], name="proof", data=contents)
        got = self.call("python", "download", runner=SECOND, cell=cells[SECOND], name="proof")
        assert got["untrusted_text"] == contents
        for who in reversed(OWNERS):
            cell = cells[who]
            receipt = self.call("node", "delete", runner=who, cell=cell)
            assert receipt == dict(cell_id=cell["id"], disk_removed=True, unit_removed=True)
        assert not worker.guests
        before = self.effects(worker)
        for who in OWNERS:
            page = self.read("python", self.feeds[who]+".0", 32, who)
            assert len(page["events"]) == {FIRST: 6, SECOND: 8, PEER_RUNNER: 4}[who]
            assert page["events"][-1]["cell_id"] == cells[who]["id"]
            if who == SECOND:
                assert [e["action"] for e in page["events"][::2]] == ["run", "put", "get", "delete"]
        after = self.lost("python", "node", origin)
        assert self.lost("node", "python", after) == self.feeds[FIRST] + ".4"
        for lang in ("python", "node"):
            pages = self.call(lang, "subscribe", after=origin, limit=2)
            assert len(pages) == 2
            assert pages == [self.read(lang, cursor, 2) for cursor in (origin, after)]
        assert self.effects(worker) == before
        print("PASS interleaved owner isolation, recorded refusal, bounded subscriptions and lost pages both ways")

    def offline(self, worker):
        before = self.effects(worker)
        origin = self.feeds[FIRST] + ".0"
        assert self.read("node", origin) == self.read("python", origin)
        assert self.effects(worker) == before
        print("PASS identical private history with the worker link offline")

    def retire(self):
        feed = self.feeds[FIRST]
        saved = self.tail()
        cfg = self.config("python", FIRST, True)
        with self.sdk.Client(**cfg, timeout=30) as live:
            assert live.read_events(saved).cursor == saved
            self.install({})
            self.restart()
            self.ready()
            try:
                live.read_events(saved)
            except self.sdk.CellsError as error:
                assert error.kind == "tool" and not isinstance(error, self.sdk.OutcomeUnknown)
            else:
                raise AssertionError("a retired subscription still worked")
        assert self.http(FIRST, "GET", PREFIX + saved + "/1")[0] == 403
        self.open_mcp(compute=self.journal(), extra_env={"CELLS_EVENT_FEED_ID": feed}, expect_error=True)
        fresh = secrets.token_hex(16)
        self.install({FIRST: fresh})
        self.restart()
        self.ready()
        assert self.http(FIRST, "GET", PREFIX + saved + "/1")[0] == 403
        self.feeds[FIRST] = fresh
        assert self.call("node", "events", after=fresh+".0", limit=2) == dict(
            cursor=fresh+".0", events=[], more=False)
        self.install({})
        self.restart()
        assert self.sql("SELECT count(*) FROM runner_event_feeds WHERE retired_at IS NULL") == "0"
        print("PASS retirement fences a connected subscriber and replacement enrollment starts empty")
