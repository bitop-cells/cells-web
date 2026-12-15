// Test-only supervisor on an isolated Linux KVM host. All state lives in
// that host's initramfs. No daemon or listener reaches the developer machine.
use cells_core::compute::Launch;
use cells_runtime::managed;
#[cfg(feature = "lifecycle")]
#[path = "host/lifecycle.rs"]
mod lifecycle;
#[cfg(feature = "snapshots")]
#[path = "host/snapshots.rs"]
mod snapshots;
#[cfg(feature = "volumes")]
#[path = "host/volumes.rs"]
mod volumes;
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
const HOST: &str = "/assets/host";
const SYSTEMCTL: &str = "/usr/bin/systemctl";
const STATS: &str = "/work/.stats";
const STATS_PROPERTIES: &str =
    "--property=LoadState,ActiveState,CPUUsageNSec,MemoryCurrent,TasksCurrent";

fn require(ok: bool, msg: &'static str) -> io::Result<()> {
    ok.then_some(()).ok_or_else(|| io::Error::other(msg))
}

fn receive() -> io::Result<Vec<String>> {
    receive_bounded(8192)
}

fn receive_bounded(limit: usize) -> io::Result<Vec<String>> {
    let mut input = io::stdin().lock();
    let mut size = [0; 4];
    input.read_exact(&mut size)?;
    let size = u32::from_be_bytes(size) as usize;
    require((1..=limit).contains(&size), "bad request size")?;
    let mut data = vec![0; size];
    input.read_exact(&mut data)?;
    let message: Vec<String> = serde_json::from_slice(&data)?;
    // One 48 KiB guest transfer expands to 64 KiB of base64 plus metadata.
    // No other serial command may use this extra space.
    require(
        size <= 8192 || (message.len() == 7 && message[0] == "put" && message[6].len() <= 65536),
        "oversized request",
    )?;
    Ok(message)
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

fn status_number(status: &str, field: &str, unit: &str) -> io::Result<u64> {
    status
        .lines()
        .find_map(|line| line.strip_prefix(field))
        .and_then(|s| s.trim().strip_suffix(unit))
        .and_then(|s| s.trim().parse().ok())
        .ok_or_else(|| io::Error::other("bad process status"))
}

// Only the diskless fixture uses this entry point. These are Firecracker
// process counters standing in for systemd's whole-cgroup accounting.
fn show(property: Option<&str>, unit: &str) -> io::Result<()> {
    let (parent, pid, id): (u32, u32, String) = serde_json::from_slice(&fs::read(STATS)?)?;
    require(
        unit == format!("bitop-cell-{id}.service")
            && parent > 1
            && pid > 1
            && pid != std::process::id()
            && status_number(&fs::read_to_string("/proc/self/status")?, "PPid:", "")?
                == u64::from(parent)
            && fs::read(format!("/proc/{parent}/cmdline"))? == format!("{HOST}\0").as_bytes(),
        "unexpected stats unit or supervisor",
    )?;
    let worker = Path::new("/proc").join(pid.to_string());
    let stat = fs::read_to_string(worker.join("stat"))?;
    // comm can include spaces and parentheses. The remaining fields start at 3.
    let (_, rest) = stat
        .rsplit_once(") ")
        .ok_or_else(|| io::Error::other("bad process stat"))?;
    let fields: Vec<_> = rest.split_ascii_whitespace().collect();
    require(
        fields.len() >= 13
            && !matches!(fields[0], "Z" | "X" | "x")
            && fields[1] == parent.to_string()
            && fs::read(worker.join("cmdline"))?
                .starts_with(format!("{ASSETS}/firecracker\0").as_bytes()),
        "unexpected Firecracker process",
    )?;
    let overflow = || io::Error::other("process counter overflow");
    let cpu = || {
        // Linux USER_HZ is 100 here. utime and stime are fields 14 and 15.
        let user = fields[11].parse::<u64>().map_err(io::Error::other)?;
        let system = fields[12].parse::<u64>().map_err(io::Error::other)?;
        user.checked_add(system)
            .and_then(|ticks| ticks.checked_mul(10_000_000))
            .ok_or_else(overflow)
    };
    let status = || fs::read_to_string(worker.join("status"));
    let memory = |status: &str| {
        status_number(status, "VmRSS:", "kB")?
            .checked_mul(1024)
            .ok_or_else(overflow)
    };
    let tasks = |status: &str| status_number(status, "Threads:", "");
    let mut out = io::stdout().lock();
    match property {
        Some("LoadState") => writeln!(out, "loaded"),
        Some("ActiveState") => writeln!(out, "active"),
        Some("CPUUsageNSec") => writeln!(out, "{}", cpu()?),
        Some("MemoryCurrent") => writeln!(out, "{}", memory(&status()?)?),
        Some("TasksCurrent") => writeln!(out, "{}", tasks(&status()?)?),
        Some(_) => Err(io::Error::other("unexpected stats property")),
        None => {
            let status = status()?;
            write!(
                out,
                concat!(
                    "LoadState=loaded\n",
                    "ActiveState=active\n",
                    "CPUUsageNSec={}\n",
                    "MemoryCurrent={}\n",
                    "TasksCurrent={}\n",
                ),
                cpu()?,
                memory(&status)?,
                tasks(&status)?,
            )
        }
    }
}

fn stats(pid: u32, reference: &str, command: &[&str]) -> io::Result<Value> {
    require(
        fs::read_link(SYSTEMCTL)? == Path::new(HOST),
        "wrong stats helper",
    )?;
    let (id, generation) = reference
        .split_once('@')
        .ok_or_else(|| io::Error::other("missing generation"))?;
    // The supervisor holds the unreaped Child across this synchronous call,
    // so the PID cannot be reused. Clear the binding even on dispatch error.
    let scope = serde_json::to_vec(&(std::process::id(), pid, id))?;
    let mut file = fs::File::create_new(STATS)?;
    let result = file
        .write_all(&scope)
        .and_then(|_| managed::dispatch(Path::new(STORE), command));
    fs::remove_file(STATS)?;
    let report = result?;
    require(
        report["state"] == "running"
            && report["id"] == id
            && report["generation"]
                .as_u64()
                .is_some_and(|n| n.to_string() == generation),
        "unexpected stats identity",
    )?;
    Ok(report)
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
                ["stats", target, "bounded-v1"] if !private && *target == reference => {
                    require(
                        child.try_wait()?.is_none() && now()? < expiry,
                        "stale stats request",
                    )?;
                    let report = stats(child.id(), reference, &command)?;
                    require(
                        child.try_wait()?.is_none()
                            && now()? < expiry
                            && report["expires_at"].as_u64() == Some(expiry),
                        "stale reply",
                    )?;
                    send(report)?;
                }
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
        .args(["-dc", "/assets/scratch.gz"])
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
    let argv: Vec<_> = std::env::args().collect();
    #[cfg(feature = "lifecycle")]
    if !private
        && fs::read_to_string("/proc/cmdline")?
            .split_whitespace()
            .any(|s| s == "cells.lifecycle=1")
    {
        if getuid().is_root() && args(&argv) == [HOST] {
            return Err(Command::new(HOST).uid(65534).gid(65534).exec());
        }
        require(getuid().as_raw() == 65534, "wrong lifecycle user")?;
        return lifecycle::main(&args(&argv));
    }
    match args(&argv).as_slice() {
        [HOST] => (),
        [SYSTEMCTL, "show", "-p", property, "--value", unit]
            if !private && getuid().as_raw() == 65534 =>
        {
            return show(Some(property), unit);
        }
        [SYSTEMCTL, "show", "--no-pager", STATS_PROPERTIES, unit]
            if !private && getuid().as_raw() == 65534 && std::env::vars_os().next().is_none() =>
        {
            return show(None, unit);
        }
        _ => return Err(io::Error::other("unexpected fixture invocation")),
    }
    if getuid().is_root() {
        return Err(Command::new(HOST).uid(65534).gid(65534).exec());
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
