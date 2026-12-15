//! One immutable grant in an isolated Linux fixture. Each private `/wire/<role>`
//! directory is the source attachment. The guest shim owns `guest.sock`.

use cells_core::project::network::{Endpoint, Policy};
use cells_runtime::project::Window;
use std::{
    fs,
    io::{self, BufRead, ErrorKind, Read, Write},
    os::unix::{
        fs::MetadataExt,
        net::{UnixListener, UnixStream},
    },
    path::{Path, PathBuf},
    sync::atomic::{AtomicBool, Ordering},
    thread,
    time::Duration,
};

const ROLES: [&str; 3] = ["web", "api", "db"];
// Leave room for discovery and handshakes alongside the runtime's 16 relays.
const MAX_HANDLERS: usize = 32;

fn read_line(input: &mut impl BufRead) -> io::Result<Vec<u8>> {
    let mut bytes = Vec::new();
    Read::take(input, 16 * 1024 + 1).read_until(b'\n', &mut bytes)?;
    if !bytes.is_empty() && !bytes.ends_with(b"\n") {
        return Err(ErrorKind::InvalidData.into());
    }
    Ok(bytes)
}

fn reply(message: &str) -> io::Result<()> {
    let mut output = io::stdout().lock();
    writeln!(output, "{message}")?;
    output.flush()
}

struct Attachment<'a> {
    endpoint: &'a Endpoint,
    listener: UnixListener,
    worker: PathBuf,
    identity: (u64, u64),
    guest: PathBuf,
}

fn identity(path: &Path) -> io::Result<(u64, u64)> {
    let metadata = fs::symlink_metadata(path)?;
    Ok((metadata.dev(), metadata.ino()))
}

impl Drop for Attachment<'_> {
    fn drop(&mut self) {
        // Clean up partial startup too, without unlinking a replacement.
        if identity(&self.worker).ok() == Some(self.identity) {
            let _ = fs::remove_file(&self.worker);
        }
    }
}

struct Hub<'a> {
    policy: &'a Policy,
    window: Window,
    active: AtomicBool,
    attachments: Vec<Attachment<'a>>,
}

impl<'a> Hub<'a> {
    fn bind(policy: &'a Policy) -> io::Result<Self> {
        let first = policy.endpoints.first().ok_or(ErrorKind::InvalidData)?;
        let window = Window::new(policy.clone(), &first.host)?;
        let members = &policy.project.members;
        // Window admission already requires unique names and cell IDs.
        if members.len() != ROLES.len() || members.iter().any(|m| !ROLES.contains(&m.name.as_str()))
        {
            return Err(ErrorKind::InvalidData.into());
        }

        let mut attachments = Vec::new();
        for member in members {
            let endpoint = policy
                .endpoints
                .iter()
                .find(|e| e.cell_id == member.cell_id)
                .ok_or(ErrorKind::InvalidData)?;
            let dir = Path::new("/wire").join(&member.name);
            let worker = dir.join("worker.sock");
            let attachment = Attachment {
                endpoint,
                listener: UnixListener::bind(&worker)?,
                identity: identity(&worker)?,
                worker,
                guest: dir.join("guest.sock"),
            };
            attachment.listener.set_nonblocking(true)?;
            attachments.push(attachment);
        }
        Ok(Self {
            policy,
            window,
            active: AtomicBool::new(true),
            attachments,
        })
    }

    fn current(&self, policy: &Policy) -> bool {
        self.active.load(Ordering::Acquire) && policy == self.policy
    }

    fn dial(&self, dest: &Endpoint) -> io::Result<UnixStream> {
        let target = self
            .attachments
            .iter()
            .find(|a| a.endpoint == dest)
            .ok_or(ErrorKind::PermissionDenied)?;
        UnixStream::connect(&target.guest)
    }

    fn serve(&self) {
        thread::scope(|scope| {
            let mut handlers: Vec<thread::ScopedJoinHandle<'_, ()>> = Vec::new();
            while self.active.load(Ordering::Acquire) {
                handlers.retain(|h| !h.is_finished());
                let mut idle = true;
                for source in &self.attachments {
                    if handlers.len() == MAX_HANDLERS {
                        break;
                    }
                    let Ok((peer, _)) = source.listener.accept() else {
                        continue;
                    };
                    let handler = thread::Builder::new().spawn_scoped(scope, move || {
                        // Denials and dropped connections end only this request.
                        let _ = self.window.handle(
                            peer,
                            source.endpoint,
                            |p| self.current(p),
                            |dest| self.dial(dest),
                        );
                    });
                    if let Ok(handler) = handler {
                        handlers.push(handler);
                        idle = false;
                    }
                }
                if idle {
                    thread::sleep(Duration::from_millis(4));
                }
            }
        });
    }

    fn commands(&self, input: &mut impl BufRead) -> io::Result<bool> {
        reply("ready")?;
        loop {
            match read_line(input)?.as_slice() {
                b"counts\n" | b"counts\r\n" => {
                    let counts = self.window.stream_counts(|p| self.current(p))?;
                    let json = serde_json::to_string(&counts).map_err(io::Error::other)?;
                    reply(&json)?;
                }
                b"close\n" | b"close\r\n" => return Ok(true),
                [] => return Ok(false),
                _ => return Err(ErrorKind::InvalidData.into()),
            }
        }
    }
}

pub(crate) fn run() -> io::Result<()> {
    let mut input = io::stdin().lock();
    let policy: Policy =
        serde_json::from_slice(&read_line(&mut input)?).map_err(|_| ErrorKind::InvalidData)?;
    let hub = Hub::bind(&policy)?;
    let closed = thread::scope(|scope| {
        let _server = thread::Builder::new().spawn_scoped(scope, || hub.serve())?;
        let result = hub.commands(&mut input);
        hub.active.store(false, Ordering::Release);
        hub.window.revoke();
        result
    })?;
    drop(hub);
    if closed {
        reply("closed")?;
    }
    Ok(())
}
