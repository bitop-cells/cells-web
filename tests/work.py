"""Personal portal using only intercepted browser responses and a temporary build."""

import os
import time
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

DIST = Path(os.environ["CELLS_TEST_DIST"]).resolve()
ORIGIN = "https://work.invalid"
CSP = "default-src 'none'; font-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; img-src 'self'"
NOW = int(time.time())
TASKS = [
    dict(
        task_id=str(index) * 32,
        project=project,
        agent=agent,
        revision="a7f8b1cd" * 5,
        step=step,
        state=state,
        cleanup=cleanup,
        created_at=NOW - age - 10,
        updated_at=NOW - age,
    )
    for index, (project, agent, state, cleanup, step, age) in enumerate(
        [
            ("Gateway integration", "Codex", "failed", "verified", "test.sh", 125),
            ("Linux build", "Build agent", "running", "pending", "build.sh", 480),
            ("Documentation", "Docs agent", "succeeded", "verified", "links.sh", 1950),
            ("API tests", "Codex", "succeeded", "unconfirmed", "check.sh", 7200),
        ]
    )
]
REPORT = dict(
    steps=[
        dict(script="setup.sh", exit_code=0, log="Ready"),
        dict(script="test.sh", exit_code=23, log="<img src=x onerror=alert(1)>"),
    ],
    artifacts=[dict(name="report.txt", size=12, sha256="1" * 64, text="Test failed.")],
    missing=[dict(name="data.bin", reason="Digest mismatch")],
    failure=None,
    cleanup_error=None,
    cell_id="c-" + "4" * 32,
    generation=1,
)
EVENTS = [
    dict(state="queued", step=None, cleanup="pending", at=NOW - 135),
    dict(state="running", step="test.sh", cleanup="pending", at=NOW - 130),
    dict(state="failed", step="test.sh", cleanup="verified", at=NOW - 125),
]
OLD = {
    **TASKS[0],
    "task_id": "a" * 32,
    "project": "Archived checks",
    "report_expired": True,
    "report": None,
    "events": EVENTS,
}
signed_in = False
response = 200
details = 200
errors = []
requests = []


def intercept(route):
    req = route.request
    path = urlsplit(req.url).path
    requests.append(path)
    if not req.url.startswith(ORIGIN + "/"):
        errors.append(req.url)
        return route.abort()
    assert "authorization" not in req.headers
    if path in ["/", "/work"]:
        return route.fulfill(
            path=DIST / "work.html", headers={"Content-Security-Policy": CSP}
        )
    if path.startswith("/assets/"):
        asset = (DIST / path[1:]).resolve()
        assert DIST / "assets" in asset.parents
        return route.fulfill(path=asset)
    if path == "/api/session":
        if not signed_in:
            return route.fulfill(status=401)
        return route.fulfill(json=dict(name="Alex Morgan", csrf="fixture", admin=False))
    if path == "/auth/logout":
        assert req.method == "POST" and req.headers["x-cells-csrf"] == "fixture"
        assert req.headers["origin"] == ORIGIN
        return route.fulfill(status=204)
    assert signed_in and req.method == "GET"
    assert req.headers["x-cells-csrf"] == "fixture"
    if path == "/api/tasks":
        if response != 200:
            return route.fulfill(status=response)
        if not TASKS:
            return route.fulfill(json={"tasks": []})
        return route.fulfill(json={"tasks": TASKS, "next_before": TASKS[-1]["task_id"]})
    if path == "/api/tasks/before/" + TASKS[-1]["task_id"]:
        return route.fulfill(json={"tasks": [OLD]})
    if path == "/api/tasks/" + OLD["task_id"]:
        return route.fulfill(json=OLD)
    if path == "/api/tasks/" + TASKS[0]["task_id"]:
        if details != 200:
            return route.fulfill(status=details)
        return route.fulfill(json={**TASKS[0], "report": REPORT, "events": EVENTS})
    errors.append(path)
    return route.abort()


with sync_playwright() as pw:
    browser = pw.chromium.launch()
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    page.context.grant_permissions(["clipboard-write", "clipboard-read"], origin=ORIGIN)
    page.route("**/*", intercept)
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on(
        "console",
        lambda msg: (
            errors.append(msg.text) if "Content Security Policy" in msg.text else None
        ),
    )
    page.set_default_timeout(5000)

    def widths(name):
        for width in [320, 390, 768, 1440]:
            page.set_viewport_size({"width": width, "height": 850})
            page.evaluate("document.fonts.ready")
            assert page.evaluate(
                "document.documentElement.scrollWidth <= innerWidth"
            ), (name, width)
            if name == "list":
                for count in page.locator("nav button span").all():
                    expect(count).to_be_visible()
                assert page.locator("nav button").evaluate_all(
                    "(buttons)=>buttons.every(b=>b.scrollWidth<=b.clientWidth)"
                )
            if "CELLS_WORK_CAPTURES" in os.environ:
                page.screenshot(
                    path=Path(os.environ["CELLS_WORK_CAPTURES"])
                    / f"{name}-{width}.png",
                    full_page=True,
                )

    login = page.get_by_role("link", name="Sign in with Authentik")
    page.goto(ORIGIN + "/")
    expect(login).to_have_attribute("href", "/auth/login")
    assert "/api/tasks" not in requests
    widths("login")
    page.goto(ORIGIN + "/work?error=access")
    expect(page.get_by_role("alert")).to_contain_text("doesn’t have access")
    signed_in = True
    page.goto(ORIGIN + "/work")
    rows = page.locator("li.row")
    expect(rows).to_have_count(4)
    expect(page.locator(".runningStep")).to_contain_text("Running build.sh")
    expect(page.locator(".runningStep")).to_contain_text("elapsed")
    widths("list")
    page.get_by_role("button", name="Older tasks").click()
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("Archived checks")
    page.get_by_role("button", name="Newer tasks").click()
    expect(rows).to_have_count(4)
    page.get_by_role("button", name="Needs attention").click()
    expect(rows).to_have_count(2)
    search = page.get_by_role("searchbox")
    search.fill("missing text")
    expect(page.get_by_text("No matching tasks")).to_be_visible()
    search.fill("GATEWAY")
    expect(rows).to_have_count(1)
    rows.first.get_by_role("button").click()
    page.locator("summary").filter(has_text="test.sh").click()
    page.locator("summary").filter(has_text="report.txt").click()
    expect(page.locator("pre").filter(has_text="<img")).to_be_visible()
    expect(page.locator("img")).to_have_count(0)
    expect(page.get_by_text("Test failed.")).to_be_visible()
    page.get_by_text("Technical details").click()
    expect(page.get_by_text(REPORT["cell_id"])).to_be_visible()
    expect(page.get_by_text("10s", exact=True)).to_be_visible()
    expect(page.locator(".timeline li")).to_have_count(3)
    expect(page.locator(".timeline li").last).to_contain_text("Cell released")
    expect(page.get_by_role("link", name="Task link")).to_have_attribute(
        "href", "#task/" + TASKS[0]["task_id"]
    )
    widths("detail")
    page.emulate_media(color_scheme="dark")
    widths("dark")
    page.get_by_role("button", name="Copy log").click()
    expect(page.get_by_text("Copied", exact=True)).to_be_visible()
    assert page.evaluate("navigator.clipboard.readText()") == REPORT["steps"][1]["log"]
    with page.expect_download() as info:
        page.get_by_role("button", name="Save text").click()
    assert info.value.suggested_filename == "report.txt"
    assert info.value.path().read_text() == "Test failed."
    page.emulate_media(color_scheme="light")
    requests.clear()
    page.goto(ORIGIN + "/work#task/" + OLD["task_id"])
    expect(page.get_by_role("heading", name="Archived checks")).to_be_visible()
    expect(page.get_by_text("The report has expired.", exact=False)).to_be_visible()
    assert "/api/tasks/" + OLD["task_id"] in requests and "/api/tasks" not in requests
    # A direct visit should recover the same task without fetching recent work.
    requests.clear()
    page.reload()
    expect(page.get_by_role("heading", name="Archived checks")).to_be_visible()
    assert "/api/tasks/" + OLD["task_id"] in requests and "/api/tasks" not in requests
    widths("permalink")
    page.get_by_role("button", name="Copy task link").click()
    expect(page.get_by_text("Copied", exact=True)).to_be_visible()
    assert (
        page.evaluate("navigator.clipboard.readText()")
        == ORIGIN + "/work#task/" + OLD["task_id"]
    )
    page.get_by_role("link", name="Back to My work").click()
    expect(rows).to_have_count(4)
    details = 404
    page.reload()
    rows.first.get_by_role("button").click()
    expect(page.get_by_text("This task is no longer available.")).to_be_visible()
    response = 503
    page.get_by_role("button", name="Refresh tasks").click()
    expect(
        page.get_by_role("alert").filter(has_text="last known task status")
    ).to_be_visible()
    expect(rows).to_have_count(4)
    expect(page.get_by_text("This task is no longer available.")).to_be_visible()
    response = 401
    page.get_by_role("button", name="Refresh tasks").click()
    expect(login).to_be_visible()
    expect(page.get_by_role("alert")).to_contain_text("session expired")
    expect(rows).to_have_count(0)
    response = 200
    TASKS.clear()
    page.reload()
    expect(page.get_by_text("No tasks yet")).to_be_visible()
    page.get_by_role("button", name="Sign out").click()
    expect(login).to_be_visible()
    assert "/auth/logout" in requests
    assert not errors, errors
    browser.close()
    print(
        "PASS: personal portal login, filters, history, deep links, safe logs and downloads, mobile layout, expiry and sign-out"
    )
