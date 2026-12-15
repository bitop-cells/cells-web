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
            # Repeated runs of one project differ only in time and outcome.
            ("Documentation", "Docs agent", "failed", "verified", "links.sh", 9000),
            ("Documentation", "Docs agent", "succeeded", "verified", "links.sh", 9900),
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
LIVE = {
    **TASKS[1],
    "report": None,
    "live_log": "Checking source files…\n"
    "  ✓ 84 files checked\n"
    "Building linux/amd64\n"
    "  [1/3] Compiling workspace\n"
    "  [2/3] Running unit tests",
    "events": [
        dict(state="queued", step=None, cleanup="pending", at=NOW - 490),
        dict(state="running", step="build.sh", cleanup="pending", at=NOW - 480),
    ],
}
live_status = 200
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
history_pages = {}
session_csrf = "fixture"
session_ttl = 1800
session_fault = None


workspace_data = [
    dict(name="api-builder", quota=3, used=2, cells=[
        dict(id="c-"+"a"*32, name="sandbox-02a34bde8922", created_at=NOW-144,
             observation=dict(state="running", generation=3, expires_at=NOW+2200, observed_at=NOW)),
        dict(id="c-"+"b"*32, name="sandbox-9e2f48c191af", created_at=NOW-1836,
             observation=dict(state="stopped", generation=1, expires_at=NOW+356, observed_at=NOW)),
    ]),
    dict(name="review", quota=2, used=1, cells=[
        dict(id="c-"+"c"*32, name="sandbox-af28c6215d51", created_at=NOW-757),
    ]),
]
workspace_status = 200
workspace_time = None
workspace_views = []
strip_streams_view = False
streams_status = 200
streams_age = 0
streams_ttl = 90
stream_projects = [
    dict(name="api", revision=2, state="confirmed", open=0),
    dict(name="data", revision=4, state="confirmed", open=5),
    dict(name="pending", revision=5, state="unconfirmed", open=None),
    dict(name="unsampled", revision=6, state="confirmed", open=None),
]
streams_mismatch = False


def intercept(route):
    req = route.request
    path = urlsplit(req.url).path
    requests.append(path)
    if not req.url.startswith(ORIGIN + "/"):
        errors.append(req.url)
        return route.abort()
    assert "authorization" not in req.headers
    view = req.headers.get("x-cells-view")
    if view is not None:
        assert path == "/api/workspace" and view == "streams"
        assert urlsplit(req.frame.url).fragment == "agents"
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
        if session_fault == "offline":
            return route.abort("internetdisconnected")
        if session_fault == "unavailable":
            return route.fulfill(status=503)
        if session_fault == "invalid":
            return route.fulfill(body="not json")
        return route.fulfill(json=dict(
            name="Alex Morgan", csrf=session_csrf, admin=False, expires_in=session_ttl
        ))
    if path == "/auth/logout":
        assert req.method == "POST" and req.headers["x-cells-csrf"] == "fixture"
        assert req.headers["origin"] == ORIGIN
        return route.fulfill(status=204)
    assert signed_in and req.method == "GET"
    assert req.headers["x-cells-csrf"] == "fixture"
    if path == "/api/workspace":
        assert req.url == ORIGIN + path and req.post_data is None
        workspace_views.append(view)
        if view is None or strip_streams_view:
            return route.fulfill(
                status=workspace_status,
                json=dict(observed_at=workspace_time or int(time.time()), agents=workspace_data),
            )
        at = int(time.time()) - streams_age
        agents = [
            dict(name="api-builder", projects=[dict(p, expires_at=at+streams_ttl) for p in stream_projects]),
            dict(name="other" if streams_mismatch else "review", projects=[]),
        ]
        return route.fulfill(status=streams_status, json=dict(observed_at=at, agents=agents))
    if path in history_pages:
        data = history_pages[path]
        if data is None:
            return route.fulfill(status=403)
        return route.fulfill(json=data)
    if path.startswith("/api/workspace/cloud/"):
        sub = path[len("/api/workspace/cloud/"):]
        if sub == "policy":
            return route.fulfill(json={"policy": {
                "id": "dev-standard", "name": "Developer Standard",
                "allowed_isolations": ["microvm", "container"],
                "allowed_networks": ["none", "project", "internet"],
                "max_cells_per_owner": 4, "max_vcpu_per_cell": 4,
                "max_memory_mib_per_cell": 8192, "max_disk_gib_per_cell": 64,
                "max_lease_seconds": 3600, "max_renewals": 6,
                "idle_suspend_seconds": 900,
                "allow_human_direct_launch": True, "allow_self_service_agents": True,
            }})
        if sub == "images":
            return route.fulfill(json={"images": [
                {"id": "ubuntu-24-04", "name": "Ubuntu 24.04", "runtime": "microvm", "arch": "amd64", "digest": "sha256:" + "a" * 64}
            ]})
        if sub == "templates":
            return route.fulfill(json={"templates": []})
        if sub == "agents":
            return route.fulfill(json={"agents": []})
        if sub == "network/meshes":
            return route.fulfill(json={"meshes": []})
        if sub == "services":
            return route.fulfill(json={"services": []})
        if sub == "ingress":
            return route.fulfill(json={"routes": []})
        if sub.startswith("storage/"):
            kind = sub.split("/", 1)[1]
            return route.fulfill(json={kind: []})
        return route.fulfill(json={"ok": True})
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
    if path == "/api/tasks/" + LIVE["task_id"]:
        if live_status != 200:
            return route.fulfill(status=live_status)
        return route.fulfill(json=LIVE)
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
                for count in page.locator(".views button span").all():
                    expect(count).to_be_visible()
                assert page.locator(".rail button").evaluate_all(
                    "(buttons)=>buttons.every(b=>b.scrollWidth<=b.clientWidth)"
                )
                # One project control per layout, never both.
                expect(project_list).to_be_visible(visible=width >= 1000)
                expect(picker).to_be_visible(visible=width < 1000)
            if "CELLS_WORK_CAPTURES" in os.environ:
                page.screenshot(
                    path=Path(os.environ["CELLS_WORK_CAPTURES"])
                    / f"{name}-{width}.png",
                    full_page=True,
                )

    login = page.get_by_role("link", name="Sign in", exact=True)
    page.goto(ORIGIN + "/")
    expect(login).to_have_attribute("href", "/auth/login")
    assert "/api/tasks" not in requests
    widths("login")
    page.goto(ORIGIN + "/work?error=access")
    expect(page.get_by_role("alert")).to_contain_text("doesn’t have access")
    signed_in = True
    page.goto(ORIGIN + "/work")
    nav = page.get_by_role("navigation", name="Personal workspace")
    expect(page.get_by_role("heading", name="My work")).to_be_visible()
    expect(page.locator(".cell-node")).to_have_count(3)
    expect(page.locator(".task-shortcut")).to_have_count(5)
    states = page.locator(".cell-node .power-state")
    expect(states).to_have_text(["Running", "Stopped", "Power unknown"])
    expect(page.locator(".cell-node .lease-left").nth(1)).to_have_attribute("data-soon", "true")
    expect(page.locator(".cell-node .lease-left").nth(2)).to_have_text("Lease unknown")
    widths("overview")
    page.emulate_media(color_scheme="dark")
    widths("overview-dark")
    page.emulate_media(color_scheme="light")
    page.locator(".cell-node").first.click()
    readings = page.get_by_role("dialog", name="Cell details").locator(".machine-facts")
    expect(readings).to_contain_text("Generation3")
    expect(readings).to_contain_text("Lease expires")
    expect(readings).to_contain_text("Last observed")
    page.keyboard.press("Escape")
    page.get_by_label("Filter compute by agent").select_option("review")
    expect(page.locator(".cell-node")).to_have_count(1)
    page.locator(".cell-node").click()
    inspector = page.get_by_role("dialog", name="Cell details")
    expect(inspector).to_contain_text("sandbox_status")
    expect(inspector).to_contain_text("c-"+"c"*32)
    widths("inspector")
    page.keyboard.press("Escape")
    expect(inspector).to_have_count(0)
    page.get_by_role("button", name="List", exact=True).click()
    expect(page.locator(".machine-list details")).to_have_count(1)
    page.get_by_label("Filter compute by agent").select_option("")
    expect(page.locator(".machine-list details")).to_have_count(3)
    page.get_by_role("button", name="Map", exact=True).click()
    expect(page.locator(".cell-node")).to_have_count(3)
    nav.get_by_role("link", name="Cells").click()
    page.get_by_role("searchbox").fill("9e2f48")
    expect(page.locator(".machine-list details")).to_have_count(1)
    page.locator(".machine-list summary").click()
    page.get_by_role("button", name="Copy ID").click()
    assert page.evaluate("navigator.clipboard.readText()") == "c-"+"b"*32
    expect(page.locator(".machine-list .power-state")).to_have_text("Stopped")
    widths("cell-assignment")
    # Keep the assignment and discard stale or expired power details.
    sample = workspace_data[0]["cells"][1]["observation"]
    refresh = page.get_by_role("button", name="Refresh workspace")
    sample["observed_at"] = int(time.time()) - 36
    refresh.click()
    expect(page.locator(".machine-list .power-state")).to_have_text("Power unknown")
    expect(page.locator(".machine-info")).to_contain_text("sandbox_status")
    expect(page.locator(".machine-facts")).not_to_contain_text("Generation")
    sample.update(observed_at=int(time.time()) - 3, expires_at=int(time.time()) - 1)
    refresh.click()
    expect(page.locator(".machine-list .lease-left")).to_have_text("Lease expired")
    # A slightly older response arriving after expiry must never restart
    # the countdown. Keep the same clock across a visit to Tasks.
    workspace_time = sample["observed_at"]
    nav.get_by_role("link", name="Tasks").click()
    expect(page.locator(".machine-list")).to_have_count(0)
    nav.get_by_role("link", name="Cells").click()
    expect(page.locator(".machine-list summary")).to_have_count(3)
    page.get_by_role("searchbox").fill("9e2f48")
    expect(page.locator(".machine-list summary")).to_have_count(1)
    assert page.locator(".machine-list .lease-left").inner_text().strip() == "Lease expired"
    page.locator(".machine-list summary").click()
    workspace_time = None
    sample["unexpected"] = "refuse this response"
    refresh.click()
    expect(page.get_by_role("alert")).to_contain_text("inventory unavailable")
    expect(page.locator(".machine-list")).to_have_count(0)
    del sample["unexpected"]
    sample.update(observed_at=int(time.time()), expires_at=int(time.time())+300)
    refresh.click()
    expect(page.locator(".machine-list .power-state")).to_have_text("Stopped")
    assert workspace_views and all(view is None for view in workspace_views)
    nav.get_by_role("link", name="Agents").click()
    expect(page.locator(".runner-title")).to_have_count(2)
    panel = page.get_by_role("region", name="Project connections for api-builder")
    counts = panel.locator(".stream-count")
    initial_counts = [
        "0 established TCP streams", "5 established TCP streams",
        "Unknown stream count", "Unknown stream count",
    ]
    expect(counts).to_have_text(initial_counts)
    assert "streams" in workspace_views
    workspace_data[0]["used"] = 3
    refresh.click()
    expect(page.get_by_text("1 other reservation", exact=False)).to_be_visible()
    expect(counts).to_have_text(initial_counts)
    expect(panel.locator(".open-receipt")).to_have_text([
        "Open receipt confirmed", "Open receipt confirmed", "Open receipt unconfirmed",
        "Open receipt confirmed"])
    expect(panel.locator(".grant-expiry")).to_have_count(4)
    expect(panel.locator("button, input, a")).to_have_count(0)
    expect(page.get_by_role("region", name="Project connections for review")).to_contain_text(
        "No active project grants")
    widths("agents")
    page.emulate_media(color_scheme="dark")
    widths("agents-dark")
    page.emulate_media(color_scheme="light")

    def unavailable():
        refresh.click()
        expect(panel.locator(".connections-unknown")).to_be_visible()
        expect(page.locator(".stream-count")).to_have_count(0)
        expect(page.locator(".runner-title")).to_have_count(2)

    def recovered():
        refresh.click()
        expect(counts).to_have_count(4)

    # An intermediary drops X-Cells-View after the browser sends it. The
    # resulting 200 inventory response must clear all previous stream counts.
    workspace_views.clear()
    strip_streams_view = True
    unavailable()
    assert None in workspace_views and "streams" in workspace_views
    strip_streams_view = False
    recovered()
    expect(counts).to_have_text(initial_counts)

    streams_status = 503
    unavailable()
    streams_status = 200
    recovered()
    streams_mismatch = True
    unavailable()
    streams_mismatch = False
    recovered()
    streams_age = 25
    unavailable()
    streams_age = 0
    recovered()
    stream_projects[2]["open"] = 0
    unavailable()
    stream_projects[2]["open"] = None
    recovered()
    stream_projects[1]["rules"] = []
    unavailable()
    del stream_projects[1]["rules"]
    streams_ttl = 2
    recovered()
    expect(panel).to_contain_text("No active project grants", timeout=4000)
    expect(counts).to_have_count(0)
    streams_ttl = 90
    stream_projects[1]["open"] = 1
    recovered()
    expect(counts.nth(1)).to_have_text("1 established TCP stream")

    # A streams observation can be a few seconds ahead of inventory. Once
    # the later clock has expired a lease, losing that query must not give
    # the Cell more time. Exercise both paths without a new inventory read.
    for change in ("navigate", "streams failure"):
        probe = browser.new_page()
        probe.on("pageerror", lambda exc: errors.append(str(exc)))
        probe.route("**/*", intercept)
        probe.clock.install()
        workspace_time = int(time.time())
        sample.update(observed_at=workspace_time, expires_at=workspace_time + 13)
        streams_age = -5
        probe.goto(ORIGIN + "/work#agents")
        expect(probe.locator(".stream-count")).to_have_count(4)
        lease = probe.locator(".machine-list summary").filter(
            has_text="sandbox-9e2f48c191af"
        ).locator(".lease-left")
        expect(lease).to_contain_text("left")
        probe.clock.fast_forward(9100)
        expect(lease).to_have_text("Lease expired")
        if change == "navigate":
            probe.get_by_role("link", name="Cells", exact=True).click()
            expect(probe.locator(".project-connections")).to_have_count(0)
        else:
            streams_status = 503
            probe.clock.fast_forward(1200)
            expect(probe.locator(".connections-unknown").first).to_be_visible()
        assert lease.inner_text().strip() == "Lease expired", change
        probe.close()
        streams_status, streams_age, workspace_time = 200, 0, None
    sample.update(observed_at=int(time.time()), expires_at=int(time.time()) + 300)
    workspace_status = 503
    refresh.click()
    expect(page.get_by_role("alert")).to_contain_text("inventory unavailable")
    expect(page.locator(".runner-title")).to_have_count(0)
    workspace_status = 200
    workspace_data.clear()
    refresh.click()
    expect(page.get_by_text("No compute agents linked")).to_be_visible()
    nav.get_by_role("link", name="Tasks", exact=True).click()
    rows = page.locator("li.row")
    project_list = page.get_by_role("navigation", name="Projects")
    picker = page.get_by_label("Project", exact=True)
    views = page.locator(".views button")
    expect(rows).to_have_count(6)
    expect(page.locator(".runningStep")).to_contain_text("Running build.sh")
    expect(page.locator(".runningStep")).to_contain_text("elapsed")
    widths("list")
    # Work that needs a decision leads, then active work, then history.
    expect(page.locator(".group > h2")).to_have_text(
        ["Needs attention 3", "In progress 1", "Finished 2"]
    )
    expect(rows.first).to_contain_text("Gateway integration")
    expect(rows.nth(3)).to_contain_text("Linux build")
    expect(rows.last).to_contain_text("Documentation")
    expect(rows.first.locator(".took")).to_have_text("10s")
    expect(rows.nth(3).locator(".took")).to_have_count(0)
    expect(page.get_by_role("heading", name="Tasks", exact=True)).to_be_visible()
    # More tasks exist on another page, so every count is scoped to this one.
    expect(page.locator(".heading p")).to_contain_text("3 tasks need attention and 1 task is in progress on this page")
    choices = project_list.get_by_role("button")
    expect(choices).to_have_text(
        [
            "All projects 6",
            "API tests 1",
            "Documentation 3",
            "Gateway integration 1",
            "Linux build 1",
        ]
    )
    docs = project_list.get_by_role("button", name="Documentation")
    expect(docs).to_have_attribute("aria-description", "Needs attention")
    expect(
        project_list.get_by_role("button", name="Linux build")
    ).not_to_have_attribute("aria-description", "Needs attention")
    docs.click()
    expect(docs).to_have_attribute("aria-pressed", "true")
    expect(rows).to_have_count(3)
    expect(views).to_have_text(
        ["All 3", "Needs attention 1", "In progress 0", "Finished 2"]
    )
    expect(page.locator(".results p")).to_have_text(
        "3 tasks in Documentation on this page"
    )
    expect(page.locator(".heading p")).to_have_text("1 task needs attention on this page.")
    # Inside one project the submission time names each run.
    titles = rows.locator("strong").all_text_contents()
    assert len(set(titles)) == 3 and all(t.startswith("Submitted ") for t in titles)
    expect(rows.first).to_have_attribute("data-state", "failed")
    widths("project")
    page.set_viewport_size({"width": 1440, "height": 900})
    # Each facet counts what choosing it would show.
    views.filter(has_text="Needs attention").click()
    expect(rows).to_have_count(1)
    expect(choices).to_have_text(
        [
            "All projects 3",
            "API tests 1",
            "Documentation 1",
            "Gateway integration 1",
            "Linux build 0",
        ]
    )
    views.filter(has_text="In progress").click()
    expect(page.get_by_text("No tasks in progress")).to_be_visible()
    views.filter(has_text="All").click()
    # A selection survives paging and never borrows counts from elsewhere.
    page.get_by_role("button", name="Older tasks").click()
    expect(page.get_by_text("No tasks from this project on this page")).to_be_visible()
    expect(page.get_by_text("Other pages may hold tasks that match.")).to_be_visible()
    expect(rows).to_have_count(0)
    expect(choices).to_have_text(
        ["All projects 1", "Archived checks 1", "Documentation 0"]
    )
    expect(docs).to_have_attribute("aria-pressed", "true")
    page.get_by_role("button", name="Show all tasks").click()
    expect(rows).to_have_count(1)
    expect(choices).to_have_text(["All projects 1", "Archived checks 1"])
    expect(choices.first).to_have_attribute("aria-pressed", "true")
    page.get_by_role("button", name="Newer tasks").click()
    expect(rows).to_have_count(6)
    docs.click()
    page.get_by_role("searchbox").fill("failed nowhere")
    expect(page.get_by_text("No matching tasks")).to_be_visible()
    page.get_by_role("searchbox").fill("a7f8")
    expect(page.locator(".results p")).to_have_text(
        "3 tasks in Documentation matching “a7f8” on this page"
    )
    page.get_by_role("button", name="Clear filters").click()
    expect(page.get_by_role("searchbox")).to_have_value("")
    expect(page.get_by_role("button", name="Clear filters")).to_have_count(0)
    expect(rows).to_have_count(6)
    # Narrow screens choose a project from one native control.
    page.set_viewport_size({"width": 320, "height": 850})
    expect(picker.locator('option[value="Documentation"]')).to_contain_text("Needs attention")
    picker.select_option("Documentation")
    expect(rows).to_have_count(3)
    expect(views).to_have_text(
        ["All 3", "Needs attention 1", "In progress 0", "Finished 2"]
    )
    assert picker.evaluate("el => el.getBoundingClientRect().height >= 40")
    assert rows.evaluate_all(
        "rows => rows.every(r => r.scrollWidth <= r.clientWidth)"
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    picker.select_option("")
    expect(rows).to_have_count(6)
    page.set_viewport_size({"width": 1440, "height": 900})
    expect(choices.first).to_have_attribute("aria-pressed", "true")
    page.get_by_role("button", name="Older tasks").click()
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("Archived checks")
    page.get_by_role("button", name="Newer tasks").click()
    expect(rows).to_have_count(6)
    page.get_by_role("button", name="Needs attention").click()
    expect(rows).to_have_count(3)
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
    expect(page.locator(".facts").get_by_text("10s", exact=True)).to_be_visible()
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
    expect(rows).to_have_count(6)
    details = 404
    page.reload()
    rows.first.get_by_role("button").click()
    expect(page.get_by_text("This task is no longer available.")).to_be_visible()
    response = 503
    page.get_by_role("button", name="Refresh tasks").click()
    expect(
        page.get_by_role("alert").filter(has_text="last known task status")
    ).to_be_visible()
    expect(rows).to_have_count(6)
    expect(page.get_by_text("This task is no longer available.")).to_be_visible()
    response = 401
    page.get_by_role("button", name="Refresh tasks").click()
    expect(login).to_be_visible()
    expect(page.get_by_role("alert")).to_contain_text("session expired")
    expect(rows).to_have_count(0)
    response = 200
    page.clock.install()
    page.reload()
    nav.get_by_role("link", name="Tasks", exact=True).click()
    build = rows.get_by_role("button", name="Linux build", exact=False)
    build.click()
    output = page.get_by_role("region", name="Latest output from build.sh")
    expect(output).to_have_text(LIVE["live_log"])
    expect(page.locator(".logNote")).to_contain_text("Up to 1,024 characters")
    widths("running")
    # Preserve a reader's place while the independently polled list advances.
    LIVE["live_log"] = "before\n" * 100
    page.clock.fast_forward(5100)
    expect(output).to_have_text(LIVE["live_log"])
    output.focus()
    output.evaluate("el => {el.scrollTop=4; el.dispatchEvent(new Event('scroll'))}")
    TASKS[1]["updated_at"] += 1
    LIVE["live_log"] = "after\n" * 100
    page.clock.fast_forward(15100)
    expect(output).to_have_text(LIVE["live_log"])
    expect(output).to_be_focused()
    assert output.evaluate("el => el.scrollTop") == 4
    LIVE["updated_at"] = TASKS[1]["updated_at"]
    LIVE["events"].append(dict(state="running", step="build.sh", cleanup="pending", at=LIVE["updated_at"]))
    LIVE["live_log"] = "again\n" * 100
    page.clock.fast_forward(5100)
    expect(output).to_have_text(LIVE["live_log"])
    assert output.evaluate("el => el.scrollTop > 4")
    page.get_by_role("link", name="Task link").click()
    expect(page.get_by_role("heading", name="Linux build")).to_be_visible()
    page.emulate_media(color_scheme="dark")
    widths("running-link")
    page.emulate_media(color_scheme="light")
    # Force a real detail refresh via the browser clock. Astral characters
    # count as one scalar. Never execute markup or retain an earlier tail.
    attack = "<img src=x onerror=alert(1)>\n"
    LIVE["live_log"] = attack + "🧪" * (1024 - len(attack))
    page.clock.fast_forward(5100)
    expect(output).to_have_text(LIVE["live_log"])
    expect(page.locator("img")).to_have_count(0)
    page.set_viewport_size({"width": 320, "height": 850})
    assert output.evaluate(
        "el => el.scrollWidth <= el.clientWidth && el.scrollHeight > el.clientHeight"
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    output.focus()
    expect(output).to_be_focused()
    page.get_by_role("button", name="Copy log").click()
    expect(page.get_by_text("Copied", exact=True)).to_be_visible()
    assert page.evaluate("navigator.clipboard.readText()") == LIVE["live_log"]
    live_status = 503
    page.clock.fast_forward(5100)
    expect(page.get_by_role("alert")).to_contain_text("last available task details")
    expect(output).to_be_visible()
    live_status = 404
    page.clock.fast_forward(5100)
    expect(page.get_by_text("This task is no longer available.")).to_be_visible()
    expect(output).to_have_count(0)
    live_status = 200
    LIVE["live_log"] = "X" * 1025
    page.reload()
    expect(page.get_by_text("We couldn’t load this task.")).to_be_visible()
    expect(output).to_have_count(0)
    LIVE["live_log"] = "Checks finished"
    page.get_by_role("button", name="Try again").click()
    expect(output).to_have_text("Checks finished")
    LIVE["cancel_requested"] = True
    LIVE["events"].append(dict(state="running", step="build.sh", cleanup="pending", at=NOW, cancel_request=True))
    page.clock.fast_forward(5100)
    expect(page.get_by_text("Stop requested. Waiting", exact=False)).to_be_visible()
    expect(page.locator(".timeline li").last).to_contain_text("Stop requested")
    widths("stopping")
    LIVE.update(state="succeeded", cleanup="verified")
    # Even a response carrying a leftover tail cannot render it after finish.
    page.clock.fast_forward(5100)
    expect(page.get_by_text("Cell released", exact=True)).to_be_visible()
    expect(page.get_by_text("The task finished before", exact=False)).to_be_visible()
    LIVE.update(state="cancelled", report={**REPORT, "failure": None, "cancelled": True,
        "artifacts": [], "missing": [], "steps": [dict(script="build.sh", exit_code=None, log="partial")]})
    page.reload()
    expect(page.get_by_text("Interrupted", exact=True)).to_be_visible()
    expect(page.get_by_text("Cell released", exact=True)).to_be_visible()
    expect(output).to_have_count(0)
    widths("cancelled")
    LIVE.update(state="unconfirmed", cleanup="unconfirmed", report=None)
    page.reload()
    expect(page.get_by_text("Stop requested. Ask your operator", exact=False)).to_be_visible()
    LIVE.pop("cancel_requested")
    LIVE["events"].pop()
    expect(page.get_by_text("Checks finished")).to_have_count(0)
    expect(page.get_by_role("button", name="Copy log")).to_have_count(0)
    page.get_by_role("link", name="Back to My work").click()
    expect(rows).to_have_count(6)
    # The list can see completion first, even without an updated_at change.
    LIVE.update(state="running", cleanup="pending")
    build.click()
    expect(output).to_be_visible()
    output.focus()
    TASKS[1]["cancel_requested"] = LIVE["cancel_requested"] = True
    LIVE["events"].append(dict(state="running", step="build.sh", cleanup="pending", at=NOW, cancel_request=True))
    page.clock.fast_forward(15100)
    expect(build).to_contain_text("Stop requested")
    expect(output).to_be_focused()
    TASKS[1].update(state="succeeded", cleanup="verified")
    page.get_by_role("button", name="Refresh tasks").click()
    expect(page.get_by_text("Updating task…")).to_be_visible()
    expect(output).to_have_count(0)
    LIVE.update(state="succeeded", cleanup="verified")
    page.clock.fast_forward(5100)
    expect(page.get_by_text("Cell released", exact=True)).to_be_visible()
    expect(output).to_have_count(0)
    # Small pages keep the five-page history boundary visible in the fixture.
    cursor = TASKS[-1]["task_id"]
    for n in range(2, 7):
        run = dict(
            TASKS[2],
            task_id=f"{n:032x}",
            project="Nightly checks",
            agent="Archive runner",
            state="failed" if n == 3 else "succeeded",
            created_at=NOW - n * 86400 - 10,
            updated_at=NOW - n * 86400,
        )
        batch = {"tasks": [run]}
        history_pages["/api/tasks/before/" + cursor] = batch
        cursor = run["task_id"]
        if n < 6:
            batch["next_before"] = cursor

    def task_reads():
        return [p for p in requests if p.startswith("/api/tasks")]

    paths = list(history_pages)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.reload()
    expect(rows).to_have_count(6)
    page.get_by_role("button", name="Older tasks", exact=True).click()
    nightly = project_list.get_by_role("button", name="Nightly checks")
    nightly.click()
    views.filter(has_text="Finished").click()
    search.fill("Archive")
    expect(rows).to_have_count(1)
    history = page.get_by_role("button", name="Search history", exact=True)
    more = page.get_by_role("button", name="Load older tasks", exact=True)
    back = page.get_by_role("button", name="Back to page", exact=True)
    requests.clear()
    history.focus()
    history.press("Enter")
    expect(rows).to_have_count(3)
    expect(nightly).to_have_text("Nightly checks 3")
    expect(views).to_have_text(["All 4", "Needs attention 1", "In progress 0", "Finished 3"])
    expect(more).to_be_enabled()
    # No reports, no speculative sixth page and no polling of the snapshot.
    page.clock.fast_forward(15100)
    assert task_reads() == ["/api/tasks", *paths[:4]]
    widths("history")
    page.set_viewport_size({"width": 320, "height": 850})
    expect(picker).to_have_value("Nightly checks")
    more.press("Enter")
    expect(rows).to_have_count(4)
    expect(more).to_have_count(0)
    assert task_reads() == ["/api/tasks", *paths]
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    # A fresh snapshot starts at the newest page and reflects changed data.
    history_pages[paths[3]]["tasks"][0]["state"] = "failed"
    requests.clear()
    page.get_by_role("button", name="Refresh history", exact=True).click()
    expect(rows).to_have_count(2)
    expect(more).to_be_enabled()
    assert task_reads() == ["/api/tasks", *paths[:4]]
    back.press("Enter")
    expect(page.get_by_text("Page 2", exact=True)).to_be_visible()
    expect(rows).to_have_count(1)
    expect(picker).to_have_value("Nightly checks")
    expect(search).to_have_value("Archive")
    expect(views.filter(has_text="Finished")).to_have_attribute("aria-pressed", "true")
    history.click()
    expect(rows).to_have_count(2)
    history_pages[paths[4]] = None
    more.click()
    expect(login).to_be_visible()
    expect(page.get_by_role("alert")).to_contain_text("Access to your workspace was denied")
    expect(rows).to_have_count(0)
    expect(picker).to_have_count(0)
    # Replacing a session in another tab must revoke an idle snapshot too.
    page.reload()
    nav.get_by_role("link", name="Tasks", exact=True).click()
    expect(rows).to_have_count(6)
    history.click()
    expect(rows).to_have_count(10)
    session_csrf = "another-session"
    requests.clear()
    page.clock.fast_forward(15100)
    expect(login).to_be_visible()
    expect(rows).to_have_count(0)
    assert "/api/session" in requests and not task_reads()
    expect(page.get_by_role("alert")).to_contain_text("session expired")
    session_csrf = "fixture"
    for fault in ("invalid", "unavailable", "offline"):
        page.reload()
        nav.get_by_role("link", name="Tasks", exact=True).click()
        history.click()
        expect(rows).to_have_count(10)
        session_fault = fault
        page.clock.fast_forward(15100)
        expect(login).to_be_visible()
        expect(page.get_by_role("alert")).to_contain_text("verify your session")
        expect(rows).to_have_count(0)
        session_fault = None
    # A later check reporting more time cannot extend this login.
    session_ttl = 22
    page.reload()
    nav.get_by_role("link", name="Tasks", exact=True).click()
    expect(rows).to_have_count(6)
    session_ttl = 1800
    history.click()
    expect(rows).to_have_count(10)
    page.clock.fast_forward(15100)
    expect(rows).to_have_count(10)
    requests.clear()
    page.clock.fast_forward(7100)
    expect(login).to_be_visible()
    expect(page.get_by_role("alert")).to_contain_text("session expired")
    expect(rows).to_have_count(0)
    assert not requests
    print("PASS: personal session deadline, changed identity and failed history checks")
    history_pages.clear()
    print("PASS: bounded history, cross-page filters, refresh and denial")
    TASKS.clear()
    page.reload()
    nav.get_by_role("link", name="Projects", exact=True).click()
    expect(page.get_by_role("heading", name="Projects & Private Topology")).to_be_visible()
    nav.get_by_role("link", name="Storage", exact=True).click()
    expect(page.get_by_role("heading", name="Personal Storage")).to_be_visible()
    nav.get_by_role("link", name="Templates", exact=True).click()
    expect(page.get_by_role("heading", name="Launch Templates")).to_be_visible()
    nav.get_by_role("link", name="Overview", exact=True).click()
    page.get_by_role("button", name="Plan & Preview Cell").click()
    expect(page.get_by_role("heading", name="Plan & Preview a Cell")).to_be_visible()
    page.get_by_role("button", name="Close").click()
    nav.get_by_role("link", name="Tasks", exact=True).click()
    expect(page.get_by_text("No tasks yet")).to_be_visible()
    page.get_by_role("button", name="Sign out").click()
    expect(login).to_be_visible()
    assert "/auth/logout" in requests
    assert not errors, errors
    browser.close()
    print(
        "PASS: personal portal login, triage, projects, filters, history, deep links, live output, safe logs and downloads, mobile layout, expiry and sign-out"
    )
