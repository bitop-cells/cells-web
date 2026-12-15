"""Follow one real ARM64 Cell across SDK sessions and controller restarts."""

from itertools import cycle
import secrets
from uuid import UUID

from compute_fixture import _assert_cells_match
from sdk_fixture import PROBE


def verify_guest(lab, worker):
    lab.ready()
    lab.inventory(worker, False)
    launches = worker.launches
    before = lab.tail()
    key, marker = secrets.token_hex(16), secrets.token_hex(16)
    readers = cycle(("python", "node"))
    operations = set()

    def check_cell(cell, state, generation):
        # Only state and generation may change. Keep the original expires_at.
        expected = dict(created, state=state, generation=generation)
        assert cell == expected, (cell, expected)
        lab.inventory(worker, True)
        _assert_cells_match(worker.record, expected)
        assert worker.launches == launches + 1

    def probe(lang, cell, *, fresh=False):
        command = PROBE
        if fresh:
            command += 'entries=$(ls -Ab /work)\ntest -z "$entries"\n'
            command += f"echo {marker} > /work/marker\n"
        result = lab.call(lang, "exec", cell=cell, command=command + "cat /work/marker")
        assert result["exit_code"] == 0 and result["truncated"] is False, result
        boot, retained = result["untrusted_output"].splitlines()
        assert str(UUID(boot)) == boot and retained == marker
        return boot

    def read_pairs(after, actions, limit):
        feed, position = after.split(".")
        base = int(position)
        events = []
        total = 2 * len(actions)
        for offset in range(0, total, limit):
            page = lab.read(next(readers), after, limit=limit)
            assert len(page["events"]) == min(limit, total - offset), page
            for event in page["events"]:
                events.append(event)
                assert event["cursor"] == f"{feed}.{base + len(events)}", event
            after = page["cursor"]
            assert after == events[-1]["cursor"] and page["more"] is (len(events) < total), page

        for action, pending, ok in zip(actions, events[::2], events[1::2]):
            assert (pending["action"], pending["state"]) == (action, "pending"), pending
            assert (ok["action"], ok["state"]) == (action, "ok"), ok
            assert pending["cell_id"] == (None if action == "run" else cid), pending
            assert ok["cell_id"] == cid, ok
            operation = pending["operation_id"]
            assert operation and operation == ok["operation_id"], (pending, ok)
            assert operation not in operations, pending
            operations.add(operation)
        return after

    try:
        created = lab.call("python", "create", key=key)
        cid = created["id"]
        assert created["network"] == "none" and created["max_run_seconds"] == 300
        check_cell(created, "running", 1)
        boot = probe("node", created, fresh=True)

        # Hand each pending phase to the other SDK for its completion.
        saved = read_pairs(before, ("run", "exec"), limit=1)
        lab.restart()
        lab.ready()
        current = lab.call("node", "recover", key=key)
        check_cell(current, "running", 1)
        same_boot = probe("python", current)
        assert same_boot == boot

        stopped = lab.call("node", "stop", cell=current)
        check_cell(stopped, "stopped", 1)
        newer = lab.call("python", "start", cell=stopped)
        check_cell(newer, "running", 2)
        new_boot = probe("node", newer)
        assert new_boot != boot
        stopped = lab.call("python", "stop", cell=newer)
        check_cell(stopped, "stopped", 2)
        receipt = lab.call("node", "delete", cell=stopped)
        assert receipt == dict(cell_id=cid, disk_removed=True, unit_removed=True), receipt
        lab.inventory(worker, False)

        # Resume from the live Cell's checkpoint after its assignment is gone.
        lab.restart()
        lab.ready()
        assert lab.call("python", "list", key=key) == []
        assert lab.call("node", "list") == []
        # Each stop also asks the launcher to quiesce managed processes via exec.
        actions = ("exec", "exec", "stop", "start", "exec", "exec", "stop", "delete")
        tail = read_pairs(saved, actions, limit=5)
        empty = lab.read(next(readers), tail)
        assert empty == dict(cursor=tail, events=[], more=False), empty
        assert tail == lab.tail()
        lab.inventory(worker, False)
        assert worker.launches == launches + 1
    finally:
        lab.cleanup(worker, key)
    print("PASS Python and Node follow one ARM64 Cell across controller restarts and release")
