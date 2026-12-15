// Test-only supervisor on an isolated Linux KVM host. All state lives in
// that host's initramfs. No daemon or listener reaches the developer machine.
use cells_core::compute::Launch;
use cells_runtime::managed;
use rustix::process::getuid;
use serde_json::{Value, json};
use std::{
    fs,
    io::{self, Read, Write},
    os::unix::net::UnixStream,
    os::unix::process::CommandExt,
    path::Path,
    process::{Command, Stdio},
    thread,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

const STORE: &str = "/work";
const ASSETS: &str = "/opt/bitop-cells/arm64";

fn require(ok: bool, msg: &'static str) -> io::Result<()> {
    ok.then_some(()).ok_or_else(|| io::Error::other(msg))
}

fn receive() -> io::Result<Vec<String>> {
    let mut input = io::stdin().lock();
    let mut size = [0; 4];
    input.read_exact(&mut size)?;
    let size = u32::from_be_bytes(size) as usize;
    require((1..=8192).contains(&size), "bad request size")?;
    let mut data = vec![0; size];
    input.read_exact(&mut data)?;
    Ok(serde_json::from_slice(&data)?)
}

fn send(reply: Value) -> io::Result<()> {
    let data = serde_json::to_vec(&reply)?;
    require(data.len() <= 98304, "bad reply size")?;
    let mut out = io::stdout().lock();
    out.write_all(&(data.len() as u32).to_be_bytes())?;
    out.write_all(&data)?;
    out.flush()
}

fn args(values: &[String]) -> Vec<&str> {
    values.iter().map(String::as_str).collect()
}

// Serial readiness alone cannot guarantee that the guest helper is
// accepting vsock connections. Probe transport only, never retry a tty
// request whose delivery is uncertain.
fn listener_ready(dir: &Path) -> io::Result<()> {
    let mut peer = UnixStream::connect(dir.join("vsock"))?;
    let wait = Some(Duration::from_millis(300));
    peer.set_write_timeout(wait)?;
    peer.set_read_timeout(wait)?;
    peer.write_all(b"CONNECT 8000\n")?;
    let mut ack = [0; 3];
    peer.read_exact(&mut ack)?;
    require(&ack == b"OK ", "guest listener unavailable")
}

// The host is already isolated and unprivileged. Use the worker curl
// arguments directly, without the production systemd namespace launcher.
// The method, destination, port and path never come from a client.
fn fetch() -> io::Result<String> {
    let out = Command::new("/usr/bin/curl")
        .env_clear()
        .args([
            "-q",
            "--noproxy",
            "*",
            "--max-time",
            "4",
            "--max-filesize",
            "65536",
            "-fsS",
            "http://192.0.2.2:3001/",
        ])
        .stdin(Stdio::null())
        .output()?;
    require(
        out.status.success() && out.stdout.len() <= 65536,
        "guest HTTP request failed",
    )?;
    Ok(String::from_utf8_lossy(&out.stdout).into_owned())
}

fn vm(dir: &Path, reference: &str, private: bool, expiry: u64) -> io::Result<()> {
    let log = dir.join("serial.out");
    let mut child = Command::new(Path::new(ASSETS).join("firecracker"))
        .current_dir(dir)
        .args([
            "--no-api",
            "--level",
            "Error",
            "--config-file",
            "config.json",
        ])
        .stdin(Stdio::piped())
        .stdout(fs::File::create(&log)?)
        .spawn()?;
    let result = (|| -> io::Result<()> {
        let begin = Instant::now();
        loop {
            if fs::read_to_string(&log)?
                .lines()
                .any(|s| s == "CELLS_READY")
            {
                break;
            }
            require(
                begin.elapsed() < Duration::from_secs(24) && child.try_wait()?.is_none(),
                "Firecracker boot",
            )?;
            thread::sleep(Duration::from_millis(25));
        }
        let wait = Instant::now();
        while listener_ready(dir).is_err() {
            require(
                wait.elapsed() < Duration::from_secs(3) && child.try_wait()?.is_none(),
                "guest listener startup",
            )?;
            thread::sleep(Duration::from_millis(25));
        }
        send(json!("booted"))?;
        loop {
            let message = receive()?;
            let command = args(&message);
            match command.as_slice() {
                ["stop", target] if *target == reference => break,
                ["fetch", target, "3001"] if private && *target == reference => {
                    require(
                        child.try_wait()?.is_none() && now()? < expiry,
                        "stale service",
                    )?;
                    let body = fetch()?;
                    require(
                        child.try_wait()?.is_none() && now()? < expiry,
                        "stale reply",
                    )?;
                    send(json!({"body":body}))?;
                }
                #[cfg(feature = "member")]
                ["member", target, _, _, ..] if !private && *target == reference => {
                    require(
                        child.try_wait()?.is_none() && now()? < expiry,
                        "stale member request",
                    )?;
                    let result = managed::dispatch(Path::new(STORE), &command)
                        .unwrap_or_else(|_| json!({"error":"member access refused"}));
                    require(
                        child.try_wait()?.is_none() && now()? < expiry,
                        "stale reply",
                    )?;
                    send(result)?;
                }
                #[cfg(feature = "previews")]
                ["app-preview", target, _, _] if !private && *target == reference => {
                    require(
                        child.try_wait()?.is_none() && now()? < expiry,
                        "stale preview",
                    )?;
                    let result = managed::dispatch(Path::new(STORE), &command)
                        .unwrap_or_else(|_| json!({"error":"application preview refused"}));
                    require(
                        child.try_wait()?.is_none() && now()? < expiry,
                        "stale reply",
                    )?;
                    send(result)?;
                }
                ["tty", target, ..] if *target == reference => {
                    let reply =
                        managed::dispatch(Path::new(STORE), &command).unwrap_or_else(|err| {
                            eprintln!("Guest operation refused ({:?})", err.kind());
                            json!({"error":"terminal refused"})
                        });
                    send(reply)?;
                }
                _ => return Err(io::Error::other("invalid guest command")),
            }
        }
        child.stdin.as_mut().unwrap().write_all(b"halt\n")?;
        let end = Instant::now();
        while child.try_wait()?.is_none() {
            require(
                end.elapsed() < Duration::from_secs(5),
                "guest stop timed out",
            )?;
            thread::sleep(Duration::from_millis(25));
        }
        let serial = fs::read_to_string(log)?;
        require(
            child.wait()?.success()
                && serial.lines().any(|s| s == "CELLS_HALTED")
                && !serial.contains("CELLS_DISK_BUSY"),
            "guest did not unmount",
        )?;
        send(json!("halted"))
    })();
    let _ = child.kill();
    let _ = child.wait();
    result
}

fn now() -> io::Result<u64> {
    Ok(SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(io::Error::other)?
        .as_secs())
}

fn run(id: &str, name: &str, network: &str, expiry: &str, private: bool) -> io::Result<()> {
    require(
        id.len() == 34
            && id.starts_with("c-")
            && id[2..].bytes().all(|b| b.is_ascii_hexdigit())
            && if private {
                network == "private"
            } else {
                matches!(network, "none" | "project")
            },
        "unexpected cell",
    )?;
    let spec = Launch::parse(
        name,
        &[
            "--image",
            "ubuntu",
            "--class",
            "nano",
            "--network",
            network,
            "--ttl",
            "300",
        ],
    )
    .map_err(io::Error::other)?;
    let expires_at = expiry.parse::<u64>().map_err(io::Error::other)?;
    let dir = Path::new(STORE).join(id);
    fs::create_dir(&dir)?;
    fs::write(dir.join("id"), id)?;
    let disk = dir.join("scratch.ext4");
    let status = Command::new("/bin/gzip")
        .args(["-dc", "/assets/empty.gz"])
        .stdout(fs::File::create_new(&disk)?)
        .status()?;
    require(
        status.success() && disk.metadata()?.len() == 1 << 30,
        "disposable scratch",
    )?;
    for generation in 1..=2 {
        let now = now()?;
        require(
            expires_at > now + 5 && expires_at <= now + u64::from(spec.lease_seconds) + 5,
            "unexpected lease",
        )?;
        let row = json!({"id":id,"spec":spec,"generation":generation,"expires_at":expires_at});
        fs::write(dir.join("record.json"), serde_json::to_vec(&row)?)?;
        let config = managed::fixture_config(Path::new(STORE), id)?;
        let net = config.get("network-interfaces");
        if private {
            require(
                net == Some(
                    &json!([{"iface_id":"eth0","guest_mac":"02:fc:00:00:00:02","host_dev_name":"celltap"}]),
                ),
                "wrong private attachment",
            )?;
        } else {
            require(net.is_none(), "NIC requested")?;
        }
        fs::write(dir.join("config.json"), serde_json::to_vec(&config)?)?;
        let reference = format!("{id}@{generation}");
        vm(&dir, &reference, private, expires_at)?;
        // Firecracker leaves its Unix socket on disk after a clean exit.
        fs::remove_file(dir.join("vsock"))?;
        match args(&receive()?).as_slice() {
            ["start", target] if *target == reference && generation == 1 => (),
            ["delete", target] if *target == reference => {
                fs::remove_file(&disk)?;
                require(!disk.try_exists()?, "disk survived deletion")?;
                // The test just created this private directory on a RAM disk.
                fs::remove_dir_all(dir)?;
                return send(json!("removed"));
            }
            _ => return Err(io::Error::other("invalid lifecycle request")),
        }
    }
    Err(io::Error::other("generation limit"))
}

fn main() -> io::Result<()> {
    let private = fs::read_to_string("/proc/cmdline")?
        .split_whitespace()
        .any(|s| s == "cells.forward=1");
    require(
        fs::read_to_string("/proc/cmdline")?
            .split_whitespace()
            .any(|s| s == "cells.fixture=1")
            && fs::read_dir("/sys/class/net")?.count() == 1 + usize::from(private)
            && Path::new("/sys/class/net/celltap").try_exists()? == private
            && fs::read_to_string("/proc/sys/net/ipv4/ip_forward")?.trim() == "0"
            && Path::new("/sys/class/net/lo").exists()
            && !Path::new("/dev/vda").try_exists()?,
        "expected isolated lab",
    )?;
    if getuid().is_root() {
        return Err(Command::new("/assets/host").uid(65534).gid(65534).exec());
    }
    require(getuid().as_raw() == 65534, "wrong user")?;
    send(json!("ready"))?;
    loop {
        match args(&receive()?).as_slice() {
            ["run", id, name, network, expiry] => run(id, name, network, expiry, private)?,
            ["exit"] => return send(json!("finished")),
            _ => return Err(io::Error::other("unexpected test command")),
        }
    }
}
