"""Check an unattended PTY deadline in a private Firecracker VM, without the stack."""
import base64
from contextlib import ExitStack
import secrets
import sys
import time

from terminal_worker import TerminalWorker, _exchange


def check(lab):
    cid = "c-" + secrets.token_hex(16)
    target = cid + "@1"
    key = secrets.token_hex(16)
    with ExitStack() as cleanup:
        host = TerminalWorker(None, None, cleanup, lab, firecracker=True).host
        assert _exchange(host, ["run", cid, "idle", "none", str(int(time.time()) + 300)], 35) == "booted"

        def request(*args):
            return _exchange(host, ["tty", target, *args])

        assert request("agent-open", key, "24", "80") == {"id": cid, "sequence": 0}
        # The waiting group ignores terminal hangup. It would write the file
        # if cleanup ran only on the next request, or only killed the shell.
        start = (
            b"stty -echo; (trap '' HUP; sleep 124; touch /work/late) </dev/null >/dev/null 2>&1 & "
            b"read -r up _ </proc/uptime; printf '%s %s %s\\n' \"$$\" \"$!\" \"$up\" >/work/before; "
            b"printf 'started:%s!\\n' job\n"
        )
        sent = request("agent-input", key, "1", base64.b64encode(start).decode())
        assert sent == {"id": cid, "sequence": 1}
        deadline = time.monotonic() + 8
        output = bytearray()
        while b"started:job!" not in output:
            assert time.monotonic() < deadline and len(output) < 65536
            reply = request("agent-read", key, str(len(output)))
            assert not reply["done"] and reply["cursor"] == len(output)
            output.extend(base64.b64decode(reply["data"], validate=True))

        print("Waiting past the 120-second guest deadline with no terminal traffic.", flush=True)
        time.sleep(128)
        assert set(request("agent-read", key, str(len(output)))) == {"error"}
        # The original operator protocol must be able to reclaim the one slot.
        other = secrets.token_hex(16)
        assert request("open", other, "25", "90") == {"id": cid, "open": True}
        assert set(request("agent-read", other, "0")) == {"error"}
        assert request("resize", other, "37", "101") == {"id": cid, "resized": True}
        command = (
            b"read -r sh job before </work/before; read -r after _ </proc/uptime; "
            b"dead() { [[ ! -e /proc/$1 || $(</proc/$1/stat) == *') Z '* ]]; }; "
            b"[[ $(stty size) == '37 101' && ! -e /work/late ]] && "
            b"(( ${after%.*} - ${before%.*} >= 125 )) && dead \"$sh\" && dead \"$job\" && "
            b"printf 'cleanup:%s!\\n' passed\n"
        )
        output.clear()
        deadline = time.monotonic() + 8
        while b"cleanup:passed!" not in output:
            assert time.monotonic() < deadline and len(output) < 65536
            reply = request("io", other, base64.b64encode(command).decode())
            command = b""
            assert not reply["done"]
            output.extend(base64.b64decode(reply["data"], validate=True))
        assert request("close", other) == {"id": cid, "done": True}
        assert _exchange(host, ["stop", target]) == "halted"
        assert _exchange(host, ["delete", target]) == "removed"
    print("PASS: idle agent cleanup, operator reuse and resize, clean guest halt and disk removal.")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("tests require assertions")
    check(sys.argv[1])
