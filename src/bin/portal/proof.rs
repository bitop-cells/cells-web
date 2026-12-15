//! Private material shared by the opt-in portal proof protocols.
use super::*;
use cells_core::member::PortalKey;
use std::{
    io,
    path::Path as FsPath,
    time::{SystemTime, UNIX_EPOCH},
};

pub(super) fn load(config: &FsPath, dist: &FsPath, file: &str) -> io::Result<Option<PortalKey>> {
    let path = config.canonicalize()?.with_file_name(file);
    if path.starts_with(dist) {
        return Err(io::Error::other("private portal configuration required"));
    }
    match path.symlink_metadata() {
        Ok(_) => PortalKey::load(&path).map(Some),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e),
    }
}

pub(super) fn clock() -> Result<u64, StatusCode> {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|v| v.as_secs())
        .map_err(|_| StatusCode::SERVICE_UNAVAILABLE)
}

pub(super) fn request(
    path: &'static str,
    body: Vec<u8>,
) -> Result<hyper::Request<Full<Bytes>>, StatusCode> {
    hyper::Request::post(path)
        .header("host", NAME)
        .header("content-type", "application/json")
        .body(Full::new(Bytes::from(body)))
        .map_err(|_| StatusCode::BAD_REQUEST)
}
