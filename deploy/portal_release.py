#!/usr/bin/env python3
"""Detached Cells portal provenance. No network access or registry operations."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric import ed25519, mldsa

KEYS = {
    "ed25519": (ed25519.Ed25519PrivateKey, ed25519.Ed25519PublicKey),
    "ml-dsa-65": (mldsa.MLDSA65PrivateKey, mldsa.MLDSA65PublicKey),
}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def payload(manifest):
    return b"bitop-cells/portal/v1\0" + canonical(manifest)


def digest(path):
    with path.open("rb") as data:
        return hashlib.sha256(data.read()).hexdigest()


def describe(stage, image, web, core):
    if not re.fullmatch(
        r"ghcr\.io/ncecere/bitop-cells-portal@sha256:[0-9a-f]{64}", image
    ):
        raise ValueError("expected a pinned portal image")
    if not all(re.fullmatch("[0-9a-f]{40}", rev) for rev in (web, core)):
        raise ValueError("full Git commits required")
    if stage.is_symlink() or any(p.is_symlink() for p in stage.rglob("*")):
        raise ValueError("symlinks in release")
    dist = stage / "dist"
    if set(stage.iterdir()) != {dist, stage / "cells-portal"} or set(
        dist.iterdir()
    ) != {dist / "work.html", dist / "assets"}:
        raise ValueError("unexpected staging contents")
    files = [dist / "work.html", *sorted((dist / "assets").iterdir())]
    if len(files) < 2 or not all(p.is_file() for p in files):
        raise ValueError("invalid asset directory")
    assets = {p.relative_to(dist).as_posix(): digest(p) for p in files}
    return {
        "image": image,
        "platform": "linux/amd64",
        "commits": {"web": web, "core": core},
        "sha256": {
            "cells-portal": digest(stage / "cells-portal"),
            "dist": hashlib.sha256(canonical(assets)).hexdigest(),
        },
    }


def verify(public, release, expected):
    if set(release) != {"manifest", "signatures"} or set(release["signatures"]) != set(
        KEYS
    ):
        raise ValueError("both signatures required")
    if release["manifest"] != expected:
        raise ValueError("portal image, source or artifact mismatch")
    for label, (_, cls) in KEYS.items():
        key = ser.load_der_public_key((public / (label + ".pub")).read_bytes())
        if not isinstance(key, cls):
            raise ValueError("unexpected public key type")
        key.verify(
            base64.b64decode(release["signatures"][label], validate=True),
            payload(expected),
        )


def sign(keys, manifest):
    signatures = {}
    for label, (cls, _) in KEYS.items():
        path = keys / (label + ".key")
        mode = path.lstat().st_mode
        if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o600:
            raise ValueError("expected private key file with mode 0600")
        key = ser.load_der_private_key(path.read_bytes(), password=None)
        if not isinstance(key, cls):
            raise ValueError("unexpected private key type")
        signatures[label] = base64.b64encode(key.sign(payload(manifest))).decode(
            "ascii"
        )
    release = {"manifest": manifest, "signatures": signatures}
    verify(keys / "public", release, manifest)
    return release


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("image", "web", "core"):
        parser.add_argument("--" + arg, required=True)
    parser.add_argument("--stage", type=Path, required=True)
    parser.add_argument("--release", type=Path, required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--sign-with", type=Path)
    action.add_argument("--verify-with", type=Path)
    args = parser.parse_args()
    expected = describe(args.stage, args.image, args.web, args.core)
    if args.sign_with:
        data = sign(args.sign_with, expected)
        with args.release.open("xb") as f:
            f.write(canonical(data) + b"\n")
    else:
        verify(args.verify_with, json.loads(args.release.read_bytes()), expected)
    print(args.image)


if __name__ == "__main__":
    main()
