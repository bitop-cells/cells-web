"""Independently exercise both allowed TCP streams and prohibited routes."""
from ipaddress import IPv4Address
import secrets
import time


CLIENT = "/work/sample-pg/bin/psql"
SEED = "setpriv --reuid=65534 --regid=65534 --clear-groups --no-new-privs " + CLIENT


def denied_routes(guest, client, cells, project):
    def host(role, dest, deny=False):
        dns = f"{dest}.{project}.cells.internal"
        observed = guest(role, "perl -MSocket=inet_aton,inet_ntoa -e '"
                         "my $a=inet_aton($ARGV[0]); print $a ? inet_ntoa($a) : q(denied);' " + dns)
        if deny:
            assert observed == "denied"
        else:
            assert IPv4Address(observed).is_loopback
        return observed

    def dial(role, addr, port):
        result = guest(role, "perl -MIO::Socket::INET -e '"
                       "print IO::Socket::INET->new(PeerAddr=>$ARGV[0],PeerPort=>$ARGV[1],"
                       f"Timeout=>1,Proto=>q(tcp)) ? q(open):q(closed)' {addr} {port}")
        assert result in ("closed", "open")
        return result

    api = host("web", "api")
    db = host("api", "db")
    host("web", "db", deny=True)
    host("db", "api", deny=True)
    host("api", "web", deny=True)
    assert dial("web", db, 5432) == dial("db", api, 8000) == "closed"

    # Make a second real listener before checking the wrong-port denial.
    start(client, cells["api"], "exec perl -MIO::Socket::INET -e 'my $s=IO::Socket::INET->new("
          "LocalAddr=>q(127.0.0.1:8001),Proto=>q(tcp),Listen=>4) or die; sleep 30'")
    live = time.monotonic() + 5
    while dial("api", "127.0.0.1", 8001) != "open":
        assert time.monotonic() < live
        time.sleep(.1)
    assert dial("web", api, 8001) == "closed"
    print("PASS name filtering, direct database and reverse denials, wrong port has a real listener")
    return api, db


def start(client, cid, command):
    key = "h" + secrets.token_hex(12)
    assert client.call("start_process", cell_id=cid, generation=1, process_id=key,
                       command=command) == {"process_id": key, "accepted": True}


def sessions(guest, wanted):
    deadline = time.monotonic() + 6
    while True:
        count = guest("db", SEED + " -XwqAt -h /work/sample-db -U seed -d app -c "
                      '''"SELECT count(*) FROM pg_stat_activity WHERE application_name='apphold'
                      AND usename='app_read' AND state='idle'"''')
        if count == str(wanted):
            return
        assert time.monotonic() < deadline, (wanted, count)
        time.sleep(.1)


def hold(guest, client, cells, project, db):
    info = (f"host=db.{project}.cells.internal hostaddr={db} port=5432 dbname=app user=app_read "
            "sslmode=disable gssencmode=disable connect_timeout=2")
    assert guest("api", f"""{CLIENT} -XwqAt -d '{info}' -c "SELECT has_table_privilege(
        current_user, 'public.sample', 'SELECT'), has_table_privilege(
        current_user, 'public.sample', 'UPDATE')" """) == "t|f"
    start(client, cells["api"], f"sleep 35 | {CLIENT} -XwqAt -d '{info} application_name=apphold'")
    sessions(guest, 1)
    project_row, = client.call("list_project_streams")["projects"]
    assert project_row["name"] == project
    assert {row["from"]: row["open"] for row in project_row["rules"]} == {"web": 0, "api": 1}
    print("PASS restricted database role, established PostgreSQL session and matching stream count")
