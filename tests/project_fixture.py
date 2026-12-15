"""Real stdio, controller, ledger and link. Substitute a local isolated container for a VM."""

import base64
import hashlib
import json
import os
import re
import secrets
import subprocess as sp
import sys
import time


def stop_container(docker, cid):
    """Reconcile only our exact --rm container, including its own timed exit."""
    if not re.fullmatch("[0-9a-f]{64}", cid):
        raise ValueError("expected a full fixture container ID")
    stopped = sp.run([*docker, "stop", "-t", "1", cid], capture_output=True, timeout=10)
    # A long stack run can outlive an earlier fixture's sleep. Check the
    # postcondition instead of ignoring failures or matching daemon text.
    until = time.monotonic() + 3
    while sp.check_output([*docker, "ps", "-aq", "--no-trunc", "--filter", "id=" + cid],
                          timeout=5).strip():
        if time.monotonic() >= until:
            stopped.check_returncode()
            raise RuntimeError("fixture container still present after stop")
        time.sleep(0.1)


class Worker:
    def __init__(self, docker, image, cleanup, *, planner=False):
        self.planner = planner
        self.expect_service = False
        self.expected_ttl = 300
        self.launches = []
        self.fetches = 0
        self.docker = docker
        self.image = image
        self.cleanup = cleanup
        self.drops = []
        self.incomplete_receipt = False

    def start(self, args):
        ttl = self.expected_ttl
        flags = dict(zip(args[2::2], args[3::2]))
        assert flags["--class"] == "micro" and flags["--network"] == (
            "private" if self.expect_service else "none"
        )
        assert (
            flags["--image"] in ("ubuntu:24.04", "busybox")
            and flags["--ttl"] == str(ttl)
        )
        self.launches.append(dict(flags))
        self.incomplete_receipt = flags["--image"] == "busybox"
        container = (
            sp.check_output(
                [
                    *self.docker,
                    "run",
                    "--rm",
                    "--pull=never",
                    "-d",
                    "--network=none",
                    "--cap-drop=ALL",
                    "--security-opt=no-new-privileges",
                    "--read-only",
                    "--user=postgres",
                    "--memory=1g",
                    "--pids-limit=100",
                    "--tmpfs=/work:rw,exec,mode=1777" if self.planner else "--tmpfs=/work:rw,mode=1777",
                    "--tmpfs=/tmp:rw,mode=1777",
                    "--workdir=/work",
                    "--entrypoint=/bin/sh",
                    self.image,
                    "-c",
                    "exec sleep 180",
                ]
            )
            .decode()
            .strip()
        )
        self.cleanup.callback(stop_container, self.docker, container)
        self.inside = [*self.docker, "exec", "-i", container]
        self.source = bytearray()
        self.cached = {}
        return dict(
            id="c-" + secrets.token_hex(16),
            name=args[1],
            state="running",
            generation=1,
            network=flags["--network"],
            image=flags["--image"],
            vcpu=1,
            memory_mib=1024,
            disk_mib=4096,
            max_run_seconds=ttl,
            expires_at=int(time.time()) + ttl,
        )

    def fetch(self, port):
        self.fetches += 1
        response = sp.check_output(
            [
                *self.inside,
                "perl",
                "-MIO::Socket::INET",
                "-e",
                r"""
                alarm 3;
                my $c = IO::Socket::INET->new(PeerAddr=>"127.0.0.1",PeerPort=>$ARGV[0],
                    Proto=>"tcp") or die;
                print $c "GET / HTTP/1.0\r\n\r\n";
                print while <$c>;
            """,
                port,
            ],
            timeout=5,
        )
        header, body = response.split(b"\r\n\r\n", 1)
        assert header == b"HTTP/1.0 200 OK\r\nContent-Length: 15" and len(body) == 15
        return body.decode("utf-8")

    def request(self, args):
        if args[0] == "exec":
            p = sp.run(
                [*self.inside, "sh", "-c", args[2]],
                input=b"",
                stdout=sp.PIPE,
                stderr=sp.STDOUT,
                timeout=10,
            )
            assert len(p.stdout) < 65536
            return dict(
                exit_code=p.returncode, output=p.stdout.decode(errors="replace")
            )
        name, offset = args[2], int(args[3])
        if self.drops and (args[0], offset) == self.drops[0]:
            self.drops.pop(0)
            self.lose.set()
        if args[0] == "put":
            assert name == "source.tar.gz" and len(self.source) == offset
            self.source.extend(base64.b64decode(args[6], validate=True))
            complete = len(self.source) == int(args[4])
            if complete:
                if len(self.source) > 8000000:
                    print("Large source received", flush=True)
                assert hashlib.sha256(self.source).hexdigest() == args[5]
                sp.check_output(
                    [*self.inside, "sh", "-c", "cat > source.tar.gz"],
                    input=bytes(self.source),
                )
            return dict(offset=len(self.source), complete=complete)
        if name == "corrupt.bin":
            return dict(size=1, data="YQ==", sha256="0" * 64)
        if self.planner:
            assert name == "plan.json"
        else:
            assert name in ("checks.txt", "report.txt", "big.bin", "large0", "large1", "large2", "large3")
        if offset == 0:
            if name.startswith("large"):
                print("Reading", name, flush=True)
            result = sp.run([*self.inside, "cat", name], capture_output=True, timeout=10)
            if result.returncode:
                raise FileNotFoundError(name)
            self.cached[name] = result.stdout
        data = self.cached[name]
        return dict(
            size=len(data),
            data=base64.b64encode(data[offset : offset + 49152]).decode(),
            sha256=None if offset else hashlib.sha256(data).hexdigest(),
        )


def verify(root, tmp, open_mcp, sql, address):
    repo = tmp / "repo"
    repo.mkdir()
    git = [
        "git",
        "-C",
        repo,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "core.hooksPath=/dev/null",
    ]
    sp.check_call([*git, "init", "-q"])
    (
        repo / "setup.sh"
    ).write_text("""initdb -D /work/db -U postgres --no-locale -A trust >/dev/null
pg_ctl -D /work/db -o "-h '' -k /work" -l /work/db.log -w start
""")
    (
        repo / "test.sh"
    ).write_text("""psql -XAt -h /work -U postgres -v ON_ERROR_STOP=1 -f report.sql > ../report.txt
cp big.bin ../big.bin
pg_ctl -D /work/db -m fast -w stop
""")
    (repo / "report.sql").write_text("select sum(n*n) from generate_series(1,58) n;")
    binary = os.urandom(60000)
    (repo / "big.bin").write_bytes(binary)
    sp.check_call([*git, "add", "-f", "."])
    sp.check_call([*git, "commit", "--no-gpg-sign", "-qm", "test"])
    (repo / "test.sh").write_text("exit 99")
    out = tmp / "project"
    info = json.loads(
        sp.check_output(
            [
                sys.executable,
                "-B",
                root / "cells-mcp/tools/prepare_project.py",
                "--repo",
                repo,
                "--revision",
                "HEAD",
                "--runner",
                "builder",
                "--out",
                out,
                "--step",
                "setup.sh",
                "--step",
                "test.sh",
                "--include",
                "report.sql",
                "--include",
                "big.bin",
                "--artifact",
                "report.txt",
                "--artifact",
                "big.bin",
            ]
        )
    )
    send, proc = open_mcp(out, address=address)
    tools = send("tools/list", {}, 2)["result"]["tools"]
    assert {t["name"] for t in tools} == {
        "preview_cell",
        "cell_project_info",
        "run_cell_project",
        "cell_project_status",
    }

    def call(number, name, args, error=False):
        reply = send("tools/call", {"name": name, "arguments": args}, number)
        if error:
            assert "error" in reply or reply["result"]["isError"], reply
            return
        assert "structuredContent" in reply.get("result", {}), reply
        return reply["result"]["structuredContent"]

    discovered = call(3, "cell_project_info", {})
    digest = discovered.pop("plan_sha256")
    assert discovered == info
    task = secrets.token_hex(16)
    resources = dict(ttl=300, image="ubuntu", **{"class": "micro"})
    assert call(4, "preview_cell", resources)["decision"] == "fits"
    args = dict(task_id=task, plan_sha256=digest, resources=resources)
    call(5, "run_cell_project", dict(args, plan_sha256="0" * 64), error=True)
    assert not (out / ("task-" + task)).exists()
    result = call(6, "run_cell_project", args)
    assert result["failure"] is None and [s["exit_code"] for s in result["steps"]] == [
        0,
        0,
    ], result
    assert result["cleanup_verified"] and not result["missing"], result
    assert result["artifacts"][0]["text"] == "66729\n"
    assert result["artifacts"][1]["sha256"] == hashlib.sha256(binary).hexdigest()
    assert (out / ("task-" + task) / "artifacts/big.bin").read_bytes() == binary
    proc.stdin.close()
    assert proc.wait(timeout=5) == 0
    send, proc = open_mcp(out)
    assert call(2, "cell_project_status", dict(task_id=task)) == result
    call(3, "run_cell_project", args, error=True)
    proc.stdin.close()
    assert proc.wait(timeout=5) == 0
    assert (
        sql("select count(*) from operations where actor='builder' and verb='run'")
        == "1"
    )
    assert sql("select count(*) from operations where verb='put' and state='ok'") == "2"
    assert sql("select count(*) from operations where verb='put' and put_digest is not null") == "2"
    assert sql("select count(*) from operations where verb='get' and state='ok'") == "4"
    intent = json.loads((out / ("task-" + task) / "intent.json").read_text())
    key = intent["downloads"][1][1]
    retry = hashlib.sha256(f"cells/get-retry/v1/{key}".encode()).hexdigest()[:32]
    assert sql(f"select count(*) from operations where verb='get' and request_id in ('{key}','{retry}')") == "2"
    print("PASS: two lost upload replies recovered without a repeat write, one lost artifact chunk read again with a fresh key.")
    assert sql("select count(*) from assignments") == "0"
    assert sql("select count(*) from ownership where released_at is null") == "0"
    print(
        "PASS: pinned project, multi-step PostgreSQL test, chunked source and two reports, MCP restart, replay refusal and quota release."
    )

    # A stock shell workload emits more than 64 KiB, writes a useful
    # failure report and exits early. Close stdio during the active task.
    (repo / "fail.sh").write_text("""head -c 70000 /dev/zero | tr '\\000' x
echo LAST-LINE
echo failed > ../report.txt
exit 23
""")
    (repo / "skipped.sh").write_text("echo unexpected > ../report.txt")
    sp.check_call([*git, "add", "fail.sh", "skipped.sh"])
    sp.check_call([*git, "commit", "--no-gpg-sign", "-qm", "fail"])
    out = tmp / "failure"
    sp.check_output(
        [
            sys.executable,
            "-B",
            root / "cells-mcp/tools/prepare_project.py",
            "--repo",
            repo,
            "--revision",
            "HEAD",
            "--runner",
            "builder",
            "--out",
            out,
            "--step",
            "fail.sh",
            "--step",
            "skipped.sh",
            "--include",
            "fail.sh",
            "--artifact",
            "report.txt",
            "--artifact",
            "corrupt.bin",
        ]
    )
    send, proc = open_mcp(out)
    digest = call(2, "cell_project_info", {})["plan_sha256"]
    task = secrets.token_hex(16)
    args = dict(
        task_id=task, plan_sha256=digest, resources=dict(resources, image="busybox")
    )
    msg = dict(
        jsonrpc="2.0",
        id=3,
        method="tools/call",
        params=dict(name="run_cell_project", arguments=args),
    )
    proc.stdin.write(json.dumps(msg).encode() + b"\n")
    proc.stdin.flush()
    journal = out / ("task-" + task)
    deadline = time.monotonic() + 8
    while not (journal / "cell.json").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert (journal / "cell.json").exists()
    proc.stdin.close()
    assert proc.wait(timeout=20) == 0
    assert (journal / "failure.json").exists()
    send, proc = open_mcp(out)
    result = call(2, "cell_project_status", dict(task_id=task))
    assert not result["cleanup_verified"], result
    assert "Cleanup unconfirmed" in result["cleanup_error"], result
    assert result["missing"] == [
        dict(name="corrupt.bin", reason="Artifact length or digest mismatch")
    ], result
    assert not (journal / "artifacts/corrupt.bin").exists()
    assert [s["exit_code"] for s in result["steps"]] == [23], result
    log = result["steps"][0]["log"]
    assert len(log) == 1024 and log.endswith("LAST-LINE\n")
    assert result["artifacts"][0]["text"] == "failed\n"
    proc.stdin.close()
    assert proc.wait(timeout=5) == 0
    assert sql("select count(*) from assignments") == "0"
    assert sql("select count(*) from ownership where released_at is null") == "0"
    print(
        "PASS: EOF during execution, 70 KB log tail, nonzero exit, skipped step, retained report, corrupt artifact rejection and unconfirmed cleanup."
    )

    if os.environ.get("CELLS_TEST_LARGE_PROJECT") != "1":
        return
    # Exercise the maximum chunk count over real mTLS and PostgreSQL.
    # Cache the bytes in the simulator to avoid timing 684 docker execs.
    names = ["large" + str(i) for i in range(4)]
    data = os.urandom(8 * 1024**2 - 8192)
    (repo / "payload").write_bytes(data)
    (repo / "large.sh").write_text("".join(f"cp payload ../{n}\n" for n in names))
    sp.check_call([*git, "add", "payload", "large.sh"])
    sp.check_call([*git, "commit", "--no-gpg-sign", "-qm", "large"])
    out = tmp / "large"
    sp.check_output(
        [
            sys.executable,
            "-B",
            root / "cells-mcp/tools/prepare_project.py",
            "--repo",
            repo,
            "--revision",
            "HEAD",
            "--runner",
            "builder",
            "--out",
            out,
            "--step",
            "large.sh",
            "--include",
            "payload",
            *[arg for n in names for arg in ("--artifact", n)],
        ]
    )
    send, proc = open_mcp(out)
    digest = call(2, "cell_project_info", {})["plan_sha256"]
    task = secrets.token_hex(16)
    count = "select count(*) from operations where verb in ('get','put')"
    before = int(sql(count))
    started = time.monotonic()
    result = call(
        3,
        "run_cell_project",
        dict(task_id=task, plan_sha256=digest, resources=resources),
    )
    elapsed = time.monotonic() - started
    assert (
        result["cleanup_verified"] and not result["failure"] and not result["missing"]
    ), result
    assert len(result["artifacts"]) == 4 and all(
        a["sha256"] == hashlib.sha256(data).hexdigest() for a in result["artifacts"]
    )
    assert int(sql(count)) - before == 855
    assert sql("select count(*) from ownership where released_at is null") == "0"
    proc.stdin.close()
    assert proc.wait(timeout=5) == 0
    print(
        f"PASS: 855 chunks, verified four near-8-MiB artifacts and cleanup in {elapsed:.2f}s on simulated worker."
    )
