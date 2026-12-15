"""Offline validation of Firecracker lab provenance and initramfs safety."""
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from firecracker import prepare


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
        for field, value in (("ROOT", self.root), ("HERE", here)):
            ctx = patch.object(prepare, field, value)
            ctx.start()
            self.addCleanup(ctx.stop)
        (self.lab / "checksums.json").write_text(json.dumps(prepare.fingerprint(self.lab)))

    def file(self, path):
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(b"fixture")

    def test_every_input_is_bound(self):
        prepare.verify(self.lab)
        recorded = json.loads((self.lab / "checksums.json").read_bytes())
        for name in recorded:
            with self.subTest(name=name):
                path = (self.root if name.startswith("cells-") else self.lab) / name
                path.write_bytes(b"changed")
                with self.assertRaises(ValueError):
                    prepare.verify(self.lab)
                self.file(path)
        expected = prepare.sources()
        self.file(self.root / "cells-runtime/src/added.rs")
        with self.assertRaisesRegex(ValueError, "changed during"):
            prepare.fingerprint(self.lab, expected=expected)
        with self.assertRaises(ValueError):
            prepare.verify(self.lab)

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
