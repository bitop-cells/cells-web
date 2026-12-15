#!/usr/bin/env python3
"""Drop selected *successful* replies. Record tool names, never arguments."""
import json
from pathlib import Path
import subprocess as sp
import sys

folder = Path(__file__).resolve().parent
with sp.Popen([folder / "launcher"], stdin=sp.PIPE, stdout=sp.PIPE) as child:
    try:
        for request in sys.stdin.buffer:
            msg = json.loads(request)
            tool = msg["params"]["name"] if msg["method"] == "tools/call" else None
            if tool:
                with (folder / "calls").open("a") as output:
                    output.write(tool + "\n")
            child.stdin.write(request)
            child.stdin.flush()
            if "id" not in msg:
                continue
            line = child.stdout.readline(512 * 1024 + 1)
            assert line.endswith(b"\n")
            answer = json.loads(line)
            assert answer["id"] == msg["id"]
            drop = folder / "drop"
            if tool and drop.is_file() and drop.read_text() == tool:
                result = answer["result"]
                assert not result.get("isError") and "structuredContent" in result
                drop.rename(folder / ("lost-" + tool))
                break
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
    finally:
        child.stdin.close()
        try:
            assert child.wait(timeout=6) == 0
        except sp.TimeoutExpired:
            child.kill()
            child.wait()
            raise
