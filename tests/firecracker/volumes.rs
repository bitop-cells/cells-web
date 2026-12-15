//! Local operator for the RAM-only test host. No user-supplied filenames.
use super::*;
use cells_core::volume::{MIB, Policy, VERSION, Volume};
use nix::sys::statvfs::statvfs;
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};

const VID: &str = "v-44444444444444444444444444444444";
const CONFIG: &str = "/work/volume/boot.json";
const DISK: &str = "/work/volume/disk.ext4";
const SIZE: u64 = MIB << 20;
const STATUS: &[&str] = &[
    VERSION,
    "status",
    "compute-one",
    "compute-owner",
    "worker",
    VID,
];

fn available() -> io::Result<u64> {
    let stat = statvfs(Path::new(STORE))?;
    Ok(stat.blocks_available() * stat.fragment_size())
}

fn report() -> io::Result<Volume> {
    let reply = managed::dispatch(Path::new(STORE), STATUS)?;
    Volume::checked(&reply["volume"], VID).ok_or_else(|| io::Error::other("invalid disk report"))
}

pub(super) struct Reservation {
    dev: u64,
    ino: u64,
    available: u64,
    interrupted: bool,
}

pub(super) fn provision() -> io::Result<Reservation> {
    let base = Path::new(STORE);
    require(
        getuid().as_raw() == 65534 && !Path::new("/dev/vda").exists(),
        "unexpected host",
    )?;
    let before = available()?;
    fs::DirBuilder::new()
        .mode(0o700)
        .create(base.join("volume"))?;
    let disk = fs::OpenOptions::new()
        .create_new(true)
        .write(true)
        .mode(0o600)
        .open(DISK)?;
    let result = Command::new("/bin/gzip")
        .args(["-dc", "/assets/volume.gz"])
        .stdin(Stdio::null())
        .stdout(disk.try_clone()?)
        .status()?;
    disk.sync_all()?;
    let meta = disk.metadata()?;
    require(
        result.success()
            && meta.len() == SIZE
            && meta.blocks() * 512 >= SIZE
            && meta.uid() == 65534
            && meta.gid() == 65534
            && available()? + SIZE <= before,
        "volume not reserved",
    )?;
    let policy = Policy {
        version: 1,
        volume_id: VID.into(),
        runner: STATUS[2].into(),
        owner: STATUS[3].into(),
        host: STATUS[4].into(),
    };
    let value = managed::provision_volume(base, policy.clone())?;
    require(
        value.clean
            && value.revision == 1
            && value.attached_to.is_none()
            && report()? == value
            && managed::provision_volume(base, policy).is_err(),
        "provisioning not exclusive",
    )?;
    Ok(Reservation {
        dev: meta.dev(),
        ino: meta.ino(),
        available: before,
        interrupted: false,
    })
}

/// The normal privileged service does not understand this extra command.
/// Compare every derived field before passing the configuration to Firecracker.
pub(super) fn configuration(
    id: &str,
    verb: &str,
    record: &Value,
    mut config: Value,
) -> io::Result<&'static str> {
    let state: Value = serde_json::from_slice(&fs::read("/work/volume/state.json")?)?;
    let mounted = state["volume"]["attached_to"] == id;
    let disk = fs::symlink_metadata(DISK)?;
    require(
        state["volume"]["volume_id"] == VID
            && state["dev"] == disk.dev()
            && state["ino"] == disk.ino()
            && disk.len() == SIZE
            && disk.is_file()
            && disk.nlink() == 1
            && disk.mode() & 0o7777 == 0o600
            && disk.uid() == 65534
            && disk.gid() == 65534
            && record["spec"]["image"] == "ubuntu:24.04"
            && config == managed::fixture_config(Path::new(STORE), id)?,
        "unexpected boot assets",
    )?;
    if !mounted {
        require(verb == "start", "unbound volume start")?;
        return Ok("config.json");
    }
    require(
        verb == "start-volume"
            && state["volume"]["clean"] == false
            && state["binding"]["name"] == record["spec"]["name"]
            && state["binding"]["expires_at"] == record["expires_at"]
            && state["binding"]["generation"] == record["generation"],
        "disk was not marked active",
    )?;
    let flags = config["boot-source"]["boot_args"].as_str().unwrap();
    config["boot-source"]["boot_args"] = json!(format!("{flags} cells.volume=1"));
    config["drives"].as_array_mut().unwrap().push(json!({
        "drive_id":"volume","path_on_host":DISK,"is_root_device":false,"is_read_only":false
    }));
    require(
        fs::read(CONFIG)? == serde_json::to_vec(&config)?,
        "unexpected third drive config",
    )?;
    Ok(CONFIG)
}

impl Reservation {
    /// Interrupt only this harness's own running Firecracker child.
    /// This control is outside the managed command dispatcher.
    pub(super) fn interrupt(
        &mut self,
        guest: &mut Option<std::process::Child>,
        target: &str,
    ) -> io::Result<()> {
        let id = target
            .strip_suffix("@2")
            .filter(|id| id.strip_prefix("c-").is_some_and(cells_core::volume::key))
            .ok_or_else(|| io::Error::other("invalid loss target"))?;
        let state = report()?;
        let record: Value =
            serde_json::from_slice(&fs::read(Path::new(STORE).join(id).join("record.json"))?)?;
        let (parent, pid, recorded): (u32, u32, String) =
            serde_json::from_slice(&fs::read(STATS)?)?;
        let child = guest
            .as_mut()
            .ok_or_else(|| io::Error::other("no test guest"))?;
        require(
            !self.interrupted
                && !state.clean
                && state.attached_to.as_deref() == Some(id)
                && record["id"] == id
                && record["generation"] == 2
                && recorded == id
                && parent == std::process::id()
                && pid == child.id()
                && child.try_wait()?.is_none(),
            "wrong interrupt target",
        )?;
        child.kill()?;
        require(!child.wait()?.success(), "unexpected clean exit")?;
        *guest = None;
        fs::remove_file(STATS)?;
        self.interrupted = true;
        require(report()? == state, "unclean exit changed the disk receipt")
    }

    pub(super) fn remove(self) -> io::Result<()> {
        let base = Path::new(STORE);
        let status = report()?;
        let meta = fs::symlink_metadata(DISK)?;
        require(
            status.clean != self.interrupted
                && status.attached_to.is_none()
                && (meta.dev(), meta.ino()) == (self.dev, self.ino)
                && !Path::new(STATS).try_exists()?
                && fs::read_dir(base.join("snapshots"))?.next().is_none(),
            "retained disk still in use",
        )?;
        for e in fs::read_dir(base)? {
            let file = e?.file_name();
            require(
                matches!(file.to_str(), Some("lock" | "snapshots" | "volume")),
                "unexpected store residue",
            )?;
        }
        let dir = base.join("volume");
        require(
            !Path::new(CONFIG).try_exists()?,
            "surviving boot configuration",
        )?;
        fs::remove_file(DISK)?;
        fs::remove_file(dir.join("state.json"))?;
        fs::remove_dir(&dir)?;
        require(
            !dir.try_exists()? && available()? >= self.available,
            "disk space not returned",
        )?;
        eprintln!("Verified reserved disk removal and restored free space");
        Ok(())
    }
}
