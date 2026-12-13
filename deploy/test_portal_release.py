"""Disposable keys only. Refuse substitutions even with a valid signature pair."""

import tempfile
import unittest
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization as ser
from portal_release import KEYS, describe, sign, verify


class PortalRelease(unittest.TestCase):
    def test_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            keys = Path(tmp)
            public = keys / "public"
            public.mkdir()
            for label, (cls, _) in KEYS.items():
                key = cls.generate()
                file = keys / (label + ".key")
                file.write_bytes(
                    key.private_bytes(
                        ser.Encoding.DER, ser.PrivateFormat.PKCS8, ser.NoEncryption()
                    )
                )
                file.chmod(0o600)
                (public / (label + ".pub")).write_bytes(
                    key.public_key().public_bytes(
                        ser.Encoding.DER, ser.PublicFormat.SubjectPublicKeyInfo
                    )
                )
            stage = keys / "stage"
            assets = stage / "dist" / "assets"
            assets.mkdir(parents=True)
            (stage / "cells-portal").write_bytes(b"test binary")
            (stage / "dist" / "work.html").write_text("test shell")
            (assets / "work.js").write_text("original")
            args = (
                stage,
                "ghcr.io/ncecere/bitop-cells-portal@sha256:" + "1" * 64,
                "2" * 40,
                "3" * 40,
            )
            expected = describe(*args)
            release = sign(keys, expected)
            verify(public, release, expected)
            for label in KEYS:
                bad = dict(release["signatures"], **{label: "AAAA"})
                with self.assertRaises(InvalidSignature):
                    verify(public, dict(release, signatures=bad), expected)
            with self.assertRaises(ValueError):
                verify(public, release, dict(expected, image=args[1][:-1] + "0"))
            (assets / "work.js").write_text("modified")
            with self.assertRaises(ValueError):
                verify(public, release, describe(*args))
            (assets / "other").symlink_to(stage / "cells-portal")
            with self.assertRaises(ValueError):
                describe(*args)


if __name__ == "__main__":
    unittest.main()
