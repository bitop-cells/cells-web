"""Intercepted /work#cells against CELLS_TEST_DIST with only VITE_CELLS_INSIGHTS=1."""

import os
import re
from datetime import datetime, timezone
from functools import partial
from itertools import cycle
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

DIST = Path(os.environ["CELLS_TEST_DIST"]).resolve()
ORIGIN = "https://work.invalid"
URL = ORIGIN + "/work#cells"
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "font-src 'self'; connect-src 'self'; base-uri 'none'; object-src 'none'; "
    "frame-ancestors 'none'; form-action 'none'"
)
START = datetime(2026, 1, 2, 12, tzinfo=timezone.utc)
BASE = int(START.timestamp())
SESSION = dict(name="alex", csrf="fixture-csrf", admin=False, fleet_role=None, expires_in=1800)
MARK = "private-command"
PRIVATE = re.compile(r"[a-f0-9]{32}|sandbox-[a-f0-9]{12}|fixture-csrf|private-command|2750000000|13107200")
A, B = [
    dict(
        id="c-" + c * 32,
        name="sandbox-" + c * 12,
        created_at=BASE - 100,
        observation=dict(state=state, generation=3, observed_at=BASE, expires_at=BASE + 900),
    )
    for c, state in (("a", "running"), ("b", "stopped"))
]
agent = dict(name="api-builder", quota=2, used=2, cells=[A, B])
VERBS = dict(run="Launch", create="Create", start="Start", stop="Stop", delete="Delete",
             exec="Command", put="Upload", get="Download")
STATES = dict(dispatched="Sent", ok="Confirmed", unconfirmed="Unconfirmed")
EVENTS = [dict(verb=v, state=s, at=t)
          for v, s, t in zip(cycle(VERBS), cycle(STATES), range(BASE - 20, BASE))]
ZERO = dict(cpu_usage_ns=0, host_memory_bytes=0, host_tasks=0)
NORMAL = ["2.75 s", "12.5 MiB", "17"]
target = reply = None
reads, errors, destinations = [], [], []


def sample(cell, at, patch):
    live = cell["observation"]
    fields = patch.copy()
    metrics = fields.pop("metrics", {})
    if metrics is not None:
        metrics = dict(generation=live["generation"], observed_at=at - 1, expires_at=live["expires_at"],
                       cpu_usage_ns=2_750_000_000, host_memory_bytes=13_107_200, host_tasks=17) | metrics
    return dict(observed_at=at, agent=agent["name"], cell_id=cell["id"], name=cell["name"],
                created_at=cell["created_at"], events=EVENTS[:1], truncated=False, metrics=metrics) | fields


def now():
    return page.evaluate("Math.floor(Date.now() / 1000)")


def intercept(route):
    selected, data = target, reply
    req = route.request
    path, headers = urlsplit(req.url).path, req.all_headers()
    workspace = path == "/api/workspace"
    activity = "x-cells-view" in headers
    expected = {"x-cells-csrf": SESSION["csrf"]} if workspace else {}
    if activity and workspace and selected:
        expected.update({"x-cells-view": "insights", "x-cells-cell": selected["id"]})
    custom = {k: headers.pop(k) for k in list(headers) if k.startswith("x-")}
    if (req.url not in (ORIGIN + path, URL) or req.method != "GET" or req.post_data_buffer is not None
            or custom != expected or {"authorization", "cookie"}.intersection(headers)
            or PRIVATE.search(req.url + str(headers))):
        errors.append("unexpected request, selector or data leak")
        return route.abort()
    send = partial(route.fulfill, headers={"Content-Security-Policy": CSP})
    if path == "/work":
        return send(path=DIST / "work.html")
    if path.startswith("/assets/"):
        asset = (DIST / path[1:]).resolve()
        assert DIST / "assets" in asset.parents and asset.is_file()
        return send(path=asset)
    if path == "/api/session":
        return send(json=SESSION)
    if workspace:
        at = now()
        if activity:
            result = data if isinstance(data, int) else sample(selected, at, data)
            reads.append(result)
            return send(status=result) if isinstance(result, int) else send(json=result)
        for cell in agent["cells"]:
            cell["observation"]["observed_at"] = at
        return send(json=dict(observed_at=at, agents=[agent]))
    errors.append("unexpected endpoint")
    route.abort()


with sync_playwright() as pw:
    browser = pw.chromium.launch()
    page = browser.new_page(service_workers="block", locale="en-US", timezone_id="UTC")
    page.context.route("**/*", intercept)
    page.context.route_web_socket("**/*", lambda ws: errors.append("websocket"))
    page.on("pageerror", lambda exc: errors.append("page error"))
    page.on("console", lambda msg: errors.append("console leak") if PRIVATE.search(msg.text) else None)
    page.on("framenavigated", lambda f: destinations.append(f.url))
    page.add_init_script("""const send = window.fetch;
        addEventListener("securitypolicyviolation", () => window.unsafe = true);
        for (const op of ["read", "write", "readText", "writeText"])
            navigator.clipboard[op] = async () => { window.unsafe = true };
        window.fetch = async (url, opts) => {
            const r = new Request(url, opts);
            if (r.credentials !== "same-origin" || r.cache !== "no-store" || r.redirect !== "error" ||
                [...r.headers.keys()].some(k => !k.startsWith("x-cells-")))
                window.unsafe = true;
            const response = await send(url, opts);
            if (window.hold && r.headers.get("X-Cells-View") === "insights") {
                window.hold = false;
                window.pending = opts.signal;
                await new Promise(resolve => window.release = resolve);
            }
            return response;
        };""")
    page.set_default_timeout(5000)
    page.clock.install(time=START)
    page.goto(URL)
    dialog = page.get_by_role("dialog", name="Cell details")
    panel = dialog.get_by_role("region", name="Cell activity")
    refresh = panel.get_by_role("button", name="Refresh activity")
    numbers = panel.locator(".resource-grid strong")
    rows = panel.locator("ol li")
    alert = panel.get_by_role("alert")

    def audit():
        assert len(page.context.pages) == 1 and not page.context.cookies()
        assert not panel.locator("a, img, iframe, object, script, [href]").count()
        assert not PRIVATE.search(panel.inner_html() if panel.count() else "")
        assert page.evaluate("""async secrets => {
            const html = document.documentElement.outerHTML;
            return !window.unsafe && !localStorage.length && !sessionStorage.length &&
                !(await indexedDB.databases()).length && !(await caches.keys()).length &&
                !secrets.some(s => html.includes(s)) && !history.state && !window.name;
        }""", [MARK, SESSION["csrf"]])
        assert not errors, errors

    def widths():
        colors = set()
        for scheme in ("light", "dark"):
            page.emulate_media(color_scheme=scheme)
            for width in (320, 390, 768, 1440):
                page.set_viewport_size({"width": width, "height": 850})
                page.evaluate("document.fonts.ready")
                assert panel.evaluate("""p => {
                    const box = p.getBoundingClientRect(), d = p.closest("dialog");
                    const items = p.querySelectorAll("button, h4, p, li, strong, span, li time");
                    return document.documentElement.scrollWidth <= innerWidth &&
                        d.scrollWidth <= d.clientWidth && box.left >= 0 && box.right <= innerWidth &&
                        [...items].every(el => {
                            const r = el.getBoundingClientRect(), style = getComputedStyle(el);
                            return r.width && r.height && r.left >= box.left && r.right <= box.right &&
                                el.scrollWidth <= el.clientWidth + 1 && style.visibility === "visible" &&
                                parseFloat(style.fontSize) >= 12 && (!el.matches("button") || r.height >= 38);
                        });
                }"""), (scheme, width)
            colors.add(dialog.evaluate("d => getComputedStyle(d).backgroundColor"))
        assert len(colors) == 2
        audit()

    def read(data, action=refresh.click):
        global reply
        reply = data
        before = len(reads)
        with page.expect_response(lambda r: r.request.headers.get("x-cells-view") == "insights"):
            action()
        assert len(reads) == before + 1
        return reads[-1]

    def inspect(cell, data):
        global target
        view = page.get_by_role("button", name="View activity for " + cell["name"])
        if not view.is_visible():
            page.locator("summary").filter(has_text=cell["name"]).click()
        expect(view).to_be_visible()
        if not reads:
            page.clock.fast_forward(11000)  # Leave the expanded assignment idle for a poll.
        expect(page.locator(".cell-insights")).to_have_count(0)
        assert not errors, errors
        target = cell
        result = read(data, view.click)
        expect(dialog.get_by_role("heading", name=cell["name"])).to_be_visible()
        expect(dialog).to_contain_text(agent["name"])
        expect(dialog).to_contain_text(cell["id"])
        return result

    def unavailable():
        expect(alert).to_contain_text("Activity unavailable")
        expect(panel.locator(".resource-grid, ol, time")).to_have_count(0)

    first = inspect(A, dict(events=EVENTS, truncated=True))
    expect(numbers).to_have_text(NORMAL)
    expect(panel.locator(".resource-grid span")).to_have_text(["CPU time", "Memory", "Tasks"])
    expect(panel).to_contain_text("Generation 3")
    expect(panel).to_contain_text("Latest 20 operations")
    expect(rows.locator("strong")).to_have_text([VERBS[e["verb"]] for e in EVENTS])
    expect(rows.locator("span")).to_have_text([STATES[e["state"]] for e in EVENTS])
    expect(rows.locator("time")).to_have_text([f"11:59:{s} AM" for s in range(40, 60)])
    times = [first["metrics"]["observed_at"], first["observed_at"], *(e["at"] for e in EVENTS)]
    assert panel.locator("time").evaluate_all("ts => ts.map(t => Date.parse(t.dateTime)/1000)") == times
    widths()

    read(dict(metrics=ZERO, events=[]))
    expect(numbers).to_have_text(["0 s", "0 MiB", "0"])
    expect(panel.get_by_text("No operations recorded.")).to_be_visible()
    read(dict(metrics=dict(cpu_usage_ns=1, host_memory_bytes=1)))
    expect(numbers).to_have_text(["<0.01 s", "<0.01 MiB", "17"])
    for mismatch in (None, dict(generation=4), dict(expires_at=BASE + 899)):
        read(dict(metrics=mismatch))
        expect(panel).to_contain_text("The readings disagree." if mismatch else
                                      "No recent measurement for this generation.")
        expect(numbers).to_have_count(0)
        expect(rows).to_have_count(1)
        read({})
        expect(numbers).to_have_text(NORMAL)

    # Every failure must evict both a previously valid reading and its log.
    for bad in (
        dict(agent="other"), dict(cell_id=B["id"]), dict(name=B["name"]), dict(created_at=BASE - 99),
        dict(metrics=dict(host_tasks=-1)), dict(metrics=dict(cpu_usage_ns=2**53)), dict(command=MARK),
        dict(metrics=dict(observed_at=BASE - 6)), dict(metrics=dict(expires_at=BASE)),
        dict(events=[dict(EVENTS[0], at=BASE - 21), *EVENTS]), dict(truncated=True),
        dict(events=[dict(EVENTS[0], at=BASE - 101)]), dict(events=[dict(EVENTS[0], at=BASE + 3600)]),
        dict(events=[dict(EVENTS[0], command=MARK)]), dict(events=[dict(EVENTS[0], state=MARK)]),
        dict(observed_at=now() - 8, metrics=None, events=[]),
        dict(observed_at=BASE + 3600, metrics=None, events=[]), 503,
    ):
        read(bad)
        unavailable()
        assert MARK not in page.content()
        read({})
        expect(numbers).to_have_text(NORMAL)
        expect(rows).to_have_count(1)

    read(dict(metrics=ZERO))
    expect(numbers).to_have_text(["0 s", "0 MiB", "0"])
    read({}, lambda: page.clock.fast_forward(11000))
    expect(numbers).to_have_text(NORMAL)
    # Stall the next poll. Worker values age out before the entire snapshot.
    page.evaluate("window.hold = true")
    read({}, lambda: page.clock.fast_forward(11000))
    page.wait_for_function("!!window.release")
    expect(refresh).to_be_disabled()
    expect(numbers).to_have_text(NORMAL)
    page.clock.fast_forward(6000)
    expect(panel).to_contain_text("No recent measurement for this generation.")
    expect(numbers).to_have_count(0)
    expect(rows).to_have_count(1)
    page.clock.fast_forward(10000)
    unavailable()
    assert not page.evaluate("window.pending.aborted")
    dialog.get_by_role("button", name="Close Cell details").click()
    expect(page.locator("dialog, .cell-insights")).to_have_count(0)
    page.wait_for_function("window.pending.aborted")
    target = None
    page.clock.fast_forward(11000)
    audit()

    inspect(B, dict(events=[], metrics=None))
    expect(panel).to_contain_text("Cell stopped. No live measurements.")
    read(dict(metrics=dict(generation=4), events=[]))
    expect(panel).to_contain_text("The readings disagree.")
    expect(panel).not_to_contain_text("Cell stopped.")
    expect(numbers).to_have_count(0)
    read(dict(events=[], metrics=None))
    page.evaluate("() => { window.release(); return new Promise(requestAnimationFrame) }")
    expect(panel).to_contain_text("No operations recorded.")
    expect(panel.locator(".resource-grid, ol")).to_have_count(0)
    # The next inventory poll moves the assignment to another owner.
    agent["name"] = "new-owner"
    A["observation"].update(generation=4, expires_at=now() + 23)
    page.clock.fast_forward(16000)
    expect(page.locator("dialog, .cell-insights")).to_have_count(0)
    expect(page.locator("summary").first).to_contain_text("new-owner")
    target = None

    inspect(A, {})
    expect(numbers).to_have_text(NORMAL)
    expect(panel).to_contain_text("Generation 4")
    # Losing the live observation invalidates the query before its next poll.
    read(dict(metrics=None), lambda: page.clock.fast_forward(8500))
    expect(dialog).to_contain_text("Lease expired")
    expect(panel).to_contain_text("No recent measurement for this generation.")
    expect(numbers).to_have_count(0)
    expect(rows).to_have_count(1)
    read(401)
    expect(page.get_by_role("alert")).to_contain_text("Your session expired.")
    expect(page.locator("dialog, .cell-insights, .machine-list")).to_have_count(0)
    assert page.url == ORIGIN + "/work" and destinations == [URL, page.url], destinations
    audit()
    browser.close()
    print("PASS: gated Cell activity, assignment, metrics, log, expiry, cleanup and layouts")
