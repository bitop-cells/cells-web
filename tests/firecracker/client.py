"""One bounded serial connection to a disposable, memory-only test machine."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import subprocess
import time

from .prepare import verify


def _exact(pipe, size, deadline):
    data = bytearray()
    while len(data) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([pipe], [], [], remaining)[0]:
            raise TimeoutError("test host reply timed out")
        chunk = os.read(pipe.fileno(), size - len(data))
        if not chunk:
            raise EOFError("test guest exited")
        data.extend(chunk)
    return data


def exchange(proc, args, timeout=6):
    deadline = time.monotonic() + timeout
    if args:
        packet = json.dumps(args, separators=(",", ":")).encode()
        assert len(packet) <= 8192
        proc.stdin.write(len(packet).to_bytes(4, "big") + packet)
        proc.stdin.flush()
    size = int.from_bytes(_exact(proc.stdout, 4, deadline), "big")
    assert 0 < size <= 98304
    return json.loads(_exact(proc.stdout, size, deadline))


@contextmanager
def machine(lab, *, forward=False, lifecycle=False, development=False):
    if development and not lifecycle:
        raise ValueError("development requires the isolated managed host")
    if forward and lifecycle:
        raise ValueError("the lifecycle fixture cannot attach a network")
    lab = Path(lab).resolve(strict=True)
    verify(lab, development=development)
    command = [lab / "runner", lab / "boot/vmlinux", lab / "lab.cpio"]
    if forward:
        command.append("--forward")
    if lifecycle:
        command.append("--lifecycle")
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          env={}, cwd="/") as proc:
        try:
            if exchange(proc, [], 10) != "ready":
                raise RuntimeError("Firecracker test host did not start")
            yield proc
            if exchange(proc, ["exit"]) != "finished" or proc.wait(timeout=6):
                raise RuntimeError("Firecracker test host did not stop")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
