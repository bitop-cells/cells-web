"""Member snapshots against CELLS_TEST_DIST built with VITE_CELLS_PREVIEWS=1."""

import base64
import json
import os
import re
import struct
import time
import zlib
from functools import partial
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
NOW = int(time.time())
SESSION = dict(name="alex", csrf="fixture", admin=False, fleet_role=None, expires_in=1800)
CELL = dict(
    id="c-" + "a" * 32,
    name="sandbox-02a34bde8922",
    created_at=NOW - 100,
    observation=dict(state="running", generation=3, observed_at=NOW, expires_at=NOW + 900),
)
AGENT = dict(name="api-builder", quota=2, used=1, cells=[CELL])
ROW = dict(
    preview_id="1" * 32,
    agent=AGENT["name"],
    cell_id=CELL["id"],
    generation=3,
    port=8080,
    expires_at=NOW + 55,
)


def png():
    def chunk(kind, data):
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    header = struct.pack(">IIBBBBB", 960, 540, 8, 2, 0, 0, 0)
    pixels = (b"\0" + b"\x20\x56\xaa" * 960) * 540
    image = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(pixels))
        + chunk(b"IEND", b"")
    )
    assert len(image) <= 256 * 1024
    return base64.b64encode(image).decode("ascii")


def sample(at=NOW, **changes):
    return dict(observed_at=at, previews=[dict(ROW, **changes)])


PNG = png()
inventory = dict(observed_at=NOW, agents=[AGENT])
listing = sample()
capture = None
views, clicks, posts, errors = [], [], [], []


def intercept(route):
    req = route.request
    path = urlsplit(req.url).path
    headers = req.headers
    view = headers.get("x-cells-view")
    respond = partial(route.fulfill, headers={"Content-Security-Policy": CSP})
    if req.url not in (ORIGIN + path, URL) or re.search("[a-f0-9]{32}", req.url + str(headers)):
        errors.append(req.url)
        return route.abort()
    assert "authorization" not in headers
    assert headers.get("x-cells-csrf") == (SESSION["csrf"] if path == "/api/workspace" else None)
    assert req.method == "POST" or (req.method == "GET" and req.post_data is None)
    if path != "/api/workspace":
        assert req.method == "GET" and view is None
        if path == "/work":
            return respond(path=DIST / "work.html")
        if path.startswith("/assets/"):
            asset = (DIST / path[1:]).resolve()
            assert DIST / "assets" in asset.parents
            return respond(path=asset)
        if path == "/api/session":
            return respond(json=SESSION)
        errors.append(req.url)
        return route.abort()
    if req.method == "POST":
        assert view == "previews"
        assert headers["origin"] == ORIGIN and headers["content-type"] == "application/json"
        posts.append(req.post_data)
        assert posts == clicks, posts
        result = capture
    else:
        assert view in (None, "previews")
        views.append(view)
        result = listing if view else inventory
    if isinstance(result, int):
        return respond(status=result)
    respond(json=result)


with sync_playwright() as pw:
    browser = pw.chromium.launch()
    page = browser.new_page(service_workers="block")
    page.context.route("**/*", intercept)
    page.context.route_web_socket("**/*", lambda socket: errors.append(socket.url))
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    destinations = []
    page.on("framenavigated", lambda f: destinations.append(f.url))
    page.on(
        "console", lambda m: errors.append(m.text) if "Content Security Policy" in m.text else None
    )
    page.set_default_timeout(5000)
    page.clock.install()
    page.goto(URL)
    panel = page.get_by_role("region", name="App snapshots")
    refresh = panel.get_by_role("button", name="Refresh snapshots")
    view = panel.get_by_role("button", name=f"View snapshot for {CELL['name']} on port 8080")
    alert = panel.get_by_role("alert")
    empty = panel.get_by_text("No snapshots available for these Cells.")
    image = panel.get_by_role("img", name=f"Static image of {CELL['name']} on port 8080")
    close = panel.get_by_role("button", name="Close preview")
    workspace = page.get_by_role("button", name="Refresh workspace")

    def widths():
        backgrounds = set()
        for scheme in ("light", "dark"):
            page.emulate_media(color_scheme=scheme)
            for width in (320, 390, 768, 1440):
                page.set_viewport_size({"width": width, "height": 850})
                page.evaluate("document.fonts.ready")
                assert panel.evaluate("""panel => {
                    const box = panel.getBoundingClientRect();
                    if (document.documentElement.scrollWidth > innerWidth) return false;
                    const items = panel.querySelectorAll("h2, p, strong, button, span[role], img");
                    return [...items].every(el => {
                        const r = el.getBoundingClientRect(), style = getComputedStyle(el);
                        if (!r.width || !r.height || style.visibility !== "visible" ||
                            r.left < box.left || r.right > box.right) return false;
                        if (el.matches("img")) return r.width >= Math.min(900, box.width * .85)
                            && Math.abs(r.width / r.height - 16/9) < .03;
                        // The 21.23px heading has 21px client and 22px scroll height.
                        return parseFloat(style.fontSize) >= 13 && el.scrollWidth <= el.clientWidth &&
                            el.scrollHeight <= el.clientHeight + 1 &&
                            (!el.matches("button") || r.height >= (innerWidth <= 390 ? 44 : 38));
                    });
                }"""), (scheme, width)
            backgrounds.add(panel.evaluate("p => getComputedStyle(p).backgroundColor"))
        assert len(backgrounds) == 2

    def relist(data):
        global listing
        listing = data
        refresh.click()

    def cleared(notice=empty):
        expect(notice).to_be_visible()
        expect(panel.locator("figure, img, li")).to_have_count(0)

    def open_snapshot(*, status=200, change=None, **fault):
        global capture
        item = listing["previews"][0]
        reply = dict(observed_at=NOW, preview=dict(item, **(change or {})), png=PNG)
        capture = {**reply, **fault} if status == 200 else status
        expect(view).to_be_visible()
        expect(alert).to_have_count(0)
        assert posts == clicks
        clicks.append(json.dumps({"preview_id": item["preview_id"]}, separators=(",", ":")))
        view.click()
        if status == 200 and not change and not fault:
            expect(image).to_be_visible()
            expect(image).to_have_attribute("src", "data:image/png;base64," + PNG)
            assert image.evaluate("""async i => {
                await i.decode(); return [i.naturalWidth, i.naturalHeight];
            }""") == [960, 540]
            expect(close).to_be_focused()
        else:
            cleared(alert.filter(has_text="Couldn’t open this snapshot"))
        assert posts == clicks and page.url == URL

    expect(view).to_be_visible()
    expect(panel.get_by_role("listitem")).to_contain_text("api-builder · Port 8080")
    expect(panel.get_by_role("timer")).to_contain_text("Expires in")
    expect(panel.locator("img")).to_have_count(0)
    widths()
    assert views[:2] == [None, "previews"] and not posts

    # Each bad refresh must remove a previously usable choice.
    unavailable = alert.filter(has_text="Snapshots unavailable")
    for bad, notice in (
        (sample(generation=4), empty),
        (sample(agent="other"), empty),
        (sample(cell_id="c-" + "b" * 32), empty),
        (sample(at=NOW - 10, expires_at=NOW - 1), empty),
        (sample(expires_at=NOW), unavailable),
        (sample(port=3128), unavailable),
        (sample(preview_id="bad"), unavailable),
        (503, unavailable),
    ):
        relist(bad)
        cleared(notice)
        relist(sample())
        expect(view).to_be_visible()
        expect(alert).to_have_count(0)

    open_snapshot()
    expect(panel.get_by_role("status")).to_have_text("Static image")
    expect(panel.get_by_role("timer")).to_contain_text("Closes in")
    widths()
    close.click()
    cleared()
    expect(refresh).to_be_focused()

    # Failed opens consume their IDs too. Offer a fresh one on each refresh.
    def fresh_snapshot(**fault):
        relist(sample(preview_id=f"{len(clicks):032x}"))
        open_snapshot(**fault)

    fresh_snapshot(change={"port": 8081})
    fresh_snapshot(observed_at=NOW - 1)
    fresh_snapshot(png="invalid")
    fresh_snapshot(status=410)
    fresh_snapshot()
    CELL["created_at"] += 1
    workspace.click()
    cleared()

    fresh_snapshot()
    inventory = 503
    workspace.click()
    expect(page.get_by_role("alert")).to_contain_text("inventory unavailable")
    expect(panel).to_have_count(0)
    expect(page.locator("img")).to_have_count(0)

    inventory = dict(observed_at=NOW, agents=[AGENT])
    listing = sample(preview_id="8" * 32, expires_at=NOW + 8)
    page.reload()
    open_snapshot()
    page.clock.fast_forward(8100)
    cleared()
    listing = sample(preview_id="9" * 32)
    page.reload()
    open_snapshot()
    relist(401)
    expect(panel).to_have_count(0)
    expect(page.locator("figure, img")).to_have_count(0)
    expect(page.get_by_text("Your session expired.", exact=False)).to_be_visible()
    assert posts == clicks and page.url == ORIGIN + "/work"
    assert destinations[-1] == page.url and set(destinations[:-1]) == {URL}, destinations
    assert not errors, errors
    browser.close()
    print(
        "PASS: member snapshot requests, validation, one-use display, expiry, workspace loss and layouts"
    )
