"""Run after npm run build with Python Playwright and Chromium. All requests are intercepted."""

import os
import random
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

DIST = Path(os.environ.get("CELLS_TEST_DIST", Path(__file__).resolve().parents[1] / "dist")).resolve()
ORIGIN = "https://console.invalid/"
HOST = "test-worker"
CELL = "c-" + "1" * 32
TOKEN = "2" * 32
pool = {"vcpu": 2, "memory_mib": 6144, "scratch_gib": 48}
site = {
    "region": "test",
    "zone": "local",
    "pool": "test",
    "trust": "private",
    "arch": "amd64",
}
host = {
    "host": HOST,
    "accepting": True,
    "draining": False,
    "site": site,
    "pool": pool,
    "available": pool,
}
cell = {"name": "demo", "id": CELL, "host": HOST, "state": "stopped", "generation": 0}
fleet = {"hosts": [host], "cells": [cell], "events": [], "inventory_error": None}
actions = []
errors = []
lookups = []
viewer = False
service_reads = []
service_status = 200
service_rows = []
overview_status = 200


def event(seq, verb, state):
    started = int(time.time()) - 100 + seq
    return dict(
        seq=seq, request_id=f"{seq:032x}", actor="operator" if verb == "fetch" else "agent",
        verb=verb, state=state, id=CELL, host=HOST, started_at=started,
        finished_at=None if state == "dispatched" else started + 1,
    )


fleet["events"] = [
    event(1, "get", "ok"), event(2, "task-service", "ok"),
    event(3, "fetch", "unconfirmed"), event(4, "task-service", "dispatched"),
]


def intercept(route):
    req = route.request
    path = urlsplit(req.url).path
    if not path.startswith("/api/"):
        asset = (DIST / (path.lstrip("/") or "index.html")).resolve()
        if DIST in asset.parents and asset.is_file():
            return route.fulfill(path=asset)
        return route.abort()
    if path == "/api/session":
        assert req.headers["authorization"] == "Pair " + "3" * 32
        return route.fulfill(json={"token": TOKEN, "expires_in": 1800})
    if not viewer and req.headers.get("authorization") != "Bearer " + TOKEN:
        return route.fulfill(status=401)
    if path == "/api/me":
        if viewer:
            return route.fulfill(json={"principal": "reader", "role": "viewer"})
        return route.fulfill(
            json={
                "principal": "alice",
                "role": "manager",
                "kind": "user",
                "max_cells": 2,
            }
        )
    if path == "/api/overview":
        return route.fulfill(status=overview_status, json=fleet)
    if path.startswith("/api/cloud/"):
        sub = path[len("/api/cloud/"):]
        if sub in ("alerts", "alerts/history"):
            return route.fulfill(json={"alerts": []})
        if sub == "alerts/rules":
            return route.fulfill(json={"rules": []})
        if sub.startswith("storage/"):
            return route.fulfill(json={sub.split("/", 1)[1]: []})
        if sub == "network/meshes":
            return route.fulfill(json={"meshes": []})
        if sub == "network/egress":
            return route.fulfill(json={"policies": []})
        if sub == "network/wireguard":
            return route.fulfill(json={"peers": []})
        if sub == "ingress":
            return route.fulfill(json={"routes": []})
        if sub == "services":
            return route.fulfill(json={"services": []})
        if sub in ("images", "templates", "policies", "teams", "users", "agents", "pools", "backups"):
            return route.fulfill(json={sub: []})
        return route.fulfill(json={"ok": True})
    if path == "/api/services":
        assert req.method == "GET" and not viewer
        service_reads.append(req.method)
        return route.fulfill(status=service_status, json={
            "observed_at": int(time.time()), "services": service_rows,
        })
    if path == "/api/cells/" + CELL:
        return route.fulfill(json=cell)
    if path == "/api/actions":
        assert not viewer
        actions.append(req.post_data_json)
        return route.fulfill(status=[504, 412, 401][len(actions) - 1])
    if path.startswith("/api/operations/"):
        key = actions[0]["request_id"]
        assert path == "/api/operations/" + key
        lookups.append(key)
        if len(lookups) == 1:
            return route.fulfill(status=503)
        if len(lookups) == 2:
            return route.fulfill(status=404)
        now = int(time.time())
        return route.fulfill(
            json={
                "request_id": key,
                "seq": 1,
                "verb": "start",
                "actor": "alice",
                "state": "ok",
                "host": HOST,
                "id": CELL,
                "started_at": now,
                "finished_at": now,
            }
        )
    return route.abort()


with sync_playwright() as playwright:
    browser = playwright.chromium.launch()
    page = browser.new_page(
        service_workers="block", viewport={"width": 1440, "height": 900}
    )
    page.route("**/*", intercept)
    page.on("pageerror", lambda error: errors.append(error))
    page.set_default_timeout(4000)

    def button(name):
        return page.get_by_role("button", name=name, exact=True)

    def pair():
        page.get_by_label("Pairing code").fill("3" * 32)
        button("Connect").click()
        expect(button("Create Cell")).to_be_visible()

    def start():
        button("Start Cell").click()
        page.locator("dialog").get_by_role("button", name="Start Cell").click()

    page.goto(ORIGIN)
    pair()
    nav = page.get_by_role("navigation", name="Fleet navigation")
    assert not service_reads

    def region(name):
        return page.get_by_role("region", name=name, exact=True)

    # The overview leads with availability and links every item to its source.
    expect(page.locator("header .scope")).to_contain_text("Fleet manager")
    expect(page.get_by_role("navigation", name="Open views")).to_have_count(0)
    expect(region("Recent tasks")).to_have_count(0)
    for section in ("Monitor", "Resources", "Access"):
        expect(nav.get_by_role("heading", name=section)).to_be_visible()
    hosts_panel = region("Host availability")
    expect(hosts_panel.get_by_role("link", name=HOST)).to_have_attribute("href", "#hosts/" + HOST)
    expect(hosts_panel).to_contain_text("Accepting")
    expect(page.locator(".kpi").first).to_contain_text("1 / 1")
    attention = region("Needs attention")
    expect(attention.get_by_role("link")).to_have_count(1)
    expect(attention.get_by_role("link", name="fetch unconfirmed")).to_have_attribute("href", "#activity/" + f"{3:032x}")
    expect(region("Active Cells")).to_contain_text("No Cells are running.")
    feed = region("Recent activity")
    expect(feed.locator("li")).to_have_count(4)
    expect(feed.locator("li a").first).to_have_attribute("href", "#activity/" + f"{4:032x}")
    expect(feed).to_contain_text("In progress")
    expect(region("Capacity by pool").get_by_role("link", name="test")).to_have_attribute("href", "#pools/test:local:test")
    for width in [1440, 1024, 768, 390, 320]:
        page.set_viewport_size({"width": width, "height": 900})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
        assert page.evaluate("[...document.querySelectorAll('.panel,.kpis')].every(e => e.scrollWidth <= e.clientWidth + 1)"), width
        if os.environ.get("CELLS_OVERVIEW_CAPTURES"):
            page.screenshot(path=Path(os.environ["CELLS_OVERVIEW_CAPTURES"]) / f"overview-{width}.png", full_page=True)
    page.set_viewport_size({"width": 1440, "height": 900})
    service_rows = [
        dict(cell_id=CELL, host=HOST, port=3001, access="unused", expires_at=int(time.time())+160),
        dict(cell_id="c-"+"2"*32, host=HOST, port=8080, access="consumed", expires_at=int(time.time())+180),
    ]
    nav.get_by_role("link", name="Alerts").click()
    expect(page.get_by_role("table", name="Operator alerts")).to_be_visible()
    nav.get_by_role("link", name="Storage").click()
    expect(page.get_by_role("table", name="Persistent volumes")).to_be_visible()
    nav.get_by_role("link", name="Networking").click()
    expect(page.get_by_role("table", name="Project meshes")).to_be_visible()
    nav.get_by_role("link", name="Catalog").click()
    expect(page.get_by_role("table", name="Catalog images")).to_be_visible()
    nav.get_by_role("link", name="Identity & Policies").click()
    expect(page.get_by_role("table", name="Platform policies")).to_be_visible()
    nav.get_by_role("link", name="Services").click()
    services = page.get_by_role("table", name="Authorized services")
    expect(services).to_contain_text("One request left")
    expect(services).to_contain_text("Consumed")
    expect(services.locator("tbody tr").filter(has_text="One request left")).to_contain_text("GET / · 3001")
    expect(services.locator("tbody tr").filter(has_text="Consumed")).to_contain_text("GET / · 8080")
    expect(services.get_by_role("link", name="demo")).to_have_attribute("href", "#cells/"+CELL)
    expect(services.locator("a").first).to_be_visible()
    recent = page.get_by_role("table", name="Recent private requests")
    expect(recent.locator("tbody tr")).to_have_count(3)
    expect(recent.locator("tbody tr").first).to_contain_text("Dispatched")
    expect(recent.locator("tbody tr").last).to_contain_text("Completed")
    expect(recent.get_by_role("link", name="Operator fetch")).to_have_attribute("href", "#activity/" + f"{3:032x}")
    expect(recent).to_contain_text("Unconfirmed")
    expect(page.locator(".requestCounts strong")).to_have_text(["2", "1", "1"])
    expect(page.get_by_text("From the latest 4 fleet operations", exact=False)).to_be_visible()
    expect(page.get_by_role("region", name="Recent tasks")).to_have_count(0)
    for width in [1440, 320, 390]:
        if width == 390:
            button("Use light theme").click()
        page.set_viewport_size({"width":width, "height":740})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert services.locator("..").evaluate("el => el.scrollWidth <= el.clientWidth")
        assert recent.locator("..").evaluate("el => el.scrollWidth <= el.clientWidth")
        expect(services.locator(".expiry").first).to_be_in_viewport()
        if os.environ.get("CELLS_SERVICE_CAPTURES"):
            captures = Path(os.environ["CELLS_SERVICE_CAPTURES"])
            page.screenshot(path=captures / f"services-{width}.png")
            recent.scroll_into_view_if_needed()
            page.screenshot(path=captures / f"requests-{width}.png")
            page.locator("main").evaluate("el => el.scrollTop = 0")
    page.set_viewport_size({"width":1440, "height":900})
    button("Use dark theme").click()
    fleet.update(cells=None, inventory_error={"host": "offline"})
    button("Refresh services").click()
    expect(page.get_by_text("Partial", exact=True)).to_be_visible()
    expect(recent).to_have_count(0)
    expect(page.locator(".requestCounts")).to_have_count(0)
    expect(services).to_contain_text("One request left")
    fleet.update(cells=[cell], inventory_error=None)
    button("Refresh services").click()
    expect(recent).to_be_visible()
    overview_status = 503
    button("Refresh services").click()
    expect(recent).to_have_count(0)
    expect(page.get_by_text("Partial", exact=True)).to_be_visible()
    expect(page.locator(".requestCounts")).to_have_count(0)
    overview_status = 200
    button("Refresh services").click()
    expect(recent).to_be_visible()
    service_status = 503
    button("Refresh services").click()
    expect(services).to_contain_text("Unknown")
    expect(services).not_to_contain_text("One request left")
    expect(recent).to_have_count(0)
    expect(page.locator(".requestCounts")).to_have_count(0)
    service_status = 403
    button("Refresh services").click()
    expect(page.get_by_text("This session cannot read services.")).to_be_visible()
    expect(services).to_have_count(0)
    expect(recent).to_have_count(0)
    service_status = 404
    button("Refresh services").click()
    expect(services).to_have_count(0)
    expect(recent).to_have_count(0)
    fleet["events"] = []
    service_status = 200
    service_rows = [dict(service_rows[0], expires_at=int(time.time())+2)]
    button("Refresh services").click()
    expect(services).to_contain_text("One request left")
    expect(page.get_by_text("No service requests in this sample.")).to_be_visible()
    expect(services).to_contain_text("No services are authorized.", timeout=4000)
    page.goto(ORIGIN+"#overview")
    tree_toggle = button("Host hierarchy")
    expect(nav.locator(".tree")).to_be_hidden()
    expect(nav.get_by_text("Inventory", exact=True)).to_have_count(0)
    tree_toggle.click()
    expect(tree_toggle).to_have_attribute("aria-expanded", "true")
    nav.get_by_role("link", name=HOST).click()
    button("Drain host").wait_for()
    tree_toggle.click()
    nav.get_by_role("link", name="Hosts").click()
    expect(page).to_have_url(ORIGIN + "#hosts")
    page.set_viewport_size({"width": 320, "height": 740})
    button("Toggle navigation").click()
    tree_toggle.click()
    nav.get_by_role("link", name="demo").click()
    expect(nav).to_be_hidden()
    button("Start Cell").wait_for()
    page.set_viewport_size({"width": 1440, "height": 900})
    tree_toggle.click()
    page.goto(ORIGIN+"#overview")
    button("Create Cell").click()
    page.get_by_label("Name", exact=True).fill("edited")
    button("Review creation").click()
    button("Back to edit").click()
    expect(page.get_by_label("Name", exact=True)).to_have_value("edited")
    page.keyboard.press("Escape")
    page.goto(ORIGIN + "#hosts/" + HOST)
    expect(page.get_by_role("heading", name="Cells allocation")).to_be_visible()
    expect(page.get_by_text("Host hardware", exact=True)).to_have_count(0)
    wide = dict(vcpu=8, memory_mib=24576, scratch_gib=48)
    host.update(hardware=dict(online_cpus=20, memory_mib=124607, nvme_bytes=4096805658624),
                pool=wide, available=dict(wide, scratch_gib=45), site=dict(site, arch="arm64"))
    button("Refresh inventory").click()
    expect(page.get_by_text("20 online CPUs · 121.7 GiB usable RAM")).to_be_visible()
    expect(page.get_by_text("4.10 TB NVMe")).to_be_visible()
    for text in ("8 / 8 vCPU", "24 / 24 GiB", "45 / 48 GiB"):
        expect(page.locator(".capacity")).to_contain_text(text)
    for width in [1440, 390, 320]:
        page.set_viewport_size({"width": width, "height": 740})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        if os.environ.get("CELLS_HOST_CAPTURES"):
            page.screenshot(path=Path(os.environ["CELLS_HOST_CAPTURES"]) / f"host-{width}.png",full_page=True)
    page.set_viewport_size({"width": 1440, "height": 740})
    host.update(hardware={"online_cpus": -1}, pool=pool, available=pool, site=site)
    button("Refresh inventory").click()
    expect(page.get_by_text("Host hardware", exact=True)).to_have_count(0)
    host.pop("hardware")
    button("Drain host").click()
    button("Cancel").click()
    host.update(draining=True, accepting=False)
    button("Refresh inventory").click()
    button("Resume host").click()
    button("Cancel").click()
    host.update(draining=False, accepting=True)
    button("Refresh inventory").click()
    button("Drain host").wait_for()
    page.goto(ORIGIN + "#cells/" + CELL)
    button("Start Cell").wait_for()
    for width in [1440, 768, 390, 320]:
        page.set_viewport_size({"width": width, "height": 740})
        expect(page.locator("header .brand img")).to_be_visible()
        button("Delete Cell").click()
        confirm = page.locator("dialog").get_by_role("button", name="Delete Cell")
        expect(confirm).to_be_disabled()
        page.get_by_label("Type the full Cell ID").fill(CELL)
        expect(confirm).to_be_enabled()
        assert page.evaluate("""() => [...document.querySelectorAll(
          'body,header,main,.intro,dialog[open],.sheet,.tools'
        )].every(e => e.scrollWidth <= e.clientWidth + 1)""")
        button("Cancel").click()
    assert not actions

    # A lost reply survives a reload. Only the request ID persists.
    start()
    button("Check status").wait_for()
    expect(button("Start Cell")).to_be_disabled()
    assert actions[0]["action"] == {"verb": "start", "id": CELL, "generation": 0}
    assert TOKEN not in page.evaluate("JSON.stringify(localStorage)")
    page.reload()
    pair()
    button("Check status").click()
    page.get_by_text("Status unavailable", exact=False).wait_for()
    expect(button("I reconciled this request")).to_have_count(0)
    expect(button("Start Cell")).to_be_disabled()
    button("Check status").click()
    button("I reconciled this request").click()
    button("Keep reminder").click()
    expect(button("Start Cell")).to_be_disabled()
    button("Check status").click()
    button("Dismiss").click()
    assert len(actions) == 1

    # Known rejection needs no reconciliation. Expired sessions must not strand a key.
    start()
    button("Dismiss").wait_for()
    expect(button("Check status")).to_have_count(0)
    button("Dismiss").click()
    start()
    pair()
    expect(button("Start Cell")).to_be_enabled()
    assert len({a["request_id"] for a in actions}) == 3
    # Unknown fleet inventory must not disable direct reads of a known healthy owner.
    fleet.update(cells=None, inventory_error={"host": "offline"})
    fleet["hosts"].append(
        {"host": "offline", "accepting": False, "error": "disconnected"}
    )
    button("Refresh inventory").click()
    page.get_by_text("This Cell was verified directly", exact=False).wait_for()
    expect(button("Create Cell")).to_be_disabled()
    expect(button("Start Cell")).to_be_enabled()
    page.goto(ORIGIN + "#overview")
    # Unknown capacity stays unknown and the unreachable host leads.
    expect(region("Active Cells")).to_contain_text("Inventory incomplete")
    expect(region("Needs attention").get_by_role("link", name="offline")).to_have_attribute("href", "#hosts/offline")
    expect(region("Host availability").locator("li").first).to_contain_text("Unavailable")
    expect(page.locator(".kpi").nth(2)).to_contain_text("Unknown")
    expect(page.locator(".meter.unknown")).not_to_have_count(0)
    button("Search fleet").click()
    page.locator("dialog input").fill(CELL)
    page.get_by_text("Check owner").click()
    button("Start Cell").wait_for()
    fleet.update(cells=[cell], inventory_error=None, hosts=[host])
    viewer = True
    page.reload()
    button("Plan Cell").wait_for()
    expect(page.locator("header .scope")).to_contain_text("Read-only viewer")
    expect(nav.get_by_role("heading", name="Access")).to_have_count(0)
    page.goto(ORIGIN + "#overview")
    expect(region("Host availability")).to_be_visible()
    expect(page.get_by_role("button", name=re.compile("Drain|Start|Delete"))).to_have_count(0)
    expect(nav.get_by_role("link", name="Services")).to_have_count(0)
    page.goto(ORIGIN+"#services")
    expect(page).to_have_url(ORIGIN+"#overview")
    expect(button("Start Cell")).to_have_count(0)
    expect(page.get_by_role("region", name="Recent requests")).to_have_count(0)
    # Replay mixed viewports, keyboard navigation and unusual search strings
    # against the bundled UI. A viewer must never issue a write.
    writes = []
    page.on("request", lambda req: writes.append(req.method) if req.method != "GET" else None)
    seed = 7341
    rng = random.Random(seed)
    for i in range(24):
        width = rng.choice([320, 360, 390, 768, 1024, 1440])
        query = "".join(rng.choices("aZ0 -_/%?<>[]é花🚀", k=rng.randrange(1, 65)))
        page.set_viewport_size({"width": width, "height": 800})
        page.keyboard.press("Control+k")
        page.locator("dialog input").fill(query)
        page.keyboard.press(rng.choice(["Tab", "ArrowDown", "ArrowUp"]))
        page.keyboard.press("Escape")
        expect(page.locator("dialog[open]")).to_have_count(0)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (seed, i, width)
        assert not writes and not errors, (seed, i, writes, errors)
    assert not errors, errors
    browser.close()
    print(
        "PASS: isolated viewer, pairing, confirmations, mobile layout, recovery and expiry"
    )
