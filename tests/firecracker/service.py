"""Exercise a fixed HTTP service in Ubuntu on loopback or the RAM-only private TAP."""
import base64
from contextlib import contextmanager
import secrets
import time

from .client import exchange, machine


class PrivateVM:
    def __init__(self, lab, cleanup, *, loopback=False):
        self.host = cleanup.enter_context(machine(lab, forward=not loopback))
        self.network = "none" if loopback else "private"
        self.ref = None

    def launch(self, args):
        assert len(args) == 10
        flags = dict(zip(args[2::2], args[3::2]))
        assert flags == {"--network": self.network, "--image": "ubuntu:24.04",
                         "--ttl": "300", "--class": "nano"}
        cid = "c-" + secrets.token_hex(16)
        expires = int(time.time()) + 300
        assert exchange(self.host, ["run", cid, args[1], self.network, str(expires)], 35) == "booted"
        self.ref = cid + "@1"
        return dict(id=cid, name=args[1], state="running", generation=1, network=self.network,
                    image="ubuntu:24.04", vcpu=1, memory_mib=512, disk_mib=1024,
                    max_run_seconds=300, expires_at=expires)

    def change(self, op):
        reply = {"stop": "halted", "start": "booted", "delete": "removed"}[op]
        assert exchange(self.host, [op, self.ref], 35 if op == "start" else 8) == reply
        if op == "start":
            assert self.ref.endswith("@1")
            self.ref = self.ref[:-1] + "2"

    def fetch(self, target, port):
        assert target == self.ref and port == "3001"
        result = exchange(self.host, ["fetch", target, port])
        assert set(result) == {"body"}
        return result["body"]

    @contextmanager
    def service(self, script):
        """Use the real operator terminal to start the test service in Ubuntu."""
        key = secrets.token_hex(16)

        def tty(op, *args):
            return exchange(self.host, ["tty", self.ref, op, key, *args])

        def wait_for(wanted, command=b""):
            deadline = time.monotonic() + 6
            output = bytearray()
            while wanted not in output:
                assert len(output) <= 65536 and time.monotonic() < deadline, "guest service timed out"
                packet = tty("io", base64.b64encode(command).decode())
                command = b""
                assert not packet["done"], "guest service exited early"
                output.extend(base64.b64decode(packet["data"], validate=True))

        assert tty("open", "24", "100")["open"]
        # Only the fixed script is sent to the PTY. The ready text cannot
        # be satisfied by shell echo. No guest bytes are printed.
        address = b"127.0.0.1" if self.network == "none" else b"192.0.2.2"
        command = (b"stty -echo; perl -MIO::Socket::INET -e \"$(printf %s "
                   + base64.b64encode(script.encode()) + b" | base64 -d)\" " + address + b" "
                   + self.ref[-1].encode() + b"\n")
        wait_for(b"service-ready", command)

        def finish():
            wait_for(b"service-finished")
            assert tty("close")["done"]
            self.finish_service = None

        self.finish_service = finish
        yield
        if self.finish_service:
            finish()
