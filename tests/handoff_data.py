"""Prove that a live Bash job survives an agent and controller handoff."""

from hashlib import sha256
import re
import secrets
from uuid import UUID


_PREFLIGHT = r"""set -euo pipefail
test "$(uname -m)" = aarch64
test "$(ls -1A /sys/class/net)" = lo
cmdline=$(</proc/cmdline)
[[ ! $cmdline =~ (^|[[:space:]])cells\.(project|packages)(=|[[:space:]]|$) ]]
cd /work
entries=$(ls -Ab)
test -z "$entries"
"""

# Only the child Bash knows the random test seed until it answers the challenge.
# Record its own PID and /proc stat field 22, since $! would identify timeout.
_LAUNCH = r"""cd /work || exit 1
nohup timeout -s KILL 125 bash -c '
set -euo pipefail
sha256_hex() { printf "%s" "$1" | sha256sum | cut -c1-64; }
seed=$(od -An -v -N32 -tx1 /dev/urandom | tr -d "[:space:]")
[[ $seed =~ ^[0-9a-f]{64}$ ]]
commitment=$(sha256_hex "$seed")
read -r boot < /proc/sys/kernel/random/boot_id
read -ra stat < /proc/$$/stat
echo "$boot $$ ${stat[21]} $commitment" > identity.new
mv identity.new identity
for ((tick=1; ; tick++)); do
    echo "$tick" > heartbeat.new
    mv heartbeat.new heartbeat
    if [[ -f challenge ]]; then
        read -r challenge < challenge
        [[ $challenge =~ ^[0-9a-f]{32}$ ]]
        digest=$(sha256_hex "$seed:$challenge")
        echo "$seed $digest" > response.new
        mv response.new response
        exit 0
    fi
    sleep 0.2
done
' </dev/null >/dev/null 2>&1 &
"""

# Require two distinct beats on each agent, even for a very fast handoff.
_OBSERVE = r"""set -euo pipefail
cd /work
first=0
for ((i=0; i<50; i++)); do
    if [[ -f heartbeat ]]; then
        read -r tick < heartbeat
        [[ $tick =~ ^[1-9][0-9]*$ ]]
        if (( first && tick > first )); then
            read -r boot pid started commitment < identity
            read -ra stat < "/proc/$pid/stat"
            [[ $boot == "$(</proc/sys/kernel/random/boot_id)" ]]
            [[ ${stat[0]} == "$pid" && ${stat[2]} != Z && ${stat[21]} == "$started" ]]
            [[ ! -e challenge && ! -e response ]]
            echo "$boot $pid $started $commitment $tick"
            exit 0
        fi
        first=$tick
    fi
    sleep 0.1
done
exit 1
"""

_CHALLENGE = r"""set -euo pipefail
cd /work
echo "$challenge" > challenge.new
mv challenge.new challenge
for ((i=0; i<50; i++)); do
    if [[ -f response ]]; then
        cat response
        exit 0
    fi
    sleep 0.1
done
exit 1
"""

_EXIT = r"""set -euo pipefail
[[ $boot == "$(</proc/sys/kernel/random/boot_id)" ]]
for ((i=0; i<50; i++)); do
    if [[ ! -d /proc/$pid ]]; then exit 0; fi
    if read -ra stat 2>/dev/null < "/proc/$pid/stat"; then
        [[ ${stat[21]} == "$started" ]]
        if [[ ${stat[2]} == Z ]]; then exit 0; fi
    fi
    sleep 0.1
done
exit 1
"""


def _observe(run):
    boot, pid, started, commitment, tick = run(_OBSERVE).split()
    if str(UUID(boot)) != boot or not re.fullmatch(r"[0-9a-f]{64}", commitment):
        raise AssertionError("Invalid guest boot ID or seed commitment")
    return (boot, int(pid), int(started), commitment), int(tick)


class Data:
    """Keep agent A's observation outside the guest for verification by agent B."""

    def start(self, run):
        run(_PREFLIGHT)
        run(_LAUNCH)
        self._job, self._tick = _observe(run)

    def finish(self, run):
        job, tick = _observe(run)
        if job != self._job or tick <= self._tick:
            raise AssertionError("Guest job changed or heartbeat failed to advance")

        boot, pid, started, commitment = self._job
        challenge = secrets.token_hex(16)
        seed, digest = run(f"challenge={challenge}\n" + _CHALLENGE).split()
        if not re.fullmatch(r"[0-9a-f]{64}", seed):
            raise AssertionError("Invalid handoff seed format")
        if sha256(seed.encode("ascii")).hexdigest() != commitment:
            raise AssertionError("Revealed seed does not match the original commitment")
        if sha256(f"{seed}:{challenge}".encode("ascii")).hexdigest() != digest:
            raise AssertionError("Invalid handoff challenge response")
        run(f"boot={boot} pid={pid} started={started}\n" + _EXIT)
