//! Agent-approved access through the personal session only. The proof key
//! and per-login nonce never cross the browser boundary.
use super::*;
#[cfg(feature = "lifecycle")]
use cells_core::member::lifecycle;
#[cfg(feature = "member")]
use cells_core::member::{Claim, Command};
use cells_core::member::{PortalKey, WINDOW};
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

#[derive(Copy, Clone)]
pub(super) enum View {
    #[cfg(feature = "member")]
    Access,
    #[cfg(feature = "lifecycle")]
    Lifecycle,
}

enum Proof {
    #[cfg(feature = "member")]
    Access(Claim, Vec<u8>),
    #[cfg(feature = "lifecycle")]
    Lifecycle(lifecycle::Claim, Vec<u8>),
}
impl Proof {
    async fn send(&mut self, s: &session::Session) -> Result<Value, StatusCode> {
        // Take the single sealed message. No retry or credential fallback.
        match self {
            #[cfg(feature = "member")]
            Self::Access(_, wire) => s.member.tasks.access(std::mem::take(wire)).await,
            #[cfg(feature = "lifecycle")]
            Self::Lifecycle(_, wire) => s.member.tasks.lifecycle(std::mem::take(wire)).await,
        }
    }
    fn project(self, v: &Value, now: u64) -> Option<Value> {
        match self {
            #[cfg(feature = "member")]
            Self::Access(c, _) => c.project(v, now),
            #[cfg(feature = "lifecycle")]
            Self::Lifecycle(c, _) => c.project(v, now),
        }
    }
}

// End both kinds of access without making one cancellation wait behind
// the other's worker cleanup. Missing proof keys disable only that view.
pub(super) async fn cancel(app: &Portal, s: &session::Session) {
    let end = |view: View| async move {
        if let Ok(mut proof) = view.signed(app, s, None, true) {
            let _ = tokio::time::timeout(Duration::from_secs(3), proof.send(s)).await;
        }
    };
    #[cfg(all(feature = "member", feature = "lifecycle"))]
    tokio::join!(end(View::Access), end(View::Lifecycle));
    #[cfg(all(feature = "member", not(feature = "lifecycle")))]
    end(View::Access).await;
    #[cfg(all(feature = "lifecycle", not(feature = "member")))]
    end(View::Lifecycle).await;
}

impl View {
    fn signed(
        self,
        app: &Portal,
        s: &session::Session,
        body: Option<&[u8]>,
        logout: bool,
    ) -> Result<Proof, StatusCode> {
        let mut random = [0; 16];
        getrandom::fill(&mut random).map_err(|_| StatusCode::SERVICE_UNAVAILABLE)?;
        let now = clock()?;
        let ends_at = if logout {
            now.saturating_add(10)
        } else {
            let limit = s.end.min(now.saturating_add(WINDOW));
            if limit <= now || s.remaining() == 0 {
                return Err(StatusCode::UNAUTHORIZED);
            }
            limit
        };
        let owner = s.member.principal.clone();
        let login = s.login.clone();
        let request_id = random.iter().map(|b| format!("{b:02x}")).collect();
        match self {
            #[cfg(feature = "member")]
            Self::Access => {
                let command = match body {
                    Some(bytes) => Command::browser(bytes).ok_or(StatusCode::BAD_REQUEST)?,
                    None if logout => Command::Logout {},
                    None => Command::Offers {},
                };
                let key = app
                    .access_proof
                    .as_ref()
                    .ok_or(StatusCode::SERVICE_UNAVAILABLE)?;
                let c = Claim {
                    owner,
                    login,
                    request_id,
                    issued_at: now,
                    ends_at,
                    command,
                };
                let wire = key.seal(&c).ok_or(StatusCode::BAD_REQUEST)?;
                Ok(Proof::Access(c, wire))
            }
            #[cfg(feature = "lifecycle")]
            Self::Lifecycle => {
                let command = match body {
                    Some(bytes) => {
                        lifecycle::Command::browser(bytes).ok_or(StatusCode::BAD_REQUEST)?
                    }
                    None if logout => lifecycle::Command::Logout {},
                    None => lifecycle::Command::Offers {},
                };
                let key = app
                    .lifecycle_proof
                    .as_ref()
                    .ok_or(StatusCode::SERVICE_UNAVAILABLE)?;
                let c = lifecycle::Claim {
                    owner,
                    login,
                    request_id,
                    issued_at: now,
                    ends_at,
                    command,
                };
                let wire = key.seal_lifecycle(&c).ok_or(StatusCode::BAD_REQUEST)?;
                Ok(Proof::Lifecycle(c, wire))
            }
        }
    }

    pub(super) async fn run(
        self,
        app: Shared,
        h: HeaderMap,
        body: Option<axum::body::Body>,
    ) -> Reply {
        let session = app.sessions.lock().unwrap().bound(&h)?.clone();
        let data = match body {
            None => {
                if h.contains_key("transfer-encoding")
                    || h.get_all("content-length").iter().count() > 1
                    || h.get_all("content-length").iter().any(|v| v != "0")
                {
                    return Err(StatusCode::BAD_REQUEST);
                }
                None
            }
            Some(body) => {
                let cap = match self {
                    #[cfg(feature = "member")]
                    Self::Access => 8192,
                    #[cfg(feature = "lifecycle")]
                    Self::Lifecycle => 256,
                };
                Some(workspace::json_body(&h, body, cap).await?)
            }
        };
        let check = || {
            app.sessions
                .lock()
                .unwrap()
                .bound(&h)
                .is_ok_and(|s| s.login == session.login && Arc::ptr_eq(&session.member, &s.member))
                .then_some(())
                .ok_or(StatusCode::UNAUTHORIZED)
        };
        let mut claim = self.signed(&app, &session, data.as_deref(), false)?;
        check()?;
        let response = claim.send(&session).await;
        check()?;
        let v = response.map_err(|code| match code.as_u16() {
            404 | 409 | 410 => StatusCode::CONFLICT,
            401 | 403 | 503 => StatusCode::SERVICE_UNAVAILABLE,
            429 | 504 => code,
            _ => StatusCode::BAD_GATEWAY,
        })?;
        if v["task_owner"] != session.member.principal {
            return Err(StatusCode::FORBIDDEN);
        }
        let view = claim.project(&v, clock()?).ok_or(StatusCode::BAD_GATEWAY)?;
        check()?;
        Ok(Json(view))
    }
}
