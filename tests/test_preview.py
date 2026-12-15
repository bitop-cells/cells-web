"""Check the isolated preview bridge with no network, Docker or real browser."""

from contextlib import ExitStack
import os
from pathlib import Path
import socket
import struct
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import zlib

from preview import renderer as r


def collect(script, timeout=2):
    return r.collect(
        [sys.executable, "-I", "-B", "-c", "import sys,time;" + script], {}, b"x" * 32768, timeout
    )


class Preview(unittest.TestCase):
    def test_only_complete_rgb_rows_become_png(self):
        # Write before reading to exercise backpressure on both pipes.
        result = collect(
            f"sys.stdout.buffer.write(bytes({r.SIZE}));"
            "assert len(sys.stdin.buffer.read())==32768"
        )
        self.assertEqual(result[:8], b"\x89PNG\r\n\x1a\n")
        offset = 8
        for name in (b"IHDR", b"IDAT", b"IEND"):
            length, tag = struct.unpack_from(">I4s", result, offset)
            self.assertEqual(tag, name)
            body = result[offset + 8 : offset + 8 + length]
            if tag == b"IHDR":
                self.assertEqual(struct.unpack(">IIBBBBB", body), (960, 540, 8, 2, 0, 0, 0))
            if tag == b"IDAT":
                self.assertEqual(zlib.decompress(body), bytes(r.SIZE))
            self.assertEqual(
                zlib.crc32(tag + body), struct.unpack_from(">I", result, offset + 8 + length)[0]
            )
            offset += length + 12
        self.assertEqual(offset, len(result))
        with self.assertRaises(r.Refused):
            r.encode(b"\5" + bytes(r.SIZE - 1))
        with self.assertRaises(r.Refused):
            r.encode(b"".join(b"\0" + os.urandom(r.STRIDE - 1) for _ in range(540)))

    def test_short_large_and_stalled_replies_are_bounded(self):
        for script in (
            "sys.stdin.buffer.read();sys.stdout.buffer.write(b'x')",
            f"sys.stdout.buffer.write(bytes({r.SIZE+1}));time.sleep(30)",
            "time.sleep(30)",
        ):
            start = time.monotonic()
            with self.assertRaises(r.Refused):
                collect(script, 0.5)
            self.assertLess(time.monotonic() - start, 3)

    def test_cleanup_verifies_exact_identity_and_handles_auto_removal(self):
        with (
            patch.object(
                r.subprocess, "check_output", side_effect=[b"", b"a" * 64 + b"\n", b"", b""]
            ) as query,
            patch.object(r.subprocess, "run") as remove,
            patch.object(r.time, "sleep"),
        ):
            r.reconcile(["docker"], {}, "owned", "unique")
            self.assertEqual(query.call_count, 4)
            self.assertIn("name=^/owned$", query.call_args.args[0])
            self.assertIn("label=unique", query.call_args.args[0])
            self.assertEqual(remove.call_args.args[0], ["docker", "rm", "-f", "a" * 64])
            query.side_effect = [b"a" * 64 + b"\n" + b"b" * 64]
            with self.assertRaises(RuntimeError):
                r.reconcile(["docker"], {}, "owned", "unique")
            self.assertEqual(remove.call_count, 1)

    def test_bridge_refuses_one_render_and_accepts_next(self):
        with (
            tempfile.TemporaryDirectory(dir="/tmp") as tmp,
            ExitStack() as cleanup,
            patch.object(r, "render", side_effect=[r.Refused(), b"pixels"]),
        ):
            root = Path(tmp)
            (root / "state").mkdir(mode=0o700)
            renderer = r.Renderer(root, [], cleanup)
            for expected in (b"", b"pixels"):
                with socket.socket(socket.AF_UNIX) as peer:
                    peer.settimeout(1)
                    peer.connect(str(renderer.path))
                    peer.sendall(b"<p>sample</p>")
                    peer.shutdown(socket.SHUT_WR)
                    self.assertEqual(peer.recv(1024), expected)
            self.assertEqual((renderer.calls, renderer.refusals), (2, 1))
            cleanup.close()
            self.assertFalse(renderer.path.exists())
            self.assertFalse(renderer.thread.is_alive())


if __name__ == "__main__":
    unittest.main()
