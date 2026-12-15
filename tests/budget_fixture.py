"""Two simultaneous private API clients and a simulated multi-Cell worker."""

from concurrent.futures import ThreadPoolExecutor
import base64
import hashlib
import json
import secrets
import subprocess
from threading import Barrier

from compute_fixture import NET_OWNER, NET_RUNNER, PEER_RUNNER, PROJECT_RUNNER, _hybrid


ONE, TWO = "compute-one", "compute-two"
OWNERS = {ONE: "compute-owner", TWO: NET_OWNER}
FITS = {"decision": "fits", "reasons": []}
FULL = {"decision": "blocked", "reasons": ["quota_exceeded"]}


def rejected(tmp, binary, options, reason):
    run = subprocess.run([binary], env=options, cwd=tmp, capture_output=True, timeout=10)
    assert run.returncode != 0 and reason.encode() in run.stderr, (reason, run.returncode)


def install(tmp, sql, binary, env, *, snapshots):
    def team(name, memory, disk, *runners):
        return dict(team=name, cells=2, vcpu=2, memory_mib=memory, scratch_gib=disk,
                    runners=[dict(runner=r, owner=OWNERS.get(r, NET_OWNER)) for r in sorted(runners)])

    groups = [
        team("alpha", 2048, 1, ONE, TWO),
        team("beta", 1280, 8, NET_RUNNER, PROJECT_RUNNER),
    ]
    if snapshots:
        groups = [team("alpha", 2048, 1, ONE)]
    ledger = sql("SELECT ledger_id FROM team_budget_ledger")
    assert len(ledger) == 32 and int(ledger, 16)
    path = tmp / "state/budgets.json"

    path.touch(mode=0o600, exist_ok=False)
    path.write_text(json.dumps(dict(version=1, ledger_id="0" * 32, teams=groups)))
    rejected(tmp, binary, env, "another ledger")
    assert sql("SELECT count(*) FROM team_budget_versions") == "0"
    path.write_text(json.dumps(dict(version=1, ledger_id=ledger, teams=groups)))
    no_api = {k: v for k, v in env.items() if k != "CELLS_API"}
    rejected(tmp, binary, no_api, "require a budgets build with the private API")
    print("PASS configured ledger identity and mandatory roster validation")


def verify_startup(tmp, sql, binary, env):
    # The first startup activated the policy. Neither losing the file nor
    # disabling the private API may leave the operator listener available.
    path = tmp / "state/budgets.json"
    saved = path.with_suffix(".saved")
    path.rename(saved)
    try:
        rejected(tmp, binary, env, "restore the active team budget file")
        no_api = {k: v for k, v in env.items() if k != "CELLS_API"}
        rejected(tmp, binary, no_api, "drain and retire team budgets")
    finally:
        saved.rename(path)
    assert sql("SELECT count(*) FROM team_budget_versions") == "1"
    print("PASS active budget requires its roster and file across controller restarts")


def verify_budgets(tmp, sql, worker, api, curl):
    def counts():
        return sql("""SELECT (SELECT count(*) FROM operations), (SELECT count(*) FROM activity),
                             (SELECT count(*) FROM ownership), (SELECT count(*) FROM team_charges)""")

    def active():
        return sql("""SELECT o.actor,c.team,c.vcpu,c.memory_mib,c.scratch_gib
                      FROM ownership o LEFT JOIN team_charges c USING(request_id)
                      WHERE o.released_at IS NULL ORDER BY o.actor""").splitlines()

    def preview(actor, expected, *, size="nano", qualified=False):
        body = {"class": size, "ttl": 300, "image": "ubuntu"}
        if qualified:
            body["arch"] = "amd64"
        before = counts()
        inspections = worker.budget_inspections
        code, data = _hybrid(curl, tmp, api, actor, "POST", "/v1/placements/preview",
                             body, idempotency=False)
        assert (code, data) == (200, expected), (actor, code, data)
        assert counts() == before
        if expected == FULL:
            assert inspections == worker.budget_inspections
        else:
            assert worker.budget_inspections > inspections

    def launch(actor, key, **changes):
        body = {"name": "sandbox-" + key[:12], "start": True, "image": "ubuntu:24.04",
                "class": "nano", "network": "none", "ttl": 300, "arch": "amd64", "trust": "private"}
        body.update(changes)
        return _hybrid(curl, tmp, api, actor, "POST", "/v1/cells", body, key)

    def delete(actor, cid):
        code, receipt = _hybrid(curl, tmp, api, actor, "DELETE", "/v1/cells/" + cid, {"generation": 1})
        assert code == 200 and receipt["state"] == "deleted" and receipt["id"] == cid, receipt
        assert receipt["disk_removed"] is True and receipt["unit_removed"] is True

    def refused(actor, key):
        assert sql("SELECT o.actor,o.verb,o.state FROM operations o LEFT JOIN ownership w "
                   f"USING(request_id) WHERE o.request_id='{key}' AND w.request_id IS NULL") == (
                       f"{actor}|run-refused|unconfirmed")
        assert sql(f"SELECT count(*) FROM team_charges WHERE request_id='{key}'") == "0"

    assert not active() and not worker.launches
    assert sql("SELECT count(*) FROM team_budget_versions") == "1"
    preview(ONE, FITS)
    preview(TWO, FITS, qualified=True)
    preview(TWO, FULL, size="micro")  # A single micro exceeds the 1 GiB scratch cap.
    preview(ONE, FULL, size="micro", qualified=True)
    key = secrets.token_hex(16)
    code, result = launch(ONE, key, disk="2Gi")
    assert (code, result) == (429, {"error": "quota exceeded", "request_id": key}), result
    refused(ONE, key)
    assert not worker.launches and not active()

    # An unmatched site is a final refusal. It must never leave an open
    # reservation or allow a corrected request to reuse the same intent.
    for start, verb in [(True, "run"), (False, "create")]:
        key = secrets.token_hex(16)
        code, result = launch(ONE, key, pool="unavailable", start=start)
        assert code == 409 and result["error"] == "no enrolled host matches placement filters", result
        assert sql("SELECT p.verb,p.state,o.released_at IS NOT NULL FROM operations p "
                   f"JOIN ownership o USING(request_id) WHERE p.request_id='{key}'") == (
                       f"{verb}-refused|unconfirmed|t")
        assert launch(ONE, key, pool="test", start=start)[0] == 409
        assert not worker.launches and not active()

    gate = Barrier(2, timeout=10)
    keys = {actor: secrets.token_hex(16) for actor in (ONE, TWO)}

    def compete(actor):
        gate.wait()
        return launch(actor, keys[actor])

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = dict(zip(keys, pool.map(compete, keys)))
    assert sorted(r[0] for r in results.values()) == [200, 429], results
    winner = next(r for r in keys if results[r][0] == 200)
    other = next(r for r in keys if r != winner)
    cid = results[winner][1]["id"]
    alpha = winner + "|alpha|1|768|1"
    assert active() == [alpha] and len(worker.launches) == 1
    assert results[other][1] == {"error": "quota exceeded", "request_id": keys[other]}
    refused(other, keys[other])
    key = secrets.token_hex(16)
    assert launch(other, key, pool="unavailable")[0] == 429
    refused(other, key)
    for actor in keys:
        preview(actor, FULL)
        preview(actor, FULL, qualified=True)

    # Sharing a budget grants no access to the other runner's operation or Cell.
    before, calls = counts(), len(worker.ops)
    path = "/v1/cells/" + cid
    payload = b"probe"
    upload = dict(generation=1, name="probe.txt", offset=0, size=len(payload),
                  sha256=hashlib.sha256(payload).hexdigest(), data=base64.b64encode(payload).decode())
    for method, target, body in [
        ("GET", "/v1/operations/" + keys[winner], None),
        ("GET", path, None),
        ("POST", path + "/exec", {"generation": 1, "command": "echo probe"}),
        ("POST", path + "/put", upload),
        ("DELETE", path, {"generation": 1}),
    ]:
        reply = _hybrid(curl, tmp, api, other, method, target, body)
        assert reply == (403, {"error": "not authorized"}), (method, target, reply)

    # Check the exact workspace fields so team policy cannot leak at any level.
    for owner, quotas in [
        (OWNERS[ONE], {ONE: 2}),
        (OWNERS[TWO], {TWO: 2, NET_RUNNER: 2, PEER_RUNNER: 2, PROJECT_RUNNER: 3}),
    ]:
        code, view = _hybrid(curl, tmp, api, owner, "GET", "/v1/workspace")
        assert code == 200 and set(view) == {"task_owner", "observed_at", "agents"}, (code, view)
        assert view["task_owner"] == owner and type(view["observed_at"]) is int, view
        assert [a["name"] for a in view["agents"]] == sorted(quotas), view
        for agent in view["agents"]:
            assert set(agent) == {"name", "quota", "used", "cells"}, agent
            runner = agent["name"]
            assert agent["quota"] == quotas[runner], agent
            assert type(agent["used"]) is int and isinstance(agent["cells"], list), agent
            assert agent["used"] == len(agent["cells"]) == int(runner == winner), agent
            if runner == winner:
                cell = agent["cells"][0]
                assert set(cell) == {"id", "name", "created_at"}, cell
                assert cell["id"] == cid and cell["name"] == "sandbox-" + keys[winner][:12], cell
                assert 0 < cell["created_at"] <= view["observed_at"], cell

    assert counts() == before and active() == [alpha]
    assert len(worker.ops) == calls, worker.ops[calls:]
    guest = worker.guests[cid]
    assert guest["record"]["state"] == "running" and not guest["commands"] and not guest["files"]
    print("PASS two runners race for one scratch reservation, no placement on denial, owner isolation")

    # Beta's 1280 MiB fits a micro exactly. Two nanos would require 1536 MiB.
    # These approvals are simulated. Neither worker nor guest opens a network.
    preview(NET_RUNNER, FITS, size="micro")
    code, project = launch(PROJECT_RUNNER, secrets.token_hex(16), network="project")
    assert code == 200, project
    assert sorted(active()) == sorted([alpha, PROJECT_RUNNER + "|beta|1|768|1"])
    preview(NET_RUNNER, FULL)
    key = secrets.token_hex(16)
    assert launch(NET_RUNNER, key, network="internet")[0] == 429
    refused(NET_RUNNER, key)
    assert len(worker.launches) == 2
    delete(PROJECT_RUNNER, project["id"])
    code, net = launch(NET_RUNNER, secrets.token_hex(16), network="internet", memory="1024Mi")
    assert code == 200, net
    assert NET_RUNNER + "|beta|1|1280|1" in active()
    delete(NET_RUNNER, net["id"])

    # The independent runner uses ordinary ownership without a team debit.
    code, peer = launch(PEER_RUNNER, secrets.token_hex(16))
    assert code == 200, peer
    assert sorted(active()) == sorted([alpha, PEER_RUNNER + "||||"])
    delete(PEER_RUNNER, peer["id"])
    delete(winner, cid)
    assert not active() and not worker.guests
    assert launch(other, keys[other])[0] == 409
    assert not worker.guests
    preview(other, FITS)
    code, admitted = launch(other, secrets.token_hex(16), region="test", zone="local",
                            pool="test", memory="640Mi", cpu=1, disk="1Gi")
    assert code == 200, admitted
    assert active() == [other + "|alpha|1|896|1"]
    delete(other, admitted["id"])
    assert not active() and not worker.guests and len(worker.launches) == 5
    assert sql("SELECT count(*) FROM assignments") == "0"
    assert sql("SELECT count(*) FROM team_charges") == "6"
    print("PASS team memory includes VM overhead, independent budgets, ordinary runner and spent keys")
