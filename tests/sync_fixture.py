"""RC33 foreground file sync: the real cell_sync.py helper, cells-mcp and controller against one container guest."""

import base64
import hashlib
import json
import os
import re
import secrets
import signal
import subprocess as sp
import sys
import time

from compute_fixture import (
    CHUNK,
    ComputeWorker,
    GuestComputeWorker,
    _cell_core,
    _Client,
    _mkdir_private,
    _parse_inventory,
)
from stack_binary import stack_binary

BLOB_SIZE = 60_000  # Crosses the 48 KiB chunk boundary once.
IDLE_SECONDS = 2.0  # Unchanged polling window. Assumes a poll at least this often.
PUBLISH_DEADLINE = 10  # Per publication, including the next poll.
EXIT_DEADLINE = 10  # Per refused or stopped helper.
DATA_OPS = ("run", "exec", "put", "get", "stop", "start", "delete")
PATH_RE = re.compile(r"^/work/sync-([0-9a-f]{16})-(\d{4})$")
EMPTY_SHA = hashlib.sha256(b"").hexdigest()
GUEST_EDIT = b"guest edit\n"


class SyncWorker(GuestComputeWorker):
    """A real container guest whose stop and start are simulated.

    The container always has an unrelated PID 1, so the real quiesce script
    refuses a halt. Answer only that script as ComputeWorker does. The
    recorded generation then advances while the container and /work stay.
    """

    def _exec(self, cid, guest, command):
        if "# cells-quiesce-v1." in command:
            return ComputeWorker._exec(self, cid, guest, command)
        return super()._exec(cid, guest, command)


class _Helper:
    """One foreground helper in its own process group, with output kept in the temporary tree."""

    def __init__(self, logs, label, argv, env, cwd):
        self.label = label
        self.out_path, self.err_path = logs / (label + ".out"), logs / (label + ".err")
        with open(self.out_path, "wb") as out, open(self.err_path, "wb") as err:
            self.proc = sp.Popen(
                argv, env=env, cwd=cwd, stdin=sp.DEVNULL, stdout=out, stderr=err,
                start_new_session=True,
            )

    def output(self):
        return self.out_path.read_bytes() + b"\n" + self.err_path.read_bytes()

    def tail(self):
        return self.output()[-600:].decode(errors="replace")

    def events(self):
        lines = self.out_path.read_bytes().split(b"\n")[:-1]  # Only complete lines.
        events = [json.loads(line) for line in lines]
        assert all(isinstance(e, dict) for e in events), events
        return events

    def published(self):
        return [e for e in self.events() if e.get("event") == "published"]

    def wait_published(self, count):
        deadline = time.monotonic() + PUBLISH_DEADLINE
        while len(found := self.published()) < count:
            assert self.proc.poll() is None, (self.label, self.proc.returncode, self.tail())
            assert time.monotonic() < deadline, (self.label, count, self.tail())
            time.sleep(0.05)
        assert len(found) == count, found
        return found[-1]

    def wait_exit(self):
        try:
            return self.proc.wait(timeout=EXIT_DEADLINE)
        except sp.TimeoutExpired:
            raise AssertionError((self.label, "still running", self.tail())) from None

    def group_gone(self):
        """The helper and its cells-mcp child have both exited."""
        deadline = time.monotonic() + 3
        while True:
            try:
                os.killpg(self.proc.pid, 0)
            except ProcessLookupError:
                return True
            if time.monotonic() > deadline:
                return False
            time.sleep(0.05)

    def kill(self):
        if self.proc.poll() is not None and self.group_gone():
            return
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=5)


def _tree(worker, guest):
    """Every /work entry: directories and links by type, regular files by SHA-256."""
    p = worker._sh(
        guest,
        r"cd /work && find . -mindepth 1 -printf '%y %P\n' | LC_ALL=C sort && echo == "
        r"&& find . -type f -exec sha256sum {} + | LC_ALL=C sort",
    )
    assert p.returncode == 0, p.stderr
    kinds, _, sums = p.stdout.decode().partition("==\n")
    entries = {}
    for line in kinds.splitlines():
        kind, name = line.split(" ", 1)
        entries[name] = kind
    for line in sums.splitlines():
        digest, name = line.split("  ", 1)
        assert entries[name[2:]] == "f", line
        entries[name[2:]] = digest
    assert not any("cells-upload" in name for name in entries), entries
    return entries


def _visible(entries):
    return {
        name: value for name, value in entries.items()
        if not any(part.startswith(".") for part in name.split("/"))
    }


def _cat(worker, guest, path):
    p = worker._sh(guest, 'test -f "$1" && test ! -L "$1" && cat "$1"', path)
    assert p.returncode == 0, (path, p.stderr)
    return p.stdout


def _flip(path, index, *, pin):
    """Invert one byte in place. `pin` restores the times so only the content differs."""
    before = os.stat(path)
    with open(path, "r+b") as f:
        f.seek(index)
        byte = f.read(1)
        f.seek(index)
        f.write(bytes([byte[0] ^ 0xFF]))
    if pin:
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = os.stat(path)
    assert after.st_size == before.st_size and (not pin or after.st_mtime_ns == before.st_mtime_ns)
    return path.read_bytes()


def _host_snapshot(root):
    """The helper's own directory in full and the names beside it."""
    tools = root / "cells-mcp/tools"
    seen = {}
    for path in sorted(tools.rglob("*")):
        st = path.lstat()
        seen[str(path)] = (st.st_mode, st.st_size, st.st_mtime_ns)
    for directory in (root, root / "cells-mcp"):
        seen[str(directory)] = sorted(os.listdir(directory))
    return seen


def _source_snapshot(source):
    return {
        str(p.relative_to(source)): None if p.is_dir() else p.read_bytes()
        for p in sorted(source.rglob("*"))
    }


def verify_sync(tmp, root, env, api, open_mcp, sql, worker):
    """One Cell, one sync session: versions, idle polls, a guest edit, a stale generation and another runner."""
    started = time.monotonic()
    helper = root / "cells-mcp/tools/cell_sync.py"
    binary = stack_binary(root, "cells-mcp", "cells-mcp")
    assert helper.is_file() and helper.is_absolute() and binary.is_absolute(), (helper, binary)
    host_before = _host_snapshot(root)

    source = _mkdir_private(tmp / "sync-source").resolve()
    assert source.is_absolute() and not any(p.startswith(".") for p in source.parts), source
    (source / "pkg").mkdir(mode=0o700)
    blob = secrets.token_bytes(BLOB_SIZE)
    assert CHUNK < BLOB_SIZE < 2 * CHUNK
    (source / "pkg/data.bin").write_bytes(blob)
    (source / "empty").write_bytes(b"")
    (source / "pkg/unlisted.txt").write_bytes(b"never selected\n")
    logs = _mkdir_private(tmp / "sync-logs")
    scratch = _mkdir_private(tmp / "sync-scratch")
    compute_dirs = {}

    c = _Client(*open_mcp(compute=_mkdir_private(tmp / "compute-sync-test"), principal="compute-one"))
    created = c.call("create_cell", request_id=secrets.token_hex(16), ttl=300)
    _cell_core(created)
    cid = created["id"]
    assert created["generation"] == 1 and created["image"] == "ubuntu:24.04", created
    guest = worker.guests[cid]
    assert guest["inside"][:-1] == [*worker.docker, "exec", "-i"]
    assert _tree(worker, guest) == {}
    helpers = []

    def launch(label, who, generation):
        compute_dirs[label] = _mkdir_private(tmp / ("compute-sync-" + label))
        settings = dict(
            env,
            CELLS_API_ADDRESS=api,
            CELLS_RUNNER_PRINCIPAL=who,
            CELLS_RUNNER_DIR=str(tmp / who),
            CELLS_COMPUTE_DIR=str(compute_dirs[label]),
            TMPDIR=str(scratch),
        )
        argv = [
            sys.executable, "-I", "-B", str(helper),
            "--mcp", str(binary),
            "--root", str(source),
            "--file", "pkg/data.bin",
            "--file", "empty",
            "--cell-id", cid,
            "--generation", str(generation),
            "--seconds", "50",
        ]
        helpers.append(_Helper(logs, label, argv, settings, str(tmp)))
        return helpers[-1]

    def accepted():
        """Uploads and commands the guest accepted, and every data operation that reached the worker."""
        return (
            list(worker.transfers),
            len(guest["commands"]),
            [op for op in worker.ops if op in DATA_OPS],
        )

    def ledger(actor="compute-one", verbs="'exec','put','get'"):
        return int(sql(
            f"select count(*) from operations where cell_id='{cid}' and actor='{actor}' "
            f"and state='ok' and verb in ({verbs})"
        ))

    def uploaded(since, version):
        """One complete gzip archive in exactly two acknowledged chunks."""
        name = version + ".tgz"
        archive = _cat(worker, guest, "/work/" + name)
        assert archive.startswith(b"\x1f\x8b") and CHUNK < len(archive) < 2 * CHUNK
        puts = [t for t in worker.transfers[since:] if t[0] == "put"]
        assert puts == [("put", name, 0, CHUNK), ("put", name, CHUNK, len(archive) - CHUNK)], puts
        return hashlib.sha256(archive).hexdigest()

    def refused(session, before_tree, before_activity, before_ledger):
        code = session.wait_exit()
        assert code == 1, (session.label, session.tail())
        assert session.published() == [], session.events()
        assert session.group_gone(), session.label
        assert accepted() == before_activity, (session.label, accepted(), before_activity)
        assert ledger() == before_ledger
        assert _tree(worker, guest) == before_tree

    try:
        # 1. Initial full version: nested 60 kB binary and an empty file.
        main = launch("main", "compute-one", 1)
        first = main.wait_published(1)
        assert set(first) >= {"event", "path", "version", "files", "bytes"}, first
        match = PATH_RE.fullmatch(first["path"])
        assert match and match[2] == "0001", first
        assert (first["version"], first["files"], first["bytes"]) == (1, 2, BLOB_SIZE), first
        assert all(type(first[k]) is int for k in ("version", "files", "bytes")), first
        session = match[1]
        v1, v2, v3 = (f"sync-{session}-{n:04d}" for n in (1, 2, 3))
        version_one = {
            v1: "d", v1 + "/pkg": "d", v1 + ".tgz": uploaded(0, v1),
            v1 + "/pkg/data.bin": hashlib.sha256(blob).hexdigest(),
            v1 + "/empty": EMPTY_SHA,
        }
        assert _visible(_tree(worker, guest)) == version_one
        assert _cat(worker, guest, f"/work/{v1}/pkg/data.bin") == blob
        assert _cat(worker, guest, f"/work/{v1}/empty") == b""

        # 2. Unchanged polling sends nothing. Another runner's helper for the
        # same Cell and generation runs in that window and sends nothing either.
        time.sleep(0.3)  # Any trailing command of the first publication.
        idle_tree, idle_activity, idle_ledger = _tree(worker, guest), accepted(), ledger()
        idle_started = time.monotonic()
        other = launch("other", "compute-two", 1)
        refused(other, idle_tree, idle_activity, idle_ledger)
        time.sleep(max(0.0, IDLE_SECONDS - (time.monotonic() - idle_started)))
        assert main.proc.poll() is None, main.tail()
        assert main.published() == [first]
        assert accepted() == idle_activity, (accepted(), idle_activity)
        assert ledger() == idle_ledger and _tree(worker, guest) == idle_tree
        assert sql(
            f"select count(*) from operations where cell_id='{cid}' and actor='compute-two' and state='ok'"
        ) == "0"

        # 3. Same size, same times, one byte past the first chunk.
        transfers = len(worker.transfers)
        edited = _flip(source / "pkg/data.bin", CHUNK + 4000, pin=True)
        assert edited != blob and len(edited) == BLOB_SIZE
        second = main.wait_published(2)
        assert second["path"] == "/work/" + v2 and second["version"] == 2, second
        assert second["bytes"] == BLOB_SIZE and second["files"] == 2, second
        versions = dict(version_one, **{
            v2: "d", v2 + "/pkg": "d", v2 + ".tgz": uploaded(transfers, v2),
            v2 + "/pkg/data.bin": hashlib.sha256(edited).hexdigest(),
            v2 + "/empty": EMPTY_SHA,
        })
        assert _visible(_tree(worker, guest)) == versions
        assert _cat(worker, guest, f"/work/{v2}/pkg/data.bin") == edited
        assert _cat(worker, guest, f"/work/{v1}/pkg/data.bin") == blob  # Earlier copy kept.

        # 4. A guest edit in the latest version stops the next publication.
        p = worker._sh(guest, 'printf "guest edit\\n" >"$1"', f"/work/{v2}/empty")
        assert p.returncode == 0, p.stderr
        edited_tree = _tree(worker, guest)
        guest_sha = hashlib.sha256(GUEST_EDIT).hexdigest()
        assert edited_tree[v2 + "/empty"] == guest_sha
        latest = _flip(source / "pkg/data.bin", 7, pin=False)
        code = main.wait_exit()
        assert code == 1 and b"Guest conflict" in main.output(), main.tail()
        assert main.published() == [first, second], main.events()
        assert main.group_gone()
        after = _tree(worker, guest)
        assert all(after.get(name) == value for name, value in edited_tree.items()), (after, edited_tree)
        assert v3 not in after and _cat(worker, guest, f"/work/{v2}/empty") == GUEST_EDIT
        assert _visible(after) == dict(versions, **{v2 + "/empty": guest_sha}), after

        # 5. After a restart the first generation is stale and sends nothing.
        stopped = c.call("stop_cell", cell_id=cid, generation=1)
        assert stopped["state"] == "stopped", stopped
        restarted = c.call("start_cell", cell_id=cid, generation=1)
        assert (restarted["generation"], restarted["state"]) == (2, "running"), restarted
        stale_tree, stale_activity, stale_ledger = _tree(worker, guest), accepted(), ledger()
        assert stale_tree == after
        puts_reaching_worker = worker.ops.count("put")
        refused(launch("stale", "compute-one", 1), stale_tree, stale_activity, stale_ledger)
        assert worker.ops.count("put") == puts_reaching_worker

        # 6. Nothing sensitive in any helper output.
        needles = [
            (tmp / "password").read_bytes().strip(),
            blob[:16], blob[:16].hex().encode(), base64.b64encode(blob[:48]),
            latest[:16].hex().encode(), base64.b64encode(latest[:48]),
        ]
        for who in ("compute-one", "compute-two"):
            needles.append(str(tmp / who).encode())
            for name in ("key.der", "cert.der"):
                secret = (tmp / who / name).read_bytes()
                needles += [secret, secret.hex().encode(), base64.b64encode(secret)]
        for session_ in helpers:
            output = session_.output()
            assert not any(n and n in output for n in needles), session_.label
            session_.events()  # Every stdout line is one JSON object.

        # 7. Host writes stay inside the temporary tree.
        assert _source_snapshot(source) == {
            "empty": b"", "pkg": None, "pkg/data.bin": latest, "pkg/unlisted.txt": b"never selected\n",
        }
        assert _host_snapshot(root) == host_before
        for directory in (*compute_dirs.values(), logs, scratch, source):
            for path in (directory, *directory.rglob("*")):
                assert path.lstat().st_mode & 0o077 == 0, path
        assert not any("unlisted" in name for name in after)

        # 8. Deletion, quota and ledger.
        puts = [t for t in worker.transfers if t[0] == "put"]
        assert ledger(verbs="'put'") == len(puts), puts
        assert c.call("delete_cell", cell_id=cid, generation=2) == {
            "cell_id": cid, "disk_removed": True, "unit_removed": True,
        }
        assert _parse_inventory(c.call("list_cells")) == {} and not worker.guests
        c.close()
    finally:
        for session_ in helpers:
            session_.kill()
    assert sql("select count(*) from assignments") == "0"
    assert sql("select count(*) from ownership where released_at is null") == "0"
    assert sql(f"select count(*) from operations where cell_id='{cid}' and verb='delete' and state='ok'") == "1"
    elapsed = time.monotonic() - started
    # The overall stack deadline bounds slow hosts. Record phase cost without a flaky speed test.
    print(
        "PASS: RC33 file sync in a network-none container. Two full versions with a 60 kB binary and an "
        "empty file, idle polls without uploads, a same-size edit, a preserved guest edit, a stale "
        f"generation and another runner refused, verified teardown in {elapsed:.1f} s."
    )
