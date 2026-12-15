"""One offline browser per request. Only the disposable stack owns Docker."""

import os
from pathlib import Path
import secrets
import selectors
import struct
import zlib
import socket
import subprocess
import threading
import time

# The arm64 manifest from mcr.microsoft.com/playwright:v1.60.0-noble.
IMAGE = "mcr.microsoft.com/playwright@sha256:beddddcf96f19abec078cd2f3da676f40abd460e0e734ad5eed73627ce161d33"
DRIVER = Path(__file__).with_name("renderer.cjs").read_text()
LIMIT = 256 * 1024


STRIDE = 1 + 960 * 3
SIZE = STRIDE * 540


class Refused(Exception):
    """A single failed request must not take down the listener."""


def encode(rows):
    # All structure is local. Never parse a PNG or inflate bytes from the
    # sandbox on this host. Each legal filter represents exactly one RGB row.
    if len(rows) != SIZE or any(rows[i] > 4 for i in range(0, SIZE, STRIDE)):
        raise Refused("invalid RGB rows")

    def chunk(tag, payload):
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload))
        )

    header = struct.pack(">IIBBBBB", 960, 540, 8, 2, 0, 0, 0)
    image = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )
    if len(image) > LIMIT:
        raise Refused("image too large")
    return image


def collect(cmd, env, body, seconds=6):
    deadline = time.monotonic() + seconds
    with subprocess.Popen(
        cmd,
        env=env,
        cwd="/",
        bufsize=0,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as child:
        try:
            rows = bytearray()
            with selectors.PollSelector() as poll:
                for pipe, event in (
                    (child.stdin, selectors.EVENT_WRITE),
                    (child.stdout, selectors.EVENT_READ),
                ):
                    os.set_blocking(pipe.fileno(), False)
                    poll.register(pipe, event)
                while poll.get_map():
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise Refused("renderer timeout")
                    for key, _ in poll.select(left):
                        try:
                            if key.fileobj is child.stdin:
                                n = os.write(key.fd, body)
                                body = body[n:]
                                if not body:
                                    poll.unregister(child.stdin)
                                    child.stdin.close()
                            else:
                                data = os.read(key.fd, min(65536, SIZE + 1 - len(rows)))
                                if not data:
                                    poll.unregister(child.stdout)
                                rows.extend(data)
                                if len(rows) > SIZE:
                                    raise Refused("oversized renderer reply")
                        except BlockingIOError:
                            continue
            if child.wait(timeout=max(0, deadline - time.monotonic())):
                raise Refused("render failed")
            return encode(rows)
        except (BrokenPipeError, subprocess.TimeoutExpired):
            raise Refused("interrupted renderer") from None
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=1)


def reconcile(docker, env, name, label):
    # --rm may already have removed the container. Only a full ID returned
    # for both of our random selectors may be used for forced cleanup.
    deadline = time.monotonic() + 6
    empty = 0
    while time.monotonic() < deadline:
        owned = (
            subprocess.check_output(
                [
                    *docker,
                    "ps",
                    "-aq",
                    "--no-trunc",
                    "--filter",
                    "label=" + label,
                    "--filter",
                    "name=^/" + name + "$",
                ],
                timeout=2,
                env=env,
                cwd="/",
            )
            .decode()
            .strip()
        )
        if not owned:
            empty += 1
            if empty == 2:
                return
        elif len(owned) == 64 and all(c in "abcdef0123456789" for c in owned):
            empty = 0
            subprocess.run(
                [*docker, "rm", "-f", owned],
                env=env,
                cwd="/",
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
        else:
            raise RuntimeError("ambiguous renderer container")
        time.sleep(0.15)
    raise RuntimeError("renderer cleanup unconfirmed")


def render(docker, body):
    if type(body) is not bytes or not 0 < len(body) <= 32768 or b"\0" in body:
        raise ValueError("invalid document")
    body.decode("utf-8", "strict")
    token = secrets.token_hex(16)
    name = "cells-snapshot-" + token
    label = "cells.snapshot=" + token
    env = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]}
    cmd = [
        *docker,
        "run",
        "--rm",
        "--name",
        name,
        "--label",
        label,
        "--init",
        "-i",
        "--platform=linux/arm64",
        "--pull=never",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--user=65534:65534",
        "--log-driver=none",
        "--pids-limit=100",
        "--security-opt=no-new-privileges",
        "--memory=512m",
        "--memory-swap=512m",
        "--cpus=1",
        "--env",
        "HOME=/tmp",
        "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777",
        IMAGE,
        "timeout",
        "--signal=KILL",
        "5",
        "/usr/bin/node",
        "-e",
        DRIVER,
    ]
    try:
        return collect(cmd, env, body)
    except BaseException:
        reconcile(docker, env, name, label)
        raise


class Renderer:
    """Private test socket with an optional barrier for in-flight invalidation."""

    def __init__(self, tmp, docker, cleanup):
        self.docker = docker
        self.path = tmp / "state/app-preview.sock"
        self.socket = socket.socket(socket.AF_UNIX)
        self.socket.bind(str(self.path))
        self.path.chmod(0o600)
        self.socket.listen(1)
        self.socket.settimeout(0.2)
        self.exiting = threading.Event()
        self.rendered = threading.Event()
        self.deliver = threading.Event()
        self.deliver.set()
        self.calls = 0
        self.refusals = 0
        self.error = None
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()
        cleanup.callback(self.close)

    def close(self):
        self.exiting.set()
        self.deliver.set()
        self.thread.join(timeout=25)
        self.socket.close()
        self.path.unlink(missing_ok=True)
        assert not self.thread.is_alive()
        if self.error:
            raise RuntimeError("snapshot fixture failed") from self.error

    def serve(self):
        try:
            while not self.exiting.is_set():
                try:
                    conn, _ = self.socket.accept()
                except socket.timeout:
                    continue
                with conn:
                    try:
                        self.one(conn)
                    except (ValueError, Refused, ConnectionError, socket.timeout):
                        self.refusals += 1
        except BaseException as exc:
            self.error = exc
            self.socket.close()
            self.path.unlink(missing_ok=True)

    def one(self, conn):
        deadline = time.monotonic() + 2
        data = bytearray()
        while len(data) <= 32768:
            left = deadline - time.monotonic()
            if left <= 0:
                raise Refused("document timeout")
            conn.settimeout(left)
            block = conn.recv(32769 - len(data))
            if not block:
                break
            data.extend(block)
        self.calls += 1
        pixels = render(self.docker, bytes(data))
        self.rendered.set()
        if not self.deliver.wait(6):
            raise RuntimeError("preview test barrier timed out")
        conn.settimeout(1)
        conn.sendall(pixels)
