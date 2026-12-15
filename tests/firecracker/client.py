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


def _write(pipe, data, deadline):
    """Bound a whole serial request, including a full binary transfer chunk."""
    fd = pipe.fileno()
    blocking = os.get_blocking(fd)
    os.set_blocking(fd, False)
    try:
        pending = memoryview(data)
        while pending:
            remaining = deadline - time.monotonic()
            if (remaining <= 0 or not select.select([], [fd], [], remaining)[1]
                    or time.monotonic() >= deadline):
                raise TimeoutError("test host request timed out")
            try:
                count = os.write(fd, pending)
            except BlockingIOError:
                continue
            if count <= 0:
                raise EOFError("test guest closed the request pipe")
            pending = pending[count:]
    finally:
        os.set_blocking(fd, blocking)


def exchange(proc, args, timeout=6):
    deadline = time.monotonic() + timeout
    if args:
        packet = json.dumps(args, separators=(",", ":")).encode()
        upload = args[0] == "put" and len(args) == 7 and len(args[-1]) <= 65536
        if len(packet) > (66 * 1024 if upload else 8192):
            raise ValueError("oversized test host request")
        _write(proc.stdin, len(packet).to_bytes(4, "big") + packet, deadline)
    size = int.from_bytes(_exact(proc.stdout, 4, deadline), "big")
    assert 0 < size <= 98304
    return json.loads(_exact(proc.stdout, size, deadline))


@contextmanager
def machine(lab, *, forward=False, lifecycle=False, development=False, volumes=False,
            snapshots=False, secrets=False):
    if secrets and (not lifecycle or development or volumes or snapshots):
        raise ValueError("secrets mode requires isolated lifecycle")
    if snapshots and not volumes:
        raise ValueError("snapshot mode requires lifecycle and volumes")
    if volumes and (not lifecycle or development):
        raise ValueError("volume mode requires lifecycle without development")
    if development and not lifecycle:
        raise ValueError("development requires the isolated managed host")
    if forward and lifecycle:
        raise ValueError("the lifecycle fixture cannot attach a network")
    lab = Path(lab).resolve(strict=True)
    verify(lab, development=development, volumes=volumes, snapshots=snapshots, secrets=secrets)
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
