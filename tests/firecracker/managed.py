"""Forward ordinary runner commands into the isolated ARM64 lifecycle lab."""

import time

from .client import exchange, machine


class ManagedWorker:
    """Forward ordinary commands unchanged and mirror confirmed transitions for list."""

    def __init__(self, cleanup, lab, *, development=False, transfers=False, volumes=False, snapshots=False,
                 secrets=False):
        self.host = cleanup.enter_context(machine(lab, lifecycle=True, development=development,
                                                  volumes=volumes, snapshots=snapshots, secrets=secrets))
        self.secrets = secrets
        self.volumes = volumes
        self.development = development
        self.allow_transfers = development or transfers
        self.record = None
        self.launches = 0

    def handle(self, op, args, cells):
        # The multi-call process launcher uploads its supervisor script.
        assert (op in {"run", "status", "exec", "stop", "start", "delete"}
                or self.volumes and op == "volume-v1"
                or self.secrets and op == "secret-check-v1"
                or self.allow_transfers and op in {"put", "get"}), op
        assert args[0] == op and "member-v1" not in args
        if op == "run":
            self.launches += 1
        started = time.monotonic()
        reply = exchange(self.host, args, timeout=35)
        if op in {"run", "stop", "start", "delete"}:
            print(f"ARM64 supervisor {op} in {time.monotonic() - started:.1f}s")
        if "error" in reply:
            return None, "supervisor refused request"
        if op in {"run", "stop", "start"}:
            assert reply["image"] == "ubuntu:24.04" and reply["network"] == "none"
            cells[reply["id"]] = self.record = reply
        elif op == "delete":
            assert reply["id"] == self.record["id"] and reply["state"] == "deleted"
            assert reply["disk_removed"] is True and reply["unit_removed"] is True
            del cells[reply["id"]]
            self.record = None
        return reply, None
