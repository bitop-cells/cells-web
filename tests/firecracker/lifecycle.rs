//! Diskless ARM test host only. Production managed::dispatch runs unchanged,
//! including admission, serial quiescence, boot records and cleanup. This
//! process replaces the systemd unit service and supplies fixed guest tools.
use super::*;
use nix::{
    fcntl::{FallocateFlags, fallocate},
    sys::{stat::Mode, statvfs::statvfs},
    unistd::mkfifo,
};
use sha2::{Digest, Sha256};
use std::{
    io::{BufRead, BufReader},
    os::unix::fs::{MetadataExt, OpenOptionsExt},
    os::unix::net::UnixListener,
    process::Child,
    sync::atomic::{AtomicBool, Ordering},
};

const SOCKET: &str = "/run/bitop-cells-vm.sock";
fn valid(id: &str) -> bool {
    id.len() == 34
        && id.starts_with("c-")
        && id[2..]
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
}

fn staging(s: &str, file: &str) -> io::Result<()> {
    let path = Path::new(s);
    let dir = path
        .parent()
        .ok_or_else(|| io::Error::other("missing staging path"))?;
    let id = dir
        .file_name()
        .and_then(|d| d.to_str())
        .and_then(|d| d.strip_prefix("new-"))
        .unwrap_or("");
    require(
        valid(id)
            && dir.parent() == Some(Path::new(STORE))
            && dir.canonicalize()? == dir
            && dir.join(file) == path
            && fs::read_to_string(dir.join("id"))? == id,
        "unexpected stage",
    )
}

fn available() -> io::Result<()> {
    let info = statvfs(Path::new(STORE))?;
    println!("{}", info.blocks_available() * info.fragment_size());
    Ok(())
}
fn hashes() -> io::Result<()> {
    require(
        std::env::current_dir()? == Path::new(ASSETS),
        "wrong checksum directory",
    )?;
    let mut data = String::new();
    for name in ["firecracker", "vmlinux", "ubuntu.gz", "initrd.gz"] {
        let mut digest = Sha256::new();
        let mut file = fs::File::open(name)?;
        let mut chunk = [0; 65536];
        loop {
            let count = file.read(&mut chunk)?;
            if count == 0 {
                break;
            }
            digest.update(&chunk[..count]);
        }
        data += &format!("{:x}  {name}\n", digest.finalize());
    }
    require(
        data == fs::read_to_string("SHA256SUMS")?,
        "wrong test assets",
    )
}
fn disk_file(path: &str) -> io::Result<fs::File> {
    use nix::fcntl::OFlag;
    staging(path, "scratch.ext4")?;
    let disk = fs::OpenOptions::new()
        .write(true)
        .custom_flags((OFlag::O_NOFOLLOW | OFlag::O_NONBLOCK).bits())
        .open(path)?;
    let meta = disk.metadata()?;
    require(
        meta.is_file()
            && meta.nlink() == 1
            && meta.uid() == 65534
            && meta.gid() == 65534
            && meta.len() == 1 << 30,
        "unexpected disk",
    )?;
    Ok(disk)
}

fn make_disk(path: &str) -> io::Result<()> {
    let disk = disk_file(path)?;
    disk.set_len(0)?;
    let success = Command::new("/bin/gzip")
        .args(["-dc", "/assets/scratch.gz"])
        .stdout(disk.try_clone()?)
        .status()?;
    require(
        success.success() && disk.metadata()?.len() == 1 << 30,
        "guest disk creation failed",
    )
}

// A recorded, unreaped Firecracker child pins its PID. A zombie can
// neither write to the disk nor keep a service alive.
fn unit(property: &str, unit: &str) -> io::Result<()> {
    let id = unit
        .strip_prefix("bitop-cell-")
        .and_then(|s| s.strip_suffix(".service"))
        .unwrap_or("");
    require(valid(id), "unexpected unit name")?;
    let live = if Path::new(STATS).try_exists()? {
        let (parent, pid, recorded): (u32, u32, String) =
            serde_json::from_slice(&fs::read(STATS)?)?;
        let state = fs::read_to_string(format!("/proc/{pid}/stat"))?;
        let fields = state
            .rsplit_once(") ")
            .ok_or_else(|| io::Error::other("bad proc stat"))?
            .1
            .split_whitespace()
            .collect::<Vec<_>>();
        require(
            recorded == id
                && fields.len() > 1
                && fields[1] == parent.to_string()
                && status_number(&fs::read_to_string("/proc/self/status")?, "PPid:", "")?
                    == u64::from(parent),
            "wrong service owner",
        )?;
        !matches!(fields[0], "X" | "Z" | "x")
    } else {
        false
    };
    if live {
        return show(Some(property), unit);
    }
    require(property == "LoadState", "unexpected absent property")?;
    println!("not-found");
    Ok(())
}

#[derive(Default)]
struct Unit(Option<Child>);
impl Drop for Unit {
    fn drop(&mut self) {
        if let Some(mut child) = self.0.take() {
            let _ = child.kill();
            let _ = child.wait();
        }
    }
}
impl Unit {
    fn start(&mut self, mut peer: UnixStream) -> io::Result<()> {
        peer.set_read_timeout(Some(Duration::from_secs(1)))?;
        let mut line = String::new();
        BufReader::new((&peer).take(129)).read_line(&mut line)?;
        let parts = line.split_whitespace().collect::<Vec<_>>();
        let [id, verb, "1", "768", "1073741824", seconds] = parts.as_slice() else {
            return Err(io::Error::other("unexpected VM service request"));
        };
        require(
            valid(id)
                && self.0.is_none()
                && seconds.parse::<u64>().is_ok_and(|s| (3..=300).contains(&s)),
            "wrong VM service limits",
        )?;
        let dir = Path::new(STORE).join(id);
        let config: Value = serde_json::from_slice(&fs::read(dir.join("config.json"))?)?;
        let record: Value = serde_json::from_slice(&fs::read(dir.join("record.json"))?)?;
        require(
            dir.canonicalize()? == dir
                && config.get("network-interfaces").is_none()
                && record["id"] == *id
                && record["spec"]["network"] == "none"
                && record["expires_at"]
                    .as_u64()
                    .is_some_and(|end| end > now().unwrap_or(u64::MAX))
                && (matches!(record["generation"].as_u64(), Some(1 | 2))
                    || (cfg!(feature = "volumes") && record["generation"] == 3)),
            "invalid isolated VM",
        )?;
        #[cfg(feature = "volumes")]
        let config_path = volumes::configuration(id, verb, &record, config)?;
        #[cfg(not(feature = "volumes"))]
        let config_path = {
            require(*verb == "start", "unexpected launch type")?;
            "config.json"
        };
        let input = fs::OpenOptions::new()
            .read(true)
            .write(true)
            .open(dir.join("serial.in"))?;
        let output = fs::OpenOptions::new()
            .write(true)
            .open(dir.join("serial.out"))?;
        let child = Command::new(Path::new(ASSETS).join("firecracker"))
            .args(["--no-api", "--level", "Error", "--config-file", config_path])
            .current_dir(&dir)
            .stdin(input)
            .stdout(output)
            .spawn()?;
        let pid = child.id();
        self.0 = Some(child);
        fs::File::create_new(STATS)?.write_all(&serde_json::to_vec(&(
            std::process::id(),
            pid,
            id,
        ))?)?;
        peer.write_all(b"ok\n")
    }

    fn route(&mut self, listener: &UnixListener, cmd: &[&str]) -> io::Result<Value> {
        let base = Path::new(STORE);
        match cmd {
            ["run", name, flags @ ..] => {
                let spec = Launch::parse(
                    name,
                    flags
                        .strip_suffix(&["--arch", "arm64"])
                        .ok_or_else(|| io::Error::other("expected ARM placement"))?,
                )
                .map_err(io::Error::other)?;
                require(
                    spec.image == "ubuntu:24.04"
                        && spec.network == "none"
                        && spec.resources.vcpu == 1
                        && spec.resources.memory_mib == 512
                        && spec.resources.scratch_gib == 1
                        && (spec.lease_seconds == 300
                            || cfg!(feature = "volumes") && spec.lease_seconds == 30)
                        && self.0.is_none(),
                    "unexpected launch",
                )?;
            }
            [
                "status" | "stop" | "start" | "delete" | "get" | "put" | "exec",
                reference,
                ..,
            ] if valid(reference.split('@').next().unwrap_or("")) => (),
            ["list"] => (),
            #[cfg(feature = "secrets")]
            ["secret-check-v1", "ready" | "verify", _, _, _, _] => (),
            #[cfg(feature = "snapshots")]
            ["snapshot-v1", "status" | "save" | "delete", ..] => (),
            #[cfg(feature = "snapshots")]
            ["snapshot-v1", "launch", ..] if self.0.is_none() => (),
            #[cfg(feature = "volumes")]
            ["reconcile"] => (),
            #[cfg(feature = "volumes")]
            ["volume-v1", "status" | "attach" | "detach", ..] => (),
            #[cfg(feature = "volumes")]
            ["snapshot", id, "reserved"] if valid(id) => (),
            _ => return Err(io::Error::other("unexpected lifecycle command")),
        }
        let launches = matches!(cmd[0], "run" | "start")
            || (cfg!(feature = "snapshots") && matches!(cmd, ["snapshot-v1", "launch", ..]));
        let result = if launches {
            let done = AtomicBool::new(false);
            thread::scope(|scope| -> io::Result<_> {
                let service = scope.spawn(|| -> io::Result<()> {
                    let until = Instant::now() + Duration::from_secs(20);
                    while !done.load(Ordering::Acquire) {
                        match listener.accept() {
                            Ok((peer, _)) => return self.start(peer),
                            Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
                                require(Instant::now() < until, "VM service wait")?;
                                thread::sleep(Duration::from_millis(10));
                            }
                            Err(e) => return Err(e),
                        }
                    }
                    Ok(())
                });
                let v = managed::dispatch(base, cmd);
                done.store(true, Ordering::Release);
                service
                    .join()
                    .map_err(|_| io::Error::other("VM service thread"))??;
                Ok(v)
            })?
        } else {
            managed::dispatch(base, cmd)
        };
        match result {
            Ok(v) => {
                if cmd[0] == "stop" {
                    let id = v["id"]
                        .as_str()
                        .filter(|s| valid(s))
                        .ok_or_else(|| io::Error::other("missing stop id"))?;
                    let dir = base.join(id);
                    let serial = fs::read_to_string(dir.join("serial.out"))?;
                    // A partial volume shutdown can be retried. Only the
                    // final halt after the busy indication can certify it.
                    let clean_halt = match serial.rsplit_once("CELLS_DISK_BUSY") {
                        None => true,
                        Some((_, last)) => {
                            cfg!(feature = "volumes")
                                && last.split_once("CELLS_VOLUME_UNMOUNTED").is_some_and(
                                    |(_, after)| after.lines().any(|l| l == "CELLS_HALTED"),
                                )
                        }
                    };
                    let child = self
                        .0
                        .as_mut()
                        .ok_or_else(|| io::Error::other("missing owned child"))?;
                    require(
                        child.try_wait()?.is_some_and(|s| s.success())
                            && v["state"] == "stopped"
                            && dir.join("scratch.ext4").metadata()?.len() == 1 << 30
                            && clean_halt,
                        "failed VM halt",
                    )?;
                    self.0 = None;
                    fs::remove_file(STATS)?;
                    #[cfg(feature = "secrets")]
                    {
                        // The verifier has halted. Examine the raw disk before
                        // the supervisor removes it, including unused blocks.
                        no_canary(&dir.join("scratch.ext4"))?;
                        no_canary(&dir.join("serial.out"))?;
                        eprintln!(
                            "Verified synthetic marker absent from scratch and serial output"
                        );
                    }
                }
                if cmd[0] == "delete" {
                    require(
                        self.0.is_none()
                            && !base.join(cmd[1].split('@').next().unwrap()).try_exists()?
                            && !Path::new(STATS).try_exists()?,
                        "surviving VM allocation",
                    )?;
                }
                Ok(v)
            }
            Err(e) => {
                // Messages from arbitrary guest commands never reach the console.
                eprintln!("Lifecycle fixture rejected {} ({:?})", cmd[0], e.kind());
                Ok(json!({"error":"supervisor refused action"}))
            }
        }
    }
}

#[cfg(feature = "secrets")]
fn no_canary(path: &Path) -> io::Result<()> {
    use base64::{Engine, engine::general_purpose::STANDARD};
    let marker = b"V48.ephem://";
    let encoded = STANDARD.encode(marker);
    // Preserve complete three-byte blocks at either nonzero frame offset.
    let shifted_one = STANDARD.encode(&marker[1..10]);
    let shifted_two = STANDARD.encode(&marker[2..11]);
    let hex = marker
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect::<String>();
    let upper = hex.to_ascii_uppercase();
    let mut file = fs::File::open(path)?;
    let mut buf = vec![0u8; (1 << 20) + 24];
    let mut carry = 0;
    loop {
        let n = file.read(&mut buf[carry..])?;
        if n == 0 {
            return Ok(());
        }
        let data = &buf[..n + carry];
        for (i, b) in data.iter().enumerate() {
            if matches!(b, b'V' | b'5' | b'N' | b'O') {
                for prefix in [
                    &marker[..],
                    encoded.as_bytes(),
                    shifted_one.as_bytes(),
                    shifted_two.as_bytes(),
                    hex.as_bytes(),
                    upper.as_bytes(),
                ] {
                    require(
                        !data[i..].starts_with(prefix),
                        "unexpected test data persisted",
                    )?;
                }
            }
        }
        let end = data.len();
        carry = end.min(23);
        buf.copy_within(end - carry..end, 0);
    }
}

fn serve() -> io::Result<()> {
    let mut unit = Unit::default();
    let listener = UnixListener::bind(SOCKET)?;
    listener.set_nonblocking(true)?;
    fs::create_dir(Path::new(STORE).join("snapshots"))?;
    #[cfg(feature = "secrets")]
    managed::provision_secret_check(
        Path::new(STORE),
        cells_core::secret::Policy {
            version: 1,
            owner: "compute-owner".into(),
            runner: "compute-one".into(),
            host: "worker".into(),
            workload: cells_core::secret::WORKLOAD.into(),
        },
    )?;
    #[cfg(feature = "volumes")]
    let mut reservation = volumes::provision()?;
    #[cfg(feature = "snapshots")]
    snapshots::provision()?;
    send(json!("ready"))?;
    loop {
        let message = receive_bounded(66 * 1024)?;
        let cmd = args(&message);
        #[cfg(feature = "snapshots")]
        if cmd == ["fixture-snapshot-probe"] && unit.0.is_none() {
            send(snapshots::probe(&listener)?)?;
            continue;
        }
        #[cfg(feature = "volumes")]
        if let ["fixture-power-loss", target] = cmd.as_slice() {
            reservation.interrupt(&mut unit.0, target)?;
            send(json!({"lost": true}))?;
            continue;
        }
        if cmd == ["exit"] {
            require(
                unit.0.is_none() && managed::dispatch(Path::new(STORE), &["list"])? == json!([]),
                "live allocation at teardown",
            )?;
            #[cfg(feature = "snapshots")]
            snapshots::teardown()?;
            #[cfg(feature = "volumes")]
            reservation.remove()?;
            return send(json!("finished"));
        }
        send(unit.route(&listener, &cmd)?)?;
    }
}

pub(super) fn main(argv: &[&str]) -> io::Result<()> {
    match argv {
        [HOST] => serve(),
        [SYSTEMCTL, "show", "-p", property, "--value", name] => unit(property, name),
        ["/usr/bin/df", "--output=avail", "-B1", STORE] => available(),
        ["/usr/bin/sha256sum", "--check", "--status", "SHA256SUMS"] => hashes(),
        ["/usr/sbin/mkfs.ext4", "-q", "-F", "-m", "0", path] => make_disk(path),
        ["/usr/bin/fallocate", "--length", "1073741824", path] => {
            let disk = disk_file(path)?;
            fallocate(&disk, FallocateFlags::empty(), 0, 1 << 30)?;
            Ok(())
        }
        ["/usr/bin/mkfifo", path] => {
            staging(path, "serial.in")?;
            mkfifo(Path::new(path), Mode::from_bits_truncate(0o600))?;
            Ok(())
        }
        _ => Err(io::Error::other("invalid fixture command")),
    }
}
