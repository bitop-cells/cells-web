//! Only the disposable RAM-only host stages or inspects backing files.
use super::*;
use cells_core::snapshot::{Policy, Slot, VERSION};
use nix::sys::statvfs::statvfs;
use std::io::{BufRead, BufReader};
use std::os::unix::fs::{FileExt, MetadataExt, OpenOptionsExt};
use std::os::unix::net::UnixListener;

const ID: &str = "s-66666666666666666666666666666666";
const QUERY: &[&str] = &[
    VERSION,
    "status",
    "compute-one",
    "compute-owner",
    "worker",
    ID,
];
const DISK: &str = "/work/agent-snapshot/data.ext4";

fn inspect() -> io::Result<Slot> {
    let reply = managed::dispatch(Path::new(STORE), QUERY)?;
    Slot::checked(&reply["snapshot"], ID).ok_or_else(|| io::Error::other("bad snapshot reply"))
}

pub(super) fn provision() -> io::Result<()> {
    let base = Path::new(STORE);
    let stat = statvfs(base)?;
    require(
        getuid().as_raw() == 65534
            && !Path::new("/dev/vda").exists()
            && Path::new("/assets/snapshots").is_file()
            && stat.blocks() * stat.fragment_size() == 4 << 30,
        "wrong snapshot host",
    )?;
    let policy = Policy {
        version: 1,
        runner: QUERY[2].into(),
        owner: QUERY[3].into(),
        host: QUERY[4].into(),
        snapshot_id: ID.into(),
    };
    let slot = managed::provision_snapshot(base, policy.clone())?;
    require(
        slot.revision == 1
            && slot == inspect()?
            && managed::provision_snapshot(base, policy).is_err(),
        "snapshot provision was not exclusive",
    )
}

// Refuse a real launch *after* disk publication, before starting Firecracker.
// Verify rollback before running any command that could sweep the store.
fn refuse_first_boot(listener: &UnixListener, launch: &[&str]) -> io::Result<()> {
    let base = Path::new(STORE);
    thread::scope(|scope| -> io::Result<()> {
        let request = scope.spawn(|| managed::dispatch(base, launch));
        let deadline = Instant::now() + Duration::from_secs(16);
        let mut peer = loop {
            match listener.accept() {
                Ok((peer, _)) => break peer,
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
                    require(
                        !request.is_finished() && Instant::now() < deadline,
                        "missing clone boot",
                    )?;
                    thread::sleep(Duration::from_millis(10));
                }
                Err(e) => return Err(e),
            }
        };
        peer.set_read_timeout(Some(Duration::from_secs(1)))?;
        let mut line = String::new();
        BufReader::new((&peer).take(129)).read_line(&mut line)?;
        let fields = line.split_whitespace().collect::<Vec<_>>();
        let [id, "start", "1", "768", "1073741824", _] = fields.as_slice() else {
            return Err(io::Error::other("unexpected clone limits"));
        };
        require(
            id.strip_prefix("c-").is_some_and(cells_core::snapshot::key)
                && base.join(id).join("deleting").is_file(),
            "clone has no rollback marker",
        )?;
        peer.write_all(b"no\n")?;
        let result = request
            .join()
            .map_err(|_| io::Error::other("clone dispatch"))?;
        require(
            result.is_err()
                && !base.join(id).try_exists()?
                && !base.join(format!("gc-{id}")).try_exists()?
                && !base.join(format!("new-{id}")).try_exists()?
                && !Path::new(STATS).try_exists()?,
            "rejected clone survived",
        )
    })?;
    eprintln!("Verified rollback after refused first boot");
    Ok(())
}

/// Called between deleting the original and creating the first clone.
pub(super) fn probe(listener: &UnixListener) -> io::Result<Value> {
    let base = Path::new(STORE);
    let slot = inspect()?;
    require(
        managed::dispatch(base, &["list"])? == json!([])
            && slot.revision == 2
            && managed::dispatch(base, &["snapshot", "list"])? == json!([]),
        "unisolated snapshot",
    )?;
    let source = slot.source.as_ref().unwrap();
    let key = "77777777777777777777777777777777";
    let mut launch = QUERY.to_vec();
    launch[1] = "launch";
    launch.extend(["2", key, &source.sha256]);
    require(
        managed::dispatch(base, &launch).is_err(),
        "implicit placement accepted",
    )?;
    launch.extend(["--arch", "arm64"]);
    for (n, v) in [
        (2, "compute-two"),
        (3, "other-owner"),
        (4, "other-worker"),
        (5, "s-55555555555555555555555555555555"),
        (6, "4"),
        (8, "bad"),
        (10, "amd64"),
    ] {
        let mut invalid = launch.clone();
        invalid[n] = v;
        require(
            managed::dispatch(base, &invalid).is_err(),
            "unapproved snapshot accepted",
        )?;
    }
    let file = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .custom_flags(nix::fcntl::OFlag::O_NOFOLLOW.bits())
        .open(DISK)?;
    let meta = file.metadata()?;
    require(
        meta.uid() == 65534
            && meta.nlink() == 1
            && meta.len() == 1 << 30
            && meta.blocks() * 512 >= meta.len(),
        "invalid snapshot backing",
    )?;
    let mut byte = [0u8];
    let offset = meta.len() - 1;
    file.read_exact_at(&mut byte, offset)?;
    file.write_all_at(&[byte[0] ^ 1], offset)?;
    file.sync_all()?;
    let rejected = managed::dispatch(base, &launch).is_err();
    file.write_all_at(&byte, offset)?;
    file.sync_all()?;
    require(
        rejected && slot == inspect()? && managed::dispatch(base, &["list"])? == json!([]),
        "changed snapshot was used",
    )?;
    refuse_first_boot(listener, &launch)?;
    require(slot == inspect()?, "rejected launch changed snapshot")?;
    Ok(json!({"independent":true,"bytes":meta.len(),"sha256":source.sha256}))
}

pub(super) fn teardown() -> io::Result<()> {
    let slot = inspect()?;
    require(
        slot.source.is_none() && !Path::new(DISK).try_exists()?,
        "snapshot retained",
    )?;
    let dir = Path::new(STORE).join("agent-snapshot");
    fs::remove_file(dir.join("state.json"))?;
    fs::remove_dir(dir)?;
    eprintln!("Verified snapshot removal and empty staging");
    Ok(())
}
