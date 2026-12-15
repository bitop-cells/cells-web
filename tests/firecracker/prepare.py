"""Prepare an offline ARM64 Firecracker terminal test on Apple silicon."""
import argparse
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
RUST = "rust@sha256:4cd829461bd5c4d511c32e269da9cb8929223b666519d8004e35fc8d1d771ab7"
# Debian trixie-curl, pinned to the linux/arm64 manifest.
CURL = "docker.io/library/buildpack-deps@sha256:4c90bdf326e8230cfe469129d1ff3bfabefb2200ddfc6ab17358b8a06921ffe0"
ASSETS = "opt/bitop-cells/arm64"
SECRET_CHECK = "etc/cells-secret-check"
SECRET_CHECK_BYTES = b"verify-synthetic-v1\n"


def development_recipe():
    path = ROOT / "cells-runtime/managed/development/build.py"
    spec = importlib.util.spec_from_file_location("development_build", path)
    recipe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(recipe)
    return recipe


def sources(development=False, *, volumes=False, snapshots=False, secrets=False):
    """Identify the fixture and the exact sibling sources it builds."""
    if secrets and (development or volumes or snapshots):
        raise ValueError("secrets mode requires isolated lifecycle")
    paths = [HERE / name for name in ("init", "host.rs", "lifecycle.rs", "runner.m", "prepare.py")]
    if volumes:
        if development:
            raise ValueError("cannot combine development and volumes")
        paths.append(HERE / "volumes.rs")
    if snapshots:
        if not volumes:
            raise ValueError("snapshot mode requires volumes")
        paths.append(HERE / "snapshots.rs")
    paths.append(ROOT / "cells-runtime/managed/init")
    for name in ("cells-core", "cells-runtime"):
        repo = ROOT / name
        paths.extend([repo / "Cargo.toml", repo / "Cargo.lock"])
        paths.extend(p for p in (repo / "src").rglob("*") if p.is_file())
    hashes = {str(p.relative_to(ROOT)): digest(p) for p in paths}
    if secrets:
        # The secrets check shares lifecycle.rs, so bind its guest marker explicitly.
        hashes[SECRET_CHECK] = hashlib.sha256(SECRET_CHECK_BYTES).hexdigest()
    if development:
        recipe = development_recipe()
        for name, value in recipe.RECIPE.items():
            path = Path(recipe.__file__).with_name(name)
            hashes[str(path.relative_to(ROOT))] = value
        hashes["development/scratch.ext4.gz"] = recipe.SCRATCH[1]
    return hashes


def digest(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("expected a regular input")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fingerprint(out, expected=None, *, development=False, volumes=False, snapshots=False, secrets=False):
    """Detect stale local builds. The local fixture directory itself must be trusted."""
    current = sources(development, volumes=volumes, snapshots=snapshots, secrets=secrets)
    if expected is not None and current != expected:
        raise ValueError("sources changed during the Firecracker build")
    return {**current, **{name: digest(out / name)
                          for name in ("runner", "boot/vmlinux", "lab.cpio")}}


def verify(out, *, development=False, volumes=False, snapshots=False, secrets=False):
    info = out.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("the disposable lab must be private to this user")
    receipt = out / "checksums.json"
    if (not stat.S_ISREG(receipt.lstat().st_mode)
            or json.loads(receipt.read_bytes()) != fingerprint(
                out, development=development, volumes=volumes, snapshots=snapshots, secrets=secrets)):
        raise ValueError("rebuild the Firecracker lab for these sources")


def run(*argv, **opts):
    return subprocess.run(argv, check=True, stdout=subprocess.PIPE, **opts).stdout


def signed_assets(stage, receipt, public, boot):
    """Verify both signatures, the stage and each actual input before unpacking."""
    module = importlib.util.spec_from_file_location(
        "arm_release", ROOT / "cells-agent/deploy/arm64/release.py")
    release = importlib.util.module_from_spec(module)
    module.loader.exec_module(release)
    proof = json.loads(receipt.read_bytes())
    manifest = release.describe(stage, **proof["manifest"]["commits"])
    release.verify(public, manifest, proof)
    hashes = (stage / "boot.sha256").read_bytes()
    if hashlib.sha256(hashes).hexdigest() != manifest["sha256"]["boot.sha256"]:
        raise ValueError("boot manifest changed")
    data = {}
    for line in hashes.decode("ascii").splitlines():
        digest, name = line.split()
        if name not in {"firecracker", "vmlinux", "initrd.gz", "ubuntu.gz"} or name in data:
            raise ValueError("unexpected or duplicate boot asset")
        path = boot / name
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("expected a regular boot asset")
        data[name] = path.read_bytes()
        if hashlib.sha256(data[name]).hexdigest() != digest:
            raise ValueError("boot hash mismatch for " + name)
    if len(data) != 4:
        raise ValueError("incomplete boot manifest")
    return data


def archive(files):
    """Linux newc, only fixed paths and regular files. Normalize owner and time."""
    out = bytearray()
    def member(mode, path, data=b""):
        name = path.encode("ascii") + b"\0"
        fields = (len(out) // 4 + 1, mode, 0, 0, 2 if stat.S_ISDIR(mode) else 1,
                  0, len(data), 0, 1, 0, 0, len(name), 0)
        out.extend(b"070701" + b"".join(b"%08x" % n for n in fields))
        for part in (name, data):
            out.extend(part)
            out.extend(bytes(-len(out) % 4))
    dirs = {"bin", "dev", "proc", "sys", "tmp", "etc", "work"}
    for name in files:
        if (not name or name in (".", "TRAILER!!!") or "\0" in name
                or Path(name).is_absolute() or ".." in Path(name).parts
                or str(Path(name)) != name):
            raise ValueError("invalid initramfs path")
        dirs.update(str(parent) for parent in Path(name).parents if parent != Path("."))
    if dirs.intersection(files):
        raise ValueError("initramfs path is both file and directory")
    for directory in sorted(dirs):
        member(0o40755, directory)
    for path, (executable, data) in sorted(files.items()):
        member(0o100755 if executable else 0o100444, path, data)
    member(0, "TRAILER!!!")
    out.extend(bytes(-len(out) % 512))
    return bytes(out)


BUILD = r"""
export CARGO_NET_OFFLINE=true CARGO_HOME=/output/cargo CARGO_TARGET_DIR=/output/target
export RUSTFLAGS='-C target-feature=+crt-static -D warnings'
cargo build --frozen --release --target aarch64-unknown-linux-gnu --bin cells-guest --bin host
for name in cells-guest host; do
    cp /output/target/aarch64-unknown-linux-gnu/release/$name /output/$name
    readelf -h /output/$name | grep AArch64
    readelf -ld /output/$name > /tmp/headers
    if grep -E 'INTERP|NEEDED' /tmp/headers; then exit 1; fi
done
# Format regular files with the signed Ubuntu tools. No device or mount access.
cd /tmp
tar --no-same-owner -xzf /ubuntu.gz usr/sbin/mke2fs usr/lib/aarch64-linux-gnu etc/mke2fs.conf
lib=/tmp/usr/lib/aarch64-linux-gnu
format_disk() {
    MKE2FS_CONFIG=/tmp/etc/mke2fs.conf "$lib/ld-linux-aarch64.so.1" --library-path "$lib" \
        /tmp/usr/sbin/mke2fs -q -t ext4 -F -m 0 "/tmp/$1.ext4" "$2"
    gzip -1c "/tmp/$1.ext4" > "/output/$1.gz"
}
format_disk empty 1G
"""


def curl_assets(docker, env):
    """Stage only curl and its shared objects for the optional private VM test."""
    # The lab replaces the worker's namespace entry but must preserve curl flags.
    worker = (ROOT / "cells-runtime/src/pilot/managed.rs").read_text()
    args = worker.split('"/usr/bin/curl",', 1)[1].split("])", 1)[0]
    flags = re.findall(r'"([^"]+)"', args.replace("{port}", "3001"))
    host = (HERE / "host.rs").read_text().split('Command::new("/usr/bin/curl")', 1)[1]
    if not flags or flags != re.findall(r'"([^"]+)"', host.split("])", 1)[0]):
        raise ValueError("the test must match the managed worker curl arguments")
    script = r"""
        set -eu
        libs=$(ldd /usr/bin/curl | awk '{for(i=1;i<=NF;i++) if ($i ~ /^\//) print substr($i,2)}')
        cd /
        tar -chf - usr/bin/curl $libs
    """
    blob = run(*docker, "run", "--rm", "--platform=linux/arm64", "--pull=never",
               "--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
               "--user=65534:65534", "--pids-limit=32", CURL, "sh", "-ec", script, env=env, timeout=30)
    files = {}
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:") as package:
        for item in package:
            if (not item.isfile() or not 0 < item.size <= 16 << 20 or item.name in files
                    or not re.fullmatch(r"usr/bin/curl|lib/(?:aarch64-linux-gnu/)?[a-zA-Z0-9_.+-]+\.so[.0-9]*", item.name)):
                raise ValueError("unexpected curl dependency")
            files[item.name] = (True, package.extractfile(item).read())
    if "usr/bin/curl" not in files or "lib/ld-linux-aarch64.so.1" not in files:
        raise ValueError("curl executable or loader unavailable")
    return files


def build(tmp, registry, ubuntu, forward, previews=False, member=False, insights=False,
          lifecycle=False, volumes=False, snapshots=False, *, secrets=False):
    isolated = lifecycle and not (forward or previews or member or insights)
    if secrets and (not isolated or volumes or snapshots):
        raise ValueError("secrets mode requires isolated lifecycle")
    if snapshots and (not isolated or not volumes):
        raise ValueError("snapshot mode requires isolated lifecycle and volumes")
    source, output = tmp / "source", tmp / "output"
    for repo in ("cells-core", "cells-runtime"):
        shutil.copytree(ROOT / repo / "src", source / repo / "src")
        for path in ("Cargo.lock", "Cargo.toml"):
            shutil.copyfile(ROOT / repo / path, source / repo / path)
    src = source / "cells-runtime/src"
    # Expose the real config builder only in the test copy.
    with (src / "pilot/managed.rs").open("a") as f:
        f.write("\npub fn fixture_config(base:&Path,id:&str)->Result<Value>{Ok(load(base,id)?.config())}\n")
    shutil.copyfile(HERE / "host.rs", src / "bin/host.rs")
    if lifecycle:
        (src / "bin/host").mkdir(exist_ok=True)
        shutil.copyfile(HERE / "lifecycle.rs", src / "bin/host/lifecycle.rs")
        if volumes:
            shutil.copyfile(HERE / "volumes.rs", src / "bin/host/volumes.rs")
        if snapshots:
            shutil.copyfile(HERE / "snapshots.rs", src / "bin/host/snapshots.rs")
    # A registry cache is sufficient. Never mount $HOME or Cargo credentials.
    for part in ("cache", "index", "src"):
        shutil.copytree(registry / part, output / "cargo/registry" / part)
    (tmp / "ubuntu.gz").write_bytes(ubuntu)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CELLS_", "DOCKER_", "BUILDKIT_", "BUILDX_"))}
    docker = ["docker", "--context", "desktop-linux"]
    endpoint = run(*docker, "context", "inspect", "desktop-linux",
                   "--format", "{{.Endpoints.docker.Host}}", env=env)
    if not endpoint.startswith(b"unix:///"):
        raise ValueError("local Docker Desktop socket required")
    http = curl_assets(docker, env) if forward else {}
    flags = {"previews": previews, "member": member, "insights": insights,
             "lifecycle": lifecycle, "volumes": volumes, "snapshots": snapshots, "secrets": secrets}
    features = ",".join(name for name, enabled in flags.items() if enabled)
    script = BUILD
    if features:
        script = script.replace("--bin cells-guest", f"--features {features} --bin cells-guest")
    if volumes:
        script += "format_disk volume 64M\n"
    run(*docker, "run", "--rm", "--platform=linux/arm64", "--pull=never",
        "--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
        "--pids-limit=128", "--tmpfs=/tmp:rw,nosuid,nodev,exec,mode=1777,size=1536m",
        "--user", f"{os.getuid()}:{os.getgid()}", "-v", f"{source}:/build:ro",
        "-v", f"{tmp}/ubuntu.gz:/ubuntu.gz:ro", "-v", f"{output}:/output",
        "-w", "/build/cells-runtime", RUST, "sh", "-ec", script, env=env, timeout=600)
    return output, http


def isolated_lifecycle(args):
    return (args.with_lifecycle and not args.with_forward and not args.with_previews
            and not args.with_insights and not args.with_member)


def development_mode(args):
    if args.development is None:
        return False
    if (args.with_volumes or getattr(args, "with_snapshots", False)
            or getattr(args, "with_secrets", False) or not isolated_lifecycle(args)):
        raise ValueError("use --development with --with-lifecycle only")
    return True


def volumes_mode(args):
    if not args.with_volumes:
        return False
    if (args.development is not None or getattr(args, "with_secrets", False)
            or not isolated_lifecycle(args)):
        raise ValueError("use --with-volumes with --with-lifecycle only")
    return True


def snapshots_mode(args):
    if not getattr(args, "with_snapshots", False):
        return False
    if (args.development is not None or not args.with_volumes
            or getattr(args, "with_secrets", False) or not isolated_lifecycle(args)):
        raise ValueError("use --with-snapshots with --with-lifecycle and --with-volumes only")
    return True


def secrets_mode(args):
    if not getattr(args, "with_secrets", False):
        return False
    if (args.development is not None or args.with_volumes or getattr(args, "with_snapshots", False)
            or not isolated_lifecycle(args)):
        raise ValueError("use --with-secrets with --with-lifecycle only")
    return True


def prepare(args):
    if platform.system() != "Darwin" or platform.machine() != "arm64" or not os.getuid():
        raise ValueError("use a non-root account on Apple silicon")
    secrets = secrets_mode(args)
    snapshots = snapshots_mode(args)
    development = development_mode(args)
    volumes = volumes_mode(args)
    start = sources(development, volumes=volumes, snapshots=snapshots, secrets=secrets)
    inputs = signed_assets(args.stage, args.receipt, args.public, args.boot)
    # The signed Ubuntu drive stays unchanged. The development fixture
    # initializes a fresh private work disk from its own verified bytes.
    if development:
        scratch = development_recipe().verified(args.development, inputs["ubuntu.gz"])
        if hashlib.sha256(scratch).hexdigest() != start["development/scratch.ext4.gz"]:
            raise ValueError("development recipe changed")
        print("Isolated scratch image SHA-256", start["development/scratch.ext4.gz"])
    out = args.output.resolve()
    out.mkdir(mode=0o700)
    (out / "boot").mkdir()
    (out / "boot/vmlinux").write_bytes(inputs["vmlinux"])
    with tempfile.TemporaryDirectory(dir=out) as temp:
        tmp = Path(temp)
        binary, http = build(tmp, args.registry, inputs["ubuntu.gz"], args.with_forward,
                             args.with_previews, args.with_member, args.with_insights,
                             args.with_lifecycle, volumes=volumes, snapshots=snapshots, secrets=secrets)
        guest = {}
        for name in ("bin/busybox", "bin/vsock.ko", "bin/vmw_vsock_virtio_transport_common.ko",
                     "bin/vmw_vsock_virtio_transport.ko", "etc/ssl/certs/ca-certificates.crt"):
            blob = run("/usr/bin/tar", "-xOzf", "-", name, input=inputs["initrd.gz"])
            if not blob:
                raise ValueError("empty guest dependency")
            guest[name] = (name == "bin/busybox", blob)
        guest["init"] = (True, (ROOT / "cells-runtime/managed/init").read_bytes())
        guest["bin/cells-guest"] = (True, (binary / "cells-guest").read_bytes())
        if secrets:
            guest[SECRET_CHECK] = (False, SECRET_CHECK_BYTES)
        initrd = gzip.compress(archive(guest), mtime=0)
        host = {
            **http,
            "bin/busybox": guest["bin/busybox"],
            "init": (True, (HERE / "init").read_bytes()),
            "assets/host": (True, (binary / "host").read_bytes()),
            "assets/scratch.gz": (False, scratch if development else (binary / "empty.gz").read_bytes()),
            ASSETS + "/initrd.gz": (False, initrd),
        }
        if volumes:
            host["assets/volume.gz"] = (False, (binary / "volume.gz").read_bytes())
        if snapshots:
            host["assets/snapshots"] = (False, b"")
        for asset in ("firecracker", "vmlinux", "ubuntu.gz"):
            host[ASSETS + "/" + asset] = (asset == "firecracker", inputs[asset])
        if args.with_lifecycle:
            checked = ("firecracker", "vmlinux", "ubuntu.gz", "initrd.gz")
            hashes = "".join(hashlib.sha256(host[ASSETS + "/" + name][1]).hexdigest()
                             + "  " + name + "\n" for name in checked)
            host[ASSETS + "/SHA256SUMS"] = (False, hashes.encode("ascii"))
        (out / "lab.cpio").write_bytes(archive(host))
        entitlements = tmp / "entitlements.plist"
        entitlements.write_bytes(plistlib.dumps({"com.apple.security.virtualization": True}))
        run("clang", "-fobjc-arc", "-fblocks", "-Wall", "-Werror", "-framework", "Foundation",
            "-framework", "Virtualization", HERE / "runner.m", "-o", out / "runner")
        run("codesign", "--force", "--sign", "-", "--entitlements", entitlements, out / "runner")
        built = fingerprint(out, expected=start, development=development, volumes=volumes,
                            snapshots=snapshots, secrets=secrets)
        (out / "checksums.json").write_text(json.dumps(built, sort_keys=True))
        print("Verified both signatures and four base hashes. Test guest SHA-256",
              hashlib.sha256(guest["bin/cells-guest"][1]).hexdigest())
        print("Test initrd SHA-256", hashlib.sha256(initrd).hexdigest())


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--development", type=Path, help="verified offline development image directory")
    parser.add_argument("--with-previews", action="store_true", help="enable one-use loopback reads in the guest and supervisor")
    parser.add_argument("--with-member", action="store_true", help="enable time-limited member PTY and file access")
    parser.add_argument("--with-insights", action="store_true", help="enable bounded VM resource measurements")
    parser.add_argument("--with-lifecycle", action="store_true", help="exercise approved transitions with ARM admission")
    parser.add_argument("--with-secrets", action="store_true",
                        help="exercise the synthetic guest secret check with --with-lifecycle only")
    parser.add_argument("--with-volumes", action="store_true", help="add a 64 MiB ext4 disk to the isolated lifecycle lab")
    parser.add_argument("--with-snapshots", action="store_true",
                        help="exercise snapshots with --with-lifecycle and --with-volumes only")
    parser.add_argument("--with-forward", action="store_true", help="include pinned ARM64 curl in the test host")
    for option in ("stage", "receipt", "public", "boot", "registry", "output"):
        parser.add_argument("--" + option, type=Path, required=True)
    return parser.parse_args(argv)


if __name__ == "__main__":
    os.umask(0o077)
    prepare(parse_args())
