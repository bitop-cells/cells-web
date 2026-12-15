"""Intercepted /work#cells against CELLS_TEST_DIST built with only VITE_CELLS_LIFECYCLE=1."""

import os
import re
from datetime import datetime, timezone
from functools import partial
from itertools import count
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
MARK = "private-note"
# Fixture approval IDs have at least 24 leading zeros, unlike the public Cell IDs.
PRIVATE = re.compile("|".join(("0" * 24, SESSION["csrf"], MARK)))
A, B = [
    dict(id="c-" + c * 32, name="sandbox-" + c * 12, created_at=BASE - 100,
         observation=dict(state=state, generation=generation, expires_at=BASE + 900))
    for c, state, generation in (("a", "running", 3), ("b", "stopped", 7))
]
agent = dict(name="api-builder", quota=2, used=2, cells=[A, B])
ids = count(1)
errors = []
pending = None
posts = 0
connected = True


def now():
    return page.evaluate("Math.floor(Date.now() / 1000)")


def offer(cell, action, ttl=90):
    return dict(approval_id=f"{next(ids):032x}", agent=agent["name"], cell_id=cell["id"],
                generation=cell["observation"]["generation"], action=action, expires_at=now() + ttl)


def intercept(route):
    global pending
    req = route.request
    path, headers = urlsplit(req.url).path, req.all_headers()
    workspace = path == "/api/workspace"
    lifecycle = workspace and "x-cells-view" in headers
    expected = {"x-cells-csrf": SESSION["csrf"]} if workspace else {}
    if lifecycle:
        expected["x-cells-view"] = "lifecycle"
    custom = {k: headers.pop(k) for k in list(headers) if k.startswith("x-")}
    if (req.url not in (ORIGIN + path, URL) or custom != expected
            or {"authorization", "cookie"}.intersection(headers) or PRIVATE.search(req.url + str(headers))
            or (lifecycle and pending is None)):
        errors.append("unexpected destination, headers, data leak or automatic lifecycle request")
        return route.abort()

    # Consume one permission per explicit read or human confirmation, even on transport loss.
    command = None
    if lifecycle:
        command, reply = pending
        pending = None
    if command is None:
        valid = req.method == "GET" and req.post_data_buffer is None
    else:
        valid = (req.method == "POST" and headers.get("origin") == ORIGIN
                 and headers.get("content-type") == "application/json"
                 and 0 < len(req.post_data_buffer or b"") <= 256 and req.post_data_json == command)
    if not valid:
        errors.append("unexpected method or confirmation body")
        return route.abort()

    send = partial(route.fulfill, headers={"Content-Security-Policy": CSP})
    if path == "/work":
        return send(path=DIST / "work.html")
    if path.startswith("/assets/"):
        asset = (DIST / path[1:]).resolve()
        assert DIST / "assets" in asset.parents and asset.is_file()
        return send(path=asset)
    if path == "/api/session":
        return send(json=SESSION) if connected else route.abort("internetdisconnected")
    if lifecycle:
        if reply == "offline":
            return route.abort("internetdisconnected")
        if isinstance(reply, int):
            return send(status=reply)
        if isinstance(reply, str):
            return send(body=reply, content_type="application/json")
        return send(json=dict(observed_at=now()) | reply)
    if workspace:
        # The active workspace revalidates the session on each inventory
        # read. Only the separate task history view polls /api/session.
        if not connected:
            return send(status=401)
        at = now()
        for cell in agent["cells"]:
            if "observation" in cell:
                cell["observation"]["observed_at"] = at
        return send(json=dict(observed_at=at, agents=[agent]))
    errors.append("unexpected endpoint")
    route.abort()


with sync_playwright() as pw:
    browser = pw.chromium.launch()
    page = browser.new_page(service_workers="block", locale="en-US", timezone_id="UTC")
    page.context.route("**/*", intercept)
    page.context.route_web_socket("**/*", lambda ws: errors.append("websocket"))
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on("console", lambda msg: errors.append("console leak") if PRIVATE.search(msg.text) else None)
    page.add_init_script("""const send = window.fetch;
        window.posts = 0;
        addEventListener("securitypolicyviolation", () => window.unsafe = true);
        window.fetch = async (url, opts) => {
            const r = new Request(url, opts);
            if (r.method !== "GET") window.posts++;
            if (r.credentials !== "same-origin" || r.cache !== "no-store" || r.redirect !== "error" ||
                [...r.headers.keys()].some(k => !k.startsWith("x-cells-") && k !== "content-type"))
                window.unsafe = true;
            const response = await send(url, opts);
            if (window.hold && r.method === "POST") {
                window.hold = false;
                window.signal = opts.signal;
                await new Promise(resolve => window.release = resolve);
            }
            return response;
        };""")
    page.set_default_timeout(5000)
    page.clock.install(time=START)
    agent["cells"][1] = {k: v for k, v in B.items() if k != "observation"}
    page.goto(URL)
    dialog = page.get_by_role("dialog", name="Cell details")
    panel = dialog.get_by_role("region", name="Cell actions")
    check = panel.get_by_role("button", name="Check for actions")
    refresh = panel.get_by_role("button", name="Refresh inventory")
    cancel = panel.get_by_role("button", name="Cancel")
    confirm = panel.get_by_role("button", name=re.compile("^Confirm "))
    typed = panel.get_by_role("textbox")
    notice = page.locator(".lifecycle-notice")

    def audit():
        assert pending is None and not errors, errors
        assert len(page.context.pages) == 1 and not page.context.cookies()
        assert not PRIVATE.search(page.content())
        assert page.evaluate("""n => window.posts === n && !window.unsafe &&
            !localStorage.length && !sessionStorage.length && !history.state && !window.name""", posts)

    def layouts():
        colors = set()
        for scheme in ("light", "dark"):
            page.emulate_media(color_scheme=scheme)
            for width in (320, 390, 1440):
                page.set_viewport_size({"width": width, "height": 800})
                page.evaluate("document.fonts.ready")
                confirm.scroll_into_view_if_needed()
                expect(confirm).to_be_in_viewport()
                assert panel.evaluate("""p => {
                    const box = p.getBoundingClientRect(), d = p.closest("dialog");
                    const items = p.querySelectorAll("button, input, h4, p, label, [role=timer]");
                    return document.documentElement.scrollWidth <= innerWidth &&
                        d.scrollWidth <= d.clientWidth && box.left >= 0 && box.right <= innerWidth &&
                        [...items].every(el => {
                            const r = el.getBoundingClientRect(), style = getComputedStyle(el);
                            return r.width && r.height && r.left >= box.left && r.right <= box.right &&
                                el.scrollWidth <= el.clientWidth + 1 && style.visibility === "visible" &&
                                parseFloat(style.fontSize) >= 12 &&
                                (!el.matches("input,button") || r.height >= (innerWidth <= 480 ? 44 : 32));
                        });
                }"""), (scheme, width)
            colors.add(panel.evaluate("p => getComputedStyle(p).backgroundColor"))
        assert len(colors) == 2
        audit()

    def is_lifecycle(req):
        return req.headers.get("x-cells-view") == "lifecycle"

    def exchange(command, reply, click):
        global pending
        assert pending is None and not errors, errors
        pending = (command, reply)
        event = (page.expect_event("requestfailed", predicate=is_lifecycle) if reply == "offline"
                 else page.expect_response(lambda response: is_lifecycle(response.request)))
        with event:
            click()
        assert pending is None and not errors, errors

    def state(kind):
        expect(panel).to_have_attribute("data-state", kind)
        if kind != "review":
            expect(confirm).to_have_count(0)
        if kind not in ("ready", "review"):
            expect(panel.locator(".lifecycle-offer")).to_have_count(0)

    def details(cell):
        return page.get_by_role("button", name="View details for " + cell["name"])

    def close():
        dialog.get_by_role("button", name="Close Cell details").click()
        expect(dialog).to_have_count(0)

    def read(offers, outcome="ready", opening=None):
        click = details(opening).click if opening else check.click
        exchange(None, dict(offers=offers), click)
        state(outcome)
        if opening:
            expect(dialog.get_by_role("heading", name=opening["name"])).to_be_visible()
            expect(dialog).to_contain_text(opening["id"])
            expect(dialog).to_contain_text(agent["name"])

    def review(cell, chosen):
        action = chosen["action"]
        label = "deletion" if action == "delete" else action
        generation = dialog.locator(".machine-facts div").filter(has_text="Generation")
        expect(generation.locator("dd")).to_have_text(str(chosen["generation"]))
        expect(panel.get_by_role("timer")).to_have_text(re.compile(r"Approval expires in [1-9]\d*s"))
        button = panel.get_by_role("button", name="Review " + label)
        button.click()
        state("review")
        expect(panel).to_contain_text(f"{action.title()} {cell['name']}?")
        expect(confirm).to_have_text("Confirm " + label)
        expect(typed if action == "delete" else cancel).to_be_focused()
        return button

    def submit(chosen, reply, *, hold=False, double=False):
        global posts
        command = dict(op="confirm", approval_id=chosen["approval_id"], cell_id=chosen["cell_id"],
                       generation=chosen["generation"], action=chosen["action"])
        assert page.evaluate("window.posts") == posts
        if hold:
            page.evaluate("window.hold = true")
        exchange(command, reply, confirm.dblclick if double else confirm.click)
        posts += 1
        assert page.evaluate("window.posts") == posts
        if hold:
            page.wait_for_function("!!window.release")
            state("sending")
            expect(check).to_be_disabled()

    def release():
        page.evaluate("""() => {
            window.release();
            delete window.release;
            return new Promise(requestAnimationFrame);
        }""")

    def recover():
        refresh.click()
        expect(check).to_be_enabled()
        audit()

    # Expanding assignments and leaving them idle through a poll must stay read-only.
    for cell in (A, B):
        page.locator(".machine-list summary").filter(has_text=cell["name"]).click()
        expect(details(cell)).to_be_visible()
    page.clock.fast_forward(16000)
    expect(dialog).to_have_count(0)
    audit()

    # An assignment alone cannot authorize starting a Cell with unknown power.
    read([offer(B, "start")], "stale", opening=B)
    expect(dialog).to_contain_text("Power unknown")
    agent["cells"][1] = B
    recover()
    close()

    read([offer(B, "start")], "missing", opening=A)
    expect(panel).to_contain_text("No pending approval")
    good = offer(A, "stop")
    for mismatch in (dict(agent="other"), dict(generation=4), dict(action="start"), dict(action="delete")):
        read([good | mismatch], "stale")
        expect(panel).to_contain_text("no longer matches")
    for bad in ([good, offer(A, "stop")], [dict(good, extra=MARK)],
                [offer(A, "stop", 0)], [offer(A, "stop", 180)]):
        read(bad, "unavailable")
        expect(panel.get_by_role("alert")).to_contain_text("verify the approvals")
        recover()

    # An open review loses authority when the approval, generation or lease changes.
    short = offer(A, "stop", 5)
    read([short])
    expect(panel.get_by_role("timer")).to_have_text(re.compile(r"Approval expires in [1-5]s"))
    review(A, short)
    page.clock.fast_forward(6100)
    state("expired")
    expect(panel).to_contain_text("Approval expired")
    read([good])
    review(A, good)
    A["observation"].update(generation=4, expires_at=now() + 22)
    page.clock.fast_forward(16000)
    state("stale")
    fresh = offer(A, "stop")
    read([fresh])
    review(A, fresh)
    page.clock.fast_forward(7100)
    state("stale")
    expect(dialog).to_contain_text("Lease expired")
    A["observation"]["expires_at"] = now() + 900
    recover()
    close()

    # Always include another Cell's offer first. Each action needs review and a separate click.
    for cell, action, result, warning in (
        (A, "stop", "stopped", "unsaved work may be lost"),
        (A, "start", "running", "new generation boots"),
        (B, "delete", "deleted", "cannot be undone"),
    ):
        other = offer(B, "start") if cell is A else offer(A, "stop")
        chosen = offer(cell, action)
        read([other, chosen], opening=cell)
        button = review(cell, chosen)
        expect(panel).to_contain_text(warning)
        if action == "delete":
            layouts()
            for wrong in (A["name"], B["name"].upper(), B["name"] + " ", B["name"][:-1]):
                typed.fill(wrong)
                expect(confirm).to_be_disabled()
            typed.fill(B["name"])
            expect(confirm).to_be_enabled()
            typed.press("Enter")
        cancel.click()
        state("ready")
        expect(button).to_be_focused()
        audit()
        review(cell, chosen)
        if action == "delete":
            expect(typed).to_have_value("")
            expect(confirm).to_be_disabled()
            typed.fill(B["name"])
        expect(confirm).to_be_enabled()
        generation = chosen["generation"] + (action == "start")
        outcome = dict(state=result, generation=generation)
        submit(chosen, dict(offer=chosen, result=outcome), hold=True, double=action == "stop")
        if action == "delete":
            agent["cells"].remove(B)
            agent["used"] = 1
        else:
            cell["observation"].update(outcome)
        release()
        if action == "delete":
            expect(dialog).to_have_count(0)
            expect(notice).to_have_text(B["name"] + " was deleted.")
            expect(page.locator(".machine-list summary")).to_have_count(1)
            expect(details(A)).to_be_visible()
        else:
            state("confirmed")
            expect(panel).to_contain_text(f"Cell {result} · Generation {generation}")
            expect(dialog.locator(".power-state")).to_have_text(result.title())
            expect(check).to_be_enabled()
            close()
        audit()

    stopped = dict(state="stopped", generation=A["observation"]["generation"])

    def uncertain():
        state("uncertain")
        expect(panel.get_by_role("alert")).to_contain_text("may have taken effect")
        expect(refresh).to_be_enabled()

    def reject(*, echo=None, result=stopped, response=None):
        chosen = offer(A, "stop")
        read([chosen], opening=None if dialog.is_visible() else A)
        review(A, chosen)
        if response is None:
            response = dict(offer=chosen | (echo or {}), result=result)
        submit(chosen, response)
        uncertain()
        if response == "offline":
            # Keep the same inspector mounted through the next poll to catch delayed retries.
            page.clock.fast_forward(16000)
            expect(check).to_be_enabled()
            state("uncertain")
            audit()
        else:
            recover()

    # Reject a plausible success if even one echoed field or the resulting transition differs.
    for change in (dict(approval_id="f" * 32), dict(agent="other"), dict(cell_id=B["id"]),
                   dict(generation=3), dict(action="start"), dict(expires_at=now() + 60)):
        reject(echo=change)
    reject(result=dict(stopped, state="running"))
    reject(result=dict(stopped, generation=3))
    reject(result=dict(stopped, extra=MARK))
    for response in ("{", 503, "offline"):
        reject(response=response)

    def pending_stop(ttl=90):
        chosen = offer(A, "stop", ttl)
        read([chosen])
        review(A, chosen)
        submit(chosen, dict(offer=chosen, result=stopped), hold=True)

    # A late success cannot outlive the approval, its inspector or the session.
    pending_stop(ttl=3)
    page.clock.fast_forward(4100)
    uncertain()
    page.wait_for_function("window.signal.aborted")
    release()
    uncertain()
    recover()

    pending_stop()
    close()
    page.wait_for_function("window.signal.aborted")
    expect(notice).to_contain_text(A["name"] + " may have taken effect")
    details(A).click()
    state("stale")
    release()
    state("stale")
    recover()

    pending_stop()
    connected = False
    page.clock.fast_forward(16000)
    expect(page.get_by_role("alert")).to_contain_text("session expired")
    expect(page.locator("dialog, .cell-lifecycle, .machine-list")).to_have_count(0)
    page.wait_for_function("window.signal.aborted")
    release()
    expect(page.get_by_role("link", name="Sign in", exact=True)).to_be_visible()
    audit()
    browser.close()
    print("PASS: gated Cell actions, explicit confirmation, expiry, uncertain outcomes and layouts")
