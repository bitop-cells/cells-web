"""Offline validation of Firecracker lab provenance, initramfs safety and serial I/O."""
import errno
import gzip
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
    # The snapshot case needs a separate volume for the attached-disk refusal.
    lifecycle_modes = (
        ("lifecycle", {}),
        ("lifecycle,secrets", {"secrets": True}),
        ("lifecycle,volumes", {"volumes": True}),
        ("lifecycle,volumes,snapshots", {"volumes": True, "snapshots": True}),
    )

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

    def arguments(self, *flags):
        paths = ("stage", "receipt", "public", "boot", "registry", "output")
        return prepare.parse_args([f"--{name}={self.root}" for name in paths] + list(flags))

    def assert_stale_lab(self, start, **mode):
        with self.assertRaisesRegex(ValueError, "changed during"):
            prepare.fingerprint(self.lab, expected=start, **mode)
        with self.assertRaisesRegex(ValueError, "rebuild"):
            prepare.verify(self.lab, **mode)

    def assert_invalid_build(self, args, reason):
        options = {name.removeprefix("with_"): value for name, value in vars(args).items()
                   if name.startswith("with_")}
        with self.assertRaisesRegex(ValueError, reason):
            prepare.build(self.root, self.root, b"unused", **options)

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
        args = self.arguments()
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

    def test_snapshots_default_off_for_existing_callers(self):
        args = self.arguments("--with-lifecycle", "--development", str(self.root))
        self.assertIs(args.with_snapshots, False)
        del args.with_snapshots
        self.assertIs(prepare.snapshots_mode(args), False)
        self.assertIs(prepare.development_mode(args), True)

    @patch.object(prepare, "run", side_effect=AssertionError("unexpected build"))
    def test_secrets_require_isolated_lifecycle(self, run):
        args = self.arguments("--with-lifecycle")
        self.assertIs(args.with_secrets, False)
        del args.with_secrets
        self.assertIs(prepare.secrets_mode(args), False)
        args = self.arguments("--with-lifecycle", "--with-secrets")
        self.assertIs(prepare.secrets_mode(args), True)
        for flag, invalid in (("with_lifecycle", False), ("with_forward", True),
                              ("with_previews", True), ("with_member", True),
                              ("with_insights", True), ("with_volumes", True),
                              ("with_snapshots", True), ("development", self.root)):
            with self.subTest(flag=flag), patch.object(args, flag, invalid):
                with self.assertRaisesRegex(ValueError, "--with-secrets"):
                    prepare.secrets_mode(args)
                if flag != "development":
                    self.assert_invalid_build(args, "secrets mode")
        for mode, flags in ((prepare.development_mode, ("--development", str(self.root))),
                            (prepare.volumes_mode, ("--with-volumes",)),
                            (prepare.snapshots_mode, ("--with-volumes", "--with-snapshots"))):
            args = self.arguments("--with-lifecycle", "--with-secrets", *flags)
            with self.subTest(flags=flags), self.assertRaises(ValueError):
                mode(args)
        run.assert_not_called()

    @patch.object(prepare, "run", side_effect=AssertionError("unexpected build"))
    def test_snapshots_require_isolated_lifecycle_with_volumes(self, run):
        flags = ("--with-lifecycle", "--with-volumes")
        self.assertIs(prepare.snapshots_mode(self.arguments(*flags)), False)
        args = self.arguments(*flags, "--with-snapshots")
        self.assertIs(prepare.snapshots_mode(args), True)
        self.assertIs(prepare.volumes_mode(args), True)
        for flag, invalid in (("with_lifecycle", False), ("with_volumes", False),
                              ("with_forward", True), ("with_previews", True),
                              ("with_member", True), ("with_insights", True),
                              ("development", self.root / "development")):
            with self.subTest(flag=flag), patch.object(args, flag, invalid):
                with self.assertRaisesRegex(ValueError, "--with-snapshots"):
                    prepare.snapshots_mode(args)
                if flag != "development":
                    self.assert_invalid_build(args, "snapshot mode")
        run.assert_not_called()

    def test_fingerprint_and_verify_reject_mode_switches(self):
        self.file(prepare.HERE / "volumes.rs")
        self.file(prepare.HERE / "snapshots.rs")
        modes = [{"development": True}] + [mode for _, mode in self.lifecycle_modes]
        for mode in modes:
            start, _ = self.record(**mode)
            prepare.verify(self.lab, **mode)
            for other in modes:
                if mode != other:
                    with self.subTest(mode=mode, other=other):
                        self.assert_stale_lab(start, **other)
        for invalid in ({"development": True, "volumes": True}, {"snapshots": True},
                        {"secrets": True, "development": True}, {"secrets": True, "volumes": True},
                        {"secrets": True, "snapshots": True},
                        {"development": True, "volumes": True, "snapshots": True}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                prepare.sources(**invalid)

    def test_secrets_bind_the_guest_marker_and_all_lifecycle_sources(self):
        base = prepare.sources()
        start, built = self.record(secrets=True)
        marker = "etc/cells-secret-check"
        digest = hashlib.sha256(b"verify-synthetic-v1\n").hexdigest()
        self.assertEqual(start, {**base, marker: digest})
        self.assertEqual(built[marker], digest)
        with patch.object(prepare, "SECRET_CHECK_BYTES", b"changed"):
            self.assert_stale_lab(start, secrets=True)
            self.assertEqual(prepare.sources(), base)
        built[marker] = "0" * 64
        self.checksums.write_text(json.dumps(built))
        with self.assertRaisesRegex(ValueError, "rebuild"):
            prepare.verify(self.lab, secrets=True)

    def test_optional_host_modules_are_bound_only_when_enabled(self):
        development = prepare.sources(development=True)
        previous = {}
        for feature in ("volumes", "snapshots"):
            with self.subTest(feature=feature):
                mode = {**previous, feature: True}
                base = prepare.sources(**previous)
                module = prepare.HERE / (feature + ".rs")
                name = str(module.relative_to(self.root))
                module.write_bytes(feature.encode())
                start, built = self.record(**mode)
                self.assertEqual(start, {**base, name: hashlib.sha256(module.read_bytes()).hexdigest()})
                self.assertEqual(built[name], start[name])
                module.write_bytes(b"changed")
                self.assert_stale_lab(start, **mode)
                self.assertEqual(prepare.sources(**previous), base)
                self.assertEqual(prepare.sources(development=True), development)
                module.unlink()
                module.symlink_to(prepare.HERE / "lifecycle.rs")
                with self.assertRaisesRegex(ValueError, "regular input"):
                    prepare.verify(self.lab, **mode)
                module.unlink()
                self.file(module)
                previous = mode

    @patch.object(prepare, "run", return_value=b"unix:///fixture")
    def test_lifecycle_build_stages_selected_modules_and_formats_offline(self, run):
        self.file(self.root / "cells-runtime/src/pilot/managed.rs")
        (self.root / "cells-runtime/src/bin").mkdir()
        (prepare.HERE / "volumes.rs").write_bytes(b"volume module")
        (prepare.HERE / "snapshots.rs").write_bytes(b"snapshot module")
        registry = self.root / "registry"
        for part in ("cache", "index", "src"):
            (registry / part).mkdir(parents=True)
        for features, mode in self.lifecycle_modes:
            with self.subTest(features=features):
                tmp = self.root / features
                prepare.build(tmp, registry, b"signed Ubuntu", forward=False, lifecycle=True, **mode)
                volumes = mode.get("volumes", False)
                snapshots = mode.get("snapshots", False)
                modules = tmp / "source/cells-runtime/src/bin/host"
                self.assertEqual((modules / "lifecycle.rs").read_bytes(), b"fixture")
                self.assertEqual((modules / "volumes.rs").exists(), volumes)
                if volumes:
                    self.assertEqual((modules / "volumes.rs").read_bytes(), b"volume module")
                self.assertEqual((modules / "snapshots.rs").exists(), snapshots)
                if snapshots:
                    self.assertEqual((modules / "snapshots.rs").read_bytes(), b"snapshot module")
                self.assertEqual((tmp / "ubuntu.gz").read_bytes(), b"signed Ubuntu")
                command = run.call_args.args
                self.assertIn("--network=none", command)
                self.assertIn("--pull=never", command)
                script = command[-1]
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
        for name in (*base, "volume.gz", "snapshots"):
            (self.root / name).write_bytes(name.encode())

        def read(names):
            hashes = "".join(hashlib.sha256(name.encode()).hexdigest() + "  " + name + "\n"
                             for name in names).encode()
            (self.root / "boot.sha256").write_bytes(hashes)
            release.describe.return_value = {"sha256": {"boot.sha256": hashlib.sha256(hashes).hexdigest()}}
            return prepare.signed_assets(self.root, receipt, self.root / "public", self.root)

        self.assertEqual(read(base), {name: name.encode() for name in base})
        release.verify.assert_called_once_with(self.root / "public", release.describe.return_value, proof)
        for extra in ("volume.gz", "snapshots", "etc/cells-secret-check"):
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, "unexpected"):
                read((*base, extra))
        with self.assertRaisesRegex(ValueError, "incomplete"):
            read(base[:-1])
        kernel = self.root / "vmlinux"
        kernel.rename(self.root / "kernel")
        kernel.symlink_to(self.root / "kernel")
        with self.assertRaisesRegex(ValueError, "regular boot asset"):
            read(base)
        kernel.unlink()
        (self.root / "kernel").rename(kernel)
        (self.root / "ubuntu.gz").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "boot hash mismatch"):
            read(base)

    @patch.object(prepare, "platform")
    @patch.object(prepare, "signed_assets")
    @patch.object(prepare, "build")
    @patch.object(prepare, "run")
    def test_lab_extras_are_separate_from_scratch_and_the_four_boot_hashes(self, run, build, signed, platform):
        platform.system.return_value = "Darwin"
        platform.machine.return_value = "arm64"
        checked = ("firecracker", "vmlinux", "ubuntu.gz", "initrd.gz")
        signed.return_value = {name: name.encode() for name in checked}
        self.file(prepare.HERE / "volumes.rs")
        self.file(prepare.HERE / "snapshots.rs")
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
        for features, mode in self.lifecycle_modes:
            volumes = mode.get("volumes", False)
            snapshots = mode.get("snapshots", False)
            secrets = mode.get("secrets", False)
            args = self.arguments(*("--with-" + name for name in features.split(",")))
            args.output = self.root / features
            with self.subTest(features=features), patch.object(prepare, "archive", wraps=prepare.archive) as archive:
                with patch.object(prepare.os, "getuid", return_value=501), patch("builtins.print"):
                    prepare.prepare(args)
                prepare.verify(args.output, **mode)
                self.assertEqual(build.call_args.kwargs["volumes"], volumes)
                self.assertEqual(build.call_args.kwargs["snapshots"], snapshots)
                self.assertEqual(build.call_args.kwargs["secrets"], secrets)
                self.assertEqual(build.call_args.args[2], signed.return_value["ubuntu.gz"])
                guest = archive.call_args_list[0].args[0]
                self.assertNotIn("assets/snapshots", guest)
                host = archive.call_args.args[0]
                marker = "etc/cells-secret-check"
                self.assertNotIn(marker, host)
                if secrets:
                    self.assertEqual(guest[marker], (False, b"verify-synthetic-v1\n"))
                else:
                    self.assertNotIn(marker, guest)
                self.assertEqual(host["assets/scratch.gz"], (False, b"empty.gz"))
                self.assertEqual("assets/volume.gz" in host, volumes)
                if volumes:
                    self.assertEqual(host["assets/volume.gz"], (False, b"volume.gz"))
                self.assertEqual("assets/snapshots" in host, snapshots)
                if snapshots:
                    self.assertEqual(host["assets/snapshots"], (False, b""))
                boot = prepare.ASSETS + "/"
                self.assertEqual(gzip.decompress(host[boot + "initrd.gz"][1]), prepare.archive(guest))
                self.assertEqual(host[boot + "ubuntu.gz"], (False, signed.return_value["ubuntu.gz"]))
                sums = "".join(hashlib.sha256(host[boot + name][1]).hexdigest()
                               + "  " + name + "\n" for name in checked)
                self.assertEqual(host[boot + "SHA256SUMS"], (False, sums.encode()))

        # Keep each lab's own receipt and swap just the two assembled archives.
        plain = self.root / "lifecycle/lab.cpio"
        checked_guest = self.root / "lifecycle,secrets/lab.cpio"
        original = plain.read_bytes()
        plain.write_bytes(checked_guest.read_bytes())
        checked_guest.write_bytes(original)
        for lab, secrets in ((plain.parent, False), (checked_guest.parent, True)):
            with self.subTest(secrets=secrets), self.assertRaisesRegex(ValueError, "rebuild"):
                prepare.verify(lab, secrets=secrets)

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
        self.file(prepare.HERE / "snapshots.rs")
        refused("rebuild", lifecycle=True, development=True)
        refused("rebuild", lifecycle=True, volumes=True)
        refused("rebuild", lifecycle=True, volumes=True, snapshots=True)
        refused("rebuild", lifecycle=True, secrets=True)
        self.record(secrets=True)
        refused("requires", secrets=True)
        refused("requires", secrets=True, lifecycle=True, development=True)
        refused("requires", secrets=True, lifecycle=True, volumes=True)
        refused("requires", secrets=True, lifecycle=True, volumes=True, snapshots=True)
        refused("network", secrets=True, lifecycle=True, forward=True)
        refused("rebuild", lifecycle=True)
        refused("rebuild")
        self.record(development=True)
        refused("requires", development=True)
        refused("network", development=True, lifecycle=True, forward=True)
        refused("rebuild", lifecycle=True, volumes=True)
        refused("rebuild", lifecycle=True)
        self.record(volumes=True)
        refused("requires", volumes=True)
        refused("requires", volumes=True, lifecycle=True, development=True)
        refused("network", volumes=True, lifecycle=True, forward=True)
        refused("rebuild", lifecycle=True, volumes=True, snapshots=True)
        refused("rebuild", lifecycle=True, development=True)
        refused("rebuild", lifecycle=True)
        refused("rebuild")
        self.record(volumes=True, snapshots=True)
        refused("requires", snapshots=True, lifecycle=True)
        refused("requires", snapshots=True, volumes=True)
        refused("requires", snapshots=True, volumes=True, lifecycle=True, development=True)
        refused("network", snapshots=True, volumes=True, lifecycle=True, forward=True)
        refused("rebuild", lifecycle=True, volumes=True)
        refused("rebuild", lifecycle=True, development=True)
        refused("rebuild", lifecycle=True)
        refused("rebuild")
        popen.assert_not_called()

    @patch.object(client, "exchange")
    @patch.object(client.subprocess, "Popen")
    def test_isolated_machines_use_the_lifecycle_runner(self, popen, exchange):
        self.file(prepare.HERE / "volumes.rs")
        self.file(prepare.HERE / "snapshots.rs")
        proc = popen.return_value.__enter__.return_value
        proc.wait.return_value = 0
        lab = self.lab.resolve()
        for features, mode in self.lifecycle_modes:
            with self.subTest(features=features):
                self.record(**mode)
                exchange.side_effect = ["ready", "finished"]
                with client.machine(self.lab, lifecycle=True, **mode) as host:
                    self.assertIs(host, proc)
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
