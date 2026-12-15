"""Verify independent scratch snapshots and a separately attached volume."""

import secrets

from volume_data import _ABSENT, _ATTACHED, _check, _guest, _marker


_PREPARE = r"""entries=$(ls -Ab /work)
test -z "$entries"
set -o noclobber
cat /proc/sys/kernel/random/boot_id > /work/boot_id
read -r boot < /work/boot_id
test "${#boot}" = 36
sha256sum /work/boot_id > /work/boot_id.sha256
"""

# Check the complete directory, including hidden entries and the absence of
# the first clone's extra marker. Keep the saved boot ID intact for restart.
_RESTORED = r"""cd /work
entries=$(LC_ALL=C ls -1Ab)
test "$entries" = $'boot_id\nboot_id.sha256\ndata\nmarker'
for file in *; do
    [[ -f $file && ! -L $file && $(stat -c %a "$file") = 600 ]]
done
sha256sum --status --strict -c boot_id.sha256
read -r source < boot_id
read -r current < /proc/sys/kernel/random/boot_id
[[ ${#source} = 36 && ${#current} = 36 && $source != "$current" ]]
"""


def _scratch():
    # Each write changes every block without changing the file length.
    token = secrets.token_hex(32)
    record = token.encode() + b"-%05d\0\xff"
    data = b"".join(record % i for i in range(1, 4097))
    write = (f"printf %s {token} > /work/marker\n"
             f"printf '{token}-%05d\\0\\xff' {{1..4096}} > /work/data\n")
    check = (_check("/work/marker", token.encode()) + _check("/work/data", data)
             + 'test "$(stat -c %a /work/marker)" = 600\n')
    return write, check


class Data:
    def __init__(self):
        scratch, self._check_scratch = _scratch()
        volume, self._check_volume = _marker("/volume/marker")
        self._seed = _PREPARE + scratch + volume + self._check_scratch + self._check_volume

        overwrite, check_overwrite = _scratch()
        extra, check_extra = _marker("/work/clone-only")
        self._mutate = overwrite + extra + check_overwrite + check_extra

    def seed(self, runner, cid):
        _guest(runner, cid, 2, _ATTACHED + self._seed)

    def clone(self, runner, cid, first: bool):
        _guest(runner, cid, 1, _ABSENT + _RESTORED + self._check_scratch)
        if first:
            _guest(runner, cid, 1, _ABSENT + self._mutate)

    def verify_volume(self, runner, cid):
        _guest(runner, cid, 2, _ATTACHED + _RESTORED + self._check_scratch + self._check_volume)
