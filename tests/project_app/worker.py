"""Isolated Linux processes with the real local project policy and guest DNS.

Only the guest transport and placement are simulated. One anonymous volume
per guest connects its virtual socket endpoints to the worker. There are no
published ports, Docker bridge networks, host application listeners or keys.
"""
from contextlib import ExitStack
import json
import os
import re
import select
import subprocess as sp
import time

from compute_fixture import ComputeWorker, GuestComputeWorker
from project_fixture import stop_container


def _cleanup_guest(docker, cidfile):
    # A detached launch can outlive its CLI response.
    if cidfile.is_file():
        cid = cidfile.read_text().strip()
        if cid:
            stop_container(docker, cid)


def _line(proc):
    deadline = time.monotonic() + 6
    data = bytearray()
    while len(data) <= 512:
        if not select.select([proc.stdout], [], [], max(0, deadline-time.monotonic()))[0]:
            raise TimeoutError("project worker reply timed out")
        part = os.read(proc.stdout.fileno(), 1)
        if part == b"\n":
            return data.decode("ascii")
        if not part:
            raise RuntimeError("project worker stopped")
        data.extend(part)
    raise ValueError("oversize project worker reply")


class AppWorker(GuestComputeWorker):
    NETWORKS = ("project",)
    CAPACITY = dict(vcpu=3, memory_mib=6144, scratch_gib=48)

    def __init__(self, docker, image, cleanup, binary, tmp):
        super().__init__(docker, image, cleanup)
        self.tmp, self.process = tmp, None
        self.volumes, self.boxes = set(), set()
        self.active_key = None
        self.run = [*docker, "run", "--rm", "--platform=linux/amd64", "--pull=never",
                    "--network=none", "--read-only", "--user=0:0", "--pids-limit=100",
                    "--memory=512m", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                    "--dns=127.0.0.1", "--dns-option=attempts:1", "--dns-option=timeout:1",
                    "--tmpfs=/tmp:rw,nosuid,nodev,mode=1777",
                    "-v", f"{binary}:/app-wire:ro", "--entrypoint=/app-wire"]

    def capacity(self, cells):
        free = self.CAPACITY.copy()
        for row in cells.values():
            free["vcpu"] -= row["vcpu"]
            free["memory_mib"] -= row["memory_mib"] + 256
            free["scratch_gib"] -= row["disk_mib"] // 1024
        assert min(free.values()) >= 0
        return self.CAPACITY, free

    def _run(self, args, cells):
        if self.capacity(cells)[1]["vcpu"] == 0:
            return None, "no capacity"
        record, err = ComputeWorker._run(self, args, cells)
        if err:
            return None, err
        assert (record["network"], record["image"], record["memory_mib"],
                record["vcpu"], record["disk_mib"], record["max_run_seconds"]) == (
                    "project", "ubuntu:24.04", 512, 1, 1024, 300)
        cid = record["id"]
        fallback = self.cleanup.enter_context(ExitStack())
        cidfile = self.tmp / ("guest-" + cid)
        fallback.callback(_cleanup_guest, self.docker, cidfile)
        # The database bootstrap drops its privileges after creating the data
        # directory. Every socket directory is a distinct anonymous volume.
        cmd = [*self.run, "-d", "--cidfile", str(cidfile), "--cap-add=CHOWN",
               "--cap-add=SETUID", "--cap-add=SETGID", "--volume=/run/postgresql", "--workdir=/work",
               "--tmpfs=/work:rw,exec,nosuid,nodev,mode=1777", self.image, "guest"]
        box = sp.check_output(cmd, text=True, timeout=10).strip()
        assert re.fullmatch("[a-f0-9]{64}", box) and cidfile.read_text().strip() == box
        self.boxes.add(box)
        details, = json.loads(sp.check_output([*self.docker, "inspect", box], timeout=5))
        assert details["HostConfig"]["NetworkMode"] == "none"
        assert not details["NetworkSettings"]["Ports"]
        volume, = [m["Name"] for m in details["Mounts"] if m["Destination"] == "/run/postgresql"]
        assert re.fullmatch("[a-f0-9]{64}", volume) and volume not in self.volumes
        self.volumes.update(m["Name"] for m in details["Mounts"] if m["Type"] == "volume")
        inside = [*self.docker, "exec", "-i", box]
        sp.run([*inside, "bash", "-ec", """
            . /etc/os-release
            test "$ID:$VERSION_ID:$(uname -m):$(id -u)" = ubuntu:24.04:x86_64:0
            if command -v psql || command -v postgres; then exit 1; fi
            # Docker Desktop also exposes inactive tunnel devices.
            for file in /sys/class/net/*/flags; do
                flags="$(cat "$file")"
                if ((flags & 1)); then test "$file" = /sys/class/net/lo/flags; fi
            done
            test "$(wc -l </proc/net/route)" -eq 1
            grep -qx 'nameserver 127.0.0.1' /etc/resolv.conf
            for i in {1..50}; do test ! -S /run/postgresql/guest.sock || exit 0; sleep .05; done
            exit 1
        """], check=True, timeout=5)
        self.guests[cid].update(inside=inside, cleanup=fallback, volume=volume)
        return record, None

    def _reap(self, proc, cidfile):
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
            _cleanup_guest(self.docker, cidfile)
            proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            proc.stdout.close()

    def _project(self, op, args, cells):
        result, error = super()._project(op, args, cells)
        if error:
            return result, error
        key = args[1]
        if op == "project-open":
            assert self.active_key is None and self.process is None
            entry = self.connections[key]
            mounts = []
            for row in entry["policy"]["project"]["members"]:
                name = row["name"]
                assert name in ("web", "api", "db")
                volume = self.guests[row["cell_id"]]["volume"]
                mounts.extend(["--mount", f"type=volume,src={volume},dst=/wire/{name},volume-nocopy"])
            cidfile = self.tmp / ("hub-" + key)
            cmd = [*self.run, "-i", "--cidfile", str(cidfile), *mounts, self.image, "hub"]
            self.guard = self.cleanup.enter_context(ExitStack())
            proc = sp.Popen(cmd, stdin=sp.PIPE, stdout=sp.PIPE, bufsize=0)
            self.guard.callback(self._reap, proc, cidfile)
            self.process, self.active_key = proc, key
            proc.stdin.write((entry["raw"] + "\n").encode())
            assert _line(proc) == "ready"
            self.boxes.add(cidfile.read_text().strip())
        elif self.active_key == key:
            proc = self.process
            proc.stdin.write(b"close\n")
            assert _line(proc) == "closed"
            assert proc.wait(timeout=5) == 0
            self.guard.close()
            self.process = self.active_key = None
        return result, None

    def _streams(self, keys):
        if keys == [self.active_key] and self.process is not None:
            self.process.stdin.write(b"counts\n")
            self.stream_counts[self.active_key] = json.loads(_line(self.process))
        return super()._streams(keys)

    def assert_clean(self):
        assert self.active_key is None and self.process is None and not self.guests
        assert all(not row["active"] for row in self.connections.values())
        until = time.monotonic() + 6
        while True:
            boxes = sp.check_output([*self.docker, "ps", "-aq", "--no-trunc"], timeout=5, text=True).split()
            volumes = sp.check_output([*self.docker, "volume", "ls", "-q"], timeout=5, text=True).split()
            if not self.boxes.intersection(boxes) and not self.volumes.intersection(volumes):
                return
            assert time.monotonic() < until, "disposable container or anonymous volume survived"
            time.sleep(0.1)
