"""Intercepted signed-in portal against CELLS_TEST_DIST built with VITE_CELLS_MEMBER=1."""

import base64
import os
import re
import time
from collections import deque
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


def b64(data):
    return base64.b64encode(data).decode("ascii")


DIST = Path(os.environ["CELLS_TEST_DIST"]).resolve()
ORIGIN = "https://work.invalid"
URL = ORIGIN + "/work#cells"
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "font-src 'self'; connect-src 'self'; base-uri 'none'; object-src 'none'; "
    "frame-ancestors 'none'; form-action 'none'"
)
SESSION = dict(name="alex", csrf="fixture-csrf", admin=False, fleet_role=None, expires_in=1800)
AGENT = "api-builder"
MARK = "private-canary"
PRIVATE = re.compile("|".join(("[0-9a-f]{32}", MARK, b64(MARK.encode()), SESSION["csrf"])))
CELLS = [dict(id="c-" + c * 32, name="sandbox-" + c * 12, created_at=int(time.time()) - 60)
         for c in "ab"]
FILES, TERM = [dict(access_id=str(i + 1) * 32, agent=AGENT, cell_id=CELLS[i]["id"],
                    access=mode, generation=3, attached=False, expires_at=int(time.time()) + 110)
               for i, mode in enumerate(("files", "terminal"))]
ROOT = dict(entries=[dict(name="logs", kind="directory", size=None)], truncated=True)
errors = []


class Portal:
    def __init__(self):
        self.offers = [FILES, TERM]
        self.steps, self.chunks, self.tabs = deque(), deque(), set()
        self.active = self.bad_ack = None
        self.cursor = self.sequence = self.jump = 0

    def now(self):
        return int(time.time()) + self.jump

    def want(self, action, result, **fields):
        self.steps.append((dict(action=action, **fields), result))

    def frame(self, data):
        start = self.cursor
        self.cursor += len(data)
        return dict(cursor=start, next_cursor=self.cursor, sequence=self.sequence,
                    data=b64(data), done=False)

    def post(self, cmd):
        action = cmd["action"]
        key, tab = cmd.pop("access_id"), cmd.pop("attachment")
        if action in ("connect_files", "connect_terminal", "resume"):
            assert self.active is None and self.steps, "unrequested connection"
            assert re.fullmatch("[0-9a-f]{32}", tab) and tab != key and tab not in self.tabs
            self.tabs.add(tab)
            offer = FILES if action == "connect_files" else TERM
            offer["attached"] = True
            self.active = (offer, tab)
        assert self.active, "POST outside an active session"
        offer, attachment = self.active
        assert (key, tab) == (offer["access_id"], attachment), "attachment changed"
        if action in ("read", "input", "resize"):
            assert offer is TERM, "terminal operation on read-only grant"
        if action in ("input", "resize"):
            self.sequence += 1
            assert cmd.pop("sequence") == self.sequence, "terminal sequence mismatch"
        # Only reads and resizes can be initiated by the terminal itself.
        if action == "read":
            assert cmd == dict(action="read", cursor=self.cursor), "wrong read cursor"
            result = self.frame(self.chunks.popleft() if self.chunks else b"")
        elif action == "resize":
            rows, cols = cmd["rows"], cmd["cols"]
            assert 20 <= cols <= 160 and rows == (16 if cols < 55 else 24)
            assert cmd == dict(action=action, rows=rows, cols=cols), "unexpected resize fields"
            self.size = (cols, rows)
        else:
            assert self.steps, "unsolicited or replayed command"
            wanted, result = self.steps.popleft()
            assert cmd == wanted, "unexpected command, expected " + wanted["action"]
        if action in ("input", "resize"):
            result = dict(sequence=self.sequence)
            if self.bad_ack == action:
                result["sequence"] -= 1
                self.active = self.bad_ack = None
        if action == "close":
            self.offers.remove(offer)
            self.active = None
        return dict(observed_at=self.now(), offer=offer, result=result)

    def intercept(self, route):
        req = route.request
        path, headers = urlsplit(req.url).path, req.all_headers()
        respond = partial(route.fulfill, headers={"Content-Security-Policy": CSP})
        workspace = path == "/api/workspace"
        assert headers.pop("x-cells-csrf", None) == (SESSION["csrf"] if workspace else None)
        if req.url not in (ORIGIN + path, URL) or PRIVATE.search(req.url + str(headers)):
            errors.append("external request, query or leaked data")
            return route.abort()
        view = headers.get("x-cells-view")
        assert not {"authorization", "cookie", "x-cells-console"}.intersection(headers)
        if req.method == "POST":
            assert workspace and view == "access" and headers["origin"] == ORIGIN
            assert headers["content-type"] == "application/json" and len(req.post_data_buffer) <= 8192
            try:
                return respond(json=self.post(req.post_data_json))
            except (AssertionError, KeyError, ValueError, TypeError):
                errors.append("invalid or unsolicited POST")
                raise
        assert req.method == "GET" and req.post_data is None
        if workspace:
            assert view in (None, "access")
            at = self.now()
            if view:
                if isinstance(self.offers, int):
                    return respond(status=self.offers)
                return respond(json=dict(observed_at=at, offers=self.offers))
            live = dict(state="running", generation=3, observed_at=at, expires_at=at + 600)
            agent = dict(name=AGENT, quota=2, used=2, cells=[dict(c, observation=live) for c in CELLS])
            return respond(json=dict(observed_at=at, agents=[agent]))
        assert view is None
        if path == "/work":
            return respond(path=DIST / "work.html")
        if path.startswith("/assets/"):
            asset = (DIST / path[1:]).resolve()
            assert DIST / "assets" in asset.parents and asset.is_file()
            return respond(path=asset)
        if path == "/api/session":
            return respond(json=SESSION)
        errors.append("unexpected endpoint")
        route.abort()


with sync_playwright() as pw:
    portal = Portal()
    browser = pw.chromium.launch()
    page = browser.new_page(service_workers="block")
    page.context.route("**/*", portal.intercept)
    page.context.route_web_socket("**/*", lambda ws: errors.append("websocket"))
    page.on("pageerror", lambda exc: errors.append("page error"))
    page.on("framenavigated", lambda f: errors.append("navigation") if f.url != URL else None)
    page.on("console", lambda m: errors.append("console leak") if PRIVATE.search(m.text) else None)
    page.add_init_script("""window.unsafe = false;
        addEventListener("securitypolicyviolation", () => window.unsafe = true);
        for (const method of ["writeText", "write", "read", "readText"])
            navigator.clipboard[method] = async () => { window.unsafe = true };""")
    page.set_default_timeout(5000)
    page.clock.install()
    page.goto(URL)
    panel = page.get_by_role("region", name="Agent access")
    files = panel.locator("[data-files]")
    preview = files.locator("[data-preview]")
    output = panel.locator("[data-output]")
    keys = panel.get_by_role("textbox", name="Terminal input")

    def button(name):
        return panel.get_by_role("button", name=name, exact=True)

    def posted(action):
        return page.expect_response(lambda r: r.request.method == "POST" and
                                    r.request.post_data_json["action"] == action)

    def audit():
        assert not portal.steps and not portal.bad_ack, "expected command missing"
        assert page.url == URL and len(page.context.pages) == 1 and not page.context.cookies()
        assert not panel.locator("a, img, object, script, iframe, embed, canvas, [href]").count()
        assert page.evaluate("""async ([marker, ...secrets]) => {
            const html = document.documentElement.cloneNode(true);
            const state = JSON.stringify(history.state) + window.name;
            const exposed = html.outerHTML + state;
            html.querySelectorAll("[data-preview]").forEach(e => e.replaceChildren());
            return !window.unsafe && !localStorage.length && !sessionStorage.length &&
                !(await indexedDB.databases()).length && !(await caches.keys()).length &&
                !(html.outerHTML + state).includes(marker) && !secrets.some(s => exposed.includes(s));
        }""", [MARK, b64(MARK.encode()), SESSION["csrf"], FILES["access_id"],
               TERM["access_id"], *portal.tabs]), "private state or clipboard/CSP violation"
        assert not errors, errors

    def widths(shell=False):
        colors = set()
        for scheme in ("light", "dark"):
            page.emulate_media(color_scheme=scheme)
            for width in (320, 390, 768, 1440):
                with posted("resize") if shell else nullcontext():
                    page.set_viewport_size({"width": width, "height": 850})
                page.evaluate("document.fonts.ready")
                if shell:
                    cols, rows = portal.size
                    assert rows == (16 if width <= 390 else 24), (scheme, width)
                    expect(panel.get_by_text(f"{cols} × {rows}", exact=True)).to_be_visible()
                assert panel.evaluate("""p => {
                    const box = p.getBoundingClientRect();
                    return document.documentElement.scrollWidth <= innerWidth &&
                        [...p.querySelectorAll("button, h2, strong, p, pre, textarea, [role=timer]")]
                        .every(el => {
                            const r = el.getBoundingClientRect();
                            return r.width && r.height && r.left >= box.left && r.right <= box.right &&
                                getComputedStyle(el).visibility === "visible" &&
                                (el.matches("pre") || el.scrollWidth <= el.clientWidth + 1);
                        });
                }"""), (scheme, width)
            colors.add(panel.evaluate("p => getComputedStyle(p).backgroundColor"))
        assert len(colors) == 2
        audit()

    def relist(offers):
        portal.offers = offers
        button("Refresh access").click()

    def navigate(control, path, result, action="entries", state=None):
        portal.want(action, result, path=path)
        with posted(action):
            control.click()
        expect(files).to_have_attribute("data-state", state or action)
        expect(files).to_have_attribute("data-path", path)

    def advance(seconds):
        portal.jump += seconds
        page.clock.fast_forward(seconds * 1000)

    browse = button("Browse files for " + CELLS[0]["name"])
    terminal = button("Open terminal for " + CELLS[1]["name"])
    resume = button("Resume terminal for " + CELLS[1]["name"])
    expect(page.get_by_role("heading", name="Cells", exact=True)).to_be_visible()
    expect(browse).to_be_enabled()
    expect(terminal).to_be_enabled()
    expect(panel.get_by_role("timer")).to_have_count(2)
    widths()
    for bad in ([TERM, FILES], [FILES, dict(TERM, cell_id=FILES["cell_id"])],
                [dict(FILES, access_id="bad")], [dict(TERM, expires_at=portal.now() - 1)], 503):
        relist(bad)
        expect(panel.get_by_role("alert")).to_be_visible()
        expect(panel.get_by_role("listitem")).to_have_count(0)
        relist([FILES, TERM])
        expect(browse).to_be_enabled()
    relist([dict(FILES, generation=4), dict(TERM, agent="other")])
    expect(panel.get_by_text("No access offers for these Cells.")).to_be_visible()
    relist([FILES, TERM])
    expect(browse).to_be_enabled()
    assert not portal.tabs, "attached before explicit click"

    portal.want("connect_files", {})
    navigate(browse, "", ROOT)
    expect(files.locator("[data-truncated]")).to_be_visible()
    expect(panel.locator("[role=group], textarea, [data-output]")).to_have_count(0)
    entry = files.locator("[data-entry]")
    folder = dict(entries=[dict(name="trace.txt", kind="file", size=32769)], truncated=False)
    navigate(entry, "logs", folder)
    prefix = b'<img src="https://bad.invalid/"><a href="#">private-canary</a>\r\n\t'
    raw = prefix.ljust(32766, b"x") + b"\xe2\x82"
    path = "logs/trace.txt"
    navigate(entry, path, dict(size=32769, data=b64(raw), truncated=True), "file")
    assert preview.text_content() == raw[:-2].decode().replace("\r\n\t", "\n "), "unsafe text render"
    expect(files.locator("[data-truncated]")).to_contain_text("32,768")
    widths()
    refresh = files.locator("[data-files-refresh]")
    for raw in (b"\xff", b"a\0b", "a\u202eb".encode(), b"\x1b[31m" + b"x" * 300):
        navigate(refresh, path, dict(size=len(raw), data=b64(raw), truncated=False), "file")
        expect(preview).to_have_attribute("data-preview", "hex")
        assert preview.text_content().split() == raw[:256].hex(" ").split(), "incorrect hex preview"
    expect(files.locator("[data-truncated]")).to_contain_text("256")
    for bad in (dict(size=1, data="YR==", truncated=False), dict(size=1, data="YQ==", truncated=True)):
        navigate(refresh, path, bad, "file", "error")
        expect(preview).to_have_count(0)
    navigate(button("Back"), "logs", folder)
    navigate(button("Root"), "", ROOT)
    directory = ROOT["entries"][0]
    for invalid in ([dict(directory, name="../escape")], [directory, directory],
                    [dict(directory, kind="symlink")], [dict(directory, size=1)]):
        navigate(refresh, "", dict(entries=invalid, truncated=False), state="error")
        expect(entry).to_have_count(0)
    long_name = "a" * 96
    deep = dict(entries=[dict(directory, name=long_name)], truncated=False)
    navigate(refresh, "", deep)
    for depth in range(1, 4):
        navigate(entry, "/".join([long_name] * depth), deep)
    expect(entry).to_be_disabled()
    portal.want("close", dict(closed=True))
    button("Close session").click()
    expect(files).to_have_count(0)

    portal.chunks.extend([b"\x1b]0;private-canary\x07\x1b]52;c;YQ==\x07\x1b[6n\x1b[1;3",
                          b"1mRED\x1b[0m \xe2", b"\x82", b"\xac\r\n\x1b]8;;https://bad.invalid/\x1b",
                          b"\\<img src=x>link\x1b]8;;\x07\r\nready"])
    portal.want("connect_terminal", dict(sequence=0), rows=24, cols=80)
    terminal.click()
    expect(keys).to_be_focused()
    output.filter(has_text="ready").wait_for()
    assert "RED €" in output.text_content() and "<img src=x>link" in output.text_content(), "split frame"
    assert output.locator(".bold.c1").text_content() == "RED"
    assert not re.search(r"private-canary|bad.invalid|[\x00-\x1f]", output.text_content())
    widths(shell=True)

    def send(data, event):
        portal.want("input", None, data=b64(data))
        with posted("input"):
            event()

    keys.fill("€" * 1366)
    expect(panel.get_by_role("alert")).to_contain_text("Input too long")
    send("€".encode(), lambda: keys.fill("€"))
    send(b"\x1b[A", lambda: keys.press("ArrowUp"))
    send(b"\x03", button("Ctrl+C").click)
    portal.bad_ack = "input"
    send(MARK.encode(), lambda: keys.fill(MARK))
    interrupted = panel.get_by_text("Connection interrupted.", exact=False)
    expect(interrupted).to_be_visible()
    expect(keys).to_have_count(0)
    advance(3)
    audit()
    portal.bad_ack = "resize"
    portal.want("resume", portal.frame(b"first resume"))
    with posted("resize"):
        resume.click()
    expect(interrupted).to_be_visible()
    expect(output).to_have_count(0)
    portal.chunks.append(b" caught up")
    portal.want("resume", portal.frame(b"restored"))
    resume.click()
    output.filter(has_text="restored caught up").wait_for()
    navigate(button("Files"), "", ROOT)
    portal.offers, portal.active = [], None
    advance(4)
    gone = panel.get_by_text("Access is no longer available", exact=False)
    expect(gone).to_be_visible()
    expect(panel.locator("pre, textarea, [data-files]")).to_have_count(0)
    # Expire locally before the next three-second access poll.
    FILES = dict(FILES, access_id="3" * 32, attached=False, expires_at=portal.now() + 2)
    relist([FILES])
    expect(browse).to_be_enabled()
    portal.want("connect_files", {})
    navigate(browse, "", ROOT)
    advance(2)
    expect(gone).to_be_visible()
    expect(files).to_have_count(0)
    audit()
    browser.close()
    print("PASS: member offers, files, terminal, acknowledgements, revocation and layouts")
