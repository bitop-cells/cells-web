"""Exercise a refused unmount on a separate, disposable ARM64 worker."""

import json
import re
import time

from firecracker.client import machine, exchange


_NAME = "sandbox-aaaacccc1111"
_VID = "v-" + "4" * 32
_POLICY = {"version": 1, "volume_id": _VID, "runner": "compute-one",
           "owner": "compute-owner", "host": "worker"}
_REFUSED = {"error": "supervisor refused action"}

# Keep the PID on disposable scratch. Only the shell exit status crosses the
# serial connection. Wait for both chdir and exec before attempting the halt.
_HOLD = r"""
(cd /volume && exec sleep 12) </dev/null >/dev/null 2>&1 &
pid=$!
for ((i=0; i<40; i++)); do
    if [[ /proc/$pid/cwd -ef /volume && $(</proc/$pid/comm) == sleep ]]; then
        printf '%s\n' "$pid" > /work/holder.pid
        exit $?
    fi
    sleep 0.05
done
exit 1
"""

# The holder must still be there after the refused stop. An exited orphan
# can remain a zombie under the guest init, but it no longer has a cwd.
_WAIT = r"""
read -r pid < /work/holder.pid || exit 1
[[ $pid =~ ^[1-9][0-9]*$ && /proc/$pid/cwd -ef /volume ]] || exit 1
for ((i=0; i<85; i++)); do
    [[ -d /proc/$pid/cwd ]] || exit 0
    sleep 0.1
done
exit 1
"""


def _volume(verb, *tail):
    return ["volume-v1", verb, _POLICY["runner"], _POLICY["owner"],
            _POLICY["host"], _VID, *tail]


def _report(revision, attached_to=None, request=None, *, clean=True):
    volume = {
        "volume_id": _VID, "size_mib": 64, "revision": revision,
        "attached_to": attached_to, "clean": clean, "last_request_id": request,
    }
    return {"protocol": "volume-v1", "policy": _POLICY, "volume": volume}


def verify_busy(lab):
    """A busy filesystem must stay attached and dirty until a confirmed halt."""
    with machine(lab, lifecycle=True, volumes=True) as host:
        def expect(args, expected, step, timeout=6):
            reply = exchange(host, args, timeout=timeout)
            # Distinguish JSON booleans from integers and never log guest output.
            if json.dumps(reply, sort_keys=True) != json.dumps(expected, sort_keys=True):
                raise AssertionError(f"unexpected worker reply during {step}")

        run = exchange(host, [
            "run", _NAME, "--image", "ubuntu", "--class", "nano",
            "--ttl", "300", "--network", "none", "--arch", "arm64",
        ], timeout=35)
        if not isinstance(run, dict):
            raise AssertionError("missing launch record")
        cid, expires = run.get("id"), run.get("expires_at")
        if (not isinstance(cid, str) or not re.fullmatch(r"c-[0-9a-f]{32}", cid)
                or type(expires) is not int or not 0 < expires < 2**53):
            raise AssertionError("invalid launch identity or lease")
        first, second = cid + "@1", cid + "@2"

        def cell(reply, generation, state):
            fields = {"id": cid, "name": _NAME, "image": "ubuntu:24.04",
                      "network": "none", "expires_at": expires,
                      "generation": generation, "state": state}
            if (not isinstance(reply, dict) or "error" in reply
                    or any(type(reply.get(k)) is not type(v) or reply[k] != v
                           for k, v in fields.items())):
                raise AssertionError(f"expected generation {generation} {state}")

        def change(verb, revision, reference, request, *, expiry=expires):
            return _volume(verb, str(revision), reference, _NAME, str(expiry), request)

        def status(expected, step):
            expect(_volume("status"), expected, f"volume status after {step}")

        def reject(args, unchanged, step):
            expect(args, _REFUSED, step)
            status(unchanged, step)

        cell(run, 1, "running")
        free = _report(1)
        status(free, "launch")
        reject(change("attach", 1, first, "1" * 32), free, "live attach")
        cell(exchange(host, ["stop", first], timeout=15), 1, "stopped")
        reject(change("attach", 1, first, "2" * 32, expiry=expires - 1),
               free, "stale lease")

        attach_id = "a" * 32
        attach = change("attach", 1, first, attach_id)
        attached = _report(2, cid, attach_id)
        expect(attach, attached, "clean attach")
        status(attached, "clean attach")
        # Exercise each guard while the cell is stopped and the disk is clean.
        reject(attach, attached, "replay of confirmed attach")
        reject(change("detach", 1, first, "3" * 32), attached, "stale revision")
        reject(change("detach", 2, first, attach_id), attached, "duplicate request ID")
        reject(change("attach", 2, first, "4" * 32), attached, "competing attach")
        reject(["snapshot", cid, "reserved"], attached, "snapshot with volume")

        cell(exchange(host, ["start", first], timeout=35), 2, "running")
        dirty = _report(3, cid, attach_id, clean=False)
        status(dirty, "volume boot")
        success = {"exit_code": 0, "id": cid, "output": ""}
        expect(["exec", second, _HOLD], success, "acquiring busy cwd", timeout=20)
        started = time.monotonic()
        expect(["stop", second], _REFUSED, "busy stop", timeout=15)
        if time.monotonic() - started < 5:
            raise AssertionError("busy stop refused before the five-second halt budget")
        status(dirty, "busy stop")
        cell(exchange(host, ["status", second]), 2, "running")
        reject(change("detach", 3, second, "5" * 32), dirty, "busy detach")

        # Issue one new stop only after observing the holder release its cwd.
        expect(["exec", second, _WAIT], success, "releasing busy cwd", timeout=20)
        status(dirty, "holder exit")
        # Hold scratch, this time allowing the volume to unmount. No
        # command can now write to the former mountpoint on scratch.
        scratch = _HOLD.replace("/volume", "/work").replace("sleep 12", "sleep 9")
        expect(["exec", second, scratch], success, "busy scratch", timeout=20)
        began = time.monotonic()
        expect(["stop", second], _REFUSED, "partial shutdown", timeout=15)
        status(dirty, "partial shutdown")
        expect(["exec", second, "exit 0"], {**success, "exit_code": 125},
               "commands disabled after volume unmount", timeout=20)
        time.sleep(max(0, began + 9.5 - time.monotonic()))
        cell(exchange(host, ["stop", second], timeout=15), 2, "stopped")
        clean = _report(4, cid, attach_id)
        status(clean, "clean stop")
        reject(change("detach", 4, first, "6" * 32), clean, "stale generation")
        detach_id = "d" * 32
        detached = _report(5, request=detach_id)
        expect(change("detach", 4, second, detach_id), detached, "clean detach")
        status(detached, "clean detach")
        expect(["delete", second], {"id": cid, "state": "deleted",
                                    "disk_removed": True, "unit_removed": True},
               "cell deletion", timeout=15)
        status(detached, "cell deletion")
