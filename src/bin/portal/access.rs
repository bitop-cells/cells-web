//! Agent-approved access through the personal session only. The proof key
//! and per-login nonce never cross the browser boundary.
use super::*;
use cells_core::member::{Claim, Command, PortalKey, WINDOW};
use std::{
    io,
    path::Path as FsPath,
    time::{SystemTime, UNIX_EPOCH},
};

pub(super) fn load(config: &FsPath, dist: &FsPath) -> io::Result<Option<PortalKey>> {
    let path = config.canonicalize()?.with_file_name("member-portal.key");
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

pub(super) fn request(body: Vec<u8>) -> Result<hyper::Request<Full<Bytes>>, StatusCode> {
    hyper::Request::post("/v1/workspace/access")
        .header("host", NAME)
        .header("content-type", "application/json")
        .body(Full::new(Bytes::from(body)))
        .map_err(|_| StatusCode::BAD_REQUEST)
}

fn signed(
    app: &Portal,
    s: &session::Session,
    command: Command,
) -> Result<(Claim, Vec<u8>), StatusCode> {
    let key = app
        .access_proof
        .as_ref()
        .ok_or(StatusCode::SERVICE_UNAVAILABLE)?;
    let mut random = [0; 16];
    getrandom::fill(&mut random).map_err(|_| StatusCode::SERVICE_UNAVAILABLE)?;
    let now = clock()?;
    // Cancellation can only remove access for this exact login. Send
    // it even in the final fraction of a second or during a clock step.
    let ends_at = if matches!(command, Command::Logout {}) {
        now.saturating_add(10)
    } else {
        let limit = s.end.min(now.saturating_add(WINDOW));
        if limit <= now || s.remaining() == 0 {
            return Err(StatusCode::UNAUTHORIZED);
        }
        limit
    };
    let c = Claim {
        owner: s.member.principal.clone(),
        login: s.login.clone(),
        request_id: random.iter().map(|b| format!("{b:02x}")).collect(),
        issued_at: now,
        ends_at,
        command,
    };
    let wire = key.seal(&c).ok_or(StatusCode::BAD_REQUEST)?;
    Ok((c, wire))
}

pub(super) async fn cancel(app: &Portal, s: &session::Session) {
    // Local removal already committed. Guest deadlines remain authoritative
    // if the controller or the worker disappears during logout.
    if let Ok((_, wire)) = signed(app, s, Command::Logout {}) {
        let _ = tokio::time::timeout(Duration::from_secs(3), s.member.tasks.access(wire)).await;
    }
}

pub(super) async fn run(app: Shared, h: HeaderMap, body: Option<axum::body::Body>) -> Reply {
    let session = app.sessions.lock().unwrap().bound(&h)?.clone();
    let command = match body {
        None => {
            if h.contains_key("transfer-encoding")
                || h.get_all("content-length").iter().any(|v| v != "0")
            {
                return Err(StatusCode::BAD_REQUEST);
            }
            Command::Offers {}
        }
        Some(body) => {
            let bytes = workspace::json_body(&h, body, 8192).await?;
            Command::browser(&bytes).ok_or(StatusCode::BAD_REQUEST)?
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
    let (claim, wire) = signed(&app, &session, command)?;
    check()?;
    let response = session.member.tasks.access(wire).await;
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
