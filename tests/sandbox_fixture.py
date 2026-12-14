"""Run a real PostgreSQL process in an isolated worker substitute across MCP clients."""

import base64
import hashlib
import subprocess as sp

from project_fixture import Worker


# Both HTTP servers and their client run inside the network-disabled
# container. Two requests prove that the UI reflects a subsequent write.
APP = r"""
use strict;
use IO::Socket::INET;
sub get {
    my ($port) = @_;
    my $s = IO::Socket::INET->new(PeerAddr=>"127.0.0.1", PeerPort=>$port,
                                   Proto=>"tcp", Timeout=>3) or die;
    print $s "GET / HTTP/1.0\r\n\r\n";
    local $/;
    my $r = <$s>;
    die unless $r =~ s/^HTTP\/1\.0 200 OK\r\n\r\n//;
    return $r;
}
alarm 60;
if ($ARGV[0] eq "check") {
    print get(3000);
    exit;
}
my $api = $ARGV[0] eq "api";
my $server = IO::Socket::INET->new(LocalAddr=>"127.0.0.1",
    LocalPort=>($api ? 8000 : 3000), Listen=>2, Proto=>"tcp") or die;
open(my $ready, ">", "$ARGV[0].ready") or die;
close $ready;
for (1..2) {
    my $c = $server->accept() or die;
    my $req = do { local $/ = "\r\n\r\n"; scalar <$c> };
    die unless $req eq "GET / HTTP/1.0\r\n\r\n";
    my $body;
    if ($api) {
        $body = qx{psql -X -h 127.0.0.1 -d postgres -Atqc 'select count(*) from orders'};
        die unless $body =~ s/^(\d+)\n$/$1/;
    } else {
        $body = "<h1>Orders: " . get(8000) . "</h1>";
    }
    print $c "HTTP/1.0 200 OK\r\n\r\n$body";
    close $c;
}
"""


class SandboxWorker(Worker):
    def request(self, args):
        if args[0] not in ("put", "get"):
            return super().request(args)
        name = args[2]
        assert name in ("seed.sql", "app.pl") and args[3] == "0"
        if args[0] == "put":
            data = base64.b64decode(args[6], validate=True)
            assert len(data) == int(args[4]) and hashlib.sha256(data).hexdigest() == args[5]
            sp.run(
                [*self.inside, "sh", "-c", 'set -C; cat >"$1"', "sh", name],
                input=data, check=True, timeout=5,
            )
            return dict(offset=len(data), complete=True)
        data = sp.check_output([*self.inside, "cat", name], timeout=5)
        return dict(
            size=len(data), sha256=hashlib.sha256(data).hexdigest(),
            data=base64.b64encode(data).decode(),
        )



def verify_sandbox(tmp, open_mcp, sql, worker):
    journal = tmp / "sandbox"
    journal.mkdir(mode=0o700)
    send, proc = open_mcp(sandbox=journal)
    number = 2
    tools = send("tools/list", {}, number)["result"]["tools"]
    assert {t["name"] for t in tools} == {
        "preview_cell", "create_cell", "sandbox_status", "exec_cell", "delete_cell",
        "upload_file", "download_file", "stop_cell", "start_cell",
    }

    def call(tool, deny=False, **args):
        nonlocal number
        if tool not in ("create_cell", "sandbox_status"):
            args.setdefault("generation", cell["generation"])
        number += 1
        reply = send("tools/call", {"name": tool, "arguments": args}, number)
        if deny:
            assert "error" in reply or reply["result"].get("isError"), reply
            return
        result = reply["result"]
        assert not result.get("isError"), result
        return result["structuredContent"]

    def run(label, command):
        result = call("exec_cell", command_id=label, command=command)
        assert result["exit_code"] == 0 and not result["truncated"], result
        return result["untrusted_output"].strip()

    def disconnect():
        proc.stdin.close()
        assert proc.wait(timeout=5) == 0

    call("sandbox_status", deny=True)
    call("create_cell", deny=True, ttl=3601)
    call("create_cell", deny=True, ttl=300, network="private")
    assert not worker.launches
    cell = call("create_cell", ttl=300)
    assert cell["state"] == "running" and cell["network"] == "none"
    assert cell["image"] == "ubuntu:24.04" and cell["generation"] == 1
    assert call("sandbox_status") == cell
    call("exec_cell", deny=True, command_id="setup", command="true", cell_id=cell["id"])
    call("delete_cell", deny=True, cell_id="other")
    run("setup", """set -e
initdb -D /work/db -A trust --no-locale >/dev/null
pg_ctl -D /work/db -l /work/db.log -o "-k /tmp -h 127.0.0.1 -p 5432" -w start
echo ready > /work/marker""")
    psql = "psql -X -h 127.0.0.1 -p 5432 -d postgres -Atq -v ON_ERROR_STOP=1 -c "
    seed = "create table orders(id int primary key); insert into orders values (41)"
    call("upload_file", deny=True, command_id="stage", name="../seed.sql", data=seed)
    uploaded = call("upload_file", command_id="stage", name="seed.sql", data=seed)
    assert uploaded == dict(bytes=len(seed), sha256=hashlib.sha256(seed.encode()).hexdigest())
    run("seed", psql + '"$(cat seed.sql)"')
    identity = run("identity", psql + "'select pg_postmaster_start_time()'")
    assert identity
    call("upload_file", command_id="app", name="app.pl", data=APP)
    run("serve", """set -e
for role in api web; do
    perl app.pl "$role" </dev/null >"$role.log" 2>&1 &
    pid=$!
    while [ ! -f "$role.ready" ]; do kill -0 "$pid"; sleep 0.05; done
done""")
    assert run("first-page", "perl app.pl check") == "<h1>Orders: 1</h1>"
    disconnect()
    assert sql("select count(*) from ownership where released_at is null and actor='interactive'") == "1"
    send, proc = open_mcp(sandbox=journal)
    assert call("sandbox_status") == cell
    call("create_cell", deny=True, ttl=300)
    call("exec_cell", deny=True, command_id="seed", command="rm /work/marker")
    assert call("download_file", name="seed.sql") == dict(untrusted_text=seed, sha256=uploaded["sha256"])
    assert run("reconnect", psql + "'select pg_postmaster_start_time()'") == identity
    value = run("inspect", psql + "'select id from orders'")
    assert value == "41"
    assert run("insert", psql + f"'insert into orders values ({int(value)+1}) returning id'") == "42"
    assert run("second-page", "perl app.pl check") == "<h1>Orders: 2</h1>"
    failed = call("exec_cell", command_id="duplicate", command=psql + "'insert into orders values (41)'")
    assert failed["exit_code"] != 0 and "duplicate key" in failed["untrusted_output"]
    assert run("check", "cat /work/marker && " + psql + "'select count(*) from orders'") == "ready\n2"
    assert len(worker.launches) == 1
    run("shutdown", "pg_ctl -D /work/db -w stop")
    # Worker lifecycle transitions are simulated. Check the controller and
    # MCP generation fence across one stop/start and another stdio restart.
    stopped = call("stop_cell", cell_id=cell["id"])
    assert stopped == dict(cell, state="stopped")
    call("exec_cell", deny=True, command_id="stopped", command="true")
    call("stop_cell", deny=True, cell_id=cell["id"])
    assert call("sandbox_status") == stopped
    restarted = call("start_cell", cell_id=cell["id"])
    assert restarted == dict(cell, generation=2)
    disconnect()
    send, proc = open_mcp(sandbox=journal)
    assert call("sandbox_status") == restarted
    call("exec_cell", deny=True, command_id="old", command="true")
    call("delete_cell", deny=True, cell_id=cell["id"])
    call("download_file", deny=True, name="seed.sql")
    cell = restarted
    assert run("disk", "cat /work/marker") == "ready"
    assert call("delete_cell", cell_id=cell["id"]) == {
        "cell_id": cell["id"], "disk_removed": True, "unit_removed": True
    }
    call("sandbox_status", deny=True)
    call("exec_cell", deny=True, command_id="late", command="true")
    call("delete_cell", deny=True, cell_id=cell["id"])
    disconnect()
    assert sql("select count(*) from assignments") == "0"
    assert sql("select count(*) from ownership where released_at is null") == "0"
    assert sql(f"select count(*) from operations where cell_id='{cell['id']}' and verb='exec'") == "13"
    assert sql(f"select count(*) from operations where cell_id='{cell['id']}' and verb='delete' and state='ok'") == "1"
    # ExitStack owns the real container. The deletion receipt above is simulated.
    print("PASS: frontend to API to PostgreSQL across an MCP disconnect and a new insert inside one container")
    print("PASS: one sandbox, PostgreSQL across MCP reconnect, adaptive commands, file digests, simulated reboot, stale generation refusal and quota release")
