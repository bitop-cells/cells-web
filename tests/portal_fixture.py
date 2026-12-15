"""Loopback-only signed OIDC and ingress fixtures. All portal requests use real binaries."""

from stack_binary import stack_binary

import base64
import datetime as dt
import hashlib
import http.client
import http.server
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import subprocess as sp
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from playwright.sync_api import sync_playwright, expect


def b64(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def token(data):
    return b64(json.dumps(data).encode())


def certificates(tmp):
    ca = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = dt.datetime.now(dt.timezone.utc)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Fixture CA")])
    builder = (
        x509.CertificateBuilder()
        .issuer_name(name)
        .not_valid_before(now - dt.timedelta(minutes=1))
        .not_valid_after(now + dt.timedelta(hours=1))
    )
    root = (
        builder.subject_name(name)
        .serial_number(1)
        .public_key(ca.public_key())
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
        .sign(ca, hashes.SHA256())
    )
    leaf = (
        builder.subject_name(
            x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
        )
        .serial_number(2)
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), False
        )
        .public_key(key.public_key())
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                ]
            ),
            False,
        )
        .sign(ca, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    (tmp / "oidc-ca.pem").write_bytes(root.public_bytes(pem))
    (tmp / "edge.pem").write_bytes(
        leaf.public_bytes(pem)
        + key.private_bytes(
            pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(tmp / "edge.pem")
    spki = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return ctx, base64.b64encode(hashlib.sha256(spki).digest()).decode()


class Silent(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass


def verify_history(page, sql):
    # Seed only the isolated ledger. Cross the 100-row API and five-page
    # browser boundaries without launching hundreds of fixture guests.
    assert sql("""
        INSERT INTO tasks(task_id,owner_id,agent,runner,project,revision,
            plan_sha256,resources,expires_at,created_at,updated_at,
            finished_at,state,cleanup)
        SELECT md5('history-'||i),'member-one','archive-agent','archive-runner',
            CASE WHEN i=501 THEN 'history-tail' ELSE 'archive' END,
            repeat('a',40),repeat('b',64),'{"class":"nano","image":"busybox","ttl":60}',
            now()-interval '1 day',at_time,at_time,at_time,'cancelled','not_needed'
        FROM (SELECT i, now()-interval '2 days'-i*interval '1 second' AS at_time
              FROM generate_series(1,501) i) archived
    """) == "INSERT 0 501"
    page.reload()
    rows = page.locator("li.row")
    expect(rows).to_have_count(100)
    page.get_by_role("searchbox").fill("history-tail")
    expect(rows).to_have_count(0)
    page.get_by_role("button", name="Search history", exact=True).click()
    more = page.get_by_role("button", name="Load older tasks", exact=True)
    expect(more).to_be_enabled()
    expect(rows).to_have_count(0)
    more.click()
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("history-tail")
    page.get_by_role("button", name="Back to page", exact=True).click()
    expect(rows).to_have_count(0)
    print("PASS: owner-scoped search reaches page six through the personal portal and real ledger.")


def launch_portal(tmp, root, env, api, cleanup, stop, port):
    subject, groups = "denied", []
    ctx, pin = certificates(tmp)
    backend = port()
    signing = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = signing.public_key().public_numbers()
    secret = secrets.token_hex(32)
    codes = {}

    def start(handler):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        cleanup.callback(server.server_close)
        cleanup.callback(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server.server_port

    class Provider(Silent):
        def emit(self, data):
            self.send_response(200)
            body = json.dumps(data).encode()
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = urlsplit(self.path)
            if path.path == "/tenants/engineering/.well-known/openid-configuration":
                self.emit(
                    dict(
                        issuer=issuer,
                        authorization_endpoint=provider_origin + "/oauth/authorize",
                        token_endpoint=provider_origin + "/oauth/token",
                        jwks_uri=provider_origin + "/signing/keys",
                        response_types_supported=["code"],
                        subject_types_supported=["public"],
                        id_token_signing_alg_values_supported=["RS256"],
                    )
                )
            elif path.path == "/signing/keys":
                self.emit(
                    dict(
                        keys=[
                            dict(
                                kid="test",
                                kty="RSA",
                                alg="RS256",
                                use="sig",
                                e="AQAB",
                                n=b64(public.n.to_bytes(256, "big")),
                            )
                        ]
                    )
                )
            elif path.path == "/oauth/authorize":
                q = parse_qs(path.query)
                assert set(q["scope"][0].split()) == {"openid", "profile"}
                assert q["response_type"] == ["code"] and q["client_id"] == ["portal"]
                assert q["redirect_uri"] == [origin + "/auth/callback"] and q[
                    "code_challenge_method"
                ] == ["S256"]
                code = secrets.token_hex(24)
                codes[code] = (q["nonce"][0], q["code_challenge"][0], subject)
                self.send_response(302)
                self.send_header(
                    "Location",
                    origin
                    + "/auth/callback?"
                    + urlencode(dict(code=code, state=q["state"][0])),
                )
                self.end_headers()
            else:
                self.send_error(404)

        def do_POST(self):
            assert self.path == "/oauth/token"
            expected = (
                "Basic " + base64.b64encode(("portal:" + secret).encode()).decode()
            )
            if self.headers.get("authorization") != expected:
                return self.send_error(401)
            q = parse_qs(self.rfile.read(int(self.headers["content-length"])).decode())
            nonce, challenge, sub = codes.pop(q["code"][0])
            assert challenge == b64(
                hashlib.sha256(q["code_verifier"][0].encode()).digest()
            )
            now = int(time.time())
            claims = dict(
                iss=issuer,
                sub=sub,
                aud="portal",
                nonce=nonce,
                iat=now,
                exp=now + 300,
                groups=groups,
            )
            message = (
                token(dict(alg="RS256", kid="test", typ="JWT")) + "." + token(claims)
            )
            sig = signing.sign(message.encode(), padding.PKCS1v15(), hashes.SHA256())
            self.emit(
                dict(
                    access_token="fixture",
                    token_type="Bearer",
                    id_token=message + "." + b64(sig),
                )
            )

    class Ingress(Silent):
        def do_GET(self):
            upstream = http.client.HTTPConnection(backend, timeout=10)
            try:
                upstream.request(
                    self.command,
                    self.path,
                    self.rfile.read(int(self.headers.get("content-length", 0))),
                    dict(self.headers),
                )
                res = upstream.getresponse()
                self.send_response(res.status)
                for k, v in res.getheaders():
                    if k.lower() not in ("connection", "transfer-encoding"):
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(res.read())
            finally:
                upstream.close()

        do_POST = do_GET

    provider_origin = f"https://localhost:{start(Provider)}"
    issuer = provider_origin + "/tenants/engineering"
    origin = f"https://127.0.0.1:{start(Ingress)}"
    (tmp / "oidc-secret").write_text(secret)
    dist = Path(os.environ["CELLS_TEST_DIST"]).resolve()
    config = dict(
        origin=origin,
        issuer=issuer,
        client_id="portal",
        client_secret_file=str(tmp / "oidc-secret"),
        issuer_ca_file=str(tmp / "oidc-ca.pem"),
        dist=str(dist),
        listen=backend,
        members=[
            dict(
                sub=s,
                principal="member-" + s,
                dir=str(tmp / ("member-" + s)),
                fleet=dict(
                    role="admin" if s == "one" else "operator",
                    principal="fleet-" + s,
                    dir=str(tmp / ("fleet-" + s)),
                    journal=str(tmp / ("fleet-" + s + "-journal")),
                ),
            )
            for s in ["one", "two"]
        ],
    )
    (tmp / "portal.json").write_text(json.dumps(config))
    proc = sp.Popen(
        [stack_binary(root, "cells-web", "cells-portal")],
        cwd=tmp,
        env=dict(
            env, CELLS_PORTAL_CONFIG=str(tmp / "portal.json"), CELLS_API_ADDRESS=api
        ),
    )
    cleanup.callback(stop, proc)
    deadline = time.monotonic() + 10
    while proc.poll() is None and time.monotonic() < deadline:
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", int(backend.split(":")[1]))) == 0:
                break
        time.sleep(0.05)
    else:
        raise RuntimeError("Isolated portal failed to start")

    def identity(who, roles):
        nonlocal subject, groups
        subject, groups = who, roles

    def enter(browser, who, roles):
        """Sign a member in through the disposable provider."""
        identity(who, roles)
        page = browser.new_page()
        page.set_default_timeout(7500)
        page.goto(origin + "/work")
        page.get_by_role("link", name="Sign in", exact=True).click()
        expect(page.get_by_role("heading", name="My work")).to_be_visible()
        return page

    return origin, pin, enter, identity


def verify_portal(tmp, root, env, api, task_id, other, cleanup, stop, port, sql):
    origin, pin, enter, identity = launch_portal(tmp, root, env, api, cleanup, stop, port)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            args=["--ignore-certificate-errors-spki-list=" + pin]
        )
        for subject, groups in [
            ("denied", []),
            ("one", ["cells-users"]),
            ("one", ["cells-users", "cells-admins"]),
            ("two", ["cells-users", "cells-operators"]),
        ]:
            identity(subject, groups)
            page = browser.new_page()
            page.set_default_timeout(7500)
            page.goto(origin + "/work")
            login = page.get_by_role("link", name="Sign in", exact=True)
            expect(login).to_be_visible()
            assert (
                page.evaluate("async()=> (await fetch('/api/session')).status") == 401
            )
            login.click()
            if subject == "denied":
                expect(page.get_by_role("alert")).to_contain_text("access")
                page.close()
                continue
            expect(page.get_by_role("heading", name="My work")).to_be_visible()
            if os.environ.get("CELLS_TEST_COMPUTE") == "1":
                expect(page.locator(".owner-node")).to_have_count(1)
                expect(page.locator(".owner-node")).to_contain_text("compute-" + subject)
                scope = page.evaluate("""async () => {
                    const session = await (await fetch('/api/session')).json();
                    const headers = {'X-Cells-CSRF':session.csrf};
                    const data = await (await fetch('/api/workspace',{headers})).json();
                    return [Object.keys(data).sort(), data.agents,
                        (await fetch('/api/workspace')).status,
                        (await fetch('/api/workspace?owner=other',{headers})).status];
                }""")
                assert scope == [["agents", "observed_at"], [
                    dict(name="compute-" + subject, quota=2, used=0, cells=[])], 403, 403], scope
            else:
                expect(page.get_by_text("No compute agents linked")).to_be_visible()
            page.get_by_role("navigation", name="Personal workspace").get_by_role("link", name="Tasks", exact=True).click()
            if subject == "one":
                rows = page.locator("li.row")
                expect(rows).to_have_count(4)
                search = page.get_by_role("searchbox")
                search.fill("offline-observation")
                expect(rows).to_have_count(2)
                rows.filter(has_text="verify-offline.sh").first.get_by_role("button").click()
                page.locator("summary").filter(has_text="checks.txt").click()
                expect(page.get_by_text("SHA-256 and gzip round-trip passed.")).to_be_visible()
                search.fill("gateway-tests")
                expect(rows).to_have_count(2)
                previous = page.evaluate("""async () => {
                    const s = await (await fetch('/api/session')).json();
                    const headers = {'X-Cells-CSRF':s.csrf};
                    const page = await (await fetch('/api/tasks',{headers})).json();
                    const cursor = page.tasks[2].task_id;
                    const older = await (await fetch('/api/tasks/before/'+cursor,{headers})).json();
                    return [page.tasks[1].task_id, ...older.tasks.map(t=>t.task_id)];
                }""")
                assert previous == [other, task_id]
                rows.filter(has_text="test.sh").first.get_by_role("button").click()
                page.locator("summary").filter(has_text="report.txt").click()
                expect(page.get_by_text("All checks passed")).to_be_visible()
                if "cells-admins" in groups:
                    verify_history(page, sql)
            else:
                expect(page.get_by_text("No tasks yet")).to_be_visible()
                expect(page.get_by_role("button", name="Search history")).to_have_count(0)
                # Not `codes`: the provider keeps issuing from that for later sign-ins.
                hidden = page.evaluate(
                    """async ids=>{
                  const s=await (await fetch('/api/session')).json();
                  const headers = {'X-Cells-CSRF':s.csrf};
                  const older = await (await fetch('/api/tasks/before/'+ids[1],{headers})).json();
                  return [older.tasks, ...await Promise.all(ids.map(async id=>(await fetch('/api/tasks/'+id,{headers})).status))];
                }""",
                    [task_id, other, hashlib.md5(b"history-501").hexdigest()],
                )
                assert hidden == [[], 404, 404, 404], hidden
            switch = page.get_by_role("button", name="Switch workspace")
            status = page.evaluate("""async () => {
              const me=await (await fetch('/api/session')).json();
              const headers={'X-Cells-CSRF':me.csrf,'X-Authentik-Groups':'cells-admins'};
              const get=(path,h)=>fetch('/api/admin/'+path,{headers:h}).then(r=>r.status);
              return [me.fleet_role,await get('me',headers),await get('me',{}),await get('me',{'X-Cells-CSRF':'stale'}),await get('overview?owner=other',headers),await get('services',headers)];
            }""")
            if len(groups) == 1:
                assert status == [None, 403, 403, 403, 403, 403], status
                expect(switch).to_have_count(0)
                page.goto(origin + "/admin")
                expect(page).to_have_url(origin + "/work")
            else:
                admin = subject == "one"
                assert status == [
                    "admin" if admin else "operator",
                    200,
                    403,
                    403,
                    403,
                    200 if admin else 403,
                ], status
                switch.click()
                page.get_by_role("link", name="Administration").click()
                expect(
                    page.get_by_role("heading", name="Fleet overview")
                ).to_be_visible()
                services = page.get_by_role("navigation", name="Fleet navigation").get_by_role("link", name="Services")
                if admin:
                    services.click()
                    expect(page.get_by_text("No services are authorized.")).to_be_visible()
                else:
                    expect(services).to_have_count(0)
                    page.goto(origin + "/admin#services")
                    expect(page).to_have_url(origin + "/admin#overview")

                def button(text):
                    return page.get_by_role("button", name=text, exact=True)

                for width in [320, 768, 1440]:
                    page.set_viewport_size(dict(width=width, height=850))
                    switch.click()
                    expect(page.get_by_role("link", name="My work")).to_be_visible()
                    assert page.evaluate(
                        "document.documentElement.scrollWidth <= innerWidth"
                    )
                    page.keyboard.press("Escape")
                page.goto(origin + "/admin#hosts/worker")
                expect(page.get_by_role("heading", name="fixture")).to_be_visible()
                if admin:
                    for label in ["Drain host", "Resume host"]:
                        button(label).click()
                        page.locator("dialog").get_by_role("button", name=label).click()
                        expect(page.locator(".receipt.success")).to_be_visible()
                        button("Dismiss").click()
                else:
                    expect(button("Drain host")).to_have_count(0)
                    denied = page.evaluate("""async () => {
                        const me=await (await fetch('/api/session')).json();
                        const headers={'X-Cells-CSRF':me.csrf,'Content-Type':'application/json'};
                        const body=JSON.stringify({action:{verb:'drain',host:'worker'},confirm:'worker',request_id:'a'.repeat(32)});
                        return (await fetch('/api/admin/actions',{method:'POST',headers,body})).status;
                    }""")
                    assert denied == 403
                    button("Create Cell").click()
                    page.get_by_label("Name", exact=True).fill("portal-test")
                    page.get_by_label("Initial state").select_option("stop")
                    button("Review creation").click()
                    page.locator("dialog").get_by_role(
                        "button", name="Create Cell"
                    ).click()
                    expect(page.locator(".receipt.success")).to_be_visible()
                    button("Dismiss").click()
                    page.get_by_role(
                        "link", name="portal-test", exact=True
                    ).first.click()
                    cell_id = page.url.split("#cells/")[1]
                    button("Delete Cell").click()
                    page.get_by_label("Type the full Cell ID").fill(cell_id)
                    page.locator("dialog").get_by_role(
                        "button", name="Delete Cell"
                    ).click()
                    expect(page.locator(".receipt.success")).to_be_visible()
                    button("Dismiss").click()
                switch.click()
                page.get_by_role("link", name="My work").click()
                expect(page.get_by_role("heading", name="My work")).to_be_visible()
            page.get_by_role("button", name="Sign out").click()
            expect(login).to_be_visible()
            assert (
                page.evaluate("async()=> (await fetch('/api/session')).status") == 401
            )
            page.close()
        browser.close()
    print(
        "PASS: HTTPS + signed OIDC, PKCE, wrong group, real personal report, cross-owner denial, workspace switching, fleet role enforcement, audited lifecycle and logout."
    )
    return origin, pin, enter
