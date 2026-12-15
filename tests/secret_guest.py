"""Supervisor and private pipe, without a controller to mask refusals."""
import hashlib
import json
import time

from firecracker.client import exchange, machine

POLICY = dict(version=1, runner="compute-one", owner="compute-owner", host="worker",
              workload="verify-synthetic-v1")
VERSION = "secret-check-v1"
SPEC = ["--image", "ubuntu", "--class", "nano", "--ttl", "300",
        "--network", "none", "--arch", "arm64"]


def verify_pipe(lab):
    def encoded(value):
        return json.dumps(value, separators=(",", ":"))

    with machine(lab, lifecycle=True, secrets=True) as host:
        def expect(args, wanted):
            result = exchange(host, args, timeout=12)
            if json.dumps(result, sort_keys=True) != json.dumps(wanted, sort_keys=True):
                raise AssertionError("unexpected verification result")

        def refused(*args):
            expect(list(args), {"error": "supervisor refused action"})

        launch, approval_id, request = "a" * 32, "b" * 32, "d" * 32
        name = "sandbox-" + launch[:12]
        cell = exchange(host, ["run", name, *SPEC], timeout=35)
        target = cell["id"] + "@1"
        try:
            assert cell["generation"] == 1 and cell["state"] == "running" and cell["network"] == "none"
            approval = dict(approval_id=approval_id, runner=POLICY["runner"], workload=POLICY["workload"],
                            cell_id=cell["id"], generation=1, expires_at=cell["expires_at"],
                            valid_until=int(time.time()) + 45)
            refused("put", target, "sample", "0", "1", hashlib.sha256(b"x").hexdigest(), "eA==")
            refused("get", target, "sample", "0")
            refused("exec", target, "true")
            for change in ({"generation": 2}, {"expires_at": cell["expires_at"] + 1},
                           {"valid_until": int(time.time()) - 5}, {"runner": "compute-two"},
                           {"workload": "other"}):
                refused(VERSION, "verify", encoded(POLICY), encoded({**approval, **change}), launch, request)
            refused(VERSION, "verify", encoded(dict(POLICY, owner="other")), encoded(approval), launch, request)
            refused(VERSION, "verify", encoded(POLICY), encoded(approval), "f" * 32, request)
            for mode, outcome, key in (("ready", "ready", approval_id), ("verify", "verified", request)):
                args = [VERSION, mode, encoded(POLICY), encoded(approval), launch, key]
                expect(args, dict(protocol=VERSION, policy=POLICY, approval=approval, launch=launch,
                                  request_id=key, outcome=outcome))
            refused(*args)
            refused(*args[:-1], "e" * 32)
        finally:
            try:
                stopped = exchange(host, ["stop", target], timeout=35)
                assert stopped["state"] == "stopped"
                refused("start", target)
            finally:
                removed = exchange(host, ["delete", target], timeout=12)
                assert removed["disk_removed"] is True and removed["unit_removed"] is True
                expect(["list"], [])
    print("PASS one synthetic verification, no ordinary guest actions, no replay and complete cleanup")
