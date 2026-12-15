#!/usr/bin/env python3
"""Consume one successful launch or event page before passing EOF to the SDK."""
import json
from pathlib import Path
import subprocess
import sys

here = Path(__file__).resolve().parent
with subprocess.Popen([here / "launcher"], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
    try:
        for line in sys.stdin.buffer:
            req = json.loads(line)
            child.stdin.write(line)
            child.stdin.flush()
            if "id" not in req:
                continue
            reply = child.stdout.readline(512 * 1024 + 1)
            assert reply.endswith(b"\n")
            message = json.loads(reply)
            assert message["id"] == req["id"] and message["jsonrpc"] == "2.0"
            if req["method"] == "tools/call":
                if req["params"]["name"] == "read_runner_events":
                    result = message["result"]
                    page = result["structuredContent"]
                    assert not result.get("isError") and page["events"]
                    with (here / "lost").open("x") as log:
                        json.dump(page, log)
                    break
                assert req["params"]["name"] == "create_cell"
                result = message["result"]
                cell = result["structuredContent"]
                assert not result.get("isError") and cell["generation"] == 1
                assert cell["state"] == "running" and cell["network"] == "none"
                with (here / "lost").open("x") as log:
                    json.dump({"request_id": req["params"]["arguments"]["request_id"], "cell": cell}, log)
                break
            sys.stdout.buffer.write(reply)
            sys.stdout.buffer.flush()
    finally:
        child.stdin.close()
        try:
            assert child.wait(timeout=5) == 0
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
            raise
