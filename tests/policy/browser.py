"""Run CELLS_TEST_DIST=... python3 -B tests/policy/browser.py on a VITE_CELLS_POLICY=1 build.
Set CAPTURES to a directory to save the layout checks.
"""

import os
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

DIST = Path(os.environ["CELLS_TEST_DIST"]).resolve()
CAPTURES = os.environ.get("CAPTURES")
ORIGIN = "https://console.invalid"
POLICY = ORIGIN + "/api/admin/runner-policy"
CSRF = "a" * 64
START = 1_800_000_000
HEADERS = {
    "cache-control": "no-store",
    "content-security-policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "font-src 'self'; connect-src 'self'; base-uri 'none'; object-src 'none'; "
        "frame-ancestors 'none'; form-action 'none'"
    ),
}

# Same inventory as tests/console.py, which runs its own suite on import.
pool = dict(vcpu=2, memory_mib=6144, scratch_gib=48)
host = dict(host="test-worker", accepting=True, draining=False, pool=pool, available=pool,
            site=dict(region="test", zone="local", pool="test", trust="private", arch="amd64"))
cell = dict(name="demo", id="c-" + "1" * 32, host=host["host"], state="stopped", generation=0)
settings = dict(maximum=6, quota=4, used=2, paused=False, revision=7)
runner = dict(settings, name="compute-" + "w" * 24, owner="member-" + "w" * 25, network="project")
event = dict(settings, runner=runner["name"], at=START - 90, by="fleet-" + "w" * 26,
             previous_quota=5, previous_paused=False)
changed = dict(runner, quota=3, paused=True, revision=8)


def instant(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc)


def verify(page, role):
    errors = []
    fleet = dict(hosts=[host], cells=[cell], events=[], inventory_error=None)
    reads = {
        ORIGIN + "/api/session": dict(name="member-one", fleet_role=role, csrf=CSRF,
                                      admin=role == "admin", expires_in=1800),
        ORIGIN + "/api/admin/me": dict(principal="fleet-one", role="manager", kind="user",
                                       fleet_role=role, max_cells=2),
        ORIGIN + "/api/admin/overview": fleet,
    }

    def intercept(route):
        req = route.request
        if req.method == "GET":
            if req.url == ORIGIN + "/admin":
                return route.fulfill(path=DIST / "work.html", headers=HEADERS)
            if req.url.startswith(ORIGIN + "/assets/"):
                asset = (DIST / urlsplit(req.url).path[1:]).resolve()
                if (DIST / "assets") in asset.parents and asset.is_file():
                    return route.fulfill(path=asset, headers=HEADERS)
            if req.url in reads:
                if "/admin/" in req.url and req.headers.get("x-cells-csrf") != CSRF:
                    errors.append("Missing CSRF on " + req.url)
                return route.fulfill(json=reads[req.url], headers=HEADERS)
        errors.append((req.method, req.url))
        route.abort()

    page.context.route("**/*", intercept)
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script("""addEventListener('securitypolicyviolation', e => {
        throw new Error(e.violatedDirective + ' blocked ' + e.blockedURI);
    })""")
    page.clock.install(time=instant(START - 60))
    page.goto(ORIGIN + "/admin")

    def button(name):
        return page.get_by_role("button", name=name, exact=True)

    toggle = button("Runner policy")
    panel = page.get_by_role("region", name="Runner policy", exact=True)
    content = panel.locator("#runner-policy-body")
    quota = panel.get_by_role("spinbutton", name="Quota")
    pause = panel.get_by_role("checkbox", name="Pause new allocations")
    history = panel.get_by_role("list", name="Runner policy history")

    def collapsed(at):
        expect(page.get_by_role("region", name="Host availability")).to_be_visible()
        if role == "admin":
            expect(toggle).to_be_visible()
        # Allow initial query notifications, then cross several inventory polls.
        page.clock.pause_at(instant(at))
        if role == "operator":
            expect(panel).to_have_count(0)
            expect(toggle).to_have_count(0)
        else:
            expect(toggle).to_have_attribute("aria-expanded", "false")
            expect(content).to_be_hidden()
        assert not errors, errors

    collapsed(START)
    if role == "operator":
        return

    # Exactly one policy request per explicit click. Any retry hits intercept.
    attempts = 0
    def exchange(label, reply, body=None):
        def respond(route):
            nonlocal attempts
            if body and reply != 409:
                attempts += 1
            if reply == "lost":
                return route.abort("connectionreset")
            if reply == 409:
                return route.fulfill(status=409, headers=HEADERS)
            return route.fulfill(json=reply, headers={**HEADERS, "x-cells-policy-attempts": str(attempts)})

        assert not errors, errors
        page.route(POLICY, respond, times=1)
        with page.expect_request(POLICY) as sent:
            button(label).click()
        req = sent.value
        assert req.headers.get("x-cells-csrf") == CSRF
        assert not {"authorization", "idempotency-key", "x-cells-view"}.intersection(req.headers)
        if body is None:
            assert req.method == "GET" and req.post_data is None
        else:
            assert req.method == "POST" and req.headers["content-type"] == "application/json"
            assert req.post_data_json == body, req.post_data

    def layout(state):
        for theme in ("light", "dark"):
            button(f"Use {theme} theme").click()
            expect(page.locator("html.light")).to_have_count(int(theme == "light"))
            for width in (320, 390, 768, 1440):
                page.set_viewport_size(dict(width=width, height=900))
                page.evaluate("document.fonts.ready.then(() => true)")
                panel.scroll_into_view_if_needed()
                expect(panel).to_be_in_viewport()
                overflow = page.locator(
                    "html, body, header, main, .board, .runnerPolicy, "
                    ".runnerPolicy :is(div, label, button, h2, h3, p, details, ol, li)"
                ).evaluate_all("""els => els
                    .filter(e => e.clientWidth && e.scrollWidth > e.clientWidth + 1)
                    .map(e => e.id || e.className || e.tagName)""")
                assert not overflow, (state, theme, width, overflow)
                if CAPTURES:
                    page.screenshot(path=Path(CAPTURES) / f"policy-{state}-{theme}-{width}.png")

    def review():
        expect(button("Review change")).to_be_disabled()
        quota.fill("3")
        pause.check()
        button("Review change").click()
        expect(panel.get_by_role("combobox")).to_be_disabled()
        expect(panel).to_contain_text("Quota changes from 4 to 3.")
        expect(panel).to_contain_text("Pause new allocations.")
        expect(button("Confirm change")).to_be_visible()
        assert not errors, errors

    def failure(message):
        expect(panel.get_by_role("alert")).to_contain_text(message)
        expect(content.locator("input, select, button, ol, [role=status]")).to_have_count(0)
        expect(panel).not_to_contain_text("Updated ")
        assert not errors, errors

    refresh = "Refresh runner policy"
    snapshot = dict(observed_at=START, runners=[runner], history=[event])
    exchange("Runner policy", snapshot)
    expect(quota).to_have_value("4")
    quota.fill("1")
    expect(panel).to_contain_text("The quota must cover all 2 reservations.")
    expect(button("Review change")).to_be_disabled()
    quota.fill("4")
    panel.locator("summary").click()
    expect(history).to_contain_text(event["by"])
    layout("edit")
    review()
    layout("review")
    button("Cancel").click()
    expect(quota).to_have_value("4")
    expect(pause).not_to_be_checked()
    review()
    page.clock.fast_forward(30_000)
    failure("This policy is out of date.")
    exchange(refresh, snapshot)
    failure("This policy is out of date.")
    snapshot = dict(snapshot, observed_at=START + 30)
    exchange(refresh, dict(snapshot, observed_at=START + 31))
    failure("This policy is out of date.")
    for malformed in (
        dict(snapshot, runners=[dict(runner, name="<img src=x>")]),
        dict(snapshot, runners=[runner, runner]),
        dict(snapshot, history=[dict(event, by="fleet-\u202eone")]),
        dict(snapshot, history=[dict(event, by="operator")]),
        dict(snapshot, history=[dict(event, by="a" * 33)]),
    ):
        exchange(refresh, malformed)
        failure("Could not verify runner policy.")

    exchange(refresh, snapshot)
    for outcome in (409, "wrong owner", "wrong history", "missing event", "wrong admin",
                    "older event", "wrong timestamp", "lost"):
        review()
        at = snapshot["observed_at"]
        change = dict(observed_at=at, runner=runner, quota=3, paused=True)
        logged = dict(event, revision=8, at=at, by="fleet-one",
                      previous_quota=4, quota=3, paused=True)
        applied = dict(observed_at=at, runners=[changed], history=[logged, event])
        # Every 200 is schema-valid and shows the requested quota and pause.
        reply = outcome
        if outcome == "wrong owner":
            reply = dict(applied, runners=[dict(changed, owner="member-two")])
        elif outcome == "wrong history":
            reply = dict(applied, history=[dict(logged, previous_quota=5), event])
        elif outcome == "missing event":
            reply = dict(applied, history=[])
        elif outcome == "wrong admin":
            reply = dict(applied, history=[dict(logged, by="fleet-two"), event])
        elif outcome == "older event":
            reply = dict(applied, history=[dict(logged, revision=9, runner="other"), logged])
        elif outcome == "wrong timestamp":
            reply = dict(applied, history=[dict(logged, at=at - 1), event])
        exchange("Confirm change", reply, change)
        failure("The policy or reservations changed." if outcome == 409
                else "The change may have taken effect.")
        page.clock.fast_forward(31_000)
        if outcome == "lost":
            assert page.evaluate("""!sessionStorage.length && localStorage.length === 1 &&
                                   ['light', 'dark'].includes(localStorage.getItem('theme'))""")
            fleet.update(cells=None, inventory_error={"host": "offline"})
            page.clock.resume()
            page.reload()
            collapsed(at + 90)
            exchange("Runner policy", dict(applied, observed_at=at + 90))
            expect(history).to_contain_text("Quota 4 → 3 · Enabled → Paused")
            layout("recovery")
        else:
            snapshot = dict(snapshot, observed_at=at + 31)
            exchange(refresh, snapshot)
            expect(history).to_contain_text("Revision 7")
        expect(panel.get_by_role("status")).to_contain_text("Review the current settings")
        expect(panel.locator("input, details, .policyReview")).to_have_count(0)
        expect(content.get_by_role("button")).to_have_count(1)
        button("I reviewed the history").click()
        expect(quota).to_have_value("3" if outcome == "lost" else "4")
        expect(pause).to_be_checked(checked=outcome == "lost")
        expect(button("Review change")).to_be_disabled()
    toggle.click()
    page.clock.fast_forward(31_000)
    expect(toggle).to_have_attribute("aria-expanded", "false")
    assert not errors, errors


with sync_playwright() as pw, closing(pw.chromium.launch()) as browser:
    for role in ("operator", "admin"):
        with closing(browser.new_page(service_workers="block", locale="en-US", timezone_id="UTC",
                                      viewport=dict(width=1440, height=900))) as page:
            verify(page, role)
print("PASS runner policy access, review, expiry, conflicts, uncertain replies, history and layout")
