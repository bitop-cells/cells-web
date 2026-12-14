"""Test the simulated worker used by the multi-Cell stack fixture."""

import base64
import hashlib
import json
import secrets
import tempfile
import unittest
from pathlib import Path

from compute_fixture import CELL_ID_RE, CHUNK, ComputeWorker, GuestComputeWorker, prepare_compute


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


if __name__ == "__main__":
    unittest.main()
