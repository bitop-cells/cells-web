//! Private administration lab. A GET issues an in-memory view for this login.
//! Consume the view on confirmation, even if the outcome becomes uncertain.
use super::*;
use cells_core::member::policy::{Change, Claim, Command, Runner};

#[derive(Default)]
pub(super) struct Review {
    snapshot: Option<(Instant, u64, Vec<Runner>)>,
    // A new page or a different tab can detect that this login attempted
    // a save, even if the browser never received its response.
    attempts: u32,
}

impl Review {
    fn take(&mut self, change: &Change, now: u64) -> Result<(), StatusCode> {
        let Some((tick, observed, rows)) = self.snapshot.take() else {
            return Err(StatusCode::CONFLICT);
        };
        if tick.elapsed() >= Duration::from_secs(30)
            || change.observed_at != observed
            || !rows.contains(&change.runner)
            || !change.valid(now)
        {
            return Err(StatusCode::CONFLICT);
        }
        Ok(())
    }
}

fn login(app: &Portal, h: &HeaderMap) -> Result<session::Session, StatusCode> {
    let sessions = app.sessions.lock().unwrap();
    let s = sessions.bound(h)?;
    if !s
        .fleet
        .as_ref()
        .is_some_and(|f| f.role == fleet::Role::Admin)
    {
        return Err(StatusCode::FORBIDDEN);
    }
    Ok(s.clone())
}

pub(super) async fn serve(
    State(app): State<Shared>,
    req: Request,
) -> Result<impl IntoResponse, StatusCode> {
    let (head, body) = req.into_parts();
    let h = &head.headers;
    let inspect = match head.method {
        Method::GET => true,
        Method::POST => false,
        _ => return Err(StatusCode::METHOD_NOT_ALLOWED),
    };
    let s = login(&app, h)?;
    let fleet = s.fleet.as_ref().ok_or(StatusCode::FORBIDDEN)?;
    let current = || {
        let active = login(&app, h)?;
        if active.login != s.login
            || !active
                .fleet
                .as_ref()
                .is_some_and(|other| Arc::ptr_eq(other, fleet))
        {
            return Err(StatusCode::UNAUTHORIZED);
        }
        Ok(())
    };
    let key = app
        .policy_proof
        .as_ref()
        .ok_or(StatusCode::SERVICE_UNAVAILABLE)?;
    if h.contains_key("transfer-encoding")
        || h.get_all("content-length").iter().count() > 1
        || h.contains_key("idempotency-key")
        || h.contains_key("x-cells-view")
        || (inspect && h.contains_key("content-length") && single(h, "content-length") != Some("0"))
        || (!inspect && single(h, "content-type") != Some("application/json"))
    {
        return Err(StatusCode::BAD_REQUEST);
    }
    let mut review = s.review.try_lock().map_err(|_| StatusCode::CONFLICT)?;
    let start = Instant::now();
    let raw = tokio::time::timeout(Duration::from_secs(2), axum::body::to_bytes(body, 2048))
        .await
        .map_err(|_| StatusCode::REQUEST_TIMEOUT)?
        .map_err(|_| StatusCode::BAD_REQUEST)?;
    current()?;
    let command = if inspect {
        if !raw.is_empty() {
            return Err(StatusCode::BAD_REQUEST);
        }
        review.snapshot = None;
        Command::Inspect {}
    } else {
        let change = Change::browser(&raw).ok_or(StatusCode::BAD_REQUEST)?;
        review.take(&change, proof::clock()?)?;
        Command::Apply { change }
    };
    let verified = tokio::time::timeout(Duration::from_secs(3), fleet.verify()).await;
    current()?;
    verified.map_err(|_| StatusCode::GATEWAY_TIMEOUT)??;
    let issued_at = proof::clock()?;
    let mut id = [0u8; 16];
    getrandom::fill(&mut id).map_err(|_| StatusCode::SERVICE_UNAVAILABLE)?;
    let claim = Claim {
        principal: fleet.management.principal.clone(),
        login: s.login.clone(),
        request_id: id.iter().map(|b| format!("{b:02x}")).collect(),
        issued_at,
        ends_at: s.end.min(issued_at + 5),
        command,
    };
    let wire = key.seal_policy(&claim).ok_or(StatusCode::CONFLICT)?;
    let req = proof::request("/v1/admin/runner-policy", wire)?;
    current()?;
    if !inspect {
        review.attempts = review
            .attempts
            .checked_add(1)
            .ok_or(StatusCode::SERVICE_UNAVAILABLE)?;
    }
    // Exactly one request. Losing the reply requires a new view of history.
    let data = fleet.client.send(req, 5).await;
    current()?;
    let data = data.map_err(|status| match status {
        StatusCode::CONFLICT => status,
        StatusCode::FORBIDDEN | StatusCode::UNAUTHORIZED | StatusCode::SERVICE_UNAVAILABLE => {
            StatusCode::SERVICE_UNAVAILABLE
        }
        _ => StatusCode::BAD_GATEWAY,
    })?;
    let checked = claim
        .project(&data, proof::clock()?)
        .ok_or(StatusCode::BAD_GATEWAY)?;
    let result = json!(&checked);
    current()?;
    review.snapshot = Some((start, checked.observed_at, checked.runners));
    Ok((
        [("x-cells-policy-attempts", review.attempts.to_string())],
        Json(result),
    ))
}
