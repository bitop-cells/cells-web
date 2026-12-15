"""Test the simulated worker used by the multi-Cell stack fixture."""

import base64
import contextlib
import hashlib
import io
import json
import os
import secrets
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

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
    _stream_rows,
    _streams,
    _wait_for_status,
    prepare_compute,
    verify_project_network_withdrawal,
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
    def test_wait_for_fit_retries_only_the_advisory_busy_read(self):
        from compute_fixture import _Client

        spec = {"class": "nano", "image": "ubuntu", "ttl": 300}
        busy = {"result": {"isError": True, "content": [{
            "type": "text", "text": "The preview service or quota ledger is busy. Try again later.",
        }]}}
        fit = {"result": {"structuredContent": {"decision": "fits"}}}
        deny = {"result": {"isError": True, "content": [{"type": "text", "text": "denied"}]}}
        send = mock.Mock(side_effect=[busy, fit, deny])
        client = _Client(send, None)
        with mock.patch("compute_fixture.time.sleep") as pause:
            client.wait_for_fit(spec, time.monotonic() + 1)
            with self.assertRaisesRegex(AssertionError, "preview failed"):
                client.wait_for_fit(spec, time.monotonic() + 1)
            with self.assertRaisesRegex(AssertionError, "did not register"):
                client.wait_for_fit(spec, time.monotonic() - 1)
            pause.assert_called_once()
        self.assertEqual(send.call_args_list, [
            mock.call("tools/call", {"name": "preview_cell", "arguments": spec}, i)
            for i in (3, 4, 5)
        ])

    def test_cleanup_requires_exact_id_and_confirmed_absence(self):
        import project_fixture as fixture

        cid = "a" * 64
        with mock.patch.object(fixture.sp, "run") as stop, \
             mock.patch.object(fixture.sp, "check_output") as listing:
            with self.assertRaises(ValueError):
                fixture.stop_container(["docker"], cid[:12])
            stop.assert_not_called()
            stop.return_value.returncode = 1  # --rm already collected it.
            listing.return_value = b""
            fixture.stop_container(["docker"], cid)
            self.assertEqual(listing.call_args.args[0][-1], "id=" + cid)
            listing.return_value = cid.encode()
            with mock.patch.object(fixture.time, "monotonic", side_effect=[0, 4]):
                with self.assertRaisesRegex(RuntimeError, "still present"):
                    fixture.stop_container(["docker"], cid)
            listing.side_effect = OSError("test daemon unavailable")
            with self.assertRaises(OSError):
                fixture.stop_container(["docker"], cid)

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
        self.assertEqual(len(EXPECTED_TOOLS), 24)
        self.assertLessEqual({"list_projects", "set_project", "connect_project", "disconnect_project",
                              "list_project_connections", "list_project_streams"},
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
        self.assertEqual(worker.handle("project-close", ["project-close", secrets.token_hex(16)], cells)[0]["active"], False)
        self.assertEqual(worker.handle("project-close", close + ["x"], cells)[1], "project connection not active")
        self.assertEqual(worker.handle("project-close", close, cells), ({"key": key, "active": False}, None))
        self.assertEqual(worker.handle("project-close", close, cells)[0]["active"], False)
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

    def test_worker_project_streams(self):
        worker = ComputeWorker()
        cells = {}
        now = int(time.time())
        keys, raws = [], {}
        for i in range(9):
            pair = [worker.handle("run", ["run", f"sandbox-{i:012x}", "--ttl", "300", "--network", "project"],
                                  cells)[0] for _ in range(2)]
            value = {
                "owner": NET_OWNER, "runner": PROJECT_RUNNER, "issued_at": now, "expires_at": now + 60,
                "project": {"name": f"app{i}", "revision": 1,
                            "members": [{"name": n, "cell_id": r["id"]} for n, r in zip(("web", "api"), pair)]},
                "endpoints": [{"cell_id": r["id"], "host": WORKER_HOST, "generation": 1,
                               "expires_at": r["expires_at"]} for r in pair],
                "rules": [_rule("web", "api", 8000), _rule("api", "web", 9000)],
            }
            key = secrets.token_hex(16)
            # Rust compact serialization: the digest covers these exact bytes.
            raws[key] = json.dumps(value, separators=(",", ":"))
            self.assertEqual(worker.handle("project-open", ["project-open", key, raws[key]], cells)[1], None)
            keys.append(key)
        calls = list(worker.project_calls)

        def ask(*batch):
            return worker.handle("project-streams", ["project-streams", *batch], cells)

        def sample(key, counts=(0, 0)):
            return {"key": key, "digest": hashlib.sha256(raws[key].encode()).hexdigest(), "counts": list(counts)}

        self.assertEqual(ask(keys[0]), ({"streams": [sample(keys[0])]}, None))
        self.assertRegex(ask(keys[0])[0]["streams"][0]["digest"], r"^[0-9a-f]{64}$")
        worker.stream_counts[keys[1]] = [2, 0]
        self.assertEqual(ask(*keys[:8]), ({"streams": [sample(keys[0]), sample(keys[1], (2, 0)),
                                                       *map(sample, keys[2:8])]}, None))
        for bad in ((), tuple(keys), (keys[0], keys[0]), ("A" * 32,), (keys[0], 7)):
            self.assertEqual(ask(*bad), (None, "invalid project request"), bad)
        self.assertEqual(ask(secrets.token_hex(16)), (None, "project connection not active"))
        worker.stream_fault = "error"
        self.assertEqual(ask(keys[0]), (None, "project streams unavailable"))
        worker.stream_fault = "missing"
        self.assertEqual(ask(keys[0]), ({"streams": []}, None))
        worker.stream_fault = "digest"
        self.assertNotEqual(ask(keys[0])[0]["streams"][0]["digest"], sample(keys[0])["digest"])
        worker.stream_fault = "counts"
        self.assertEqual(ask(keys[0])[0]["streams"][0]["counts"], [0, 0, 0])
        worker.stream_fault = None
        self.assertEqual(worker.handle("project-close", ["project-close", keys[0]], cells)[1], None)
        self.assertEqual(ask(keys[0]), (None, "project connection not active"))
        self.assertEqual(ask(keys[0], keys[1]), (None, "project connection not active"))
        # Read-only: recorded apart from the grant calls, no connection changed.
        self.assertEqual(worker.project_calls, calls + [("project-close", keys[0])])
        self.assertEqual(worker.ops.count("project-streams"), len(worker.stream_calls))
        self.assertEqual(worker.stream_calls[0], (keys[0],))
        self.assertTrue(all(worker.connections[k]["active"] for k in keys[1:]))

    def test_stream_listing_shape(self):
        now = int(time.time())
        held = [dict(name="hold", revision=1, rules=[_rule("web", "api", 8000), _rule("api", "web", 9000)],
                     expires_at=now + 60, state="confirmed")]
        for opens in ([0, 0], [3, 0], None):
            rows = _stream_rows(held, opens)
            self.assertEqual(_streams({"observed_at": now, "projects": rows}), rows)
            self.assertEqual([r["open"] for r in rows[0]["rules"]], opens or [None, None])
        self.assertEqual(_streams({"observed_at": now, "projects": []}), [])
        good = _stream_rows(held, [1, 2])[0]
        mixed = dict(good, rules=[dict(good["rules"][0], open=None), good["rules"][1]])
        for bad in (
            {"observed_at": now, "connections": []},
            {"observed_at": now, "projects": [dict(good, state="confirmed")]},
            {"observed_at": now, "projects": [mixed]},
            {"observed_at": now, "projects": [dict(good, rules=[dict(good["rules"][0], open=-1)])]},
            {"observed_at": now, "projects": [dict(good, rules=[dict(good["rules"][0], open=True)])]},
            {"observed_at": now, "projects": [dict(good, rules=[_rule("web", "api", 8000)])]},
        ):
            with self.assertRaises(AssertionError):
                _streams(bad)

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

    def test_wait_for_status_retries_and_times_out(self):
        attempts = []

        class FlakyClient:
            def __init__(self, fail_count):
                self.remaining = fail_count

            def call(self, tool, **args):
                attempts.append((tool, args))
                if self.remaining > 0:
                    self.remaining -= 1
                    raise AssertionError("worker unavailable")
                return {"id": args["cell_id"], "state": "running"}

        cid = "c-" + "1" * 32
        seen = _wait_for_status(FlakyClient(2), cid, timeout=5, interval=0.001, label="timed out")
        self.assertEqual(seen, {"id": cid, "state": "running"})
        self.assertEqual(len(attempts), 3)
        with self.assertRaisesRegex(AssertionError, "custom timeout"):
            _wait_for_status(FlakyClient(100), cid, timeout=0.005, interval=0.001, label="custom timeout")

    def test_worker_project_withdrawal_lifecycle(self):
        worker = ComputeWorker()
        cells = {}

        def launch(network):
            return worker.handle(
                "run",
                ["run", "sandbox-" + secrets.token_hex(6), "--ttl", "300", "--image", "ubuntu:24.04", "--network", network],
                cells,
            )

        web, err = launch("project")
        self.assertIsNone(err)
        api_cell, err = launch("project")
        self.assertIsNone(err)

        payload = b"before-withdrawal"
        digest = hashlib.sha256(payload).hexdigest()
        put_res, err = worker.handle(
            "put",
            ["put", f"{web['id']}@1", "pre.txt", "0", str(len(payload)), digest, base64.b64encode(payload).decode()],
            cells,
        )
        self.assertEqual((err, put_res["complete"]), (None, True))

        now = int(time.time())
        key = secrets.token_hex(16)
        policy = {
            "owner": NET_OWNER,
            "runner": PROJECT_RUNNER,
            "issued_at": now,
            "expires_at": now + 120,
            "project": {
                "name": "hold",
                "revision": 1,
                "members": [
                    {"name": "web", "cell_id": web["id"]},
                    {"name": "api", "cell_id": api_cell["id"]},
                ],
            },
            "endpoints": [
                {"cell_id": web["id"], "host": WORKER_HOST, "generation": 1, "expires_at": web["expires_at"]},
                {"cell_id": api_cell["id"], "host": WORKER_HOST, "generation": 1, "expires_at": api_cell["expires_at"]},
            ],
            "rules": [_rule("web", "api", 8000)],
        }
        self.assertEqual(
            worker.handle("project-open", ["project-open", key, json.dumps(policy)], cells),
            ({"key": key, "active": True}, None),
        )
        self.assertTrue(worker.connections[key]["active"])

        # Disconnect using the original key, then stop one project Cell and delete both.
        self.assertEqual(
            worker.handle("project-close", ["project-close", key], cells),
            ({"key": key, "active": False}, None),
        )
        self.assertFalse(worker.connections[key]["active"])

        stopped, err = worker.handle("stop", ["stop", f"{web['id']}@1"], cells)
        self.assertEqual((err, stopped["state"], stopped["network"], stopped["generation"]), (None, "stopped", "project", 1))
        self.assertEqual(worker.handle("exec", ["exec", f"{web['id']}@1", "network-probe"], cells)[1], "cell is not running")

        for cell in (web, api_cell):
            receipt, err = worker.handle("delete", ["delete", f"{cell['id']}@1"], cells)
            self.assertIsNone(err)
            self.assertTrue(receipt["disk_removed"] and receipt["unit_removed"])
        self.assertFalse(worker.guests or cells)

        # Post-withdrawal offline default still launches and deletes cleanly.
        plain, err = launch("none")
        self.assertEqual((err, plain["network"]), (None, "none"))
        receipt, err = worker.handle("delete", ["delete", f"{plain['id']}@1"], cells)
        self.assertTrue(err is None and receipt["disk_removed"] and not worker.guests)

    def test_verify_project_network_withdrawal_harness(self):
        for with_curl in (False, True):
            with self.subTest(with_curl=with_curl), tempfile.TemporaryDirectory() as d:
                tmp = Path(d)
                env = {}
                accounts = {"alice": {"kind": "user", "role": "manager", "quota": 1}}
                prepare_compute(tmp, env, accounts, lambda _: None, durable=False)
                roster = json.loads(json.dumps(accounts))
                worker = ComputeWorker()
                cells = {}
                owners = {}  # cell_id -> {"actor", "network", "released": bool}
                projects = {}  # (actor, owner, name) -> {"revision": int, "members": dict, "retired": bool}
                conns = {}  # wire_key -> {"actor", "owner", "name", "revision", "closed_by": str | None}
                operations = []  # {"actor", "verb", "state", "cell_id", "host"}
                used_keys = set()
                clients = []
                state = {"restarts": 0, "reconnect_failures": 0}
                hybrid_calls = []

                def record_op(actor, verb, state_val="ok", cell_id=None, host=None):
                    operations.append(
                        {"actor": actor, "verb": verb, "state": state_val, "cell_id": cell_id, "host": host}
                    )

                def sql(query):
                    q = " ".join(query.lower().split())
                    if q == f"select count(*) from operations where actor='{NET_OWNER}'":
                        return str(sum(1 for o in operations if o["actor"] == NET_OWNER))
                    if q == "select count(*) from project_connections where closed_by is null":
                        return str(sum(1 for c in conns.values() if c["closed_by"] is None))
                    if q == f"select count(*) from operations where actor='{PROJECT_RUNNER}' and verb='project-open' and state='ok'":
                        return str(sum(1 for o in operations if o["actor"] == PROJECT_RUNNER and o["verb"] == "project-open" and o["state"] == "ok"))
                    if q == f"select count(*) from operations where actor='{PROJECT_RUNNER}' and verb='project-close' and state='ok'":
                        return str(sum(1 for o in operations if o["actor"] == PROJECT_RUNNER and o["verb"] == "project-close" and o["state"] == "ok"))
                    if q == "select count(*) from operations":
                        return str(len(operations))
                    if q == "select count(*) from operations where verb in ('project-open','project-close') and state<>'ok'":
                        return str(sum(1 for o in operations if o["verb"] in ("project-open", "project-close") and o["state"] != "ok"))
                    if q in (
                        "select count(*) from operations where verb in ('project-open','project-close') and (cell_id is not null or host is not null)",
                        "select count(*) from activity where verb in ('project-open','project-close') and (cell_id is not null or host is not null)",
                    ):
                        return str(
                            sum(
                                1
                                for o in operations
                                if o["verb"] in ("project-open", "project-close")
                                and (o["cell_id"] is not None or o["host"] is not None)
                            )
                        )
                    if q == "select count(*) from assignments":
                        return str(len(cells))
                    if q == "select count(*) from ownership where released_at is null":
                        return str(sum(1 for o in owners.values() if not o["released"]))
                    raise AssertionError(f"unexpected SQL query: {query}")

                def active_conn(actor, owner, name, revision=None):
                    for key, c in conns.items():
                        if (
                            c["actor"] == actor
                            and c["owner"] == owner
                            and c["name"] == name
                            and c["closed_by"] is None
                            and (revision is None or c["revision"] == revision)
                        ):
                            return key, c
                    return None, None

                def listing(actor):
                    now = int(time.time())
                    rows = sorted(
                        (dict(name=c["name"], revision=c["revision"], rules=c["rules"],
                              expires_at=c["expires_at"], state="confirmed")
                         for c in conns.values()
                         if c["actor"] == actor and c["closed_by"] is None and c["expires_at"] > now),
                        key=lambda r: r["name"],
                    )
                    return {"observed_at": now, "connections": rows}

                def streams(actor):
                    """The controller rule: sample only with live project approval."""
                    now = int(time.time())
                    live = sorted(
                        ((k, c) for k, c in conns.items()
                         if c["actor"] == actor and c["closed_by"] is None and c["expires_at"] > now),
                        key=lambda kc: kc[1]["name"],
                    )
                    samples = {}
                    if live and roster[actor].get("compute_network") == "project":
                        for at in range(0, len(live), 8):
                            reply, err = worker.handle(
                                "project-streams", ["project-streams", *(k for k, _ in live[at:at + 8])], cells)
                            if err is None:
                                samples.update((s["key"], s) for s in reply["streams"])
                    rows = []
                    for key, c in live:
                        s = samples.get(key)
                        ok = (
                            s is not None
                            and s["digest"] == hashlib.sha256(c["raw"].encode()).hexdigest()
                            and len(s["counts"]) == len(c["rules"])
                        )
                        rows.append(dict(
                            name=c["name"], revision=c["revision"], expires_at=c["expires_at"],
                            rules=[dict(r, open=s["counts"][i] if ok else None) for i, r in enumerate(c["rules"])],
                        ))
                    return {"observed_at": now, "projects": rows}

                def restart_controller(change):
                    state["restarts"] += 1
                    change(roster)
                    state["reconnect_failures"] = 1

                class FakeProc:
                    def __init__(self):
                        self.closed = False
                        self.stdin = self

                    def close(self):
                        self.closed = True

                    def wait(self, timeout=5):
                        assert self.closed
                        return 0

                def err_reply(num, message):
                    return {"id": num, "result": {"isError": True, "content": [{"type": "text", "text": message}]}}

                def ok_reply(num, payload):
                    return {"id": num, "result": {"isError": False, "structuredContent": payload}}

                def open_mcp(*, compute, principal):
                    self.assertTrue(compute.is_dir())
                    proc = FakeProc()
                    clients.append(proc)

                    def send(method, params, number=None):
                        if method != "tools/call":
                            raise AssertionError(method)
                        tool, args = params["name"], params["arguments"]
                        acct = roster[principal]
                        owner = acct.get("compute_owner")
                        net_ok = acct.get("compute_network")

                        if tool == "list_cells":
                            rows = [
                                {"id": cid, "name": cells[cid]["name"]}
                                for cid, o in owners.items()
                                if o["actor"] == principal and not o["released"] and cid in cells
                            ]
                            return ok_reply(number, {"cells": rows})

                        if tool == "create_cell":
                            req = args["request_id"]
                            if req in used_keys:
                                return err_reply(number, "duplicate")
                            net = args.get("network")
                            if net == "project":
                                if net_ok != "project" or not owner:
                                    return err_reply(number, "project network disabled")
                                wire_net = "project"
                            elif net in (None, "isolated"):
                                wire_net = "none"
                            else:
                                return err_reply(number, "unsupported network")
                            active_count = sum(1 for o in owners.values() if o["actor"] == principal and not o["released"])
                            if active_count >= acct["quota"]:
                                return err_reply(number, "quota exceeded")
                            rec, err = worker.handle(
                                "run",
                                ["run", "sandbox-" + req[:12], "--ttl", str(args["ttl"]), "--image", "ubuntu:24.04", "--network", wire_net],
                                cells,
                            )
                            if err:
                                return err_reply(number, err)
                            used_keys.add(req)
                            owners[rec["id"]] = {"actor": principal, "network": wire_net, "released": False}
                            record_op(principal, "run", cell_id=rec["id"], host=WORKER_HOST)
                            return ok_reply(number, rec)

                        if tool == "sandbox_status":
                            if state["reconnect_failures"] > 0:
                                state["reconnect_failures"] -= 1
                                return err_reply(number, "worker unavailable")
                            cid = args["cell_id"]
                            own = owners.get(cid)
                            if not own or own["actor"] != principal or own["released"]:
                                return err_reply(number, "denied")
                            rec, err = worker.handle("status", ["status", cid], cells)
                            return err_reply(number, err) if err else ok_reply(number, rec)

                        if tool in ("exec_cell", "upload_file", "download_file"):
                            cid = args["cell_id"]
                            own = owners.get(cid)
                            if not own or own["actor"] != principal or own["released"]:
                                return err_reply(number, "denied")
                            if own["network"] == "project" and net_ok != "project":
                                return err_reply(number, "project approval withdrawn")
                            if tool == "exec_cell":
                                res, err = worker.handle("exec", ["exec", f"{cid}@{args['generation']}", args["command"]], cells)
                                if err:
                                    return err_reply(number, err)
                                record_op(principal, "exec", cell_id=cid, host=WORKER_HOST)
                                return ok_reply(number, {"exit_code": res["exit_code"], "truncated": False, "untrusted_output": res["output"]})
                            if tool == "upload_file":
                                raw = args["data"].encode()
                                digest = hashlib.sha256(raw).hexdigest()
                                _, err = worker.handle(
                                    "put",
                                    ["put", f"{cid}@{args['generation']}", args["name"], "0", str(len(raw)), digest, base64.b64encode(raw).decode()],
                                    cells,
                                )
                                if err:
                                    return err_reply(number, err)
                                record_op(principal, "put", cell_id=cid, host=WORKER_HOST)
                                return ok_reply(number, {"bytes": len(raw), "sha256": digest})
                            res, err = worker.handle("get", ["get", f"{cid}@{args['generation']}", args["name"], "0"], cells)
                            if err:
                                return err_reply(number, err)
                            record_op(principal, "get", cell_id=cid, host=WORKER_HOST)
                            return ok_reply(number, {"untrusted_text": base64.b64decode(res["data"]).decode(), "sha256": res["sha256"]})

                        if tool == "stop_cell":
                            cid = args["cell_id"]
                            own = owners.get(cid)
                            if not own or own["actor"] != principal or own["released"]:
                                return err_reply(number, "denied")
                            rec, err = worker.handle("stop", ["stop", f"{cid}@{args['generation']}"], cells)
                            if err:
                                return err_reply(number, err)
                            record_op(principal, "stop", cell_id=cid, host=WORKER_HOST)
                            return ok_reply(number, rec)

                        if tool == "start_cell":
                            cid = args["cell_id"]
                            own = owners.get(cid)
                            if not own or own["actor"] != principal or own["released"]:
                                return err_reply(number, "denied")
                            if own["network"] == "project" and net_ok != "project":
                                return err_reply(number, "project approval withdrawn")
                            rec, err = worker.handle("start", ["start", f"{cid}@{args['generation']}"], cells)
                            if err:
                                return err_reply(number, err)
                            record_op(principal, "start", cell_id=cid, host=WORKER_HOST)
                            return ok_reply(number, rec)

                        if tool == "delete_cell":
                            cid = args["cell_id"]
                            own = owners.get(cid)
                            if not own or own["actor"] != principal or own["released"]:
                                return err_reply(number, "denied")
                            rec, err = worker.handle("delete", ["delete", f"{cid}@{args['generation']}"], cells)
                            if err:
                                return err_reply(number, err)
                            own["released"] = True
                            record_op(principal, "delete", cell_id=cid, host=WORKER_HOST)
                            return ok_reply(
                                number,
                                {"cell_id": cid, "disk_removed": rec["disk_removed"], "unit_removed": rec["unit_removed"]},
                            )

                        if tool == "list_projects":
                            if not owner:
                                return err_reply(number, "unlinked")
                            out = [
                                {
                                    "name": name,
                                    "revision": p["revision"],
                                    "members": [
                                        {"name": m, "cell_id": cid}
                                        for m, cid in p["members"].items()
                                        if cid in cells and not owners[cid]["released"]
                                    ],
                                }
                                for (a, o, name), p in projects.items()
                                if a == principal and o == owner and not p["retired"]
                            ]
                            return ok_reply(number, {"projects": out})

                        if tool == "set_project":
                            if not owner:
                                return err_reply(number, "unlinked")
                            name = args["name"]
                            if active_conn(principal, owner, name)[0] is not None:
                                return err_reply(number, "project held")
                            key = (principal, owner, name)
                            cur = projects.get(key)
                            if args["delete"]:
                                if not cur or cur["retired"] or cur["revision"] != args["revision"]:
                                    return err_reply(number, "conflict")
                                cur["retired"] = True
                                cur["revision"] += 1
                                cur["members"] = {}
                                record_op(principal, "project-delete")
                            else:
                                if args["revision"] == 0:
                                    if cur and not cur["retired"]:
                                        return err_reply(number, "exists")
                                    rev = (cur["revision"] + 1) if cur else 1
                                    projects[key] = {
                                        "revision": rev,
                                        "members": {m["name"]: m["cell_id"] for m in args["members"]},
                                        "retired": False,
                                    }
                                else:
                                    if not cur or cur["retired"] or cur["revision"] != args["revision"]:
                                        return err_reply(number, "conflict")
                                    cur["revision"] += 1
                                    cur["members"] = {m["name"]: m["cell_id"] for m in args["members"]}
                                record_op(principal, "project-set")
                            return send("tools/call", {"name": "list_projects", "arguments": {}}, number)

                        if tool == "connect_project":
                            if not owner or net_ok != "project":
                                return err_reply(number, "disabled")
                            name, rev = args["name"], args["revision"]
                            p = projects.get((principal, owner, name))
                            if not p or p["retired"] or p["revision"] != rev:
                                return err_reply(number, "conflict")
                            if active_conn(principal, owner, name)[0] is not None:
                                return err_reply(number, "already active")
                            wire_key = hashlib.sha256(
                                f"cells/compute/v1/{principal}/connections/{args['request_id']}".encode()
                            ).hexdigest()[:32]
                            if wire_key in used_keys:
                                return err_reply(number, "replayed")
                            now = int(time.time())
                            expires = now + args["seconds"]
                            policy = {
                                "owner": owner,
                                "runner": principal,
                                "issued_at": now,
                                "expires_at": expires,
                                "project": {
                                    "name": name,
                                    "revision": rev,
                                    "members": [{"name": m, "cell_id": cid} for m, cid in p["members"].items()],
                                },
                                "endpoints": [
                                    {
                                        "cell_id": cid,
                                        "host": WORKER_HOST,
                                        "generation": cells[cid]["generation"],
                                        "expires_at": cells[cid]["expires_at"],
                                    }
                                    for cid in p["members"].values()
                                ],
                                "rules": args["rules"],
                            }
                            raw = json.dumps(policy, separators=(",", ":"))
                            _, err = worker.handle("project-open", ["project-open", wire_key, raw], cells)
                            if err:
                                return err_reply(number, err)
                            used_keys.add(wire_key)
                            conns[wire_key] = {
                                "actor": principal,
                                "owner": owner,
                                "name": name,
                                "revision": rev,
                                "rules": args["rules"],
                                "expires_at": expires,
                                "raw": raw,
                                "closed_by": None,
                            }
                            record_op(principal, "project-open")
                            return ok_reply(number, {"name": name, "revision": rev, "expires_at": expires, "rules": args["rules"]})

                        if tool == "list_project_connections":
                            if args or not owner:
                                return err_reply(number, "denied")
                            return ok_reply(number, listing(principal))

                        if tool == "list_project_streams":
                            if args or not owner:
                                return err_reply(number, "denied")
                            return ok_reply(number, streams(principal))

                        if tool == "disconnect_project":
                            if not owner:
                                return err_reply(number, "unlinked")
                            name, rev = args["name"], args["revision"]
                            close_key = hashlib.sha256(
                                f"cells/compute/v1/{principal}/connections/{args['request_id']}".encode()
                            ).hexdigest()[:32]
                            if close_key in used_keys:
                                return err_reply(number, "replayed")
                            open_key, entry = active_conn(principal, owner, name, rev)
                            if open_key is None:
                                return err_reply(number, "conflict")
                            _, err = worker.handle("project-close", ["project-close", open_key], cells)
                            if err:
                                return err_reply(number, err)
                            used_keys.add(close_key)
                            entry["closed_by"] = close_key
                            record_op(principal, "project-close")
                            return ok_reply(number, {"name": name, "revision": rev, "expires_at": 0, "rules": []})

                        raise AssertionError(f"unexpected tool: {tool}")

                    return send, proc

                def fake_hybrid(curl_path, _tmp, _api, role, method, path, body=None, key=None, *, idempotency=True):
                    hybrid_calls.append((role, method, path))
                    acct = roster[role]
                    if method == "GET" and path == "/v1/me":
                        me = {"principal": role, "role": acct["role"], "kind": acct["kind"], "max_cells": acct["quota"]}
                        if acct["role"] == "runner" and acct.get("compute_owner"):
                            me["compute_projects"] = True
                        if acct.get("compute_network"):
                            me["compute_network"] = acct["compute_network"]
                        return 200, me
                    if method == "GET" and path == "/v1/compute/connections":
                        if acct["role"] != "runner" or not acct.get("compute_owner"):
                            return 403, {"error": "denied"}
                        return (400, {"error": "unexpected body"}) if body is not None else (200, listing(role))
                    if method == "GET" and path == "/v1/compute/streams":
                        if acct["role"] != "runner" or not acct.get("compute_owner"):
                            return 403, {"error": "denied"}
                        return (400, {"error": "unexpected body"}) if body is not None else (200, streams(role))
                    if method == "POST" and path == "/v1/compute/connections":
                        if acct["role"] != "runner" or not acct.get("compute_owner"):
                            return 403, {"error": "denied"}
                        if body["seconds"] > 0:
                            if acct.get("compute_network") != "project":
                                return 403, {"error": "denied"}
                            return 409, {"error": "project connection conflict"}
                        open_key, _ = active_conn(role, acct["compute_owner"], body["name"], body["revision"])
                        return (200, {}) if open_key else (409, {"error": "project connection conflict"})
                    if method == "POST" and path == "/v1/cells":
                        if body.get("network") == "project" and acct.get("compute_network") != "project":
                            return 403, {"error": "denied"}
                        return 403, {"error": "denied"}
                    if method == "POST" and path.startswith("/v1/cells/") and path.endswith("/start"):
                        cid = path.split("/")[3]
                        if owners[cid]["network"] == "project" and acct.get("compute_network") != "project":
                            return 403, {"error": "denied"}
                        return 200, cells[cid]
                    if method == "GET" and path.startswith("/v1/cells/"):
                        cid = path.split("/")[3]
                        return 200, dict(cells[cid])
                    raise AssertionError((role, method, path, body))

                stdout = io.StringIO()
                with mock.patch("compute_fixture._hybrid", side_effect=fake_hybrid), contextlib.redirect_stdout(stdout):
                    verify_project_network_withdrawal(
                        tmp,
                        "127.0.0.1:1",
                        sql,
                        open_mcp,
                        worker,
                        accounts,
                        restart_controller,
                        curl="/fake/curl" if with_curl else None,
                    )

                self.assertEqual(state["restarts"], 1)
                self.assertNotIn("compute_network", roster[PROJECT_RUNNER])
                self.assertEqual(roster[PROJECT_RUNNER]["compute_owner"], NET_OWNER)
                self.assertEqual(roster[NET_RUNNER]["compute_network"], "internet")
                self.assertEqual(accounts[PROJECT_RUNNER]["compute_network"], "project")
                self.assertTrue(clients and all(c.closed for c in clients))
                self.assertIn("PASS: RC26 project withdrawal:", stdout.getvalue())
                self.assertIn("RC32 stream counts", stdout.getvalue())
                # 7 sampled reads (0, positive, 4 faults, fresh client), each MCP plus GET with curl.
                self.assertEqual(len(worker.stream_calls), 14 if with_curl else 7)
                self.assertEqual(worker.ops.count("project-streams"), len(worker.stream_calls))
                self.assertNotIn("project-streams", {o["verb"] for o in operations})
                if with_curl:
                    self.assertIn((PROJECT_RUNNER, "POST", "/v1/compute/connections"), hybrid_calls)
                    self.assertIn(("alice", "POST", "/v1/compute/connections"), hybrid_calls)
                    self.assertIn((NET_OWNER, "POST", "/v1/compute/connections"), hybrid_calls)
                    gets = [r for r, m, p in hybrid_calls if (m, p) == ("GET", "/v1/compute/connections")]
                    self.assertEqual(gets.count(PROJECT_RUNNER), 5 * 3)  # 3 held + 2 empty reads; 1 ok + 2 refused each.
                    self.assertEqual(gets.count("alice"), 5)
                    self.assertIn("listed (MCP and GET", stdout.getvalue())
                    self.assertTrue(any(r == "alice" and p.endswith("/start") for r, _, p in hybrid_calls))
                else:
                    self.assertEqual(hybrid_calls, [])


if __name__ == "__main__":
    unittest.main()
