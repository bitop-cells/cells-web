"""One-use member snapshots with real OIDC, encrypted links, Firecracker and Chromium."""

import base64
import io
import json
import secrets
import threading
import time

from PIL import Image
from playwright.sync_api import sync_playwright, expect

from compute_fixture import (
    ComputeWorker,
    EXPECTED_TOOLS,
    _Client,
    _hybrid,
    _mkdir_private,
    _wait_for_status,
)
from firecracker.service import PrivateVM, exchange

SHARE = "/v1/compute/previews"
LIST = "/v1/workspace/previews"

# Each response depends on the number of *real* GETs. A forwarded header,
# a path change, hidden prefetch, retry or script execution fails the check.
SERVICE = r"""
alarm 100;
my $s = IO::Socket::INET->new(LocalAddr=>$ARGV[0], LocalPort=>3001,
    Proto=>"tcp", Listen=>1) or die;
$|=1; print "service-ready\n";
local $/="\r\n\r\n";
for (1..7) {
    my $client = $s->accept() or die;
    die unless <$client> eq "GET / HTTP/1.1\r\nHost: 127.0.0.1:3001\r\nConnection: close\r\n\r\n";
    my $color = $_ == 1 ? "234567" : "168460";
    my $body = qq{<!doctype html><style>body{background:#$color;color:white}</style>
        <h1>Active projects: $_</h1><img src="https://preview.invalid/leak">
        <script>document.body.style.background="red";fetch("/api/session")</script>
        <p>private-rc37-application</p>};
    my $status = $_ == 7 ? "302 Found\r\nLocation: http://127.0.0.1:3001/unexpected" : "200 OK";
    print $client "HTTP/1.1 $status\r\nContent-Type: text/html; charset=utf-8\r\n",
        "Set-Cookie: private-rc37-cookie=yes\r\nContent-Length: ", length($body), "\r\n\r\n", $body;
    close $client;
}
print "service-finished\n";
"""


class PreviewWorker(ComputeWorker):
    """Placement and unit records are simulated. Guest network, vsock and disk are real."""

    def __init__(self, cleanup, lab):
        super().__init__()
        self.vm = PrivateVM(lab, cleanup, loopback=True)
        self.reads = 0
        self.checking = threading.Event()
        self.resume = threading.Event()
        self.resume.set()

    def handle(self, op, args, cells):
        if op == "status" and not self.resume.is_set():
            self.checking.set()
            assert self.resume.wait(4), "preview status barrier timed out"
        if op == "run":
            if "--network" not in args:
                args = [*args, "--network", "none"]
            record = self.vm.launch(args)
            self.guests[record["id"]] = dict(record=record, files={}, commands=[])
            cells[record["id"]] = dict(record)
            return record, None
        if op == "app-preview":
            assert len(args) == 4 and args[1] == self.vm.ref and args[2] == "3001"
            assert int(time.time()) < int(args[3]) <= int(time.time()) + 60
            self.reads += 1
            reply = exchange(self.vm.host, args)
            if "error" in reply:
                return None, "guest refused preview"
            return reply, None
        if op in ("stop", "start", "delete"):
            assert args[1] == self.vm.ref
            if op == "delete":
                self.vm.change("stop")
            self.vm.change(op)
        return super().handle(op, args, cells)


REQUEST = """async ({id, count=1, start=false}) => {
  const me = await (await fetch('/api/session')).json();
  const run = async () => {
    const headers = {'X-Cells-View':'previews','X-Cells-CSRF':me.csrf};
    const options = {headers,cache:'no-store'};
    if (id) {
      headers['Content-Type'] = 'application/json';
      options.method='POST';
      options.body=JSON.stringify({preview_id:id});
    }
    const r = await fetch('/api/workspace',options);
    if (r.headers.get('cache-control')!=='no-store' ||
        !r.headers.get('vary')?.toLowerCase().includes('x-cells-view')) throw Error('cache policy');
    return [r.status, r.ok ? await r.json() : await r.text()];
  };
  const waiting = Promise.all(Array.from({length:count},run));
  if (start) {window.pending = waiting;return;}
  return waiting;
}"""


def listing(page):
    ((status, result),) = page.evaluate(REQUEST, {})
    assert status == 200 and set(result) == {"previews", "observed_at"}
    assert abs(result["observed_at"] - time.time()) < 6
    return result["previews"]


def refuse(page, key):
    ((code, body),) = page.evaluate(REQUEST, {"id": key})
    assert code == 409 and not body, code


def check_image(encoded, expected):
    with Image.open(io.BytesIO(base64.b64decode(encoded, validate=True))) as image:
        assert image.format == "PNG" and image.mode == "RGB" and image.size == (960, 540)
        assert image.getpixel((500, 500)) == expected
        assert len(image.getcolors(100000)) > 8  # the app text is visible


def verify_previews(tmp, portal, open_mcp, sql, worker, renderer, api, curl, restart, replace_link):
    origin, pin, enter, _ = portal
    start = time.monotonic()

    def client(name, who="one"):
        return _Client(
            *open_mcp(compute=_mkdir_private(tmp / ("preview-" + name)), principal="compute-" + who)
        )

    runner, other, fresh = client("one"), client("two", "two"), client("fresh")
    assert {t["name"] for t in runner.tools()} == set(EXPECTED_TOOLS) | {
        "share_app_preview",
        "revoke_app_preview",
    }
    spec = {"class": "nano", "image": "ubuntu", "ttl": 300}
    while runner.call("preview_cell", **spec)["decision"] != "fits":
        assert time.monotonic() - start < 20
        time.sleep(0.15)
    launched = runner.call("create_cell", request_id=secrets.token_hex(16), **spec)
    cid = launched["id"]
    cell = dict(cell_id=cid, generation=1)
    assert launched["network"] == "none" and launched["generation"] == 1
    print("PASS isolated Ubuntu app Cell booted, preview-enabled tools discovered")

    def share(seconds=45):
        key = secrets.token_hex(16)
        reply = runner.call(
            "share_app_preview", **cell, request_id=key, port=3001, ttl_seconds=seconds
        )
        expires = reply["expires_at"]
        assert time.time() < expires <= min(launched["expires_at"], time.time() + seconds + 1)
        assert reply == dict(**cell, request_id=key, preview_id=key, port=3001, expires_at=expires)
        return dict(**cell, agent="compute-one", preview_id=key, port=3001, expires_at=expires)

    def revoke(key):
        req = secrets.token_hex(16)
        assert fresh.call("revoke_app_preview", request_id=req, preview_id=key) == {
            "request_id": req,
            "preview_id": key,
            "revoked": True,
        }

    def api_call(who, path, body=None, key=None):
        return _hybrid(
            curl,
            tmp,
            api,
            who,
            "GET" if body is None else "POST",
            path,
            body,
            key,
            idempotency=path.startswith(SHARE),
        )[0]

    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--ignore-certificate-errors-spki-list=" + pin])
        owner = enter(browser, "one", ["cells-users"])
        stranger = enter(browser, "two", ["cells-users", "cells-operators"])
        assert listing(owner) == listing(stranger) == []
        args = dict(**cell, port=3001, ttl_seconds=45)
        other.call("share_app_preview", deny=True, request_id=secrets.token_hex(16), **args)
        for who in ["member-one", "fleet-one", "compute-two", "builder"]:
            assert api_call(who, SHARE, args) in (403, 409)
        for who in ["fleet-one", "compute-one", "builder"]:
            assert api_call(who, LIST) == 403
        for bad in (
            dict(args, agent="compute-two"),
            dict(args, port=3128),
            dict(args, path="/"),
            dict(args, ttl_seconds=61),
            dict(args, ttl_seconds=4),
        ):
            assert api_call("compute-one", SHARE, bad) == 400
        record = share()
        key = record["preview_id"]
        assert listing(owner) == [record] and listing(stranger) == []
        other.call(
            "revoke_app_preview", deny=True, preview_id=key, request_id=secrets.token_hex(16)
        )
        refuse(stranger, key)
        assert api_call("compute-one", SHARE, args, key) == 409
        assert api_call("compute-one", SHARE, args) == 409
        assert (
            sql("select count(*) from operations where verb='preview-share' and state='ok'") == "1"
        )
        assert listing(owner) == [record] and worker.reads == 0
        revoke(key)
        assert listing(owner) == []
        refuse(owner, key)
        # Revoke an already selected grant while its status preflight is
        # blocked on the worker. No second job may reach the guest.
        selected = share()["preview_id"]
        worker.resume.clear()
        try:
            owner.evaluate(REQUEST, {"id": selected, "start": True})
            assert worker.checking.wait(2)
            revoke(selected)
        finally:
            worker.resume.set()
        assert owner.evaluate("() => window.pending") == [[409, ""]]
        assert worker.reads == 0 and not listing(owner)
        # Three more rejected duplicate request IDs fill this runner's
        # ten-second bucket without creating grants or spending the last one.
        expiring = share(12)
        for _ in range(3):
            assert api_call("compute-one", SHARE, args, key) == 409
        assert api_call("compute-one", SHARE, args) == 429
        assert listing(owner) == [expiring] and worker.reads == 0
        time.sleep(max(0, expiring["expires_at"] - time.time()) + 0.1)
        refuse(owner, expiring["preview_id"])
        assert not listing(owner) and worker.reads == 0
        print(
            "PASS owner and role boundaries, duplicate reservation, early revocation, rate limit and expiry before use"
        )

        with worker.vm.service(SERVICE):
            record = share()
            key = record["preview_id"]
            results = owner.evaluate(REQUEST, {"id": key, "count": 2})
            assert sorted(r[0] for r in results) == [200, 409], [r[0] for r in results]
            result = next(r[1] for r in results if r[0] == 200)
            assert set(result) == {"png", "preview", "observed_at"} and result["preview"] == record
            check_image(result["png"], (35, 69, 103))
            assert worker.reads == renderer.calls == 1 and not listing(owner)
            refuse(owner, key)
            print("PASS concurrent spend produced one GET and one image, replay rejected")

            record = share(12)
            page = enter(browser, "one", ["cells-users"])
            page.get_by_role("link", name="Cells", exact=True).click()
            panel = page.get_by_role("region", name="App snapshots")
            button = panel.get_by_role(
                "button",
                name="View snapshot for " + worker.guests[cid]["record"]["name"] + " on port 3001",
            )
            expect(button).to_be_visible()
            assert worker.reads == 1
            button.click()
            picture = panel.locator("img")
            expect(picture).to_be_visible()
            src = picture.get_attribute("src")
            assert src.startswith("data:image/png;base64,")
            check_image(src.split(",", 1)[1], (22, 132, 96))
            assert worker.reads == renderer.calls == 2
            assert "private-rc37" not in page.content() and "private-rc37" not in json.dumps(
                page.context.cookies()
            )
            assert page.url.startswith(origin + "/work")
            assert not listing(page)
            panel.get_by_role("button", name="Close preview").click()
            expect(picture).to_have_count(0)
            page.close()
            print(
                "PASS Cells UI displays changed service pixels only, no app markup, script or cookie"
            )

            for fault in ("revoke", "logout", "replace", "expiry"):
                page = enter(browser, "one", ["cells-users"]) if fault == "logout" else owner
                key = share(5 if fault == "expiry" else 30)["preview_id"]
                renderer.rendered.clear()
                renderer.deliver.clear()
                try:
                    page.evaluate(REQUEST, {"id": key, "start": True})
                    assert renderer.rendered.wait(3), fault
                    if fault == "revoke":
                        revoke(key)
                    elif fault == "replace":
                        replace_link()
                        _wait_for_status(fresh, cid, timeout=4, interval=0.15)
                    elif fault == "logout":
                        code = page.evaluate("""async () => {
                            const me=await (await fetch('/api/session')).json();
                            return (await fetch('/auth/logout',{method:'POST',headers:{'X-Cells-CSRF':me.csrf}})).status;
                        }""")
                        assert code == 204, code
                    else:
                        time.sleep(5)
                finally:
                    renderer.deliver.set()
                ((status, body),) = page.evaluate("() => window.pending")
                assert status == (401 if fault == "logout" else 409) and not body, (fault, status)
                refuse(owner, key)
                if fault == "logout":
                    page.close()
            refuse(owner, share()["preview_id"])  # the service returned a redirect
            assert worker.reads == 7 and renderer.calls == 6
            print(
                "PASS in-flight revocation, logout, link replacement, expiry and redirect withheld all pixels"
            )

        stale = share()["preview_id"]
        assert runner.call("stop_cell", **cell)["state"] == "stopped"
        assert not listing(owner)
        assert runner.call("start_cell", **cell)["generation"] == 2
        refuse(owner, stale)
        assert api_call("compute-one", SHARE, args) == 409
        cell["generation"] = 2
        pending = share()["preview_id"]
        restart(lambda roster: None)
        _wait_for_status(runner, cid)
        assert listing(owner) == []
        refuse(owner, pending)
        assert api_call("compute-one", SHARE, dict(args, generation=2), pending) == 409
        assert worker.reads == 7
        assert runner.call("delete_cell", **cell)["disk_removed"]
        assert sql("select count(*) from assignments") == "0"
        assert sql("select count(*) from ownership where released_at is null") == "0"
        browser.close()
    for c in (runner, other, fresh):
        c.close()
    for file in tmp.glob("preview-*/*.json"):
        assert b"private-rc37" not in file.read_bytes()
    assert (
        sql("select count(*) from operations o where row_to_json(o)::text like '%private-rc37%'")
        == "0"
    )
    print(
        f"PASS restart, old generation and replay fences, no app content in journals, zero assignments ({time.monotonic()-start:.1f}s)"
    )
