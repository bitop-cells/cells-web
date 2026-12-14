"""Test the simulated worker used by the multi-Cell stack fixture."""

import base64
import hashlib
import json
import os
import secrets
import tempfile
import time
import unittest
from pathlib import Path

from compute_fixture import (
    CELL_ID_RE,
    CHUNK,
    EXPECTED_TOOLS,
    KEY_RE,
    MAX_RULES,
    NET_OWNER,
    NET_RUNNER,
    PEER_RUNNER,
    PROJECT_RUNNER,
    PROJECT_VERBS,
    WORKER_HOST,
    ComputeWorker,
    GuestComputeWorker,
    _assert_cells_match,
    _cell_core,
    _connect_args,
    _connection,
    _disconnect_args,
    _hybrid,
    _policy_valid,
    _project_args,
    _projects,
    _rule,
    prepare_compute,
)


def _sample_policy(now=100):
    """The cells-core tests/project_network.rs sample, shifted to `now`."""
    members = [{"name": n, "cell_id": f"c-{i + 1:032x}"} for i, n in enumerate(("web", "api", "db"))]
    return {
        "owner": "alice",
        "runner": "agent",
        "issued_at": now,
        "expires_at": now + 300,
        "project": {"name": "store", "revision": 2, "members": members},
        "endpoints": [{"cell_id": m["cell_id"], "host": "worker-a", "generation": 1,
                       "expires_at": now + 400} for m in members],
        "rules": [_rule("web", "api", 8000), _rule("api", "db", 5432), _rule("web", "api", 65535)],
    }


class ComputeFixtureTests(unittest.TestCase):
    def test_worker_multi_guest_isolation_lifecycle_and_errors(self):
        worker = ComputeWorker()
        cells = {}

        rec1, err = worker.handle(
            "run",
            ["run", "sandbox-111111111111", "--class", "micro", "--image", "ubuntu:24.04", "--ttl", "300", "--network", "none"],
            cells,
        )
        self.assertIsNone(err)
        rec2, err = worker.handle(
            "run",
            ["run", "sandbox-222222222222", "--class", "nano", "--image", "busybox", "--ttl", "120", "--network", "none", "--memory", "640Mi", "--disk", "2Gi"],
            cells,
        )
        self.assertIsNone(err)
        self.assertNotEqual(rec1["id"], rec2["id"])
        self.assertEqual((rec1["memory_mib"], rec1["disk_mib"]), (1024, 4096))
        self.assertEqual((rec2["memory_mib"], rec2["disk_mib"]), (640, 2048))

        # Policy rejections on launch.
        bad, err = worker.handle(
            "run",
            ["run", "sandbox-bad", "--class", "micro", "--image", "ubuntu:24.04", "--ttl", "300", "--network", "private"],
            cells,
        )
        self.assertIsNone(bad)
        self.assertIsNotNone(err)

        # Isolated exec & file storage.
        r1, err = worker.handle("exec", ["exec", f"{rec1['id']}@1", "echo one > /work/id.txt && hostname"], cells)
        self.assertIsNone(err)
        self.assertEqual(r1["exit_code"], 0)
        self.assertEqual(r1["output"].strip(), rec1["id"])

        r2, err = worker.handle("exec", ["exec", f"{rec2['id']}@1", "echo two > /work/id.txt && cat /work/id.txt"], cells)
        self.assertIsNone(err)
        self.assertEqual(r2["output"].strip(), "two")

        r1_check, err = worker.handle("exec", ["exec", f"{rec1['id']}@1", "cat id.txt"], cells)
        self.assertIsNone(err)
        self.assertEqual(r1_check["output"].strip(), "one")

        # Put/get digest verification and no-overwrite check.
        payload = b"hello-compute"
        digest = hashlib.sha256(payload).hexdigest()
        b64 = base64.b64encode(payload).decode()
        put_res, err = worker.handle("put", ["put", f"{rec1['id']}@1", "data.txt", "0", str(len(payload)), digest, b64], cells)
        self.assertIsNone(err)
        self.assertEqual(put_res, {"id": rec1["id"], "offset": len(payload), "complete": True})
        _, err = worker.handle("put", ["put", f"{rec1['id']}@1", "data.txt", "0", str(len(payload)), digest, b64], cells)
        self.assertEqual(err, "file already exists")
        _, err = worker.handle("get", ["get", f"{rec2['id']}@1", "data.txt", "0"], cells)
        self.assertEqual(err, "artifact unavailable")
        get_res, err = worker.handle("get", ["get", f"{rec1['id']}@1", "data.txt", "0"], cells)
        self.assertIsNone(err)
        self.assertEqual(base64.b64decode(get_res["data"]), payload)

        # Stop/start generation fencing & disk retention.
        stopped, err = worker.handle("stop", ["stop", f"{rec1['id']}@1"], cells)
        self.assertIsNone(err)
        self.assertEqual(stopped["state"], "stopped")
        _, err = worker.handle("exec", ["exec", f"{rec1['id']}@1", "true"], cells)
        self.assertIsNotNone(err)
        started, err = worker.handle("start", ["start", f"{rec1['id']}@1"], cells)
        self.assertIsNone(err)
        self.assertEqual((started["state"], started["generation"], started["expires_at"]), ("running", 2, rec1["expires_at"]))
        _, err = worker.handle("exec", ["exec", f"{rec1['id']}@1", "true"], cells)
        self.assertEqual(err, "stale Cell generation")
        _, err = worker.handle("delete", ["delete", f"{rec1['id']}@1"], cells)
        self.assertEqual(err, "stale Cell generation")
        after_boot, err = worker.handle("get", ["get", f"{rec1['id']}@2", "data.txt", "0"], cells)
        self.assertIsNone(err)
        self.assertEqual(base64.b64decode(after_boot["data"]), payload)

        # Teardown.
        deleted, err = worker.handle("delete", ["delete", f"{rec1['id']}@2"], cells)
        self.assertIsNone(err)
        self.assertTrue(deleted["disk_removed"] and deleted["unit_removed"])
        _, err = worker.handle("status", ["status", rec1["id"]], cells)
        self.assertEqual(err, "cell not found")
        self.assertIn(rec2["id"], cells)

    def test_worker_simulated_internet_network(self):
        worker = ComputeWorker()
        cells = {}

        def run(*flags):
            return worker.handle("run", ["run", "sandbox-" + secrets.token_hex(6), "--ttl", "300", *flags], cells)

        online, err = run("--class", "micro", "--image", "ubuntu:24.04", "--network", "internet")
        self.assertIsNone(err)
        self.assertEqual(online["network"], "internet")
        isolated, err = run("--image", "ubuntu:24.04", "--network", "none")
        self.assertIsNone(err)
        # Only Ubuntu gets internet; unknown wire values never launch.
        for flags in (
            ("--image", "busybox", "--network", "internet"),
            ("--image", "ubuntu:24.04", "--network", "private"),
            ("--image", "ubuntu:24.04", "--network", "isolated"),
            ("--image", "ubuntu:24.04", "--network", "Internet"),
        ):
            self.assertEqual(run(*flags), (None, "launch policy rejected"), flags)
        self.assertEqual([f["--network"] for f in worker.launches], ["internet", "none"])

        def probe(cell, gen=1):
            r, err = worker.handle("exec", ["exec", f"{cell['id']}@{gen}", "network-probe"], cells)
            self.assertIsNone(err)
            return r["output"].strip()

        self.assertEqual((probe(online), probe(isolated)), ("internet", "none"))
        worker.handle("stop", ["stop", f"{online['id']}@1"], cells)
        restarted, err = worker.handle("start", ["start", f"{online['id']}@1"], cells)
        self.assertEqual((err, restarted["network"], probe(online, 2)), (None, "internet", "internet"))
        _cell_core(restarted, network="internet")
        _assert_cells_match(restarted, online, generation=2)
        with self.assertRaises(AssertionError):
            _cell_core(restarted)  # Default expectation stays offline.
        with self.assertRaises(AssertionError):
            _assert_cells_match(dict(restarted, network="none"), online, generation=2)

        # A real fixture container has no network: refuse before Docker is touched.
        guest = GuestComputeWorker(["false"], "unused", None)
        self.assertEqual(
            ComputeWorker._run(guest, ["run", "sandbox-444444444444", "--image", "ubuntu:24.04",
                                       "--ttl", "300", "--network", "internet"], {}),
            (None, "launch policy rejected"),
        )
        self.assertFalse(guest.launches or guest.guests)

    def test_guest_worker_chunked_put_get_and_split_exec(self):
        with tempfile.TemporaryDirectory() as d:
            worker = GuestComputeWorker(["true"], "unused", None)
            cells = {}
            rec, err = ComputeWorker._run(
                worker,
                ["run", "sandbox-333333333333", "--class", "micro", "--image", "ubuntu:24.04", "--ttl", "300", "--network", "none"],
                cells,
            )
            self.assertIsNone(err)
            # Stand in for `docker exec -i <container>` with a local /work directory.
            worker.guests[rec["id"]]["inside"] = ["bash", "-c", 'cd "$0" && exec "$@"', d]
            ref = f"{rec['id']}@1"
            r, err = worker.handle("exec", ["exec", ref, "echo out; echo err >&2; [[ -d . ]] && exit 4"], cells)
            self.assertEqual((err, r["exit_code"], sorted(r["output"].split())), (None, 4, ["err", "out"]))

            blob = secrets.token_bytes(CHUNK + 7)
            digest = hashlib.sha256(blob).hexdigest()

            def put(offset, name="blob.bin"):
                part = base64.b64encode(blob[offset : offset + CHUNK]).decode()
                return worker.handle("put", ["put", ref, name, str(offset), str(len(blob)), digest, part], cells)

            self.assertEqual(put(CHUNK)[1], "invalid guest request")
            self.assertEqual(put(0), ({"id": rec["id"], "offset": CHUNK, "complete": False}, None))
            self.assertEqual(put(0)[1], "invalid guest request")
            self.assertFalse((Path(d) / "blob.bin").exists())
            self.assertEqual(put(CHUNK), ({"id": rec["id"], "offset": len(blob), "complete": True}, None))
            self.assertEqual(sorted(p.name for p in Path(d).iterdir()), ["blob.bin"])
            self.assertEqual((Path(d) / "blob.bin").read_bytes(), blob)
            self.assertEqual(put(0)[1], "invalid guest request")
            self.assertEqual(put(0, "../x")[1], "invalid guest request")

            head, err = worker.handle("get", ["get", ref, "blob.bin", "0"], cells)
            self.assertEqual((err, head["size"], head["sha256"]), (None, len(blob), digest))
            tail, err = worker.handle("get", ["get", ref, "blob.bin", str(CHUNK)], cells)
            self.assertIsNone(tail["sha256"])
            self.assertEqual(base64.b64decode(head["data"]) + base64.b64decode(tail["data"]), blob)
            self.assertEqual(worker.handle("get", ["get", ref, "absent", "0"], cells)[1], "artifact unavailable")
            self.assertEqual(
                [t[2:] for t in worker.transfers],
                [(CHUNK, 7), (0, CHUNK), (0, CHUNK), (CHUNK, 7), (0, CHUNK), (0, CHUNK), (CHUNK, 7)],
            )
            deleted, err = worker.handle("delete", ["delete", ref], cells)
            self.assertTrue(err is None and deleted["disk_removed"] and not worker.guests)


    def test_prepare_compute_standalone_and_durable(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            env = {}
            accounts = {"alice": {"kind": "user", "role": "manager", "quota": 1}}
            provisioned = []
            task_worker = prepare_compute(
                tmp, env, accounts, provisioned.append, durable=False
            )
            self.assertEqual(task_worker, "compute-task")
            self.assertEqual(accounts["compute-one"], {"kind": "service", "role": "runner", "quota": 2})
            self.assertEqual(accounts["compute-two"], {"kind": "service", "role": "runner", "quota": 2})
            self.assertEqual(accounts["compute-task"], {"kind": "service", "role": "runner", "quota": 1})
            self.assert_network_runner(accounts, grant_owners={"compute-owner"})
            grants = json.loads(Path(env["CELLS_TASK_GRANTS"]).read_text())
            self.assertEqual(len(grants), 1)
            plan = grants[0]["plan"]
            manifest = {
                k: plan[k] for k in ("revision", "sha256", "runner", "steps", "artifacts")
            }
            expected_digest = hashlib.sha256(
                json.dumps(manifest, separators=(",", ":")).encode()
            ).hexdigest()
            self.assertEqual(plan["plan_sha256"], expected_digest)

        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            env = {"CELLS_TASK_GRANTS": "/existing/grants.json"}
            accounts = {"builder": {"kind": "service", "role": "runner", "quota": 1}}
            task_worker = prepare_compute(
                tmp, env, accounts, lambda _: None, durable=True
            )
            self.assertEqual(task_worker, "builder")
            self.assertEqual(env["CELLS_TASK_GRANTS"], "/existing/grants.json")
            self.assertNotIn("compute-task", accounts)
            self.assert_network_runner(accounts, grant_owners=set())

    def assert_network_runner(self, accounts, *, grant_owners):
        # One extra dedicated runner opts in; its member is new and passive.
        self.assertEqual(
            accounts[NET_RUNNER],
            {"kind": "service", "role": "runner", "quota": 2,
             "compute_owner": NET_OWNER, "compute_network": "internet"},
        )
        self.assertEqual(accounts[NET_OWNER], {"kind": "user", "role": "member", "quota": 0})
        self.assertNotEqual(NET_OWNER, NET_RUNNER)
        self.assertNotIn(NET_OWNER, grant_owners)
        # RC25: an offline peer shares the owner, giving a second project namespace.
        self.assertEqual(
            accounts[PEER_RUNNER],
            {"kind": "service", "role": "runner", "quota": 2, "compute_owner": NET_OWNER},
        )
        # RC26: a third runner of the same member opts into project networking only.
        self.assertEqual(
            accounts[PROJECT_RUNNER],
            {"kind": "service", "role": "runner", "quota": 3,
             "compute_owner": NET_OWNER, "compute_network": "project"},
        )
        self.assertEqual(len({NET_RUNNER, PEER_RUNNER, PROJECT_RUNNER, NET_OWNER}), 4)
        linked = sorted(n for n, a in accounts.items() if a.get("compute_owner") == NET_OWNER)
        self.assertEqual(linked, sorted([NET_RUNNER, PEER_RUNNER, PROJECT_RUNNER]))
        opted = {n: a["compute_network"] for n, a in accounts.items() if "compute_network" in a}
        self.assertEqual(opted, {NET_RUNNER: "internet", PROJECT_RUNNER: "project"})
        for name in ("compute-one", "compute-two"):
            self.assertNotIn("compute_network", accounts[name])
            self.assertNotEqual(accounts[name].get("compute_owner"), NET_OWNER)

    def test_worker_records_every_op(self):
        worker = ComputeWorker()
        cells = {}
        rec, _ = worker.handle("run", ["run", "sandbox-555555555555", "--ttl", "300"], cells)
        worker.handle("status", ["status", rec["id"]], cells)
        worker.handle("exec", ["exec", f"{rec['id']}@1", "true"], cells)
        worker.handle("delete", ["delete", f"{rec['id']}@1"], cells)
        self.assertEqual(worker.ops, ["run", "status", "exec", "delete"])

    def test_project_tools_and_inventory_shape(self):
        self.assertEqual(len(EXPECTED_TOOLS), 22)
        self.assertLessEqual({"list_projects", "set_project", "connect_project", "disconnect_project"},
                             EXPECTED_TOOLS)
        self.assertEqual(PROJECT_VERBS, ("project-set", "project-delete"))
        a, b = ("c-" + secrets.token_hex(16) for _ in range(2))
        args = _project_args("web", 2, {"api": a, "db": b})
        self.assertRegex(args.pop("request_id"), r"^[0-9a-f]{32}$")
        self.assertEqual(args, {"name": "web", "revision": 2, "delete": False,
                                "members": [{"name": "api", "cell_id": a}, {"name": "db", "cell_id": b}]})
        self.assertEqual(_project_args("x", 1, delete=True, key="k")["members"], [])
        self.assertEqual(_project_args("x", 1, key="k")["request_id"], "k")

        inventory = {"projects": [
            {"name": "web", "revision": 3, "members": [{"name": "api", "cell_id": a}]},
            {"name": "db", "revision": 1, "members": []},
        ]}
        self.assertEqual(_projects(inventory), {"web": (3, {"api": a}), "db": (1, {})})
        self.assertEqual(_projects({"projects": []}), {})

        def project(**over):
            return dict({"name": "web", "revision": 1, "members": []}, **over)

        for bad in (
            {},
            {"projects": [], "extra": 1},
            {"projects": {}},
            {"projects": [project(), project()]},
            {"projects": [project(name="Web")]},
            {"projects": [project(name="web-")]},
            {"projects": [project(name="w" * 32)]},
            {"projects": [project(revision=0)]},
            {"projects": [project(revision=True)]},
            {"projects": [project(revision=2**53)]},
            {"projects": [project(revision="1")]},
            {"projects": [project(retired=False)]},
            {"projects": [project(members=[{"name": "api", "cell_id": "c-x"}])]},
            {"projects": [project(members=[{"name": "api", "cell_id": a, "x": 1}])]},
            {"projects": [project(members=[{"name": "api", "cell_id": a}, {"name": "api", "cell_id": b}])]},
            {"projects": [project(members=[{"name": "api", "cell_id": a}]),
                          project(name="db", members=[{"name": "db", "cell_id": a}])]},
            {"projects": [project(name=f"p{i}") for i in range(9)]},
            {"projects": [project(members=[{"name": f"m{i}", "cell_id": "c-" + secrets.token_hex(16)}
                                           for i in range(9)])]},
        ):
            with self.assertRaises(AssertionError, msg=bad):
                _projects(bad)

    def test_policy_mirrors_cells_core(self):
        self.assertTrue(_policy_valid(_sample_policy()))

        def mutate(change):
            policy = json.loads(json.dumps(_sample_policy()))
            change(policy)
            return policy

        bad = [
            lambda p: p.update(extra=1),
            lambda p: p.pop("rules"),
            lambda p: p.update(owner="Alice"),
            lambda p: p.update(runner="alice"),
            lambda p: p.update(owner="operator"),
            lambda p: p.update(runner="r" * 33),
            lambda p: p.update(issued_at=0),
            lambda p: p.update(issued_at=True),
            lambda p: p.update(expires_at=p["issued_at"]),
            lambda p: p.update(expires_at=p["issued_at"] + 301),
            lambda p: p.update(expires_at=-1),
            lambda p: p["project"].update(revision=0),
            lambda p: p["project"].update(name="Store"),
            lambda p: p["project"].update(retired=False),
            lambda p: p["endpoints"].pop(),
            lambda p: p["endpoints"].append(dict(p["endpoints"][0])),
            lambda p: p["endpoints"][0].update(host="Worker"),
            lambda p: p["endpoints"][0].update(generation=0),
            lambda p: p["endpoints"][0].update(expires_at=p["expires_at"] - 1),
            lambda p: p["endpoints"][0].update(cell_id="c-" + "f" * 32),
            lambda p: p["endpoints"][0].update(port=1),
            lambda p: p["endpoints"][1].update(cell_id=p["endpoints"][0]["cell_id"]),
            # Two members whose derived guest aliases collide.
            lambda p: (p["project"]["members"][2].update(cell_id="c-" + "1" * 26 + "000001"),
                       p["endpoints"][2].update(cell_id="c-" + "1" * 26 + "000001")),
            lambda p: p.update(rules=[]),
            lambda p: p.update(rules=[_rule("web", "api", 8000)] * 2),
            lambda p: p.update(rules=[_rule("web", "web", 8000)]),
            lambda p: p.update(rules=[_rule("web", "cache", 8000)]),
            lambda p: p.update(rules=[_rule("web", "api", 1023)]),
            lambda p: p.update(rules=[_rule("web", "api", 3128)]),
            lambda p: p.update(rules=[_rule("web", "api", 65536)]),
            lambda p: p.update(rules=[_rule("web", "api", True)]),
            lambda p: p.update(rules=[dict(_rule("web", "api", 8000), x=1)]),
            lambda p: p.update(rules=[_rule("web", "api", 1024 + i) for i in range(MAX_RULES + 1)]),
        ]
        for change in bad:
            self.assertFalse(_policy_valid(mutate(change)), change)
        # Boundaries that cells-core accepts.
        for change in (
            lambda p: p.update(expires_at=p["issued_at"] + 300),
            lambda p: p.update(rules=[_rule("web", "api", 1024 + i) for i in range(MAX_RULES)]),
            lambda p: p["endpoints"].reverse(),
            lambda p: p["project"]["members"].reverse(),
            lambda p: p.update(owner="o" * 32),
        ):
            self.assertTrue(_policy_valid(mutate(change)), change)

    def test_worker_project_open_close(self):
        worker = ComputeWorker()
        cells = {}

        def run(network="project", image="ubuntu:24.04"):
            return worker.handle("run", ["run", "sandbox-" + secrets.token_hex(6), "--ttl", "300",
                                         "--image", image, "--network", network], cells)

        self.assertEqual(run(image="busybox"), (None, "launch policy rejected"))
        guests = {}
        for name in ("web", "api", "db"):
            rec, err = run()
            self.assertIsNone(err)
            self.assertEqual(rec["network"], "project")
            guests[name] = rec
        plain, _ = run("none")
        probe, _ = worker.handle("exec", ["exec", f"{guests['web']['id']}@1", "network-probe"], cells)
        self.assertEqual(probe["output"], "project\n")
        status, err = worker.handle("status", ["status", f"{guests['api']['id']}@1"], cells)
        self.assertEqual((err, status["id"]), (None, guests["api"]["id"]))

        def policy(members=None, **over):
            now = int(time.time())
            members = members or guests
            value = {
                "owner": NET_OWNER, "runner": PROJECT_RUNNER, "issued_at": now, "expires_at": now + 60,
                "project": {"name": "app", "revision": 1,
                            "members": [{"name": n, "cell_id": r["id"]} for n, r in members.items()]},
                "endpoints": [{"cell_id": r["id"], "host": WORKER_HOST, "generation": r["generation"],
                               "expires_at": r["expires_at"]} for r in members.values()],
                "rules": [_rule("web", "api", 8000), _rule("api", "db", 5432)],
            }
            value.update(over)
            return value

        def open_(key, value):
            return worker.handle("project-open", ["project-open", key, json.dumps(value)], cells)

        key = secrets.token_hex(16)
        self.assertTrue(_policy_valid(policy()))
        stale = policy()
        stale["endpoints"][0]["generation"] = 2
        elsewhere = policy()
        elsewhere["endpoints"][1]["host"] = "worker-b"
        now = int(time.time())
        for bad_key, value, err in (
            ("A" * 32, policy(), "invalid project request"),
            ("a" * 31, policy(), "invalid project request"),
            (key, dict(policy(), extra=1), "invalid project policy"),
            (key, policy(issued_at=now - 120, expires_at=now - 60), "invalid project policy"),
            (key, policy(issued_at=now + 60, expires_at=now + 120), "invalid project policy"),
            (key, policy(expires_at=now + 301), "invalid project policy"),
            (key, policy(rules=[_rule("web", "web", 8000)]), "invalid project policy"),
            (key, stale, "stale project endpoint"),
            (key, elsewhere, "stale project endpoint"),
            (key, policy(dict(guests, plain=plain), rules=[_rule("web", "plain", 8000)]),
             "stale project endpoint"),
        ):
            self.assertEqual(open_(bad_key, value), (None, err), value)
        self.assertEqual(worker.handle("project-open", ["project-open", key, "{"], cells),
                         (None, "invalid project policy"))
        self.assertEqual(worker.handle("project-open", ["project-open", key], cells),
                         (None, "invalid project request"))
        self.assertFalse(worker.connections)

        self.assertEqual(open_(key, policy()), ({"key": key, "active": True}, None))
        self.assertTrue(KEY_RE.match(key) and worker.connections[key]["active"])
        self.assertEqual(open_(key, policy())[1], "project connection key already used")
        self.assertEqual(open_(secrets.token_hex(16), policy())[1], "project connection already active")
        close = ["project-close", key]
        self.assertEqual(worker.handle("project-close", ["project-close", secrets.token_hex(16)], cells)[1],
                         "project connection not active")
        self.assertEqual(worker.handle("project-close", close + ["x"], cells)[1], "project connection not active")
        self.assertEqual(worker.handle("project-close", close, cells), ({"key": key, "active": False}, None))
        self.assertEqual(worker.handle("project-close", close, cells)[1], "project connection not active")
        # The open key is never reused; a new key may open once the old one is closed.
        self.assertEqual(open_(key, policy())[1], "project connection key already used")
        again = secrets.token_hex(16)
        self.assertEqual(open_(again, policy()), ({"key": again, "active": True}, None))
        self.assertEqual(worker.handle("project-close", ["project-close", again], cells)[0]["active"], False)
        self.assertEqual(
            [c[0] for c in worker.project_calls].count("project-open"), 17)
        self.assertEqual(worker.project_calls[-1], ("project-close", again))
        # A stopped member is not a live endpoint.
        worker.handle("stop", ["stop", f"{guests['db']['id']}@1"], cells)
        self.assertEqual(open_(secrets.token_hex(16), policy())[1], "stale project endpoint")
        self.assertEqual(worker.handle("project-close", ["project-close", 7], cells)[1], "invalid project request")

        # A real fixture container never gets the project network.
        guest = GuestComputeWorker(["false"], "unused", None)
        self.assertEqual(
            ComputeWorker._run(guest, ["run", "sandbox-666666666666", "--image", "ubuntu:24.04",
                                       "--ttl", "300", "--network", "project"], {}),
            (None, "launch policy rejected"),
        )

    def test_connection_arguments_and_reply_shape(self):
        rules = [_rule("web", "api", 8000), _rule("api", "db", 5432)]
        args = _connect_args("app", 1, rules)
        self.assertRegex(args.pop("request_id"), r"^[0-9a-f]{32}$")
        self.assertEqual(args, {"name": "app", "revision": 1, "seconds": 60, "rules": rules})
        self.assertIsNot(args["rules"][0], rules[0])
        self.assertEqual(_connect_args("app", 2, [], 5, key="k")["request_id"], "k")
        args = _disconnect_args("app", 3)
        self.assertRegex(args.pop("request_id"), r"^[0-9a-f]{32}$")
        self.assertEqual(args, {"name": "app", "revision": 3})

        expires = int(time.time()) + 60
        reply = {"name": "app", "revision": 1, "expires_at": expires, "rules": rules[::-1]}
        self.assertEqual(_connection(reply, "app", 1, rules, 60), reply)
        closed = {"name": "app", "revision": 1, "expires_at": 0, "rules": []}
        self.assertEqual(_connection(closed, "app", 1), closed)
        for bad, kwargs in (
            (dict(reply, extra=1), {}),
            (dict(reply, revision=2), {}),
            (dict(reply, revision=True), {}),
            (dict(reply, name="web"), {}),
            (dict(reply, expires_at=60), {}),  # A duration, not an absolute time.
            (dict(reply, expires_at=expires + 3600), {}),
            (dict(reply, expires_at=float(expires)), {}),
            (dict(reply, rules=rules[:1]), {}),
            (dict(reply, rules=[dict(rules[0], host="worker"), rules[1]]), {}),
            ({k: v for k, v in reply.items() if k != "rules"}, {}),
            (closed, {"rules": rules, "seconds": 60}),
            (dict(closed, expires_at=expires), {"rules": None}),
            (dict(closed, rules=rules), {"rules": None}),
        ):
            kwargs = {"rules": rules, "seconds": 60, **kwargs}
            with self.assertRaises(AssertionError, msg=bad):
                _connection(bad, "app", 1, **kwargs)

    def test_hybrid_idempotency_header(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            log = tmp / "argv.json"
            fake = tmp / "curl"
            fake.write_text(
                "#!/usr/bin/env python3\nimport json, sys\n"
                f"open({str(log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
                "sys.stdout.write('{\"ok\": true}\\n201')\n"
            )
            os.chmod(fake, 0o700)
            body = {"name": "web"}
            self.assertEqual(_hybrid(fake, tmp, "127.0.0.1:1", "r", "GET", "/v1/me"), (201, {"ok": True}))
            _hybrid(fake, tmp, "127.0.0.1:1", "r", "POST", "/p", body)
            _hybrid(fake, tmp, "127.0.0.1:1", "r", "POST", "/p", body, "f" * 32)
            _hybrid(fake, tmp, "127.0.0.1:1", "r", "POST", "/p", body, idempotency=False)
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            headers = [[a for a in c if a.startswith("Idempotency-Key")] for c in calls]
            self.assertEqual(headers[0], [])
            self.assertRegex(headers[1][0], r"^Idempotency-Key: [0-9a-f]{32}$")
            self.assertEqual(headers[2], ["Idempotency-Key: " + "f" * 32])
            self.assertEqual(headers[3], [])
            self.assertNotIn("--json", calls[0])
            for c in calls[1:]:
                self.assertEqual(c[c.index("--json") + 1], json.dumps(body))
                self.assertEqual(c[c.index("-X") + 1], "POST")


if __name__ == "__main__":
    unittest.main()
