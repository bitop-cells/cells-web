"""Build and exercise a small offline Go text filter across a Cell restart."""

import secrets
import time


_ENV = """set -eu
cd /work
export GOTOOLCHAIN=local GOPROXY=off CGO_ENABLED=0 GOSUMDB=off
export GOMAXPROCS=1 GOMEMLIMIT=300MiB GOFLAGS=-p=1
export GOENV=off GOCACHE=/work/go-cache
"""

_BUILD = r"""
mkdir vocab
cd vocab
printf 'pear NONCE\tpear\nplum NONCE\n' > words.txt
cat > main.go <<'GO'
package main

import (
    "fmt"
    "io"
    "os"
    "slices"
    "strings"
)

func vocabulary(text string) string {
    words := strings.Fields(text)
    slices.Sort(words)
    return strings.Join(slices.Compact(words), "\n")
}

func main() {
    data, err := io.ReadAll(os.Stdin)
    if err != nil { panic(err) }
    fmt.Println(vocabulary(string(data)))
}
GO
cat > main_test.go <<'GO'
package main

import "testing"

func TestVocabulary(t *testing.T) {
    if got := vocabulary("two\tone\ntwo "); got != "one\ntwo" {
        t.Fatalf("unexpected vocabulary: %q", got)
    }
}
GO
/usr/local/go/bin/gofmt -w main.go main_test.go
echo FORMATTED
/usr/local/go/bin/go build -o vocab main.go
echo COMPILED
/usr/local/go/bin/go test -v -count=1 -vet=off main.go main_test.go
"""


def probe(runner, cid, generation):
    # Package and project networking can also expose just lo.
    output = runner.run(cid, generation, "go-probe-" + secrets.token_hex(8), _ENV + r"""
cmdline=$(</proc/cmdline)
[[ ! $cmdline =~ cells\.(packages|project)=1 ]]
ls -1A /sys/class/net
test "$(command -v go)" = /usr/local/bin/go
test "$(command -v gofmt)" = /usr/local/bin/gofmt
test "$(stat -c %u:%g:%a /usr/local/go/bin/go)" = 0:0:755
go version
""")
    assert output == "lo\ngo version go1.27.4 linux/arm64", output
    if generation == 1:
        output = runner.run(cid, 1, "go-empty-" + secrets.token_hex(8), _ENV + r"""
test ! -e vocab
test ! -L vocab
test ! -e "$GOCACHE"
test ! -L "$GOCACHE"
echo clean
""")
        assert output == "clean"


def _run(runner, cid, generation, marker):
    output = runner.run(
        cid, generation, "go-run-" + secrets.token_hex(8), _ENV + "cd vocab\n./vocab < words.txt"
    )
    assert output == f"{marker}\npear\nplum", output


def build(runner, cid):
    """Compile and test on generation one, returning the fixture's random word."""
    probe(runner, cid, 1)
    marker = secrets.token_hex(16)
    job = dict(cell_id=cid, generation=1, process_id="go-build-" + secrets.token_hex(8))
    started = time.monotonic()
    deadline = started + 200
    ack = runner.call("start_process", command=_ENV + _BUILD.replace("NONCE", marker), **job)
    assert ack["accepted"] is True and ack["process_id"] == job["process_id"], ack
    so = se = 0
    out = err = ""
    pending = ["FORMATTED", "COMPILED", "--- PASS: TestVocabulary"]
    while time.monotonic() < deadline:
        frame = runner.call("read_process", stdout_offset=so, stderr_offset=se, **job)
        assert not frame["capture_limit_reached"], frame
        out += frame["untrusted_stdout"]
        err += frame["untrusted_stderr"]
        while pending and pending[0] in out:
            print(f"Go {pending.pop(0)} after {time.monotonic() - started:.1f}s", flush=True)
        if time.monotonic() >= deadline:
            raise TimeoutError("Go build and tests exceeded 200s")
        so, se = frame["next_stdout_offset"], frame["next_stderr_offset"]
        if frame["more"]:
            continue
        if frame["state"] in ("exited", "stopped"):
            assert frame["state"] == "exited" and frame["exit_code"] == 0, (frame, out, err)
            assert not pending and "--- PASS: TestVocabulary " in out, (out, err)
            break
        time.sleep(2)
    else:
        raise TimeoutError("Go build and tests exceeded 200s")
    _run(runner, cid, 1, marker)
    space = runner.run(cid, 1, "go-usage-" + secrets.token_hex(8), _ENV + r"""
test -s vocab/vocab
test -d "$GOCACHE"
df -Pk /work | awk 'NR == 2 {print $4}'
""")
    assert space.isdecimal() and 0 < int(space) < 1024 * 1024
    print(f"Remaining scratch after build and test: {int(space)} KiB")
    return marker


def retained(runner, cid, marker):
    """Run the original binary on the original input without rebuilding."""
    probe(runner, cid, 2)
    _run(runner, cid, 2, marker)
