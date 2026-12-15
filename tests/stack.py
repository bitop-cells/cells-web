"""Ephemeral loopback controller/PG/paired console. Only the Linux VM supervisor is simulated."""

from stack_binary import stack_binary

import contextlib
import datetime as dt
import errno
import fcntl
import hashlib
import http.client
import io
import ipaddress
import json
import os
import pty
import re
import secrets
import select
import socket
import subprocess as sp
import sys
import tarfile
import tempfile
import termios
import threading
import time
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.x509.oid import ExtendedKeyUsageOID as Usage
from cryptography.x509.oid import NameOID
from playwright.sync_api import expect, sync_playwright

root = Path(__file__).resolve().parents[2]
deploy = root / "cells-controller/deploy"
sys.path.insert(0, str(deploy))
from schedule import make, private

os.umask(0o077)


def port(n=0):
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", n))
        except OSError as exc:
            if not n or exc.errno != errno.EADDRINUSE:
                raise
            raise SystemExit(
                f"Loopback port {n} is busy. Run one stack at a time and "
                "leave ports 7841 and 5432 free. No service was stopped."
            ) from None
        return "127.0.0.1:" + str(s.getsockname()[1])


project_worker = None


def agent(sock):
    draining = False
    cells = {}
    while True:
        conn, _ = sock.accept()
        with conn:
            conn.settimeout(10)
            with conn.makefile() as request:
                args = json.load(request)
            op = args[0]
            if op == "inspect":
                if hasattr(project_worker, "budget_inspections"):
                    project_worker.budget_inspections += 1
                pool = {"vcpu": 2, "memory_mib": 6144, "scratch_gib": 48}
                available = pool
                if hasattr(project_worker, "capacity"):
                    pool, available = project_worker.capacity(cells)
                value = {
                    "pool": pool,
                    "available": available,
                    "draining": draining,
                    "accepting": not draining,
                    "hostname": "fixture",
                    "supports": ["microvm"],
                    "runtime": "fixture",
                }
                if "project" in getattr(project_worker, "NETWORKS", ()):
                    value["project_host"] = "worker"
            elif op == "list":
                value = list(cells.values())
            elif op in ("drain", "resume"):
                draining = op == "drain"
                value = {"draining": draining}
            elif getattr(project_worker, "handle", None):
                value, err = project_worker.handle(op, args, cells)
                if err is not None:
                    conn.sendall(json.dumps({"error": err}).encode())
                    continue
            elif project_worker and op == "run":
                value = project_worker.start(args)
                cells[value["id"]] = value
            elif project_worker and op == "fetch":
                cid, gen = args[1].split("@")
                assert (
                    project_worker.expect_service
                    and gen == "1"
                    and args[2:] == ["3001"]
                )
                assert cells[cid]["network"] == "private"
                value = dict(id=cid, body=project_worker.fetch(args[2]))
            elif project_worker and op in ("exec", "put", "get"):
                cid, gen = args[1].split("@")
                assert cells[cid]["generation"] == int(gen)
                try:
                    value = dict(project_worker.request(args), id=cid)
                except FileNotFoundError:
                    if op != "get":
                        raise
                    conn.sendall(json.dumps({"error": "artifact unavailable"}).encode())
                    continue
            elif op in ("create", "run"):
                if args[1] == "refused":
                    conn.sendall(
                        json.dumps({"error": "insufficient host capacity"}).encode()
                    )
                    continue
                cid = "c-" + (secrets.token_hex(16) if project_worker else "a" * 32)
                cells[cid] = value = {
                    "name": args[1],
                    "id": cid,
                    "state": "stopped",
                    "generation": 0,
                    "expires_at": int(time.time()) + 1200,
                }
            elif op == "status":
                value = cells[args[1]]
            elif op == "stats":
                value = {}
            elif op in ("start", "stop", "delete"):
                cid, gen = args[1].split("@")
                value = cells[cid]
                assert int(gen) == value["generation"]
                if op == "start":
                    value.update(generation=int(gen) + 1, state="running")
                if op == "stop":
                    value.update(state="stopped")
                if op == "delete":
                    del cells[cid]
                    value.update(state="deleted", disk_removed=True, unit_removed=True)
                    if project_worker and project_worker.incomplete_receipt:
                        del value["unit_removed"]
            else:
                raise AssertionError(op)
            try:
                conn.sendall(json.dumps({"ok": value}).encode())
                conn.shutdown(socket.SHUT_WR)
            except (BrokenPipeError, ConnectionResetError):
                # Exactly the deliberately stalled generation-bound sample
                # may lose its local peer. Never ignore lost lifecycle writes.
                if op != "stats" or not getattr(project_worker, "expect_abandoned", False):
                    raise
                project_worker.abandoned += 1


def attach():
    os.setsid()
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def stop(proc):
    if proc.poll() is None:
        proc.terminate()
        proc.wait(timeout=6)


def gen_server_key():
    k = Ed25519PrivateKey.generate()
    return k, k.public_key().public_bytes(
        ser.Encoding.DER, ser.PublicFormat.SubjectPublicKeyInfo
    )


@contextlib.contextmanager
def service_inventory(web, master):
    """Pair a new manager session after the Chromium logout."""
    os.write(master, b"\n")
    output = b""
    while not (code := re.search(rb"Pairing code .*?: ([0-9a-f]{32})", output)):
        assert len(output) < 4096 and select.select([master], [], [], 5)[0]
        output += os.read(master, 1024)

    def request(method, path, auth, status):
        headers = {"Authorization": auth, "X-Cells-Console": "1"}
        if method != "GET":
            headers["Origin"] = "http://" + web
        with contextlib.closing(http.client.HTTPConnection(web, timeout=8)) as client:
            client.request(method, "/api/" + path, headers=headers)
            response = client.getresponse()
            assert response.status == status, (path, response.status)
            assert response.getheader("cache-control") == "no-store"
            if status == 200:
                return json.load(response)

    origin = "http://" + web
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        page = browser.new_page(service_workers="block")
        page.set_default_timeout(6000)
        page.route(re.compile("^(?!" + re.escape(origin + "/") + ")"), lambda r: r.abort())
        page.goto(origin + "/#services")
        page.get_by_label("Pairing code").fill(code[1].decode())
        with page.expect_response(origin + "/api/session") as paired:
            page.get_by_role("button", name="Connect", exact=True).click()
        assert paired.value.status == 200
        assert paired.value.headers["cache-control"] == "no-store"
        token = "Bearer " + paired.value.json()["token"]

        def check_console(task, cid, *, revoked):
            # A worker step probe can cause an advisory overview to return
            # incomplete. Retry only the paired console's two read-only GETs.
            refresh = page.get_by_role("button", name="Refresh services")
            for _ in range(5):
                expect(refresh).to_be_enabled()
                with (
                    page.expect_response(origin + "/api/overview") as overview,
                    page.expect_response(origin + "/api/services") as services,
                ):
                    refresh.click()
                for response in [overview.value, services.value]:
                    assert response.request.method == "GET" and response.status == 200
                    assert response.headers["cache-control"] == "no-store"
                fleet = overview.value.json()
                if fleet["cells"] is not None and not any(h.get("error") for h in fleet["hosts"]):
                    break
                page.wait_for_timeout(220)
            else:
                raise AssertionError("no complete service activity snapshot")

            snapshot = services.value.json()
            assert set(snapshot) == {"observed_at", "services"}
            rows = snapshot["services"]
            if revoked:
                assert rows == []
            else:
                assert len(rows) == 1
                assert (rows[0]["cell_id"], rows[0]["port"], rows[0]["access"]) == (cid, 3001, "consumed")
            event, = [e for e in fleet["events"] if e["verb"] in ("task-service", "fetch")]
            assert set(event) == {
                "seq", "request_id", "actor", "verb", "host", "id", "state", "started_at", "finished_at",
            }
            key = hashlib.sha256(f"cells/task-service/v1/{task}".encode()).hexdigest()[:32]
            assert (event["request_id"], event["verb"], event["actor"], event["id"],
                    event["host"], event["state"]) == (key, "task-service", "agent-four", cid, "worker", "ok")

            listing = page.get_by_role("table", name="Authorized services")
            if revoked:
                expect(listing).to_contain_text("No services are authorized.")
            else:
                expect(listing).to_contain_text("GET / · 3001")
                expect(listing).to_contain_text("Consumed")
                expect(listing.locator("a").first).to_have_attribute("href", "#cells/" + cid)
            recent = page.get_by_role("table", name="Recent private requests")
            expect(recent.locator("tbody tr")).to_have_count(1)
            expect(recent.get_by_role("link", name="Agent GET")).to_have_attribute("href", "#activity/" + key)
            expect(recent).to_contain_text("Completed")
            expect(page.locator(".requestCounts strong")).to_have_text(["1", "0", "0"])
            for value in [json.dumps(fleet), json.dumps(snapshot), page.content()]:
                assert all(secret not in value for secret in ("fixture service", "member-one", task))

        try:
            expect(page.get_by_role("table", name="Authorized services")).to_contain_text("No services are authorized.")
            yield (lambda: request("GET", "services", token, 200)), check_console
        finally:
            page.close()
            request("DELETE", "session", token, 204)
            request("GET", "services", token, 401)


with tempfile.TemporaryDirectory(dir="/tmp") as d, contextlib.ExitStack() as cleanup:
    tmp = Path(d)
    with_app = os.environ.get("CELLS_TEST_PROJECT_APP") == "1"
    if with_app:
        from project_app.build import build
        build(tmp / "app-wire")
    web = port(7841)
    port(5432)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CELLS_", "PG"))}
    env.update(HOME=d, PYTHONPATH=os.pathsep.join(sys.path))
    pg = tmp / "database"

    def command(*args):
        return sp.run(args, env=env, cwd=d, check=True, stdout=sp.PIPE).stdout

    (tmp / "password").write_text(secrets.token_hex(24))
    pg.mkdir()
    server, pub = gen_server_key()
    worker, wp = gen_server_key()
    (tmp / "control.pub").write_bytes(pub)
    (tmp / "worker.pub").write_bytes(wp)
    address, gateway, api = port(), port(), port()
    command(
        sys.executable,
        "-B",
        deploy / "issue.py",
        "bundle",
        address,
        "control.pub",
        "worker.pub",
    )
    ctrl = tmp / "bundle/controller"
    ca = x509.load_der_x509_certificate((ctrl / "ca.der").read_bytes())
    issuer = ser.load_der_private_key((tmp / "bundle/ca.key").read_bytes(), None)
    now = dt.datetime.now(dt.timezone.utc)
    dbkey = Ed25519PrivateKey.generate()
    cert = (
        x509.CertificateBuilder()
        .issuer_name(ca.subject)
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
        .public_key(dbkey.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=1))
        .not_valid_after(now + dt.timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                ]
            ),
            False,
        )
        .add_extension(x509.ExtendedKeyUsage([Usage.SERVER_AUTH]), False)
        .sign(issuer, None)
    )
    (pg / "server.crt").write_bytes(cert.public_bytes(ser.Encoding.PEM))
    (pg / "server.key").write_bytes(
        dbkey.private_bytes(
            ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption()
        )
    )
    (tmp / "ca.crt").write_bytes(ca.public_bytes(ser.Encoding.PEM))
    image = os.environ.get("CELLS_TEST_PG_IMAGE")
    if not image or image.startswith("-"):
        raise ValueError(
            "set CELLS_TEST_PG_IMAGE to a trusted local PostgreSQL 18 image"
        )
    host = (
        os.environ.get("DOCKER_HOST")
        or sp.check_output(
            ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"]
        )
        .decode()
        .strip()
    )
    if not host.startswith("unix://"):
        raise RuntimeError("a local Docker socket is required")
    docker = ["docker", "--host", host]
    if with_app:
        from project_app.build import import_guest
        application_image = import_guest(docker, cleanup)
    cid = (
        sp.check_output(
            [
                *docker,
                "run",
                "--rm",
                "--pull=never",
                "-d",
                "-p",
                "127.0.0.1:5432:5432",
                "--entrypoint",
                "/bin/sh",
                image,
                "-c",
                "exec sleep 300",
            ]
        )
        .decode()
        .strip()
    )
    from project_fixture import stop_container
    cleanup.callback(stop_container, docker, cid)

    def inside(*args, **kwargs):
        return sp.check_output([*docker, "exec", "-i", cid, *args], **kwargs)

    bundle = io.BytesIO()
    with tarfile.open(fileobj=bundle, mode="w") as archive:
        for name in ["password", "database/server.key", "database/server.crt"]:
            archive.add(tmp / name, arcname=name)
    inside("tar", "-C", "/tmp", "-xf", "-", input=bundle.getvalue())
    inside(
        "initdb",
        "-D",
        "/tmp/db",
        "--auth-local=trust",
        "--auth-host=scram-sha-256",
        "--no-locale",
        "-U",
        "cells",
        "--pwfile",
        "/tmp/password",
    )
    inside(
        "sh",
        "-c",
        """cp /tmp/database/server.* /tmp/db/
chmod 600 /tmp/db/server.key
echo "hostssl cells cells all scram-sha-256" >>/tmp/db/pg_hba.conf
echo "ssl=on
ssl_groups='X25519MLKEM768'
ssl_min_protocol_version='TLSv1.3'
listen_addresses='*'
unix_socket_directories='/tmp'" >>/tmp/db/postgresql.conf""",
    )
    try:
        inside("pg_ctl", "-D", "/tmp/db", "-w", "-l", "/tmp/pg.log", "start")
    except sp.CalledProcessError:
        print(inside("tail", "/tmp/pg.log").decode()[-360:])
        raise
    cleanup.callback(inside, "pg_ctl", "-D", "/tmp/db", "-m", "fast", "-w", "stop")
    inside("createdb", "-h", "/tmp", "-U", "cells", "cells")
    (ctrl / "key.der").write_bytes(private(server))

    def provision(name):
        directory = tmp / name
        directory.mkdir()
        user = Ed25519PrivateKey.generate()
        (directory / "key.der").write_bytes(private(user))

        def leaf():
            return make(ca, issuer, user.public_key(), "api-" + name, now)

        client = leaf()
        (ctrl / f"api-{name}.der").write_bytes(client)
        (directory / "cert.der").write_bytes(client)
        (directory / "ca.der").write_bytes(ca.public_bytes(ser.Encoding.DER))
        (directory / "server.der").write_bytes((ctrl / "cert.der").read_bytes())
        (directory / "rotation.json").write_text(
            json.dumps({"cert": [[int(now.timestamp()) + 600, list(leaf())]]})
        )
        return directory

    manager = provision("alice")
    accounts = {"alice": {"kind": "user", "role": "manager", "quota": 1}}
    with_mcp = os.environ.get("CELLS_TEST_MCP", "1") == "1"
    if with_mcp:
        runner = provision("builder")
        accounts["builder"] = {"kind": "service", "role": "runner", "quota": 1}
    with_sandbox = os.environ.get("CELLS_TEST_SANDBOX") == "1"
    if with_sandbox:
        assert with_mcp, "CELLS_TEST_SANDBOX needs MCP enabled"
        sandbox_runner = provision("interactive")
        accounts["interactive"] = dict(kind="service", role="runner", quota=1)
    with_compute = os.environ.get("CELLS_TEST_COMPUTE") == "1"
    if with_compute:
        assert with_mcp, "CELLS_TEST_COMPUTE needs MCP enabled"
    durable = os.environ.get("CELLS_TEST_TASKS") == "1"
    planner = os.environ.get("CELLS_TEST_PLANNER")
    if planner and not durable:
        raise ValueError("CELLS_TEST_PLANNER requires CELLS_TEST_TASKS=1")
    if durable:
        from task_stack import prepare

        assert with_mcp
        plan = prepare(tmp, root, env, accounts, provision)
        if planner:
            import planner_fixture
            planner_plan = planner_fixture.provision_plan(root, tmp, env, accounts, provision)
        if os.environ.get("CELLS_TEST_PORTAL") == "1":
            for name in ["fleet-one", "fleet-two"]:
                provision(name)
                accounts[name] = dict(kind="user", role="manager", quota=1)
                (tmp / (name + "-journal")).mkdir(mode=0o700)
    firecracker = os.environ.get("CELLS_TEST_FIRECRACKER")
    with_forward = os.environ.get("CELLS_TEST_FORWARD") == "1"
    with_previews = os.environ.get("CELLS_TEST_PREVIEWS") == "1"
    with_member = os.environ.get("CELLS_TEST_MEMBER") == "1"
    with_insights = os.environ.get("CELLS_TEST_INSIGHTS") == "1"
    with_lifecycle = os.environ.get("CELLS_TEST_LIFECYCLE") == "1"
    with_policy = os.environ.get("CELLS_TEST_POLICY") == "1"
    with_development = os.environ.get("CELLS_TEST_DEVELOPMENT") == "1"
    with_templates = os.environ.get("CELLS_TEST_TEMPLATES") == "1"
    with_cache = os.environ.get("CELLS_TEST_CACHE") == "1"
    with_snapshots = os.environ.get("CELLS_TEST_SNAPSHOTS") == "1"
    with_volumes = os.environ.get("CELLS_TEST_VOLUMES") == "1"
    with_budgets = os.environ.get("CELLS_TEST_BUDGETS") == "1"
    with_schedules = os.environ.get("CELLS_TEST_SCHEDULES") == "1"
    with_events = os.environ.get("CELLS_TEST_EVENTS") == "1"
    with_sdk = os.environ.get("CELLS_TEST_SDK") == "1"
    with_handoff = os.environ.get("CELLS_TEST_HANDOFF") == "1"
    with_reader = os.environ.get("CELLS_TEST_PROJECT_READER") == "1"
    with_secrets = os.environ.get("CELLS_TEST_SECRETS") == "1"
    budget_snapshots = os.environ.get("CELLS_TEST_SNAPSHOT_BUDGETS") == "1"
    assert not budget_snapshots or with_snapshots
    assert sum((with_member, with_previews, with_insights, with_lifecycle, with_policy,
                with_development, with_templates, with_cache, with_volumes, with_snapshots,
                with_budgets, with_secrets, with_reader, with_handoff, with_sdk, with_events, with_schedules)) <= 1
    with_guest_compute = any((with_development, with_templates, with_cache, with_volumes,
                              with_snapshots, with_budgets, with_secrets, with_reader, with_handoff, with_sdk, with_events, with_schedules))
    if with_guest_compute:
        assert with_mcp and firecracker and not (with_compute or with_forward or durable or with_sandbox)
    with_guest_portal = with_previews or with_member or with_insights or with_lifecycle or with_policy
    if with_guest_portal:
        assert with_mcp and (firecracker or with_insights or with_policy) and not (with_compute or with_forward or durable)
        for who in ("one", "two"):
            provision("member-" + who)
            accounts["member-" + who] = dict(kind="user", role="member", quota=0)
            provision("fleet-" + who)
            accounts["fleet-" + who] = dict(kind="user", role="manager", quota=1)
            (tmp / ("fleet-" + who + "-journal")).mkdir(mode=0o700)
    terminal_guest = os.environ.get("CELLS_TEST_TERMINAL_GUEST")
    assert not (terminal_guest and (with_forward or firecracker))
    if firecracker and not (with_forward or with_guest_portal or with_guest_compute):
        terminal_guest = firecracker
    if terminal_guest:
        assert with_mcp and not with_compute and not durable
    if with_app:
        assert with_mcp and not (firecracker or terminal_guest or with_guest_portal or with_guest_compute
                                or with_compute or with_forward or durable or with_sandbox)
    if with_compute or terminal_guest or with_guest_portal or with_guest_compute or with_app:
        from compute_fixture import prepare_compute

        compute_task_worker = prepare_compute(
            tmp, env, accounts, provision, durable=durable
        )
        if with_schedules or with_events or with_sdk or with_handoff or with_templates or with_cache or with_volumes or (with_snapshots and not budget_snapshots):
            accounts["compute-one"]["quota"] = 1
        if durable or with_guest_portal:
            for person in ("one", "two"):
                accounts["compute-" + person]["compute_owner"] = "member-" + person
        if terminal_guest or with_volumes or with_snapshots or with_secrets or with_reader or with_handoff or with_sdk or with_events or with_schedules:
            for person in ("one", "two"):
                accounts["compute-" + person]["compute_owner"] = "compute-owner"
        if with_budgets:
            from compute_fixture import NET_OWNER
            accounts["compute-one"]["compute_owner"] = "compute-owner"
            accounts["compute-two"]["compute_owner"] = NET_OWNER
    with_relay = os.environ.get("CELLS_TEST_RELAY") == "1"
    portal = None  # Set by the portal phase for the later compute phase.
    if with_relay:
        assert with_mcp, "CELLS_TEST_RELAY needs MCP enabled"
        from relay_fixture import prepare_relay

        prepare_relay(accounts, provision)
    (ctrl / "accounts.json").write_text(json.dumps(accounts))
    (tmp / "sites").write_text(
        json.dumps(
            {
                "worker": {
                    "region": "test",
                    "zone": "local",
                    "pool": "test",
                    "trust": "private",
                    "arch": "amd64",
                }
            }
        )
    )
    (tmp / "state").mkdir()
    if with_member or with_lifecycle or with_policy:
        # Dedicated disposable proof, distinct from every personal TLS key.
        proof = secrets.token_bytes(32)
        feature = "lifecycle" if with_lifecycle else "policy" if with_policy else "member"
        for directory in (tmp, tmp / "state"):
            path = directory / (feature + "-portal.key")
            with path.open("xb") as handle:
                handle.write(proof)
            path.chmod(0o600)
        del proof
    if with_policy:
        (tmp / "state" / "policy-admins.json").write_text(json.dumps(["fleet-one"]))
    (tmp / "journal").mkdir()
    link = tmp / ".config/bitop-cells/link"
    link.parent.mkdir(parents=True)
    link.symlink_to(tmp / "bundle/worker")
    (link / "endpoint").write_text(gateway)
    (link / "key.der").write_bytes(private(worker))
    sock = socket.socket(socket.AF_UNIX)
    path = tmp / ".local/share/bitop-cells/managed-v1/agent.sock"
    path.parent.mkdir(parents=True)
    sock.bind(str(path))
    sock.listen()

    def sql(q):
        return (
            inside("psql", "-X", "-h", "/tmp", "-U", "cells", "-d", "cells", "-Atc", q)
            .decode()
            .strip()
        )

    def controller_options(**extra):
        return dict(
            env,
            CELLS_LISTEN=address,
            CELLS_GATEWAY=gateway,
            CELLS_API=api,
            CREDENTIALS_DIRECTORY=str(ctrl),
            STATE_DIRECTORY=str(tmp / "state"),
            CELLS_SITES=str(tmp / "sites"),
            CELLS_PG_HOST="127.0.0.1",
            CELLS_PG_DIR=d,
            **extra,
        )

    def launch_controller(**extra):
        controller = sp.Popen(
            [stack_binary(root, "cells-controller", "cells-controller")],
            cwd=d, env=controller_options(**extra),
        )
        cleanup.callback(stop, controller)
        deadline = time.monotonic() + 6
        while controller.poll() is None and time.monotonic() < deadline:
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", int(api.split(":")[1]))) == 0:
                    break
            time.sleep(0.05)
        else:
            print(inside("tail", "/tmp/pg.log").decode()[-380:])
            raise RuntimeError("disposable controller unavailable")
        return controller

    if with_reader:
        from reader_fixture import Readers
        readers = Readers(tmp, api, os.environ["CELLS_TEST_HYBRID_CURL"], sql)
        readers.provision(command, deploy)
    controller = launch_controller()
    if with_events or with_schedules:
        from event_fixture import Events
        stop(controller)
        events = Events(tmp, root, api, os.environ["CELLS_TEST_HYBRID_CURL"], sql,
                        stack_binary(root, "cells-mcp", "cells-mcp"))
        events.verify_startup(stack_binary(root, "cells-controller", "cells-controller"),
                              controller_options())
        controller = launch_controller()
    if with_budgets or budget_snapshots:
        from budget_fixture import install, verify_startup
        stop(controller)
        budget_server = stack_binary(root, "cells-controller", "cells-controller")
        install(tmp, sql, budget_server, controller_options(), snapshots=budget_snapshots)
        controller = launch_controller()
        applied = time.monotonic() + 6
        while sql("SELECT count(*) FROM team_budget_versions") != "1":
            assert controller.poll() is None and time.monotonic() < applied
            time.sleep(.05)
        stop(controller)
        verify_startup(tmp, sql, budget_server, controller_options())
        controller = launch_controller()

    def launch_link(*, legacy=False):
        binary = (os.environ["CELLS_TEST_LEGACY_LINK"] if legacy
                  else stack_binary(root, "cells-agent", "cells-link"))
        link_child = sp.Popen([binary], env=env, cwd=d)
        cleanup.callback(stop, link_child)
        return link_child

    child = launch_link()
    master, slave = pty.openpty()
    cleanup.callback(os.close, master)
    cleanup.callback(os.close, slave)
    console_root = root / "cells-web"
    if os.environ.get("CELLS_TEST_DIST"):
        (tmp / "dist").symlink_to(Path(os.environ["CELLS_TEST_DIST"]).resolve())
        console_root = tmp
    console = sp.Popen(
        [stack_binary(root, "cells-web", "cells-web")],
        cwd=console_root,
        stdin=slave,
        preexec_fn=attach,  # noqa: PLW1509 - attach the TTY before starting any threads
        env=dict(
            env,
            CELLS_MANAGER_DIR=str(manager),
            CELLS_JOURNAL_DIR=str(tmp / "journal"),
            CELLS_MANAGER_PRINCIPAL="alice",
            CELLS_API_ADDRESS=api,
        ),
    )
    cleanup.callback(stop, console)
    if not select.select([master], [], [], 5)[0] or console.poll() is not None:
        raise RuntimeError("disposable manager failed to start")
    code = re.search(rb"[0-9a-f]{32}", os.read(master, 1024))[0].decode()
    threading.Thread(target=agent, args=(sock,), daemon=True).start()

    def open_mcp(
        project=None,
        submitter=None,
        address=api,
        *,
        sandbox=None,
        compute=None,
        principal=None,
        extra_env=None,
        reader=None,
        handoff=None,
        expect_error=False,
    ):
        binary = stack_binary(root, "cells-mcp", "cells-mcp")
        settings = dict(
            env,
            CELLS_API_ADDRESS=address,
            CELLS_RUNNER_DIR=str(runner),
            CELLS_RUNNER_PRINCIPAL="builder",
        )
        launch = [binary]
        if reader is not None or handoff is not None:
            assert (with_reader and reader is not None) or (with_handoff and handoff is not None)
            launch.append("handoff" if with_handoff else "project-reader")
            settings = dict(PATH=env["PATH"], CELLS_API_ADDRESS=address, **(handoff or reader))
            if expect_error:
                result = sp.run(launch, env=settings, cwd=d, input=b"", capture_output=True, timeout=10)
                assert result.returncode != 0 and not result.stdout
                return result.stderr.decode(errors="replace")
        elif submitter:
            settings.update(
                CELLS_TASK_MODE="submit",
                CELLS_RUNNER_PRINCIPAL=submitter,
                CELLS_RUNNER_DIR=str(tmp / submitter),
            )
        elif compute is not None:
            who = principal or "compute-one"
            settings["CELLS_COMPUTE_DIR"] = str(compute)
            settings.update(
                CELLS_RUNNER_PRINCIPAL=who,
                CELLS_RUNNER_DIR=str(tmp / who),
            )
            if extra_env:
                settings.update(extra_env)
            if expect_error:
                bad = sp.run(
                    [binary],
                    env=settings,
                    cwd=d,
                    input=b"",
                    check=False,
                    capture_output=True,
                    timeout=10,
                )
                assert bad.returncode != 0, (who, compute, bad.stdout, bad.stderr)
                return bad.stderr.decode(errors="replace")
        elif sandbox:
            settings["CELLS_SANDBOX_DIR"] = str(sandbox)
            if durable:
                denied = sp.run(
                    [binary], env=settings, cwd=d, input=b"", capture_output=True, timeout=10
                )
                assert denied.returncode and b"without a task grant" in denied.stderr
            settings.update(
                CELLS_RUNNER_PRINCIPAL="interactive",
                CELLS_RUNNER_DIR=str(sandbox_runner),
            )
        elif project:
            settings["CELLS_PROJECT_DIR"] = str(project)
        else:
            for name, directory in [("alice", manager), ("another", runner)]:
                bad = sp.run(
                    [binary],
                    env=dict(
                        settings,
                        CELLS_RUNNER_PRINCIPAL=name,
                        CELLS_RUNNER_DIR=str(directory),
                    ),
                    cwd=d,
                    input=b"",
                    check=False,
                    capture_output=True,
                    timeout=10,
                )
                assert (
                    bad.returncode and b"Expected a named service runner" in bad.stderr
                )
        proc = sp.Popen(launch, env=settings, cwd=d, stdin=sp.PIPE, stdout=sp.PIPE)
        cleanup.callback(stop, proc)

        def send(method, params, number=None):
            msg = {"jsonrpc": "2.0", "method": method, "params": params}
            if number is not None:
                msg["id"] = number
            proc.stdin.write(json.dumps(msg).encode() + b"\n")
            proc.stdin.flush()
            if number is None:
                return None
            timeout = 100 if os.environ.get("CELLS_TEST_LARGE_PROJECT") == "1" else 20
            # Wait for the managed host's bounded launch result.
            if (with_guest_compute and method == "tools/call"
                    and params["name"] in ("create_cell", "launch_cell_template", "launch_cell_snapshot",
                                           "save_cell_snapshot", "start_cell")):
                timeout = 45
            if (with_cache and method == "tools/call"
                    and params["name"] in ("cache_dependency", "restore_dependency")):
                timeout = 50
            assert select.select([proc.stdout], [], [], timeout)[0], method
            reply = json.loads(proc.stdout.readline())
            assert reply["id"] == number
            return reply

        send(
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "fixture", "version": "1"},
            },
            1,
        )["result"]
        send("notifications/initialized", {})
        return send, proc

    def preview_tests():
        send, proc = open_mcp()
        tools = send("tools/list", {}, 2)["result"]["tools"]
        assert (
            len(tools) == 1
            and tools[0]["name"] == "preview_cell"
            and tools[0]["annotations"]["readOnlyHint"]
        )

        def call(number, **fields):
            args = {"class": "nano", "image": "ubuntu", "ttl": 300, **fields}
            return send(
                "tools/call", {"name": "preview_cell", "arguments": args}, number
            )

        invalid = call(3, host="other")
        assert "error" in invalid or invalid["result"]["isError"]
        assert call(4, ttl=3601)["result"]["structuredContent"] == {
            "decision": "blocked",
            "reasons": ["runner_policy"],
        }
        assert call(5)["result"]["structuredContent"] == {
            "decision": "fits",
            "reasons": [],
        }
        for table in ["operations", "activity", "assignments", "ownership"]:
            assert sql("select count(*) from " + table) == "0"
        # Emulate an outstanding claim whose worker reply never arrived.
        sql("""INSERT INTO operations(request_id,actor,verb,state) VALUES(repeat('a',32),'builder','create','dispatched');
        INSERT INTO ownership(request_id,actor) VALUES(repeat('a',32),'builder')""")
        assert call(6)["result"]["structuredContent"] == {
            "decision": "blocked",
            "reasons": ["quota_exceeded"],
        }
        assert sql("select count(*) from activity") == "1"
        sql("UPDATE ownership SET released_at=clock_timestamp() WHERE actor='builder'")
        assert call(7)["result"]["structuredContent"]["decision"] == "fits"
        return call, proc

    def close_preview(proc):
        proc.stdin.close()
        assert proc.wait(timeout=5) == 0
        print(
            "PASS: MCP discovery, identity refusal, input boundary, policy, placement and quota. Zero preview writes."
        )

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 860})
        page.set_default_timeout(6000)

        def btn(label):
            return page.get_by_role("button", name=label, exact=True)

        def submit(label):
            page.locator("dialog").get_by_role("button", name=label, exact=True).click()
            btn("Dismiss").wait_for()
            assert page.locator(".receipt.success").count(), page.locator(
                ".receipt"
            ).inner_text()
            btn("Dismiss").click()

        page.goto("http://" + web)
        page.get_by_label("Pairing code").fill(code)
        btn("Connect").click()
        expect(btn("Create Cell")).to_be_enabled(timeout=15000)
        if with_mcp:
            call_preview, preview_process = preview_tests()
        for name in ["refused", "demo"]:
            btn("Create Cell").click()
            page.get_by_label("Name", exact=True).fill(name)
            page.get_by_label("Initial state").select_option("stop")
            btn("Review creation").click()
            if name == "refused":
                page.locator("dialog").get_by_role("button", name="Create Cell").click()
                btn("Dismiss").wait_for()
                assert page.locator(".receipt.warning").count()
                btn("Dismiss").click()
            else:
                submit("Create Cell")
        btn("Host hierarchy").click()
        page.get_by_role("link", name="demo", exact=True).first.click()
        for label in ["Start Cell", "Stop Cell", "Delete Cell"]:
            btn(label).click()
            if label == "Delete Cell":
                page.get_by_label("Type the full Cell ID").fill("c-" + "a" * 32)
            submit(label)
        page.goto("http://" + web + "/#hosts/worker")
        for label in ["Drain host", "Resume host"]:
            btn(label).click()
            submit(label)
            if with_mcp and label == "Drain host":
                assert call_preview(8)["result"]["structuredContent"] == {
                    "decision": "blocked",
                    "reasons": ["not_accepting"],
                }
                close_preview(preview_process)
        btn("Console account").click()
        btn("Sign out").click()
        page.get_by_label("Pairing code").wait_for()
        browser.close()

    assert sql("select count(*) from assignments") == "0"
    assert sql("select count(*) from ownership where released_at is null") == "0"
    assert (
        sql("select count(*) from operations where actor='alice' and state='ok'") == "6"
    )
    assert sql("select count(*) from activity where actor='alice'") == "14"
    assert len(list((tmp / "journal").iterdir())) == 7
    print(
        "PASS: Chromium -> cells-web -> pinned management API -> isolated PostgreSQL -> cells-link -> simulated worker. 6 actions, one refusal, 14 audit transitions, 0 quota leaks, logout."
    )

    if os.environ.get("CELLS_TEST_PROJECT") == "1":
        from project_fixture import Worker, verify

        assert with_mcp, "CELLS_TEST_PROJECT needs MCP enabled"
        project_worker = Worker(docker, image, cleanup)
        from executor_faults import lost_replies

        with lost_replies(api, project_worker) as address:
            verify(root, tmp, open_mcp, sql, address)

    if durable:
        from project_fixture import Worker
        from task_stack import verify_extended_lease, verify_service, verify_tasks

        project_worker = Worker(docker, image, cleanup)
        task_id, other = verify_tasks(tmp, root, env, plan, api, open_mcp, sql, cleanup, stop, project_worker)
        if os.environ.get("CELLS_TEST_PORTAL") == "1":
            from portal_fixture import verify_portal

            portal = verify_portal(tmp, root, env, api, task_id, other, cleanup, stop, port, sql)
            for name in ["fleet-one", "fleet-two"]:
                assert (
                    sql(
                        f"select count(*) from operations where actor='{name}' and state='ok'"
                    )
                    == "2"
                )
                assert len(list((tmp / (name + "-journal")).iterdir())) == 2
            assert (
                sql("select count(*) from ownership where released_at is null") == "0"
            )
        with service_inventory(web, master) as (inventory, check_console):
            verify_service(tmp, root, env, api, open_mcp, sql, stop, other, project_worker, inventory, check_console)
        verify_extended_lease(tmp, root, env, api, open_mcp, sql, stop, other, project_worker)
        from executor_faults import verify_faults

        verify_faults(tmp, root, env, api, open_mcp, sql, stop)
        if planner:
            project_worker = Worker(docker, image, cleanup, planner=True)
            planner_fixture.verify(root, tmp, env, api, open_mcp, sql, stop, planner_plan)

    if with_sandbox:
        from sandbox_fixture import SandboxWorker, verify_sandbox

        project_worker = SandboxWorker(docker, image, cleanup)
        verify_sandbox(tmp, open_mcp, sql, project_worker)

    if with_compute or terminal_guest or with_guest_portal or with_guest_compute:
        def restart_controller(change):
            global controller
            stop(controller)
            roster = json.loads((ctrl / "accounts.json").read_text())
            change(roster)
            (ctrl / "accounts.json").write_text(json.dumps(roster))
            controller = launch_controller()

    if with_guest_portal:
        from portal_fixture import launch_portal
        portal = launch_portal(tmp, root, env, api, cleanup, stop, port)

        def replace_link(*, legacy=False):
            global child
            stop(child)
            child = launch_link(legacy=legacy)

    if with_policy:
        from compute_fixture import ComputeWorker
        from policy.stack import verify_policy
        project_worker = ComputeWorker()
        verify_policy(tmp, portal, open_mcp, sql, project_worker, api,
                      os.environ["CELLS_TEST_HYBRID_CURL"], restart_controller)
        if not firecracker:
            print("Simulated worker only. Set CELLS_TEST_FIRECRACKER for the ARM64 reservation check.")
    if with_reader:
        from compute_fixture import ComputeWorker
        project_worker = ComputeWorker()
        readers.verify(open_mcp, project_worker, restart_controller)
    if with_budgets:
        from budget_fixture import verify_budgets
        from compute_fixture import ComputeWorker
        project_worker = ComputeWorker()
        project_worker.budget_inspections = 0
        verify_budgets(tmp, sql, project_worker, api, os.environ["CELLS_TEST_HYBRID_CURL"])
    if with_events:
        from compute_fixture import ComputeWorker
        project_worker = ComputeWorker()
        events.verify(open_mcp, project_worker, restart_controller)
        stop(child)
        events.offline(project_worker)
        child = launch_link()
    if with_sdk:
        from sdk_fixture import verify_preview
        verify_preview(tmp, root, api, stack_binary(root, "cells-mcp", "cells-mcp"), sql)
    if with_lifecycle or with_guest_compute or (with_policy and firecracker):
        # The nested supervisor only accepts explicit ARM64 placement.
        sites = json.loads((tmp / "sites").read_text())
        sites["worker"]["arch"] = "arm64"
        (tmp / "sites").write_text(json.dumps(sites))
        if with_volumes or with_snapshots:
            from volume_fixture import install
            install(tmp)
        if with_snapshots:
            from snapshot_fixture import install_snapshot
            install_snapshot(tmp)
        if with_handoff:
            from handoff_fixture import Handoff
            handoff_lab = Handoff(tmp, api, os.environ["CELLS_TEST_HYBRID_CURL"], sql)
            handoff_lab.provision(command, deploy)
        if with_secrets:
            from secret_fixture import install
            install(tmp)
        restart_controller(lambda roster: None)
    if with_schedules:
        from schedule_fixture import ScheduledWorker, verify_schedules
        project_worker = ScheduledWorker(cleanup, firecracker)
        verify_schedules(events, project_worker, open_mcp, restart_controller)
    if with_events:
        from firecracker.managed import ManagedWorker
        from event_guest import verify_guest
        project_worker = ManagedWorker(cleanup, firecracker, transfers=True)
        verify_guest(events, project_worker)
        events.retire()
    if with_sdk:
        from firecracker.managed import ManagedWorker
        from sdk_fixture import verify_sdks
        project_worker = ManagedWorker(cleanup, firecracker, transfers=True)
        verify_sdks(tmp, root, open_mcp, sql, project_worker, restart_controller,
                    api, os.environ["CELLS_TEST_HYBRID_CURL"], stack_binary(root, "cells-mcp", "cells-mcp"))
    if with_handoff:
        from handoff_fixture import HandoffWorker
        project_worker = HandoffWorker(cleanup, firecracker)
        handoff_lab.verify(open_mcp, project_worker, restart_controller)
        for phase in ("preflight", "executed", "damaged"):
            race = Handoff(tmp, api, os.environ["CELLS_TEST_HYBRID_CURL"], sql)
            race.provision(command, deploy)
            restart_controller(lambda roster: None)
            race.withdraw(open_mcp, project_worker, restart_controller, phase)
    if with_reader:
        from firecracker.managed import ManagedWorker
        from reader_guest import verify_guest
        project_worker = ManagedWorker(cleanup, firecracker)
        readers.wait_for_link()
        verify_guest(tmp, open_mcp, sql, project_worker, restart_controller, readers.proof)
        print("PASS project-only access through two real ARM64 boots, withdrawal after deletion and cleanup")
    if with_secrets:
        from secret_guest import verify_pipe
        from secret_fixture import SecretWorker, verify_secrets
        verify_pipe(firecracker)
        project_worker = SecretWorker(cleanup, firecracker)
        verify_secrets(tmp, open_mcp, sql, project_worker, restart_controller, api,
                       os.environ["CELLS_TEST_HYBRID_CURL"])
    if with_budgets:
        from budget_guest import verify_guest
        from firecracker.managed import ManagedWorker
        project_worker = ManagedWorker(cleanup, firecracker)
        verify_guest(tmp, open_mcp, sql, project_worker, restart_controller,
                     api, os.environ["CELLS_TEST_HYBRID_CURL"])
    if with_snapshots:
        from snapshot_fixture import SnapshotWorker, verify_snapshots
        project_worker = SnapshotWorker(cleanup, firecracker)
        verify_snapshots(tmp, open_mcp, sql, project_worker, restart_controller, api,
                         os.environ["CELLS_TEST_HYBRID_CURL"], budgets=budget_snapshots)
    if with_volumes:
        from volume_fixture import VolumeWorker, verify_volumes
        from volume_unmount import verify_busy
        from volume_recovery import verify_recovery
        verify_busy(firecracker)
        print("PASS busy volume, command refusal after partial shutdown and clean halt retry")
        verify_recovery(firecracker)
        print("PASS real lease expiry, unclean exit quarantine and full RAM store recovery")
        project_worker = VolumeWorker(cleanup, firecracker)
        verify_volumes(tmp, open_mcp, sql, project_worker, restart_controller, api,
                       os.environ["CELLS_TEST_HYBRID_CURL"])
    if with_templates:
        from template_fixture import verify_templates
        from firecracker.managed import ManagedWorker
        project_worker = ManagedWorker(cleanup, firecracker)
        verify_templates(tmp, open_mcp, sql, project_worker, restart_controller,
                         api, os.environ["CELLS_TEST_HYBRID_CURL"])
    if with_cache:
        from cache_fixture import CacheWorker, verify_cache
        project_worker = CacheWorker(cleanup, firecracker)
        verify_cache(tmp, open_mcp, sql, project_worker, api)
    if with_development:
        from development.stack import verify_development
        from firecracker.managed import ManagedWorker
        project_worker = ManagedWorker(cleanup, firecracker, development=True)
        verify_development(tmp, open_mcp, sql, project_worker)
    if with_policy and firecracker:
        from firecracker.managed import ManagedWorker
        from policy.guest import verify_guest
        project_worker = ManagedWorker(cleanup, firecracker)
        verify_guest(tmp, portal, open_mcp, sql, project_worker, api,
                     os.environ["CELLS_TEST_HYBRID_CURL"], restart_controller)
    if with_lifecycle:
        from lifecycle.stack import LifecycleWorker, verify_lifecycle
        project_worker = LifecycleWorker(cleanup, firecracker)
        verify_lifecycle(tmp, portal, open_mcp, sql, project_worker, api,
                         os.environ["CELLS_TEST_HYBRID_CURL"], restart_controller, replace_link)
    if with_insights:
        from workspace_insights import MeteredWorker, verify_insights
        project_worker = MeteredWorker()
        verify_insights(tmp, portal[:3], open_mcp, sql, project_worker,
                        api, os.environ["CELLS_TEST_HYBRID_CURL"], replace_link)
        if firecracker:
            from insights.guest import StatsWorker, verify_guest
            project_worker = StatsWorker(cleanup, firecracker)
            verify_guest(tmp, portal[:3], open_mcp, sql, project_worker, replace_link)
            assert not project_worker.processes
        else:
            print("Simulation only. Set CELLS_TEST_FIRECRACKER for the real boot and worker process checks.")
    if with_member:
        from member.stack import MemberWorker, verify_member
        project_worker = MemberWorker(cleanup, firecracker)
        verify_member(tmp, portal, open_mcp, sql, project_worker, api,
                      os.environ["CELLS_TEST_HYBRID_CURL"], restart_controller, replace_link)
    if with_previews:
        from preview.renderer import Renderer
        from preview.workspace import PreviewWorker, verify_previews
        renderer = Renderer(tmp, docker, cleanup)
        project_worker = PreviewWorker(cleanup, firecracker)
        verify_previews(tmp, portal, open_mcp, sql, project_worker, renderer,
                        api, os.environ["CELLS_TEST_HYBRID_CURL"], restart_controller, replace_link)
    if terminal_guest:
        from terminal_worker import TerminalWorker
        from terminal_fixture import verify_terminal
        project_worker = TerminalWorker(docker, image, cleanup, terminal_guest, firecracker=bool(firecracker))
        verify_terminal(tmp, open_mcp, sql, project_worker, api,
                        os.environ["CELLS_TEST_HYBRID_CURL"], restart_controller)
        assert not project_worker.processes
    if with_app:
        from project_app.fixture import verify_app
        from project_app.worker import AppWorker
        project_worker = AppWorker(docker, application_image, cleanup, tmp / "app-wire", tmp)
        verify_app(tmp, root, api, sql, open_mcp, project_worker,
                   stack_binary(root, "cells-mcp", "cells-mcp"))
    if with_compute:
        from compute_fixture import (
            ComputeWorker,
            GuestComputeWorker,
            verify_compute,
            verify_compute_network,
            verify_compute_project_network,
            verify_compute_projects,
            verify_network_api,
            verify_network_withdrawal,
            verify_project_network_withdrawal,
            verify_compute_processes,
        )

        curl = os.environ.get("CELLS_TEST_HYBRID_CURL")
        project_worker = ComputeWorker()
        verify_compute(tmp, open_mcp, sql, project_worker, compute_task_worker)
        if portal:
            from workspace_observed import verify_observed

            # After the absolute run and delete counts above. The portal from
            # the task phase is still serving both linked members.
            project_worker = ComputeWorker()
            verify_observed(tmp, portal, open_mcp, sql, project_worker)
        project_worker = ComputeWorker()
        if curl:
            verify_network_api(tmp, api, sql, curl)
            from template_fixture import verify_ordinary_preview
            verify_ordinary_preview(tmp, api, sql, curl)
            from handoff_fixture import standard_disabled
            standard_disabled(tmp, api, sql, curl, open_mcp)
            from event_fixture import standard_events_disabled
            standard_events_disabled(tmp, api, sql, curl, open_mcp)
            from schedule_fixture import standard_schedules_disabled
            standard_schedules_disabled(tmp, api, sql, curl, open_mcp)
        verify_compute_network(tmp, open_mcp, sql, project_worker)
        project_worker = ComputeWorker()
        verify_compute_projects(tmp, open_mcp, sql, project_worker, accounts, api, curl)
        project_worker = ComputeWorker()
        verify_compute_project_network(tmp, open_mcp, sql, project_worker, accounts, api, curl)
        project_worker = GuestComputeWorker(docker, image, cleanup)
        verify_compute_processes(tmp, open_mcp, sql, project_worker)
        from sync_fixture import SyncWorker, verify_sync

        project_worker = SyncWorker(docker, image, cleanup)
        verify_sync(tmp, root, env, api, open_mcp, sql, project_worker)

        if portal:
            from workspace_streams import verify_streams

            # RC34. Its disposable project runner is linked to member-one only
            # inside this phase, after every earlier workspace ownership check.
            project_worker = ComputeWorker()
            verify_streams(tmp, portal, open_mcp, sql, project_worker, provision, restart_controller)

        project_worker = ComputeWorker()
        verify_project_network_withdrawal(
            tmp, api, sql, open_mcp, project_worker, accounts, restart_controller, curl
        )

        project_worker = ComputeWorker()
        verify_network_withdrawal(
            tmp, api, sql, open_mcp, project_worker, restart_controller, curl
        )

    if with_relay:
        from relay_fixture import PROJECT_RUNNER, RelayWorker, enroll, verify_relay

        # Last phase: the same controller, restarted with a second pinned host
        # and the data protocol on its worker gateway for this one runner.
        stop(controller)
        second_home = enroll(tmp, ctrl, ca, issuer, now, gateway)
        controller = launch_controller(CELLS_RELAY_RUNNER=PROJECT_RUNNER)
        project_worker = RelayWorker("worker", path.parent)
        verify_relay(tmp, root, env, cleanup, stop, open_mcp, sql, project_worker, second_home)

    if with_forward:
        from forward_fixture import ForwardWorker, verify_forward

        assert not with_relay, "run the single-worker forward and relay phases separately"
        project_worker = ForwardWorker(docker, image, cleanup, lab=firecracker)
        verify_forward(tmp, root, env, sql, project_worker, stop)
