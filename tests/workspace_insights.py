"""Opt-in lab Cell history and counters through two signed member sessions."""

from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import secrets
from threading import Event
import time

from compute_fixture import (
    CELL_ID_RE, ComputeWorker, _Client, _assert_cells_match, _hybrid, _mkdir_private, _wait_for_status,
)
from playwright.sync_api import expect, sync_playwright

RUNNER, OTHER = "compute-one", "compute-two"
NORMAL = (1234567890, 67108864, 9)
COUNTERS = ("cpu_usage_ns", "host_memory_bytes", "host_tasks")
VERBS = {"run", "create", "start", "stop", "delete", "exec", "put", "get"}
STATES = {"ok", "dispatched", "unconfirmed"}
LEDGER = f"""
    select json_build_object(
        'operations', count(*),
        'runner_ok', count(*) filter (where actor='{RUNNER}' and state='ok'),
        'activity', (select count(*) from activity),
        'assignments', (select count(*) from assignments),
        'ownership', (select count(*) from ownership),
        'active', (select count(*) from ownership where released_at is null)
    ) from operations
"""
GET = """async headers => {
    const response = await fetch('/api/workspace', {method: 'GET', headers, redirect: 'error'});
    return [response.status, await response.text()];
}"""


class MeteredWorker(ComputeWorker):
    """Controlled readings and faults. The separate nested VM uses live counters."""

    def __init__(self):
        super().__init__()
        self.metric_fault = None
        self.metric_calls = []
        self.before_stats_reply = None
        self.expect_abandoned = False
        self.abandoned = 0

    def handle(self, op, args, cells):
        if op != "stats":
            return super().handle(op, args, cells)
        self.ops.append(op)
        self.metric_calls.append(tuple(args))
        cell, generation = args[1].split("@")
        assert args == ["stats", f"{cell}@{cells[cell]['generation']}", "bounded-v1"]
        assert cells[cell]["state"] == "running"
        if self.metric_fault == "error":
            return None, "sample unavailable"
        if self.before_stats_reply:
            self.before_stats_reply()
        values = (0, 0, 0) if self.metric_fault == "zero" else NORMAL
        return dict(cells[cell], **dict(zip(COUNTERS, values)), internal="private-worker-state"), None


def verify_insights(tmp, portal, open_mcp, sql, worker, api, curl, replace_link):
    started = time.monotonic()
    origin, pin, enter = portal
    url = origin + "/api/workspace"
    initial = json.loads(sql(LEDGER))
    assert initial["assignments"] == initial["active"] == 0 and not worker.guests
    launches, ops, samples = len(worker.launches), len(worker.ops), len(worker.metric_calls)
    assert worker.metric_fault is None
    requests, history, seen = [], [], {}
    created_at = None
    reads = sampled = 0

    def track(request):
        if request.resource_type in ("fetch", "xhr"):
            # The stall and both link replacements can span the dashboard's
            # 15-second refresh. Only its ordinary GETs may omit the selectors.
            if (request.method == "GET" and request.url in (url, origin + "/api/tasks")
                    and not {"x-cells-view", "x-cells-cell"}.intersection(request.headers)
                    and request.post_data is None):
                return
            requests.append((request.method, request.url))

    def login(context, who, roles, runner):
        # Reuse the CSRF header from the inventory that /work loads on sign-in.
        with context.expect_event("response", predicate=lambda r: r.url == url, timeout=7500) as ready:
            page = enter(context, who, roles)
        response = ready.value
        assert response.status == 200 and response.request.method == "GET"
        csrf = response.request.headers["x-cells-csrf"]
        assert csrf and "x-cells-view" not in response.request.headers
        expect(page.locator(".owner-node")).to_contain_text(runner)
        page.on("request", track)
        return page, csrf

    @contextmanager
    def read_only():
        # One pair of psql calls per unchanged lifecycle state. In particular
        # there is no Docker/psql round trip between the two immediate reads.
        ledger, guests = sql(LEDGER), deepcopy(worker.guests)
        yield
        assert sql(LEDGER) == ledger, "insights changed the ledger"
        assert worker.guests == guests, "insights changed a guest"

    def get(session, selector, status=200, view="insights", *, moved=False):
        nonlocal reads, sampled
        page, csrf = session
        headers = {"X-Cells-CSRF": csrf, "X-Cells-View": view}
        if selector is not None:
            headers["X-Cells-Cell"] = selector
        before, count = len(worker.ops), len(worker.metric_calls)
        actual, body = page.evaluate(GET, headers)
        reads += 1
        assert actual == status, (view, selector, status, actual)
        calls = worker.metric_calls[count:]
        assert worker.ops[before:] == ["stats"] * len(calls), worker.ops[before:]
        if status != 200:
            assert calls == ([("stats", f"{cell}@2", "bounded-v1")] if moved else []), calls
            sampled += len(calls)
            private = (
                cell, name, key, csrf, RUNNER, OTHER, "member-one", "member-two",
                "fleet-one", "fleet-two", "task_owner", "request_id",
            )
            assert all(s not in body for s in private), "identifier in a denied response"
            return
        assert len(calls) <= 1, calls
        sampled += len(calls)
        return json.loads(body), calls

    def read(state, generation, counters, *, repeat_since=None, legacy=False):
        nonlocal created_at
        earliest = int(time.time())
        data, calls = get(owner, cell)
        latest = int(time.time())
        assert isinstance(data, dict) and set(data) == {
            "observed_at", "agent", "cell_id", "name", "created_at", "events", "truncated", "metrics",
        }, data
        assert (data["agent"], data["cell_id"], data["name"]) == (RUNNER, cell, name)
        observed = data["observed_at"]
        assert type(observed) is int and earliest - 5 <= observed <= latest + 5, observed
        if created_at is None:
            created_at = data["created_at"]
        assert type(data["created_at"]) is int and data["created_at"] == created_at
        assert launched_at - 5 <= created_at <= observed

        events = data["events"]
        assert isinstance(events, list) and len(events) == min(len(history), 20), events
        assert data["truncated"] is (len(history) > 20)
        # All our runner operations succeeded in sequence. Several can share
        # an epoch second, so check dispatch order and preserve prior events.
        for offset, event in enumerate(events):
            assert isinstance(event, dict) and set(event) == {"at", "verb", "state"}, event
            assert type(event["at"]) is int and launched_at - 5 <= event["at"] <= observed, event
            assert event["verb"] in VERBS and event["state"] in STATES, event
            index = len(history) - 1 - offset
            assert (event["verb"], event["state"]) == (history[index], "ok"), events
            previous = seen.setdefault(index, event)
            assert event == previous, (previous, event)

        record = worker.guests[cell]["record"]
        assert (record["state"], record["generation"]) == (state, generation)
        metrics = data["metrics"]
        if repeat_since is not None:
            if time.monotonic() - repeat_since < 2:
                assert not calls, "sampled twice inside the worker throttle"
            if not calls:
                assert metrics is None, "replayed counters without a sample"
                return
        assert len(calls) == int(state == "running" and not legacy), (state, legacy, calls)
        for args in calls:
            assert list(args) == ["stats", f"{cell}@{generation}", "bounded-v1"], args
        if counters is None:
            assert metrics is None, metrics
            return
        assert isinstance(metrics, dict) and set(metrics) == {
            "observed_at", "expires_at", "generation", *COUNTERS,
        }, metrics
        assert all(type(v) is int for v in metrics.values()), metrics
        assert metrics["generation"] == generation
        assert metrics["expires_at"] == record["expires_at"] == launched["expires_at"]
        assert earliest - 5 <= metrics["observed_at"] <= latest + 5
        assert created_at <= metrics["observed_at"] < metrics["expires_at"]
        assert tuple(metrics[k] for k in COUNTERS) == counters, metrics
        return metrics["observed_at"]

    with (
        sync_playwright() as pw,
        pw.chromium.launch(args=["--ignore-certificate-errors-spki-list=" + pin]) as browser,
        closing(browser.new_context()) as one,
        closing(browser.new_context()) as two,
    ):
        owner = login(one, "one", ["cells-users"], RUNNER)
        other = login(two, "two", ["cells-users", "cells-operators"], OTHER)
        directory = _mkdir_private(tmp / "compute-one-insights")
        with closing(_Client(*open_mcp(compute=directory, principal=RUNNER))) as client:
            key = secrets.token_hex(16)
            launched_at = int(time.time())
            launched = client.call("create_cell", request_id=key, ttl=300, image="busybox")
            cell = launched["id"]
            try:
                assert CELL_ID_RE.fullmatch(cell) and set(worker.guests) == {cell}
                assert (launched["state"], launched["generation"]) == ("running", 1)
                name = worker.launches[launches]["name"]
                history.append("run")
                with read_only():
                    path = "/v1/workspace/insights/" + cell
                    for who, method, suffix, body, status in [
                        ("alice", "GET", "", None, 403),
                        (RUNNER, "GET", "", None, 403),
                        ("member-two", "GET", "", None, 404),
                        ("member-one", "POST", "", {}, 403),
                        ("member-one", "GET", "", {}, 400),
                        ("member-one", "GET", "/stats", None, 400),
                    ]:
                        code, reply = _hybrid(curl, tmp, api, who, method, path + suffix, body)
                        assert code == status and cell not in str(reply), (who, method, suffix, code)
                    assert len(worker.metric_calls) == samples
                    first = time.monotonic()
                    read("running", 1, NORMAL)
                    read("running", 1, NORMAL, repeat_since=first)
                    get(other, cell, 404)
                    for invalid in (None, cell[:-1], "c-" + "A" * 32, cell + "@1", cell + ", " + cell):
                        get(owner, invalid, 400)
                    get(owner, cell, 400, view="insights, insights")

                stopped = client.call("stop_cell", cell_id=cell, generation=1)
                assert (stopped["state"], stopped["generation"]) == ("stopped", 1)
                history.append("stop")
                with read_only():
                    read("stopped", 1, None)

                restarted = client.call("start_cell", cell_id=cell, generation=1)
                assert (restarted["state"], restarted["generation"]) == ("running", 2)
                history.append("start")
                with read_only():
                    # The new generation resets the throttle without a wait.
                    restarted_at = read("running", 2, NORMAL)
                    next_sample = time.monotonic() + 2.15

                # Fill the history during the cooldown. Exercise both sides of
                # the 20-event boundary with real runner actions on this Cell.
                target = dict(cell_id=cell, generation=2)
                for i in range(8):
                    filename = f"private-{i}.txt"
                    client.call("upload_file", **target, command_id=f"put-{i}", name=filename, data=key)
                    result = client.call("download_file", **target, name=filename)
                    assert result["untrusted_text"] == key
                    history.extend(("put", "get"))
                assert client.run(cell, 2, "first-marker", "echo " + key) == key
                history.append("exec")
                with read_only():
                    time.sleep(max(0, next_sample - time.monotonic()))
                    get(other, cell, 404)  # Denied even with a fresh sampling window.
                    worker.metric_fault = "error"
                    read("running", 2, None)
                    worker.metric_fault = None
                    next_sample = time.monotonic() + 2.15

                assert client.run(cell, 2, "last-marker", "true") == ""
                history.append("exec")
                with read_only():
                    time.sleep(max(0, next_sample - time.monotonic()))
                    worker.metric_fault = "zero"
                    zero_at = read("running", 2, (0, 0, 0))
                    assert zero_at > restarted_at

                    # Change only the assignment in our disposable database,
                    # after the first snapshot but before a successful reply.
                    time.sleep(2.1)
                    worker.metric_fault = None
                    assert sql("select host from assignments") == "worker"

                    def move():
                        assert sql("update assignments set host='other' where host='worker'") == "UPDATE 1"

                    worker.before_stats_reply = move
                    try:
                        get(owner, cell, 404, moved=True)
                        get(owner, cell, 404)
                        get(other, cell, 404)
                    finally:
                        worker.before_stats_reply = None
                        assert sql("update assignments set host='worker' where host='other'") == "UPDATE 1"
                    time.sleep(2.1)
                    read("running", 2, NORMAL)

                # Occupy the simulated supervisor for longer than a lifecycle
                # job can queue on the control link. Its one-use stats socket
                # must be abandoned, leaving the link able to dispatch stop.
                time.sleep(2.1)
                entered, release = Event(), Event()
                stop_key = secrets.token_hex(16)
                state = f"select state from operations where request_id='{stop_key}' and verb='stop'"

                def stall():
                    entered.set()
                    assert release.wait(9)

                def stop():
                    assert entered.wait(3)
                    return _hybrid(curl, tmp, api, RUNNER, "POST",
                                   f"/v1/cells/{cell}/stop", {"generation": 2}, stop_key)

                worker.before_stats_reply = stall
                worker.expect_abandoned = True
                with ThreadPoolExecutor(max_workers=1) as pool:
                    result = pool.submit(stop)
                    try:
                        data, calls = get(owner, cell)
                        assert calls == [("stats", f"{cell}@2", "bounded-v1")] and data["metrics"] is None
                        assert data["events"] and sql(state) == "dispatched"
                        time.sleep(5.2)
                        assert not result.done() and sql(state) == "dispatched"
                    finally:
                        release.set()
                        worker.before_stats_reply = None
                    code, reply = result.result(timeout=3)
                worker.expect_abandoned = False
                assert code == 200 and reply["state"] == "stopped" and sql(state) == "ok"
                assert worker.abandoned == 1
                history.append("stop")
                with read_only():
                    read("stopped", 2, None)
                running = client.call("start_cell", **target)
                assert (running["state"], running["generation"]) == ("running", 3)
                history.append("start")
                with read_only():
                    before_swap = read("running", 3, NORMAL)

                # Let the throttle expire across each swap so it cannot mask a
                # stats request to the legacy worker or suppress the fresh sample.
                try:
                    next_sample = time.monotonic() + 2.15
                    replace_link(legacy=True)
                    _assert_cells_match(_wait_for_status(client, cell), running)
                    with read_only():
                        time.sleep(max(0, next_sample - time.monotonic()))
                        read("running", 3, None, legacy=True)
                finally:
                    next_sample = time.monotonic() + 2.15
                    replace_link()
                    _assert_cells_match(_wait_for_status(client, cell), running)
                with read_only():
                    time.sleep(max(0, next_sample - time.monotonic()))
                    worker.metric_fault = "zero"  # Distinguish recovery from replayed counters.
                    recovered_at = read("running", 3, (0, 0, 0))
                    assert recovered_at > before_swap
            finally:
                worker.metric_fault = None
                receipt = client.call(
                    "delete_cell", cell_id=cell, generation=worker.guests[cell]["record"]["generation"]
                )
            assert receipt == dict(cell_id=cell, disk_removed=True, unit_removed=True)
            history.append("delete")
            with read_only():
                get(owner, cell, 404)

    assert requests == [("GET", url)] * reads, requests
    assert len(worker.launches) == launches + 1 and not worker.guests
    assert len(worker.metric_calls) == samples + sampled
    assert [op for op in worker.ops[ops:] if op not in ("status", "stats")] == history
    final = json.loads(sql(LEDGER))
    for field in ("operations", "runner_ok"):
        assert final[field] == initial[field] + len(history), (field, initial, final)
    assert final["assignments"] == final["active"] == 0
    print(f"PASS: {reads} signed workspace insights reads checked private Cell history, "
          "generation-scoped counters, unavailable and zero samples, reassignment, stop behind a "
          "stalled sample, generation 3, legacy link fallback, recovery and cleanup "
          f"in {time.monotonic() - started:.1f} s.")
