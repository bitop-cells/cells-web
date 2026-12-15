"""Build the offline project lab transport. Never mount a Cargo home."""
from hashlib import sha256
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess as sp
from tempfile import TemporaryDirectory

from firecracker.prepare import RUST

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
BUILD = r"""
export CARGO_NET_OFFLINE=true CARGO_HOME=/output/cargo CARGO_TARGET_DIR=/output/target
export RUSTFLAGS='-C target-feature=+crt-static -D warnings'
cargo build --frozen --target aarch64-unknown-linux-gnu --bin app-wire
cp /output/target/aarch64-unknown-linux-gnu/debug/app-wire /output/app-wire
strip /output/app-wire
readelf -h /output/app-wire | grep AArch64
readelf -ld /output/app-wire > /tmp/headers
if grep -E 'INTERP|NEEDED' /tmp/headers; then exit 1; fi
"""


def import_guest(docker, cleanup):
    """Use the worker's verified root filesystem, with no preinstalled database."""
    path = Path(os.environ["CELLS_TEST_APP_UBUNTU"])
    with path.open("rb") as archive:
        root = archive.read(30_028_293 + 1)
    if len(root) != 30_028_293 or sha256(root).hexdigest() != (
        "e77b6f10c2590cef872b33ee9f635a0e3fd1f57fb074c0e52b5c7f56147a0c86"
    ):
        raise ValueError("unexpected Ubuntu Base archive")
    image = sp.check_output([*docker, "import", "--platform=linux/amd64",
                             "--message", "app-test-" + secrets.token_hex(16), "-"],
                            input=root, timeout=60).decode("ascii").strip()
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        raise ValueError("unknown local fixture image")
    cleanup.callback(sp.run, [*docker, "image", "rm", image], check=True, timeout=30,
                     stdout=sp.DEVNULL)
    return image


def build(binary):
    registry = Path(os.environ["CELLS_TEST_APP_REGISTRY"]).resolve(strict=True)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("CELLS_", "DOCKER_", "BUILDKIT_", "BUILDX_"))}
    docker = ["docker", "--context", "desktop-linux"]
    endpoint = sp.check_output([*docker, "context", "inspect", "desktop-linux",
                                "--format", "{{.Endpoints.docker.Host}}"], env=env)
    if os.getuid() == 0 or not endpoint.startswith(b"unix:///"):
        raise ValueError("use a non-root account and a local Docker Desktop socket")
    with TemporaryDirectory(dir=binary.parent) as d:
        tmp = Path(d)
        source, output = tmp / "source", tmp / "output"
        for repo in ("cells-core", "cells-runtime"):
            shutil.copytree(ROOT / repo / "src", source / repo / "src")
            for name in ("Cargo.lock", "Cargo.toml"):
                shutil.copyfile(ROOT / repo / name, source / repo / name)
        src = source / "cells-runtime" / "src"
        lab = src / "bin" / "app-wire"
        lab.mkdir()
        shutil.copyfile(HERE / "transport.rs", lab / "main.rs")
        shutil.copyfile(HERE / "hub.rs", lab / "hub.rs")
        shutil.copyfile(src / "guest" / "project.rs", lab / "project.rs")
        for part in ("cache", "index", "src"):
            shutil.copytree(registry / part, output / "cargo/registry" / part)
        sp.run([*docker, "run", "--rm", "--platform=linux/arm64", "--pull=never",
                "--network=none", "--read-only", "--cap-drop=ALL",
                "--security-opt=no-new-privileges", "--pids-limit=128",
                "--tmpfs=/tmp:rw,nosuid,nodev,exec,mode=1777,size=768m",
                "--user", f"{os.getuid()}:{os.getgid()}", "-v", f"{source}:/build:ro",
                "-v", f"{output}:/output", "-w", "/build/cells-runtime",
                RUST, "sh", "-ec", BUILD], check=True, env=env, timeout=600)
        with binary.open("xb") as target:
            target.write((output / "app-wire").read_bytes())
        binary.chmod(0o555)
