"""Bounded CLI forwarding through the real controller, ledger and worker link."""
import contextlib
import http.client
import importlib.util
import json
import re
import select
import subprocess as sp
import sys
from urllib.parse import urlsplit

from project_fixture import Worker
from stack_binary import stack_binary


class ForwardWorker(Worker):
    """Keep the same worker protocol for both disposable service backends."""

    def __init__(self, docker, image, cleanup, *, lab=None):
        super().__init__(docker, image, cleanup)
        self.vm = None
        self.invalidate = False
        if lab:
            from firecracker.service import PrivateVM
            self.vm = PrivateVM(lab, cleanup)

    def handle(self, op, args, cells):
        if op == "run":
            self.expect_service = True
            cell = self.vm.launch(args) if self.vm else self.start(args)
            cells[cell["id"]] = cell
            return cell, None
        cid, _, generation = args[1].partition("@")
        cell = cells[cid]
        if generation and generation != str(cell["generation"]):
            return None, "stale Cell generation"
        if op == "status":
            return cell, None
        if op == "start":
            assert self.vm and cell["state"] == "stopped" and cell["generation"] == 1
            self.vm.change("start")
            cell.update(state="running", generation=2)
            return cell, None
        if op == "stop":
            if self.vm:
                self.vm.change("stop")
            cell["state"] = "stopped"
            return cell, None
        if op == "delete":
            if self.vm:
                assert cell["state"] == "stopped"
                self.vm.change("delete")
            del cells[cid]
            return dict(cell, state="deleted", disk_removed=True, unit_removed=True), None
        assert op == "fetch" and generation in ("1", "2") and args[2:] == ["3001"]
        assert cell["state"] == "running" and cell["network"] == "private"
        if self.vm:
            self.fetches += 1
            body = self.vm.fetch(args[1], args[2])
        else:
            body = self.fetch(args[2])
        if self.invalidate and self.vm:
            # Actually halt the guest after the HTTP read but before status.
            self.vm.finish_service()
            self.vm.change("stop")
            cell["state"] = "stopped"
        elif self.invalidate:
            # The container fixture simulates a restart instead.
            cell["generation"] += 1
        return dict(id=cid, body=body), None


def line(proc):
    if not select.select([proc.stdout], [], [], 10)[0]:
        raise RuntimeError("timed out waiting for local fixture")
    result = proc.stdout.readline()
    if not result:
        raise RuntimeError("fixture exited before becoming ready")
    return result


def offline_view(root, body):
    """Render the fetched document with the same viewer embedded in preview-app."""
    spec = importlib.util.spec_from_file_location("viewer", root / "cells-cli/src/preview/app.py")
    viewer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(viewer)
    with viewer.isolated(headless=True) as page:
        finished = []
        page.context.on("requestfinished", lambda request: finished.append(request.url))
        viewer.show(page, body)
        page.locator("header").wait_for(timeout=4000)
        assert page.locator("iframe").get_attribute("sandbox") == "allow-scripts"
        button = page.frame_locator("iframe").get_by_role("button", name="Count")
        button.click(timeout=4000)
        assert page.frame_locator("iframe").locator("output").inner_text(timeout=4000) == "1"
        assert page.frames[1].evaluate("window.origin") == "null"
        assert len(page.context.pages) == 1 and finished == [viewer.ORIGIN]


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
        timeout = 45 if worker.vm and args[0] in ("run", "start") else 15
        return json.loads(sp.check_output([*cli, *args], timeout=timeout, **options))

    cell = call("run", "forward-test", "--class", "nano" if worker.vm else "micro", "--network", "private",
                "--image", "ubuntu:24.04", "--ttl", "300")
    cid = cell["id"]
    assert cell["generation"] == 1 and cell["network"] == "private"

    @contextlib.contextmanager
    def forward(generation=1, requests=2):
        with sp.Popen([*cli, "forward", cid, "3001", str(requests)], stdout=sp.PIPE,
                      stderr=sp.PIPE, **options) as proc:
            try:
                info = json.loads(line(proc))
                assert re.fullmatch(r"http://127\.0\.0\.1:[0-9]+/", info["url"])
                assert info["cell"] == f"{cid}@{generation}" and info["port"] == 3001
                assert info["requests"] == requests and 0 < info["seconds"] <= 60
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

    # The application checks the entire request. A client header, bearer
    # credential, query or different path would fail the service.
    script = r"""
        alarm 60;
        my $s = IO::Socket::INET->new(LocalAddr=>$ARGV[0], LocalPort=>3001,
            Proto=>"tcp", Listen=>1) or die;
        $|=1; print "service-ready\n";
        local $/="\r\n\r\n";
        my $vm = $ARGV[0] eq "192.0.2.2";
        my $app = q{<button onclick="document.querySelector('output').textContent++">Count</button><output>0</output>};
        my $again = $vm && $ARGV[1] eq "2";
        for (1..($again ? 1 : $vm ? 5 : 4)) {
            my $client = $s->accept() or die;
            my $request = <$client>;
            if ($vm) {
                # The worker generates these three headers. None comes from the caller.
                die unless $request =~ m{\AGET / HTTP/1\.1\r\nHost: 192\.0\.2\.2:3001\r\nUser-Agent: curl/[0-9.]+\r\nAccept: \*/\*\r\n\r\n\z};
            } else {
                die unless $request eq "GET / HTTP/1.0\r\n\r\n";
            }
            my $body = ($vm && $_ == 4) ? $app : "fixture service";
            $body = "v2" x 32768 if $again;
            print $client "HTTP/1.0 200 OK\r\nContent-Length: ", length($body), "\r\n\r\n", $body;
            close $client;
        }
        print "service-finished\n";
    """

    @contextlib.contextmanager
    def container_service():
        with sp.Popen([*worker.inside, "perl", "-MIO::Socket::INET", "-e", script, "127.0.0.1"],
                      stdout=sp.PIPE, stdin=sp.DEVNULL) as server:
            try:
                assert line(server) == b"service-ready\n"
                yield
                assert server.wait(timeout=5) == 0
            finally:
                stop(server)

    expected = 5 if worker.vm else 4
    # Keep a second listener for generation one open across the entire restart.
    stale = forward() if worker.vm else contextlib.nullcontext()
    with stale as old, (worker.vm.service(script) if worker.vm else container_service()):
        with forward() as (proc, read):
            assert read(valid=False)[0] == 403 and read("/other")[0] == 403
            assert worker.fetches == 0
            for _ in range(2):
                assert read() == (200, b"fixture service")
            assert proc.wait(timeout=5) == 0 and worker.fetches == 2
        browser_preview()
        assert worker.fetches == 3
        if worker.vm:
            with forward(requests=1) as (proc, read):
                code, html = read()
                assert code == 200 and proc.wait(timeout=5) == 0
                offline_view(root, html.decode("ascii"))
                assert worker.fetches == 4
        with forward() as (proc, read):
            worker.invalidate = True
            code, body = read()
            assert code == 403 and b"fixture service" not in body
            assert proc.wait(timeout=5) == 2 and worker.fetches == expected
        if worker.vm:
            assert call("status", cid)["state"] == "stopped"
            restarted = call("start", cid + "@1")
            assert restarted["generation"] == 2 and restarted["expires_at"] == cell["expires_at"]
            # The original listener has an unspent budget. A stale status
            # must prevent dispatch even though the Cell is running again.
            old_proc, old_read = old
            assert old_read()[0] == 403
            assert old_proc.wait(timeout=5) == 2 and worker.fetches == expected
    if worker.vm:
        worker.invalidate = False
        expected += 1
        with worker.vm.service(script), forward(2, requests=1) as (proc, read):
            assert read() == (200, b"v2" * 32768)
            assert proc.wait(timeout=5) == 0 and worker.fetches == expected
    assert call("status", cid)["generation"] == 2
    with forward(2) as (proc, read):
        assert call("stop", cid + "@2")["state"] == "stopped"
        assert read()[0] == 403
        assert proc.wait(timeout=5) == 2 and worker.fetches == expected
    removed = call("delete", cid + "@2")
    assert removed["disk_removed"] and removed["unit_removed"]
    query = "select count(*) from operations where actor='operator' and verb='fetch'"
    assert sql(query + " and state='ok'") == str(expected)
    assert sql(query) == str(expected)
    assert sql("select count(*) from assignments") == "0"
    print("PASS: CLI forward rejected bad credentials and paths, served two reads and a one-use browser preview, "
          "withheld a stale response and refused a stopped service before dispatch.")
    if worker.vm:
        print("PASS: Ubuntu on isolated Firecracker TAP, offline viewer interaction, guest stop during "
              "a read, reboot, stale listener denial, 64 KiB on the new generation, clean disk removal.")
