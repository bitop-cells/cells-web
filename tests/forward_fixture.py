"""Bounded CLI forwarding through the real controller, ledger and worker link."""
import contextlib
import http.client
import json
import re
import select
import subprocess as sp
import sys
from urllib.parse import urlsplit

from project_fixture import Worker
from stack_binary import stack_binary


class ForwardWorker(Worker):
    """Model managed generation checks. Run the service on container loopback."""

    expect_restart = False

    def handle(self, op, args, cells):
        if op == "run":
            self.expect_service = True
            cell = self.start(args)
            cells[cell["id"]] = cell
            return cell, None
        cid, _, generation = args[1].partition("@")
        cell = cells[cid]
        if generation and generation != str(cell["generation"]):
            return None, "stale Cell generation"
        if op == "status":
            return cell, None
        if op == "stop":
            cell["state"] = "stopped"
            return cell, None
        if op == "delete":
            del cells[cid]
            return dict(cell, state="deleted", disk_removed=True, unit_removed=True), None
        assert op == "fetch" and generation == "1" and args[2:] == ["3001"]
        body = self.fetch(args[2])
        if self.expect_restart:
            # Invalidate the pin between the HTTP read and the final status check.
            cell["generation"] += 1
        return dict(id=cid, body=body), None


def line(proc):
    if not select.select([proc.stdout], [], [], 10)[0]:
        raise RuntimeError("timed out waiting for local fixture")
    result = proc.stdout.readline()
    if not result:
        raise RuntimeError("fixture exited before becoming ready")
    return result


def verify_forward(tmp, root, env, sql, worker, stop):
    # The stack's normal HOME belongs to cells-link. Give only this subprocess
    # the independently generated operator identity for this disposable stack.
    home = tmp / "cli"
    link = home / ".config/bitop-cells/link"
    link.parent.mkdir(parents=True)
    link.symlink_to(tmp / "bundle/operator")
    for marker in ("v2", "enabled"):
        (link / marker).touch()
    cli = [stack_binary(root, "cells-cli", "cells-ctl"), "--json"]
    options = dict(env=dict(env, HOME=str(home)), cwd=home, stdin=sp.DEVNULL)

    def call(*args):
        return json.loads(sp.check_output([*cli, *args], timeout=15, **options))

    cell = call("run", "forward-test", "--class", "micro", "--network", "private",
                "--image", "ubuntu:24.04", "--ttl", "300")
    cid = cell["id"]
    assert cell["generation"] == 1 and cell["network"] == "private"

    @contextlib.contextmanager
    def forward(generation=1):
        with sp.Popen([*cli, "forward", cid, "3001", "2"], stdout=sp.PIPE,
                      stderr=sp.PIPE, **options) as proc:
            try:
                info = json.loads(line(proc))
                assert re.fullmatch(r"http://127\.0\.0\.1:[0-9]+/", info["url"])
                assert info["cell"] == f"{cid}@{generation}" and info["port"] == 3001
                assert info["requests"] == 2 and 0 < info["seconds"] <= 60
                assert re.fullmatch("[a-f0-9]{32}", info["token"])

                def read(path="/", valid=True):
                    token = info["token"] if valid else "invalid"
                    port = urlsplit(info["url"]).port
                    with contextlib.closing(http.client.HTTPConnection(
                            "127.0.0.1", port, timeout=8)) as conn:
                        conn.request("GET", path, headers={"Authorization": "Bearer " + token})
                        response = conn.getresponse()
                        assert response.getheader("Cache-Control") == "no-store"
                        assert response.getheader("Content-Type").startswith("text/plain")
                        return response.status, response.read()

                yield proc, read
            finally:
                stop(proc)

    def browser_preview():
        # Pass the one-time link on stdin only. The CLI browser fixture also
        # rejects cookie-bearing requests and checks refusal on a second visit.
        with sp.Popen([*cli, "preview", cid, "3001"], stdout=sp.PIPE,
                      stderr=sp.PIPE, **options) as proc:
            try:
                info = json.loads(line(proc))
                assert info["cell"] == cid + "@1" and info["port"] == "3001"
                assert re.fullmatch(r"http://127\.0\.0\.1:[0-9]+/[0-9a-f]{32}", info["url"])
                uri = urlsplit(info["url"])
                fixture = dict(port=uri.port, token=uri.path[1:], body="fixture service")
                sp.run([sys.executable, "-B", root / "cells-cli/tests/preview_browser.py"],
                       input=json.dumps(fixture).encode(), check=True, timeout=25)
                assert proc.wait(timeout=5) == 0
            finally:
                stop(proc)

    # Only the service and simulated guest HTTP client share this container.
    # No client headers, bearer token or path may reach the application.
    service = r"""
        alarm 45;
        my $s = IO::Socket::INET->new(LocalAddr=>"127.0.0.1", LocalPort=>3001,
            Proto=>"tcp", Listen=>1) or die;
        $|=1; print "ready\n";
        local $/="\r\n\r\n";
        for (1..4) {
            my $client = $s->accept() or die;
            die unless <$client> eq "GET / HTTP/1.0\r\n\r\n";
            print $client "HTTP/1.0 200 OK\r\nContent-Length: 15\r\n\r\nfixture service";
            close $client;
        }
    """
    with sp.Popen([*worker.inside, "perl", "-MIO::Socket::INET", "-e", service],
                  stdout=sp.PIPE, stdin=sp.DEVNULL) as server:
        try:
            assert line(server) == b"ready\n"
            with forward() as (proc, read):
                assert read(valid=False)[0] == 403 and read("/other")[0] == 403
                assert worker.fetches == 0
                for _ in range(2):
                    assert read() == (200, b"fixture service")
                assert proc.wait(timeout=5) == 0 and worker.fetches == 2
            browser_preview()
            assert worker.fetches == 3
            with forward() as (proc, read):
                worker.expect_restart = True
                code, body = read()
                assert code == 403 and b"fixture service" not in body
                assert proc.wait(timeout=5) == 2 and worker.fetches == 4
            assert server.wait(timeout=5) == 0
        finally:
            stop(server)
    assert call("status", cid)["generation"] == 2
    with forward(2) as (proc, read):
        assert call("stop", cid + "@2")["state"] == "stopped"
        assert read()[0] == 403
        assert proc.wait(timeout=5) == 2 and worker.fetches == 4
    removed = call("delete", cid + "@2")
    assert removed["disk_removed"] and removed["unit_removed"]
    assert sql("select count(*) from operations where actor='operator' and verb='fetch' "
               "and state='ok'") == "4"
    assert sql("select count(*) from operations where actor='operator' and verb='fetch'") == "4"
    assert sql("select count(*) from assignments") == "0"
    print("PASS: CLI forward rejected bad credentials and paths, served two reads and a one-use browser preview, "
          "withheld a stale response and refused a stopped service before dispatch.")
