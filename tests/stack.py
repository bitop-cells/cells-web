"""Ephemeral loopback controller/PG/paired console. Only the Linux VM supervisor is simulated."""

import contextlib
import datetime as dt
import fcntl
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
        s.bind(("127.0.0.1", n))
        return "127.0.0.1:" + str(s.getsockname()[1])


def agent(sock):
    draining = False
    cells = {}
    while True:
        conn, _ = sock.accept()
        with conn:
            args = json.load(conn.makefile())
            op = args[0]
            if op == "inspect":
                pool = {"vcpu": 2, "memory_mib": 6144, "scratch_gib": 48}
                value = {
                    "pool": pool,
                    "available": pool,
                    "draining": draining,
                    "accepting": not draining,
                    "hostname": "fixture",
                    "supports": ["microvm"],
                    "runtime": "fixture",
                }
            elif op == "list":
                value = list(cells.values())
            elif op in ("drain", "resume"):
                draining = op == "drain"
                value = {"draining": draining}
            elif op in ("create", "run"):
                if args[1] == "refused":
                    conn.sendall(
                        json.dumps({"error": "insufficient host capacity"}).encode()
                    )
                    continue
                cid = "c-" + "a" * 32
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
            else:
                raise AssertionError(op)
            conn.sendall(json.dumps({"ok": value}).encode())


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


with tempfile.TemporaryDirectory(dir="/tmp") as d, contextlib.ExitStack() as cleanup:
    tmp = Path(d)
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
                "exec sleep 180",
            ]
        )
        .decode()
        .strip()
    )
    cleanup.callback(sp.run, [*docker, "stop", "-t", "1", cid], stdout=sp.DEVNULL)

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
    (ctrl / "accounts.json").write_text(
        json.dumps({"alice": {"kind": "user", "role": "manager", "quota": 1}})
    )
    manager = tmp / "manager"
    manager.mkdir()
    user = Ed25519PrivateKey.generate()
    (manager / "key.der").write_bytes(private(user))
    client = make(ca, issuer, user.public_key(), "api-alice", now)
    (ctrl / "api-alice.der").write_bytes(client)
    (manager / "cert.der").write_bytes(client)
    (manager / "ca.der").write_bytes(ca.public_bytes(ser.Encoding.DER))
    (manager / "server.der").write_bytes((ctrl / "cert.der").read_bytes())
    (manager / "rotation.json").write_text(
        json.dumps(
            {
                "cert": [
                    [
                        int(now.timestamp()) + 600,
                        list(make(ca, issuer, user.public_key(), "api-alice", now)),
                    ]
                ]
            }
        )
    )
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
    controller = sp.Popen(
        [root / "cells-controller/target/debug/cells-controller"],
        cwd=d,
        env=dict(
            env,
            CELLS_LISTEN=address,
            CELLS_GATEWAY=gateway,
            CELLS_API=api,
            CREDENTIALS_DIRECTORY=str(ctrl),
            STATE_DIRECTORY=str(tmp / "state"),
            CELLS_SITES=str(tmp / "sites"),
            CELLS_PG_HOST="127.0.0.1",
            CELLS_PG_DIR=d,
        ),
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
    child = sp.Popen([root / "cells-agent/target/debug/cells-link"], env=env, cwd=d)
    cleanup.callback(stop, child)
    master, slave = pty.openpty()
    cleanup.callback(os.close, master)
    cleanup.callback(os.close, slave)
    console = sp.Popen(
        [root / "cells-web/target/debug/cells-web"],
        cwd=root / "cells-web",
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
        btn("Console account").click()
        btn("Sign out").click()
        page.get_by_label("Pairing code").wait_for()
        browser.close()

    def sql(q):
        return (
            inside("psql", "-X", "-h", "/tmp", "-U", "cells", "-d", "cells", "-Atc", q)
            .decode()
            .strip()
        )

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
