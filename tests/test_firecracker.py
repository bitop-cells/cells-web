"""Offline validation of Firecracker lab provenance, initramfs safety and serial I/O."""
import errno
import hashlib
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

    def record(self, **mode):
        start = prepare.sources(**mode)
        built = prepare.fingerprint(self.lab, expected=start, **mode)
        self.checksums.write_text(json.dumps(built))
        return start, built

    def file(self, path):
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(b"fixture")

    def assert_stale_lab(self, start, **mode):
        with self.assertRaisesRegex(ValueError, "changed during"):
            prepare.fingerprint(self.lab, expected=start, **mode)
        with self.assertRaisesRegex(ValueError, "rebuild"):
            prepare.verify(self.lab, **mode)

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

    def test_development_and_volumes_require_explicit_isolated_lifecycle(self):
        args = SimpleNamespace(development=None, with_lifecycle=False, with_forward=False,
                               with_previews=False, with_member=False, with_insights=False,
                               with_volumes=False)
        for mode, option, value in ((prepare.development_mode, "development", self.root / "development"),
                                    (prepare.volumes_mode, "with_volumes", True)):
            self.assertIs(mode(args), False)
            args.with_lifecycle = True
            self.assertIs(mode(args), False)
            with patch.object(args, option, value):
                self.assertIs(mode(args), True)
                for flag, invalid in (("with_lifecycle", False), ("with_forward", True),
                                      ("with_previews", True), ("with_member", True),
                                      ("with_insights", True)):
                    with self.subTest(mode=option, flag=flag), patch.object(args, flag, invalid):
                        with self.assertRaises(ValueError):
                            mode(args)
            args.with_lifecycle = False
        args.with_lifecycle = args.with_volumes = True
        args.development = self.root / "development"
        for mode in (prepare.development_mode, prepare.volumes_mode):
            with self.assertRaises(ValueError):
                mode(args)

    def test_fingerprint_and_verify_reject_mode_switches(self):
        self.file(prepare.HERE / "volumes.rs")
        modes = ({}, {"development": True}, {"volumes": True})
        for mode in modes:
            start, _ = self.record(**mode)
            prepare.verify(self.lab, **mode)
            for other in modes:
                if mode != other:
                    with self.subTest(mode=mode, other=other):
                        self.assert_stale_lab(start, **other)
        with self.assertRaises(ValueError):
            prepare.sources(development=True, volumes=True)

    def test_only_volumes_binds_the_additional_host_module(self):
        module = prepare.HERE / "volumes.rs"
        name = str(module.relative_to(self.root))
        base = prepare.sources()
        development = prepare.sources(development=True)
        module.write_bytes(b"volume fixture")
        start, built = self.record(volumes=True)
        self.assertEqual(start, {**base, name: hashlib.sha256(module.read_bytes()).hexdigest()})
        self.assertEqual(built[name], start[name])
        module.write_bytes(b"changed")
        self.assert_stale_lab(start, volumes=True)
        self.assertEqual(prepare.sources(), base)
        self.assertEqual(prepare.sources(development=True), development)
        module.unlink()
        module.symlink_to(prepare.HERE / "lifecycle.rs")
        with self.assertRaisesRegex(ValueError, "regular input"):
            prepare.verify(self.lab, volumes=True)

    @patch.object(prepare, "run", return_value=b"unix:///fixture")
    def test_volume_build_stages_the_module_and_formats_offline(self, run):
        self.file(self.root / "cells-runtime/src/pilot/managed.rs")
        (self.root / "cells-runtime/src/bin").mkdir()
        (prepare.HERE / "volumes.rs").write_bytes(b"volume module")
        registry = self.root / "registry"
        for part in ("cache", "index", "src"):
            (registry / part).mkdir(parents=True)
        for volumes in (False, True):
            with self.subTest(volumes=volumes):
                tmp = self.root / ("volumes" if volumes else "ordinary")
                prepare.build(tmp, registry, b"signed Ubuntu", forward=False,
                              lifecycle=True, volumes=volumes)
                modules = tmp / "source/cells-runtime/src/bin/host"
                self.assertEqual((modules / "lifecycle.rs").read_bytes(), b"fixture")
                self.assertEqual((modules / "volumes.rs").exists(), volumes)
                if volumes:
                    self.assertEqual((modules / "volumes.rs").read_bytes(), b"volume module")
                self.assertEqual((tmp / "ubuntu.gz").read_bytes(), b"signed Ubuntu")
                command = run.call_args.args
                self.assertIn("--network=none", command)
                self.assertIn("--pull=never", command)
                script = command[-1]
                features = "lifecycle,volumes" if volumes else "lifecycle"
                self.assertIn(f"--features {features} --bin cells-guest --bin host", script)
                self.assertIn('"$lib/ld-linux-aarch64.so.1" --library-path "$lib"', script)
                self.assertIn('/tmp/usr/sbin/mke2fs -q -t ext4 -F -m 0 "/tmp/$1.ext4" "$2"', script)
                self.assertIn('gzip -1c "/tmp/$1.ext4" > "/output/$1.gz"', script)
                self.assertIn("format_disk empty 1G", script)
                self.assertEqual("format_disk volume 64M" in script, volumes)

    @patch.object(prepare, "importlib")
    def test_signed_boot_manifest_still_requires_exactly_four_assets(self, imports):
        release = imports.util.module_from_spec.return_value
        receipt = self.root / "receipt"
        proof = {"manifest": {"commits": {}}}
        receipt.write_text(json.dumps(proof))
        base = ("firecracker", "vmlinux", "ubuntu.gz", "initrd.gz")
        for name in (*base, "volume.gz"):
            (self.root / name).write_bytes(name.encode())

        def read(names):
            hashes = "".join(hashlib.sha256(name.encode()).hexdigest() + "  " + name + "\n"
                             for name in names).encode()
            (self.root / "boot.sha256").write_bytes(hashes)
            release.describe.return_value = {"sha256": {"boot.sha256": hashlib.sha256(hashes).hexdigest()}}
            return prepare.signed_assets(self.root, receipt, self.root / "public", self.root)

        self.assertEqual(read(base), {name: name.encode() for name in base})
        release.verify.assert_called_once_with(self.root / "public", release.describe.return_value, proof)
        with self.assertRaisesRegex(ValueError, "unexpected"):
            read((*base, "volume.gz"))
        with self.assertRaisesRegex(ValueError, "incomplete"):
            read(base[:-1])
        (self.root / "ubuntu.gz").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "boot hash mismatch"):
            read(base)

    @patch.object(prepare, "platform")
    @patch.object(prepare, "signed_assets")
    @patch.object(prepare, "build")
    @patch.object(prepare, "run")
    def test_volume_is_separate_from_scratch_and_the_four_boot_hashes(self, run, build, signed, platform):
        platform.system.return_value = "Darwin"
        platform.machine.return_value = "arm64"
        checked = ("firecracker", "vmlinux", "ubuntu.gz", "initrd.gz")
        signed.return_value = {name: name.encode() for name in checked}
        self.file(prepare.HERE / "volumes.rs")
        binaries = self.root / "binaries"
        binaries.mkdir()
        for name in ("cells-guest", "host", "empty.gz", "volume.gz"):
            (binaries / name).write_bytes(name.encode())
        build.return_value = binaries, {}

        def fake_command(*argv, **opts):
            if argv[0] == "clang":
                self.file(argv[-1])
            return b"guest dependency"

        run.side_effect = fake_command
        for volumes in (False, True):
            args = SimpleNamespace(development=None, with_lifecycle=True, with_forward=False,
                                   with_previews=False, with_member=False, with_insights=False,
                                   with_volumes=volumes, stage=self.root, receipt=self.root,
                                   public=self.root, boot=self.root, registry=self.root,
                                   output=self.root / ("volumes" if volumes else "ordinary"))
            with self.subTest(volumes=volumes), patch.object(prepare, "archive", wraps=prepare.archive) as archive:
                with patch.object(prepare.os, "getuid", return_value=501), patch("builtins.print"):
                    prepare.prepare(args)
                prepare.verify(args.output, volumes=volumes)
                self.assertEqual(build.call_args.kwargs["volumes"], volumes)
                self.assertEqual(build.call_args.args[2], signed.return_value["ubuntu.gz"])
                host = archive.call_args.args[0]
                self.assertEqual(host["assets/scratch.gz"], (False, b"empty.gz"))
                self.assertEqual("assets/volume.gz" in host, volumes)
                if volumes:
                    self.assertEqual(host["assets/volume.gz"], (False, b"volume.gz"))
                boot = prepare.ASSETS + "/"
                self.assertEqual(host[boot + "ubuntu.gz"], (False, signed.return_value["ubuntu.gz"]))
                sums = "".join(hashlib.sha256(host[boot + name][1]).hexdigest()
                               + "  " + name + "\n" for name in checked)
                self.assertEqual(host[boot + "SHA256SUMS"], (False, sums.encode()))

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
    def test_machine_rejects_invalid_variants_before_launch(self, popen):
        def refused(reason, **flags):
            with self.subTest(flags=flags), self.assertRaisesRegex(ValueError, reason):
                with client.machine(self.lab, **flags):
                    self.fail("accepted invalid lab variant")

        self.file(prepare.HERE / "volumes.rs")
        refused("rebuild", lifecycle=True, development=True)
        refused("rebuild", lifecycle=True, volumes=True)
        self.record(development=True)
        refused("requires", development=True)
        refused("network", development=True, lifecycle=True, forward=True)
        refused("rebuild", lifecycle=True, volumes=True)
        refused("rebuild", lifecycle=True)
        self.record(volumes=True)
        refused("requires", volumes=True)
        refused("requires", volumes=True, lifecycle=True, development=True)
        refused("network", volumes=True, lifecycle=True, forward=True)
        refused("rebuild", lifecycle=True, development=True)
        refused("rebuild", lifecycle=True)
        refused("rebuild")
        popen.assert_not_called()

    @patch.object(client, "exchange", side_effect=["ready", "finished"])
    @patch.object(client.subprocess, "Popen")
    def test_volume_machine_uses_the_lifecycle_runner(self, popen, exchange):
        self.file(prepare.HERE / "volumes.rs")
        self.record(volumes=True)
        proc = popen.return_value.__enter__.return_value
        proc.wait.return_value = 0
        with client.machine(self.lab, lifecycle=True, volumes=True) as host:
            self.assertIs(host, proc)
        lab = self.lab.resolve()
        self.assertEqual(popen.call_args.args[0],
                         [lab / "runner", lab / "boot/vmlinux", lab / "lab.cpio", "--lifecycle"])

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
