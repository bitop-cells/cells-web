"""Check retained volume and per-Cell scratch data in isolated Ubuntu guests."""

from hashlib import sha256
import secrets


_GUEST = r"""set -euo pipefail
umask 077
test "$(uname -m)" = aarch64
grep -qx 'ID=ubuntu' /etc/os-release
test "$(ls -1A /sys/class/net)" = lo
[[ ! $(</proc/cmdline) =~ cells\.(project|packages)=1 ]]
scratch=$(stat -c %r /dev/vda)
test "$(stat -c %d /work)" = "$scratch"
mounted=0
while read -r dev dir fs opts rest; do
    if [[ $dir = /volume || $dev = /dev/vdc ]]; then
        [[ $mounted = 0 && $dir = /volume && $dev = /dev/vdc && $fs = ext4 ]]
        for flag in rw nodev noexec nosuid; do
            [[ ,$opts, = *,$flag,* ]]
        done
        mounted=1
    fi
done < /proc/mounts
"""

_ABSENT = """[[ $mounted = 0 && ! -e /dev/vdc && ! -L /dev/vdc && ! -e /sys/class/block/vdc ]]
test ! -L /volume
if test -e /volume; then
    test -d /volume
    entries=$(ls -Ab /volume)
    test -z "$entries"
fi
"""

_ATTACHED = """[[ $mounted = 1 && -b /dev/vdc && ! -L /volume ]]
volume=$(stat -c %r /dev/vdc)
[[ $volume != "$scratch" && $(stat -c %d /volume) = "$volume" ]]
# Linux reports 512-byte sectors, or 2048 per MiB.
read -r sectors < /sys/class/block/vdc/size
(( sectors == 64 * 2048 ))
"""

# Numbered binary records make reordered, zeroed or truncated blocks detectable.
_PAYLOAD = b"".join(b"cells-%05d\0\xff" % i for i in range(1, 8193))
_WRITE_PAYLOAD = r"""[[ ! -e /volume/data && ! -L /volume/data ]]
printf 'cells-%05d\0\xff' {1..8192} > /volume/data
"""


def _guest(runner, cid, generation, commands):
    # The serial protocol accepts at most 1024 bytes per command. Inspect
    # the mount before running the payload on the same boot generation.
    probe = _ATTACHED if commands.startswith(_ATTACHED) else _ABSENT
    assert commands.startswith(probe)
    for script in (_GUEST + probe, "set -euo pipefail\numask 077\n" + commands[len(probe):]):
        assert len(script.encode()) <= 1024
        runner.run(cid, generation, "volume-" + secrets.token_hex(8), script)


def _check(path, data):
    return f"sha256sum --status -c <<< '{sha256(data).hexdigest()}  {path}'\n"


def _marker(path):
    token = secrets.token_hex(32)
    write = f"[[ ! -e {path} && ! -L {path} ]]\nprintf %s {token} > {path}\n"
    return write, _check(path, token.encode())


class Data:
    def __init__(self):
        self._write_volume, self._check_volume = _marker("/volume/marker")
        self._write_scratch, self._check_scratch = _marker("/work/marker")
        self._write_second, self._check_second = _marker("/work/marker")
        self._check_volume += _check("/volume/data", _PAYLOAD)

    def ordinary(self, runner, cid, generation):
        _guest(runner, cid, generation, _ABSENT)

    def write(self, runner, cid, generation):
        _guest(runner, cid, generation, _ATTACHED + self._write_volume + self._write_scratch
               + _WRITE_PAYLOAD + self._check_volume + self._check_scratch)

    def retained(self, runner, cid, generation):
        _guest(runner, cid, generation, _ATTACHED + self._check_volume + self._check_scratch)

    def fresh(self, runner, cid, generation):
        write, check = _marker("/volume/second")
        _guest(runner, cid, generation, _ATTACHED + self._check_volume
               + 'entries=$(ls -Ab /work)\ntest -z "$entries"\n'
               + self._write_second + write + self._check_second + check)

    def detached(self, runner, cid, generation):
        _guest(runner, cid, generation, _ABSENT + self._check_second)
