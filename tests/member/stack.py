"""Gated OIDC member file and PTY access to one real, disposable Ubuntu guest."""

import base64
import re
import secrets
import threading
import time

from playwright.sync_api import expect, sync_playwright

from compute_fixture import (
    ComputeWorker, EXPECTED_TOOLS, _Client, _hybrid, _mkdir_private, _wait_for_status,
)
from firecracker.service import PrivateVM, exchange
from terminal_fixture import foreground_sleep

SHARE = "/v1/compute/access"
PERSONAL = "/v1/workspace/access"


def token():
    return secrets.token_hex(16)


class MemberWorker(ComputeWorker):
    """Placement and service records are simulated. Guest disk, PTY and vsock are real."""

    def __init__(self, cleanup, lab):
        super().__init__()
        self.vm = PrivateVM(lab, cleanup, loopback=True)
        self.member_ops = []
        self.lost = None
        self.stall = None
        self.paused = threading.Event()
        self.next = threading.Event()

    def handle(self, op, args, cells):
        if op == self.lost == "status":
            self.lost = None
            return None, "status unavailable"
        if op == "run":
            if "--network" not in args:
                args = [*args, "--network", "none"]
            record = self.vm.launch(args)
            self.guests[record["id"]] = dict(record=record, files={}, commands=[])
            cells[record["id"]] = dict(record)
            return record, None
        if op == "member":
            assert args[1] == self.vm.ref
            assert int(time.time()) < int(args[2]) <= int(time.time()) + 120
            action = args[3]
            assert action in {"entries", "file", "agent-open", "agent-input", "agent-read", "agent-resize", "drop"}
            self.member_ops.append(action)
            response = exchange(self.vm.host, args)
            if "error" in response:
                return None, "guest refused member operation"
            if self.lost == action:
                self.lost = None
                return None, "missing guest reply"
            if self.stall == action:
                self.paused.set()
                assert self.next.wait(5)
            return response, None
        if op in ("stop", "start", "delete"):
            assert args[1] == self.vm.ref
            if op == "delete":
                self.vm.change("stop")
            self.vm.change(op)
        return super().handle(op, args, cells)


REQUEST = """async ({data, count=1, defer=false}) => {
  const me = await (await fetch('/api/session')).json();
  async function once() {
    const headers = {'X-Cells-View':'access', 'X-Cells-CSRF':me.csrf};
    const opts = {headers,cache:'no-store'};
    if (data) {
      opts.method = 'POST';
      headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(data);
    }
    const r=await fetch('/api/workspace',opts);
    if (r.headers.get('cache-control')!=='no-store' ||
        !r.headers.get('vary')?.toLowerCase().includes('x-cells-view')) throw Error('cache policy');
    return [r.status, r.ok ? await r.json() : await r.text()];
  }
  const p = Promise.all(Array.from({length:count},once));
  if (defer) {window.pending=p;return;}
  return p;
}"""


def call(page, data=None, code=200):
    ((actual, body),) = page.evaluate(REQUEST, {"data": data})
    assert actual == code, ((data or {}).get("action", "offers"), code, actual)
    if code != 200:
        assert not body
        return
    assert abs(body["observed_at"] - time.time()) < 6
    for item in body.get("offers", []) if data is None else [body["offer"]]:
        assert set(item) == {"access_id", "agent", "access", "cell_id", "generation", "expires_at", "attached"}
    if data is None:
        assert set(body) == {"observed_at", "offers"}
        return body["offers"]
    assert set(body) == {"observed_at", "offer", "result"}
    assert body["offer"]["access_id"] == data["access_id"] and body["offer"]["attached"]
    return body["result"]


def wait_for(page, tab, wanted, cursor):
    data = b""
    deadline = time.monotonic() + 6
    while wanted not in data:
        assert len(data) < 131072 and time.monotonic() < deadline, "terminal marker absent"
        chunk = call(page, dict(tab, action="read", cursor=cursor))
        assert chunk["cursor"] == cursor and not chunk["done"]
        output = base64.b64decode(chunk["data"], validate=True)
        cursor += len(output)
        assert chunk["next_cursor"] == cursor
        data += output
    return cursor


def send(tab, sequence, text):
    return dict(tab, action="input", sequence=sequence, data=base64.b64encode(text).decode())


def panel(page, worker):
    """Drive the actual bundle and session rather than its fetch helper."""
    errors = []
    page.on("pageerror", lambda error: errors.append(type(error).__name__))
    page.on("console", lambda message: errors.append("CSP") if "Content Security Policy" in message.text else None)
    page.get_by_role("link", name="Cells", exact=True).click()
    view = page.get_by_role("region", name="Agent access")
    before = worker.member_ops.count("agent-open")
    view.get_by_role("button", name=re.compile("^Open terminal for sandbox-")).click()
    keys = view.get_by_role("textbox", name="Terminal input")
    out = view.locator("[data-output]")
    expect(keys).to_be_visible()
    # Prove the shell sees our keystrokes, including mixed Unicode.
    keys.fill("stty -echo; printf '%s%s 👋\\n' PANEL_ READY")
    keys.press("Enter")
    expect(out).to_contain_text("PANEL_READY 👋")
    assert worker.member_ops.count("agent-open") == before + 1
    resizes = worker.member_ops.count("agent-resize")
    page.set_viewport_size({"width": 390, "height": 780})
    expect(view.locator(".shell-title")).to_contain_text("× 16")
    assert worker.member_ops.count("agent-resize") > resizes

    # Simulate losing a successful input reply. The browser must discard
    # session data, then resume manually without a second input or shell.
    worker.lost = "agent-input"
    count = worker.member_ops.count("agent-input")
    keys.press("x")
    expect(out).to_have_count(0)
    expect(view.get_by_role("status")).to_contain_text("Connection interrupted")
    assert worker.lost is None
    view.get_by_role("button", name=re.compile("^Resume terminal for sandbox-")).click()
    expect(keys).to_be_visible()
    assert worker.member_ops.count("agent-open") == before + 1
    assert worker.member_ops.count("agent-input") == count + 1
    keys.fill("=OK; printf '%s%s\\n' RESUMED_ \"$x\"")
    keys.press("Enter")
    expect(out).to_contain_text("RESUMED_OK")
    page.set_viewport_size({"width": 1280, "height": 900})
    view.get_by_role("button", name="Files", exact=True).click()
    view.locator('[data-entry="logs"]').click()
    view.locator('[data-entry="trace"]').click()
    expect(view.locator("[data-preview=text]")).to_have_text("rc38-private-data")
    view.locator("[data-files-back]").click()
    view.locator('[data-entry="large"]').click()
    expect(view.locator("[data-preview=hex]")).to_be_visible()
    expect(view.locator("[data-truncated]")).to_contain_text("256")
    view.get_by_role("button", name="Terminal", exact=True).click()
    expect(out).to_contain_text("RESUMED_OK")
    view.get_by_role("button", name="Close session").click()
    expect(view.get_by_role("status")).to_have_text("Session closed.")
    expect(out).to_have_count(0)
    assert "rc38-private-data" not in page.content()
    assert not errors, errors
    assert worker.member_ops[-1] == "drop"
    print("PASS signed browser shell, Unicode, responsive PTY resize, explicit resume after lost input, files and close")


def verify_member(tmp, portal, open_mcp, sql, worker, api, curl, restart, replace_link):
    _, pin, enter, _ = portal
    start = time.monotonic()

    def client(name, who="one"):
        return _Client(*open_mcp(compute=_mkdir_private(tmp / ("access-" + name)), principal="compute-" + who))

    runner, other, fresh = client("one"), client("two", "two"), client("fresh")
    assert {t["name"] for t in runner.tools()} == set(EXPECTED_TOOLS) | {
        "share_cell_access", "revoke_cell_access",
    }
    spec = {"class": "nano", "image": "ubuntu", "ttl": 300}
    runner.wait_for_fit(spec, start + 20)
    launched = runner.call("create_cell", request_id=token(), **spec)
    cid = launched["id"]
    cell = dict(cell_id=cid, generation=1)
    assert launched["network"] == "none" and launched["generation"] == 1

    def share(mode, seconds=90):
        key = token()
        reply = runner.call("share_cell_access", **cell, access=mode, request_id=key, ttl_seconds=seconds)
        expires = reply["expires_at"]
        assert time.time() < expires <= min(launched["expires_at"], time.time() + seconds + 1)
        assert reply == dict(**cell, request_id=key, access_id=key, access=mode, expires_at=expires)
        return dict(access_id=key, attachment=token())

    def revoke(tab):
        key = token()
        access_id = tab["access_id"]
        assert fresh.call("revoke_cell_access", request_id=key, access_id=access_id) == {
            "request_id": key, "access_id": access_id, "revoked": True,
        }

    def direct(who, path, data, key=None):
        return _hybrid(curl, tmp, api, who, "POST", path, data, key, idempotency=path == SHARE)[0]

    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--ignore-certificate-errors-spki-list=" + pin])
        owner = enter(browser, "one", ["cells-users"])
        same = enter(browser, "one", ["cells-users"])
        stranger = enter(browser, "two", ["cells-users", "cells-operators"])
        assert call(owner) == call(same) == call(stranger) == []
        spec = dict(**cell, access="terminal", ttl_seconds=90)
        for who in ("member-one", "fleet-one", "compute-one", "builder"):
            assert direct(who, PERSONAL, {"action": "offers"}) == 403
        for who in ("member-one", "fleet-one", "compute-two", "builder"):
            assert direct(who, SHARE, spec) in (403, 409)
        for bad in (dict(spec, owner="member-two"), dict(spec, access="root"), dict(spec, ttl_seconds=121)):
            assert direct("compute-one", SHARE, bad) == 400
        other.call("share_cell_access", request_id=token(), **spec, deny=True)
        tab = share("terminal")
        grant = tab["access_id"]
        other.call("revoke_cell_access", request_id=token(), access_id=grant, deny=True)
        assert direct("compute-one", SHARE, spec, grant) == 409
        assert direct("compute-one", SHARE, spec) == 409
        offers = call(owner)
        assert call(same) == offers and call(stranger) == [] and not worker.member_ops
        assert len(offers) == 1 and offers[0]["access_id"] == grant and not offers[0]["attached"]
        call(stranger, dict(tab, action="connect_terminal", rows=24, cols=80), 409)
        call(owner, dict(tab, action="read", cursor=0), 409)
        assert not worker.member_ops
        request = dict(tab, action="connect_terminal", rows=24, cols=80)
        # Failed status must not consume a grant before open reaches a guest.
        worker.lost = "status"
        call(owner, request, 409)
        assert worker.lost is None and not worker.member_ops
        assert call(owner) == call(same) == offers
        pair = owner.evaluate(REQUEST, {"data": request, "count": 2})
        assert sorted(status for status, _ in pair) == [200, 409]
        assert worker.member_ops == ["agent-open"]
        assert not call(same) and call(owner)[0]["attached"]
        call(same, dict(tab, action="resume", attachment=token()), 409)
        call(stranger, dict(tab, action="entries", path=""), 409)
        assert call(owner, dict(tab, action="resize", rows=31, cols=103, sequence=1)) == {"sequence": 1}
        print("PASS linked agent, separate login, foreign member, proof, duplicate connect and resize")

        # A failed resume cannot evict an existing tab.
        worker.lost = "agent-read"
        call(owner, dict(tab, action="resume", attachment=token()), 409)
        assert worker.lost is None
        assert call(owner, dict(tab, action="entries", path=""))["entries"] == []

        # Deliberately drop a successful input acknowledgement. No retry.
        cmd = (
            b"stty -echo; mkdir logs; printf X >> logs/once; ln -s /etc/passwd logs/link; "
            b"printf 'rc38-private-data' > logs/trace; mkfifo logs/pipe; "
            b"head -c 35000 /dev/zero > logs/large; "
            b"printf '\\n%s%s %s\\n' RC38_ SIZE \"$(stty size)\"\n"
        )
        worker.lost = "agent-input"
        call(owner, send(tab, 2, cmd), 409)
        assert worker.lost is None
        owner.reload()
        old, tab = tab, dict(tab, attachment=token())
        resumed = call(owner, dict(tab, action="resume"))
        assert resumed["sequence"] == 2 and resumed["cursor"] == 0
        assert call(owner, dict(tab, action="read", cursor=0)) == resumed
        call(owner, dict(old, action="read", cursor=0), 409)
        call(owner, send(tab, 2, cmd), 409)
        cursor = wait_for(owner, tab, b"RC38_SIZE 31 103", 0)
        assert worker.member_ops.count("agent-open") == 1
        data = call(owner, dict(tab, action="file", path="logs/once"))
        assert data == {"data": "WA==", "size": 1, "truncated": False}
        # Wait until sleep actually owns the terminal. Bash skips later
        # commands on an interrupted line, so read the status at the prompt.
        assert call(owner, send(tab, 3, foreground_sleep())) == {"sequence": 3}
        cursor = wait_for(owner, tab, b"running:sleep!", cursor)
        assert call(owner, send(tab, 4, b"\x03")) == {"sequence": 4}
        wait_for(owner, tab, b"exit-status:130!", cursor)
        assert call(owner, dict(tab, action="close")) == {"closed": True}
        assert worker.member_ops[-1] == "drop" and not call(owner)
        print("PASS Ubuntu PTY interrupt, missing input acknowledgement, one side effect, cursor replay and tab takeover")

        files = share("files")
        call(owner, dict(files, action="connect_terminal", rows=24, cols=80), 409)
        assert call(owner, dict(files, action="connect_files")) == {}
        prior = worker.member_ops.copy()
        for invalid in ("../passwd", "/etc/passwd", ".ssh/key", "logs//once"):
            call(owner, dict(files, action="file", path=invalid), 400)
        call(owner, send(files, 1, b"pwd\n"), 409)
        assert worker.member_ops == prior
        listing = call(owner, dict(files, action="entries", path="logs"))
        assert [row["name"] for row in listing["entries"]] == ["large", "once", "trace"]
        assert listing["truncated"]
        for forbidden in ("logs/link", "logs/pipe"):
            call(owner, dict(files, action="file", path=forbidden), 409)
        large = call(owner, dict(files, action="file", path="logs/large"))
        assert large["truncated"] and large["size"] == 35000
        assert base64.b64decode(large["data"], validate=True) == bytes(32768)
        def withheld(page, grant, event, code):
            # Let the worker finish a real guest file read, then stop before delivery.
            worker.stall = "file"
            worker.paused.clear()
            worker.next.clear()
            try:
                page.evaluate(REQUEST, {"defer": True, "data": dict(grant, action="file", path="logs/trace")})
                assert worker.paused.wait(3)
                event()
            finally:
                worker.stall = None
                worker.next.set()
            assert page.evaluate("() => window.pending") == [[code, ""]]

        withheld(owner, files, lambda: revoke(files), 409)
        call(owner, dict(files, action="entries", path=""), 409)
        print("PASS read-only files, path confinement, symlink and FIFO refusal, bounded 32 KiB read, withdrawal during delivery")

        share("terminal")
        panel(same, worker)
        same.close()
        assert not call(owner)

        def leave_job(tab, verify=False):
            call(owner, dict(tab, action="connect_terminal", rows=24, cols=80))
            # A background process in a second job group keeps a reference to
            # /work even after its terminal disappears. HUP alone cannot clean it.
            probe = (
                b"stty -echo; dead(){ [ ! -e /proc/$1 ] || grep -Eq '^State:.*[ZX]' /proc/$1/status; }; "
                b"read shell job < logs/pids; dead $shell && dead $job && printf '%s%s\\n' JOBS_ GONE\n"
            )
            spawn = (
                b"stty -echo; (trap '' HUP; exec sleep 90) </dev/null >/dev/null 2>&1 & job=$!; "
                b"printf '%s %s\\n' $$ $job > logs/pids; "
                b"for i in {1..60}; do if [[ $(</proc/$job/comm) = sleep ]] && kill -0 $job; then "
                b"printf '%s%s\\n' JOB_ RUNNING; break; fi; sleep .02; done\n"
            )
            call(owner, send(tab, 1, probe if verify else spawn))
            wait_for(owner, tab, b"JOBS_GONE" if verify else b"JOB_RUNNING", 0)

        # A replacement control link ends all access. No later cleanup can
        # reach the old shell. Its own guest timer has to reap the job.
        lost = share("terminal", 15)
        terminal_end = call(owner)[0]["expires_at"]
        leave_job(lost)
        drops = worker.member_ops.count("drop")
        replace_link()
        _wait_for_status(fresh, cid)
        assert not call(owner)
        call(owner, dict(lost, action="read", cursor=0), 409)
        # The diskless host boots with whole-second time and no RTC.
        # Separate the two expiry probes by the permitted clock skew.
        # The abandoned guest's own deadline stays at fifteen seconds.
        expiring = share("files", 20)
        expires = call(owner)[0]["expires_at"]
        assert expires >= terminal_end + 5
        call(owner, dict(expiring, action="connect_files"))
        # Avoid initiating a request with less than a second remaining.
        time.sleep(max(0, expires - time.time() - 2))
        withheld(owner, expiring, lambda: time.sleep(max(0, expires - time.time()) + 0.2), 409)
        assert not call(owner) and worker.member_ops.count("drop") == drops
        # A missing open reply is ambiguous. A new login cannot bind, and
        # recovery has to ask the original shell without another launch.
        lost_open = share("terminal")
        worker.lost = "agent-open"
        opens = worker.member_ops.count("agent-open")
        connect = dict(lost_open, action="connect_terminal", rows=24, cols=80)
        call(owner, connect, 409)
        assert worker.member_ops.count("agent-open") == opens + 1, "open never reached guest"
        assert worker.lost is None, "guest refused open before the lost-reply injection"
        bound = call(owner)
        assert len(bound) == 1 and bound[0]["attached"], "ambiguous open lost its login binding"
        second_login = enter(browser, "one", ["cells-users"])
        assert call(second_login) == []
        call(second_login, dict(lost_open, action="resume", attachment=token()), 409)
        second_login.close()
        call(owner, connect, 409)
        resumed = dict(lost_open, attachment=token())
        frame = call(owner, dict(resumed, action="resume"))
        assert frame["cursor"] == frame["sequence"] == 0 and not frame["done"]
        revoke(resumed)
        assert not call(owner) and worker.member_ops.count("agent-open") == opens + 1
        assert worker.member_ops[-1] == "drop"
        print("PASS ambiguous open resumes the original shell, terminal revocation drops its channel")

        proof = share("terminal")
        leave_job(proof, verify=True)
        call(owner, dict(proof, action="close"))
        print("PASS worker replacement, late file discarded at expiry and abandoned PTY jobs gone without a controller drop")

        leaving = enter(browser, "one", ["cells-users"])
        abandoned = share("files")
        call(leaving, dict(abandoned, action="connect_files"))

        def logout():
            assert leaving.evaluate("""async () => {
                const me=await (await fetch('/api/session')).json();
                return (await fetch('/auth/logout',{method:'POST',headers:{'X-Cells-CSRF':me.csrf}})).status;
            }""") == 204

        withheld(leaving, abandoned, logout, 401)
        leaving.close()
        call(owner, dict(abandoned, action="resume", attachment=token()), 409)
        assert not call(owner)
        print("PASS logout during a real guest read withholds bytes and rejects a second login")

        # The only assignment here is in the disposable PostgreSQL instance.
        # Replacing its host during a successful file read must end authority,
        # including after the original row is restored.
        moved = share("files")
        call(owner, dict(moved, action="connect_files"))
        assert sql("select count(*) from assignments") == "1"
        assert sql("select host from assignments") == "worker"

        def move():
            assert sql("update assignments set host='other' where host='worker'") == "UPDATE 1"

        try:
            withheld(owner, moved, move, 409)
        finally:
            assert sql("update assignments set host='worker' where host='other'") == "UPDATE 1"
        before = worker.member_ops.copy()
        assert not call(owner)
        call(owner, dict(moved, action="file", path="logs/trace"), 409)
        assert worker.member_ops == before
        print("PASS reassignment during delivery discards late bytes and restoring the assignment cannot revive access")

        stale = share("terminal")
        leave_job(stale)
        assert runner.call("stop_cell", **cell)["state"] == "stopped"
        assert not call(owner)
        assert runner.call("start_cell", **cell)["generation"] == 2
        cell["generation"] = 2
        call(owner, dict(stale, action="resume", attachment=token()), 409)
        pending = share("files")
        restart(lambda roster: None)
        _wait_for_status(runner, cid)
        assert not call(owner)
        call(owner, dict(pending, action="connect_files"), 409)
        assert direct("compute-one", SHARE, dict(spec, generation=2), pending["access_id"]) == 409
        assert runner.call("delete_cell", **cell)["disk_removed"]
        assert sql("select count(*) from assignments") == "0"
        assert sql("select count(*) from ownership where released_at is null") == "0"
        browser.close()
    for client in (runner, other, fresh):
        client.close()
    for file in tmp.glob("access-*/**/*.json"):
        assert b"rc38-private-data" not in file.read_bytes() and b"logs/trace" not in file.read_bytes()
    for needle in ("rc38-private-data", "logs/trace", base64.b64encode(cmd).decode()):
        assert sql(f"select count(*) from operations o where row_to_json(o)::text like '%{needle}%'") == "0"
    print(f"PASS lifecycle, restart, audit hygiene, disk removal and zero assignments ({time.monotonic()-start:.1f}s)")
