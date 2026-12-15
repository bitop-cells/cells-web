"""Guest-local evidence for recurring commands on one isolated Ubuntu arm64 VM."""

import re
import secrets
from typing import Callable
from uuid import UUID

_Run = Callable[[str], str]
_BOOT = "/proc/sys/kernel/random/boot_id"
_MARKER = "/work/schedule-marker"


def _log(name: str) -> str:
    if type(name) is not str or name not in ("series", "cancel", "lost", "withdrawn", "stale"):
        raise ValueError("unknown schedule name")
    return f"/work/schedule-{name}"


class Data:
    def __init__(self) -> None:
        self.canary = secrets.token_hex(16)
        self._boot = ""
        self._marker = ""

    def start(self, run: _Run) -> None:
        if self._boot:
            raise RuntimeError("guest proof already started")
        facts = run(
            "set -e; grep -Fxq ID=ubuntu /etc/os-release; uname -m; "
            "ls -1A /sys/class/net; test -d /work; test ! -L /work; "
            "find /work -mindepth 1 -printf 'dirty\\n' -quit; "
            f"cat {_BOOT}"
        ).split("\n")
        if len(facts) != 3 or facts[:2] != ["aarch64", "lo"]:
            raise AssertionError("expected an isolated arm64 guest with empty /work")
        boot = facts[2]
        if str(UUID(boot)) != boot:
            raise AssertionError("noncanonical boot ID")
        marker = f"{boot} {secrets.token_hex(16)}"
        run(
            f"set -eC; grep -Fxq '{boot}' {_BOOT}; "
            f"printf '%s\\n' '{marker}' >{_MARKER}"
        )
        self._boot, self._marker = boot, marker

    def _guard(self) -> str:
        if not self._boot:
            raise RuntimeError("call start first")
        return (
            f"set -e; grep -Fxq '{self._boot}' {_BOOT}; "
            f"test ! -L /work; test -f {_MARKER}; test ! -L {_MARKER}; "
            f"printf '%s\\n' '{self._marker}' | cmp -s - {_MARKER}; "
        )

    def command(self, name: str) -> str:
        path = _log(name)
        # Lock through the line count. Only stdout should contain the intact canary.
        cmd = (
            f"{self._guard()}test ! -L {path}; "
            f"if test -e {path}; then test -f {path}; fi; "
            f"exec 9>>{path}; flock 9; "
            f"printf '%s ' '{self._marker} {name}' >&9; "
            "cut -d ' ' -f1 /proc/uptime >&9; "
            f"printf '%s%s\\n' '{self.canary[:16]}' '{self.canary[16:]}'"
        )
        if name == "series":
            cmd += f"; if wc -l <{path} | grep -qx 2; then exit 7; fi"
        return cmd

    def verify(self, run: _Run, name: str, count: int) -> None:
        path = _log(name)
        if type(count) is not int or count < 0:
            raise ValueError("expected a nonnegative execution count")
        check = f"{self._guard()}test ! -L {path}; "
        if count == 0:
            run(check + f"test ! -e {path}")
            return

        # Frame the file so run's strip cannot hide whitespace or a missing newline.
        lines = run(
            check + f"test -f {path}; exec 9<{path}; flock -s 9; "
            "echo begin; cat <&9; echo end"
        ).split("\n")
        if len(lines) != count + 2 or lines[0] != "begin" or lines[-1] != "end":
            raise AssertionError(f"{name}: expected exactly {count} complete rows")
        expected = f"{self._marker} {name}"
        previous = -1
        for row in lines[1:-1]:
            proof, _, uptime = row.rpartition(" ")
            if proof != expected or not re.fullmatch(r"[0-9]+\.[0-9]{2}", uptime):
                raise AssertionError(f"{name}: invalid execution evidence")
            centiseconds = int(uptime.replace(".", ""))
            if centiseconds <= previous:
                raise AssertionError(f"{name}: uptime did not increase")
            previous = centiseconds
