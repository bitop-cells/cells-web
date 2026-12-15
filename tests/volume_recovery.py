"""Exercise lease expiry and power loss on one disposable ARM64 worker."""

from dataclasses import dataclass
import json
import re
import time

from firecracker.client import exchange, machine
from volume_unmount import _REFUSED, _report, _volume


@dataclass(frozen=True)
class _Cell:
    cid: str
    name: str
    expires: int
    ttl: int

    def ref(self, generation):
        return f"{self.cid}@{generation}"

    def change(self, verb, revision, generation, request):
        return _volume(verb, str(revision), self.ref(generation), self.name,
                       str(self.expires), request)

    def check(self, reply, generation, state):
        fields = {
            "id": self.cid, "name": self.name, "image": "ubuntu:24.04",
            "network": "none", "vcpu": 1, "memory_mib": 512, "disk_mib": 1024,
            "expires_at": self.expires, "max_run_seconds": self.ttl,
            "generation": generation, "state": state,
        }
        if (not isinstance(reply, dict) or "error" in reply
                or any(type(reply.get(k)) is not type(v) or reply[k] != v
                       for k, v in fields.items())):
            raise AssertionError(f"expected generation {generation} {state}")


def _expect(host, args, expected, step, timeout=6):
    reply = exchange(host, args, timeout=timeout)
    # Compare exact JSON types without exposing the serial reply on failure.
    if json.dumps(reply, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise AssertionError(f"unexpected worker reply during {step}")


def _wait_for_expiry(host, cell, attached, started):
    # The worker owns the lease clock. Count boot time toward the deadline
    # and bound each poll and sleep by the remaining time.
    deadline = started + cell.ttl + 15

    def remaining():
        left = deadline - time.monotonic()
        if left <= 0:
            raise AssertionError("stopped Cell was not reclaimed before timeout")
        return left

    while True:
        _expect(host, ["reconcile"], {"ok": True}, "lease reconciliation",
                timeout=min(6, remaining()))
        rows = exchange(host, ["list"], timeout=min(6, remaining()))
        if rows == []:
            # The worker rounds creation time down to whole seconds.
            if time.monotonic() - started < cell.ttl - 1:
                raise AssertionError("stopped Cell disappeared before lease expiry")
            return
        if not isinstance(rows, list) or len(rows) != 1:
            raise AssertionError("unexpected inventory while awaiting lease expiry")
        cell.check(rows[0], 1, "stopped")
        _expect(host, _volume("status"), attached, "unexpired lease",
                timeout=min(6, remaining()))
        time.sleep(min(0.5, remaining()))


def verify_recovery(lab):
    """Expiry releases a clean disk. Power loss leaves it quarantined."""
    with machine(lab, lifecycle=True, volumes=True) as host:
        seen = set()

        def run_stopped(name, ttl):
            run = exchange(host, [
                "run", name, "--image", "ubuntu", "--class", "nano",
                "--ttl", str(ttl), "--network", "none", "--arch", "arm64",
            ], timeout=35)
            if not isinstance(run, dict):
                raise AssertionError("missing launch record")
            cid, expires = run.get("id"), run.get("expires_at")
            if (not isinstance(cid, str) or not re.fullmatch(r"c-[0-9a-f]{32}", cid)
                    or cid in seen):
                raise AssertionError("invalid or reused launch identity")
            if type(expires) is not int or not 0 < expires < 2**53:
                raise AssertionError("invalid launch lease")
            seen.add(cid)
            cell = _Cell(cid, name, expires, ttl)
            cell.check(run, 1, "running")
            cell.check(exchange(host, ["stop", cell.ref(1)], timeout=15), 1, "stopped")
            return cell

        def status(expected, step):
            _expect(host, _volume("status"), expected, f"volume status after {step}")

        def reject(args, unchanged, step):
            _expect(host, args, _REFUSED, step)
            status(unchanged, step)

        def delete(cell, generation):
            _expect(host, ["delete", cell.ref(generation)],
                    {"id": cell.cid, "state": "deleted",
                     "disk_removed": True, "unit_removed": True},
                    "Cell deletion", timeout=15)
            _expect(host, ["list"], [], "inventory after deletion")

        status(_report(1), "provisioning")
        started = time.monotonic()
        short = run_stopped("sandbox-aaaacccc2222", 30)
        expiry_request = "a" * 32
        attached = _report(2, short.cid, expiry_request)
        _expect(host, short.change("attach", 1, 1, expiry_request),
                attached, "short lease attach")
        status(attached, "short lease attach")
        _wait_for_expiry(host, short, attached, started)
        status(_report(3, request=expiry_request), "lease expiry")

        owner = run_stopped("sandbox-aaaacccc3333", 300)
        owner_request = "b" * 32
        attached = _report(4, owner.cid, owner_request)
        _expect(host, owner.change("attach", 3, 1, owner_request),
                attached, "second attach")
        status(attached, "second attach")
        owner.check(exchange(host, ["start", owner.ref(1)], timeout=35), 2, "running")
        dirty = _report(5, owner.cid, owner_request, clean=False)
        status(dirty, "volume boot")

        ref = owner.ref(2)
        _expect(host, ["fixture-power-loss", ref], {"lost": True}, "power loss")
        owner.check(exchange(host, ["status", ref]), 2, "stopped")
        status(dirty, "power loss")
        reject(owner.change("detach", 5, 2, "d" * 32), dirty, "dirty detach")
        reject(["start", ref], dirty, "dirty restart")
        owner.check(exchange(host, ["status", ref]), 2, "stopped")
        delete(owner, 2)
        quarantined = _report(6, request=owner_request, clean=False)
        status(quarantined, "owner deletion")

        target = run_stopped("sandbox-aaaacccc4444", 300)
        status(quarantined, "target stop")
        reject(target.change("attach", 6, 1, "c" * 32),
               quarantined, "quarantined attach")
        delete(target, 1)
        status(quarantined, "target deletion")
