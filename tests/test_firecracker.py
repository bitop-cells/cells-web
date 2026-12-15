"""Offline validation of Firecracker lab provenance, initramfs safety and serial I/O."""
import errno
import io
import json
from pathlib import Path
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from firecracker import client, prepare


class SerialWrite(unittest.TestCase):
    def setUp(self):
        self.pipe = SimpleNamespace(fileno=lambda: 7)
        self.os = Mock()
        self.wait = Mock(return_value=([], [7], []))
        # Each write attempt costs one second, including EAGAIN.
        clock = SimpleNamespace(monotonic=lambda: 10 + self.os.write.call_count)
        ctx = patch.multiple(client, os=self.os, time=clock,
                             select=SimpleNamespace(select=self.wait))
        ctx.start()
        self.addCleanup(ctx.stop)

    def test_partial_write_and_eagain_share_deadline(self):
        self.os.get_blocking.return_value = True
        self.os.write.side_effect = [2, BlockingIOError(errno.EAGAIN, "try again"), 3]
        client._write(self.pipe, b"abcde", 14)
        self.assertEqual(self.wait.call_args_list, [call([], [7], [], t) for t in (4, 3, 2)])
        self.assertEqual(self.os.write.call_args_list,
                         [call(7, b"abcde"), call(7, b"cde"), call(7, b"cde")])
        self.assertEqual(self.os.set_blocking.call_args_list, [call(7, False), call(7, True)])

    def test_no_retry_at_deadline_preserves_nonblocking_mode(self):
        self.os.get_blocking.return_value = False
        self.os.write.return_value = 1
        with self.assertRaises(TimeoutError):
            client._write(self.pipe, b"ab", 11)
        self.wait.assert_called_once_with([], [7], [], 1)
        self.os.write.assert_called_once_with(7, b"ab")
        self.assertEqual(self.os.set_blocking.call_args_list, [call(7, False), call(7, False)])

    def test_expired_deadline_skips_wait_and_write(self):
        self.os.get_blocking.return_value = True
        with self.assertRaises(TimeoutError):
            client._write(self.pipe, b"x", 9)
        self.wait.assert_not_called()
        self.os.write.assert_not_called()
        self.assertEqual(self.os.set_blocking.call_args_list, [call(7, False), call(7, True)])

    def test_writable_notification_arriving_after_deadline_never_writes(self):
        self.os.get_blocking.return_value = True
        with patch.object(client.time, "monotonic", side_effect=[10, 12]):
            with self.assertRaises(TimeoutError):
                client._write(self.pipe, b"x", 11)
        self.wait.assert_called_once_with([], [7], [], 1)
        self.os.write.assert_not_called()
        self.assertEqual(self.os.set_blocking.call_args_list, [call(7, False), call(7, True)])


class SerialExchange(unittest.TestCase):
    # 48 KiB of zeros encoded as base64.
    put = ["put", "cell", "file", "0", "49152", "1", "A" * 65536]

    @patch.object(client, "_exact", side_effect=[b"\x00\x00\x00\x02", b"{}"])
    @patch.object(client, "_write")
    @patch.object(client, "time")
    def test_full_put_frame_and_reply_share_deadline(self, clock, write, read):
        proc = SimpleNamespace(stdin=object(), stdout=object())
        clock.monotonic.side_effect = [10, 11, 12]
        self.assertEqual(client.exchange(proc, self.put, timeout=5), {})
        packet = json.dumps(self.put, separators=(",", ":")).encode()
        write.assert_called_once_with(proc.stdin, len(packet).to_bytes(4, "big") + packet, 15)
        self.assertEqual(read.call_args_list, [call(proc.stdout, 4, 15), call(proc.stdout, 2, 15)])

    def test_oversized_requests_rejected_before_io(self):
        for reason, args in (
            ("ordinary", ["exec", *self.put[1:-1], "x" * 8192]),
            ("wrong arity", ["put", *self.put[2:]]),
            ("payload", [*self.put[:-1], self.put[-1] + "A"]),
            ("metadata", ["put", "x" * 2048, *self.put[2:]]),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, "oversized"):
                client.exchange(None, args)


class Firecracker(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.lab = self.root / "lab"
        self.lab.mkdir(mode=0o700)
        here = self.root / "cells-web/tests/firecracker"
        for name in ("init", "host.rs", "lifecycle.rs", "runner.m", "prepare.py"):
            self.file(here / name)
        for name in ("cells-core", "cells-runtime"):
            for path in ("Cargo.toml", "Cargo.lock", "src/lib.rs"):
                self.file(self.root / name / path)
        self.file(self.root / "cells-runtime/managed/init")
        for name in ("runner", "boot/vmlinux", "lab.cpio"):
            self.file(self.lab / name)
        self.recipe = SimpleNamespace(
            __file__=self.root / "cells-runtime/managed/development/build.py",
            RECIPE={"build.py": "a" * 64, "seed.py": "b" * 64},
            SCRATCH=(4, "c" * 64),
        )
        for field, value in (("ROOT", self.root), ("HERE", here),
                             ("development_recipe", lambda: self.recipe)):
            ctx = patch.object(prepare, field, value)
            ctx.start()
            self.addCleanup(ctx.stop)
        self.checksums = self.lab / "checksums.json"
        self.record()

    def record(self, *, development=False):
        start = prepare.sources(development=development)
        built = prepare.fingerprint(self.lab, expected=start, development=development)
        self.checksums.write_text(json.dumps(built))
        return start, built

    def file(self, path):
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(b"fixture")

    def assert_stale_lab(self, start, *, development):
        with self.assertRaisesRegex(ValueError, "changed during"):
            prepare.fingerprint(self.lab, expected=start, development=development)
        with self.assertRaisesRegex(ValueError, "rebuild"):
            prepare.verify(self.lab, development=development)

    def test_every_input_is_bound(self):
        prepare.verify(self.lab)
        recorded = json.loads(self.checksums.read_bytes())
        for name in recorded:
            with self.subTest(name=name):
                path = (self.root if name.startswith("cells-") else self.lab) / name
                path.write_bytes(b"changed")
                with self.assertRaises(ValueError):
                    prepare.verify(self.lab)
                self.file(path)
        expected = prepare.sources()
        self.file(self.root / "cells-runtime/src/added.rs")
        self.assert_stale_lab(expected, development=False)

    def test_development_requires_explicit_isolated_lifecycle(self):
        args = SimpleNamespace(development=None, with_lifecycle=False, with_forward=False,
                               with_previews=False, with_member=False, with_insights=False)
        self.assertIs(prepare.development_mode(args), False)
        args.with_lifecycle = True
        self.assertIs(prepare.development_mode(args), False)
        args.development = self.root / "development"
        self.assertIs(prepare.development_mode(args), True)
        for flag, value in (("with_lifecycle", False), ("with_forward", True),
                            ("with_previews", True), ("with_member", True),
                            ("with_insights", True)):
            with self.subTest(flag=flag), patch.object(args, flag, value):
                with self.assertRaises(ValueError):
                    prepare.development_mode(args)

    def test_fingerprint_and_verify_reject_mode_switches(self):
        for development in (False, True):
            with self.subTest(development=development):
                start, _ = self.record(development=development)
                prepare.verify(self.lab, development=development)
                self.assert_stale_lab(start, development=not development)

    def test_development_binds_recipe_and_scratch_pin(self):
        start, built = self.record(development=True)
        for name, digest in self.recipe.RECIPE.items():
            self.assertEqual(built["cells-runtime/managed/development/" + name], digest)
            stale = {**self.recipe.RECIPE, name: "d" * 64}
            with self.subTest(name=name), patch.object(self.recipe, "RECIPE", stale):
                self.assert_stale_lab(start, development=True)
        self.assertEqual(built["development/scratch.ext4.gz"], self.recipe.SCRATCH[1])
        with patch.object(self.recipe, "SCRATCH", (4, "e" * 64)):
            self.assert_stale_lab(start, development=True)

    def test_development_rejects_changed_archive_or_checksums(self):
        _, built = self.record(development=True)
        archive = self.lab / "lab.cpio"
        archive.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "rebuild"):
            prepare.verify(self.lab, development=True)
        self.file(archive)
        prepare.verify(self.lab, development=True)
        built["development/scratch.ext4.gz"] = "0" * 64
        self.checksums.write_text(json.dumps(built))
        with self.assertRaisesRegex(ValueError, "rebuild"):
            prepare.verify(self.lab, development=True)

    @patch.object(client.subprocess, "Popen", side_effect=AssertionError("unexpected runner"))
    def test_machine_rejects_invalid_development_before_launch(self, popen):
        def refused(reason, **flags):
            with self.subTest(flags=flags), self.assertRaisesRegex(ValueError, reason):
                with client.machine(self.lab, **flags):
                    self.fail("accepted invalid development mode")

        refused("rebuild", lifecycle=True, development=True)
        self.record(development=True)
        refused("requires", development=True)
        refused("network", development=True, lifecycle=True, forward=True)
        refused("rebuild", lifecycle=True)
        popen.assert_not_called()

    def test_private_lab_and_regular_outputs(self):
        self.lab.chmod(0o750)
        with self.assertRaisesRegex(ValueError, "private"):
            prepare.verify(self.lab)
        self.lab.chmod(0o700)
        for name in ("runner", "boot/vmlinux", "lab.cpio", "checksums.json"):
            path = self.lab / name
            moved = path.with_suffix(".other")
            path.rename(moved)
            path.symlink_to(moved)
            with self.assertRaises(ValueError):
                prepare.verify(self.lab)
            path.unlink()
            moved.rename(path)

    def test_archive(self):
        init = (True, b"example")
        files = {"init": init, "etc/certs/test": (False, b"data")}
        blob = prepare.archive(files)
        self.assertEqual(blob, prepare.archive(dict(reversed(list(files.items())))))
        self.assertEqual(len(blob) % 512, 0)
        self.assertEqual(blob.count(b"TRAILER!!!\0"), 1)
        self.assertIn(b"etc/certs/test\0", blob)
        for name in (".", "", "TRAILER!!!", "/init", "a/../init", "bin//a", "a\0b", "bin"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                prepare.archive({name: init})
        with self.assertRaises(ValueError):
            prepare.archive({"conflict": init, "conflict/nested": init})

    def test_curl_is_pinned_to_worker_flags_and_only_regular_dependencies(self):
        worker = self.root / "cells-runtime/src/pilot/managed.rs"
        worker.parent.mkdir()
        worker.write_text('"/usr/bin/curl", "-q", &format!("http://192.0.2.2:{port}/"), ])')
        host = self.root / "cells-web/tests/firecracker/host.rs"
        host.write_text('Command::new("/usr/bin/curl").args(["-q", "http://192.0.2.2:3001/"])')
        required = ("usr/bin/curl", "lib/ld-linux-aarch64.so.1", "lib/aarch64-linux-gnu/libc.so.6")

        def bundle(names, link=False):
            output = io.BytesIO()
            with tarfile.open(fileobj=output, mode="w") as tar:
                for name in names:
                    entry = tarfile.TarInfo(name)
                    if link and name == names[-1]:
                        entry.type = tarfile.SYMTYPE
                        entry.linkname = "other"
                    else:
                        entry.size = 1
                    tar.addfile(entry, io.BytesIO(b"x"))
            return output.getvalue()

        with patch.object(prepare, "run") as run:
            run.return_value = bundle(required)
            self.assertEqual(set(prepare.curl_assets(["docker"], {})), set(required))
            self.assertIn("--network=none", run.call_args.args)
            self.assertIn("--pull=never", run.call_args.args)
            for data in (bundle(required[:1]), bundle(required, link=True),
                         bundle((*required, "init")), bundle((*required, required[0]))):
                run.return_value = data
                with self.assertRaises(ValueError):
                    prepare.curl_assets(["docker"], {})
            run.reset_mock()
            host.write_text('Command::new("/usr/bin/curl").args(["-L", "http://192.0.2.2:3001/"])')
            with self.assertRaisesRegex(ValueError, "arguments"):
                prepare.curl_assets(["docker"], {})
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
