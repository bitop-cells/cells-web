//! Test-only replacement for the two virtual sockets in the stock project
//! guest. Each container sees just its own private socket directory. The
//! worker sees all three. Keep the production guest and Window unchanged.
#![forbid(unsafe_code)]

extern crate self as vsock;

mod hub;
mod project;

use std::{
    io::{self, Read, Write},
    ops::Deref,
    os::unix::net::{UnixListener, UnixStream},
    time::Duration,
};

pub struct VsockStream(UnixStream);

impl VsockStream {
    pub fn connect_with_cid_port(cid: u32, port: u32) -> io::Result<Self> {
        if (cid, port) != (2, 9001) {
            return Err(io::ErrorKind::PermissionDenied.into());
        }
        UnixStream::connect("/run/postgresql/worker.sock").map(Self)
    }

    pub fn try_clone(&self) -> io::Result<Self> {
        self.0.try_clone().map(Self)
    }
}

impl Deref for VsockStream {
    type Target = UnixStream;
    fn deref(&self) -> &UnixStream {
        &self.0
    }
}

impl Read for VsockStream {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        self.0.read(out)
    }
}

impl Write for VsockStream {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        self.0.write(buf)
    }
    fn flush(&mut self) -> io::Result<()> {
        self.0.flush()
    }
}

pub struct VsockListener(UnixListener);
pub struct Host;

impl Host {
    pub fn cid(&self) -> u32 {
        2
    }
}

impl VsockListener {
    pub fn bind_with_cid_port(cid: u32, port: u32) -> io::Result<Self> {
        if (cid, port) != (u32::MAX, 8002) {
            return Err(io::ErrorKind::PermissionDenied.into());
        }
        UnixListener::bind("/run/postgresql/guest.sock").map(Self)
    }

    pub fn accept(&self) -> io::Result<(VsockStream, Host)> {
        let (mut peer, _) = self.0.accept()?;
        peer.set_read_timeout(Some(Duration::from_secs(2)))?;
        peer.set_write_timeout(Some(Duration::from_secs(2)))?;
        let mut request = [0; 13];
        peer.read_exact(&mut request)?;
        if &request != b"CONNECT 8002\n" {
            return Err(io::ErrorKind::InvalidData.into());
        }
        peer.write_all(b"OK 1\n")?;
        Ok((VsockStream(peer), Host))
    }
}

fn main() -> io::Result<()> {
    match std::env::args().nth(1).as_deref() {
        Some("hub") => hub::run(),
        Some("guest") => {
            project::run()?;
            println!("ready");
            std::thread::sleep(Duration::from_secs(300));
            Ok(())
        }
        _ => Err(io::ErrorKind::InvalidInput.into()),
    }
}
