"""Controlled test worker with a Linux PTY or a disposable Firecracker guest."""
import json
import os
from pathlib import Path
import secrets
import select
import subprocess
import time

from compute_fixture import ComputeWorker


def _exact(pipe, size, deadline):
    data = bytearray()
    while len(data) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([pipe], [], [], remaining)[0]:
            raise TimeoutError("terminal fixture reply timed out")
        chunk = os.read(pipe.fileno(), size - len(data))
        if not chunk:
            raise EOFError("terminal guest exited")
        data.extend(chunk)
    return data


def _exchange(proc, args, timeout=6):
    deadline = time.monotonic() + timeout
    if args:
        packet = json.dumps(args, separators=(",", ":")).encode()
        assert len(packet) <= 8192
        proc.stdin.write(len(packet).to_bytes(4, "big") + packet)
        proc.stdin.flush()
    size = int.from_bytes(_exact(proc.stdout, 4, deadline), "big")
    assert 0 < size <= 98304
    return json.loads(_exact(proc.stdout, size, deadline))


class TerminalWorker(ComputeWorker):
    def __init__(self, docker, image, cleanup, binary, *, firecracker=False):
        super().__init__()
        self.docker, self.image = docker, image
        self.binary = Path(binary).resolve(strict=True)
        self.host = None
        self.tty_calls = []
        self.lose_next = False
        self.processes = {}
        cleanup.callback(self.close)
        if firecracker:
            from firecracker.prepare import verify
            verify(self.binary)
            self.host = subprocess.Popen(
                [self.binary / "runner", self.binary / "boot/vmlinux", self.binary / "lab.cpio"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, env={}, cwd="/",
            )
            if _exchange(self.host, []) != "ready":
                raise RuntimeError("Firecracker test host did not start")
        else:
            assert self.binary.is_file() and os.access(self.binary, os.X_OK)

    def _guest(self, cid):
        if self.host:
            return self.processes[cid][0]
        if cid not in self.processes:
            name = "cells-tty-test-" + secrets.token_hex(10)
            record = self.guests[cid]["record"]
            proc = subprocess.Popen(
                self.docker + [
                    "run", "--name", name, "--rm", "--init", "--pull=never",
                    "--network=none", "--read-only", "--user=65534:65534", "--memory=512m",
                    "--pids-limit=128", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                    "--tmpfs=/work:rw,mode=1777,size=16m", "--tmpfs=/tmp:rw,size=64m",
                    "--mount", f"type=bind,src={self.binary},dst=/tty-lab,readonly",
                    "-e", f"TEST_ID={cid}", "-e", f"TEST_GENERATION={record['generation']}",
                    "-e", f"TEST_EXPIRY={record['expires_at']}", "-e", f"TEST_NAME={record['name']}",
                    "-e", f"TEST_NETWORK={record['network']}",
                    "-e", "CELLS_DISPOSABLE_PTY_TEST=1", "--entrypoint=/tty-lab", "-i",
                    self.image,
                ],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
            self.processes[cid] = proc, name
        return self.processes[cid][0]

    def _stop(self, cid):
        if cid not in self.processes:
            return
        proc, name = self.processes.pop(cid)
        proc.stdin.close()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            subprocess.run(self.docker + ["rm", "-f", name], check=True, timeout=8,
                           stdout=subprocess.DEVNULL)
            proc.wait(timeout=3)
        finally:
            proc.stdout.close()

    def close(self):
        if self.host:
            proc = self.host
            self.host = None
            try:
                if not self.processes and proc.poll() is None:
                    if _exchange(proc, ["exit"]) != "finished" or proc.wait(timeout=6):
                        raise RuntimeError("Firecracker test host did not stop")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                proc.stdin.close()
                proc.stdout.close()
            return
        for cid in list(self.processes):
            self._stop(cid)

    def _lifecycle(self, op, args, record):
        cid = record["id"]
        if op in ("run", "start"):
            assert not self.processes
            assert (record["memory_mib"], record["disk_mib"], record["vcpu"]) == (512, 1024, 1)
            command = (["run", cid, record["name"], record["network"], str(record["expires_at"])]
                       if op == "run" else ["start", args[1]])
            if _exchange(self.host, command, 35) != "booted":
                raise RuntimeError("Firecracker guest did not boot")
            self.processes[cid] = self.host, None
        elif op in ("stop", "delete"):
            if cid in self.processes:
                if _exchange(self.host, ["stop", args[1]], 8) != "halted":
                    raise RuntimeError("Firecracker guest did not halt")
                self.processes.pop(cid)
            if op == "delete" and _exchange(self.host, ["delete", args[1]]) != "removed":
                raise RuntimeError("Firecracker scratch disk survived deletion")

    def handle(self, op, args, cells):
        if op != "tty":
            value, error = super().handle(op, args, cells)
            if self.host and op in ("run", "start", "stop", "delete") and error is None:
                self._lifecycle(op, args, value)
            elif op in ("stop", "delete") and error is None:
                self._stop(args[1].split("@")[0])
            return value, error
        self.tty_calls.append(tuple(args))
        cid, generation = args[1].split("@", 1)
        record = cells.get(cid)
        if (record is None or record["state"] != "running"
                or str(record["generation"]) != generation
                or record["expires_at"] <= time.time()
                or args[2] not in {"agent-open", "agent-read", "agent-input",
                                   "agent-resize", "agent-close"}):
            return None, "invalid terminal target"
        result = _exchange(self._guest(cid), args)
        if "error" in result:
            return None, "guest rejected terminal action"
        if self.lose_next:
            self.lose_next = False
            return None, "terminal outcome unconfirmed"
        assert result["id"] == cid
        return result, None
