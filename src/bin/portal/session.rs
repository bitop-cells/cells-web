//! Opaque host-only cookies. The browser never receives an ID or access token.
use super::{Member, identity::Flow, single};
use axum::http::{HeaderMap, HeaderValue, StatusCode};
use std::{
    collections::HashMap,
    sync::Arc,
    time::{Duration, Instant},
};
use subtle::ConstantTimeEq;

pub const LOGIN: &str = "__Host-cells-login";
pub const SESSION: &str = "__Host-cells-session";
pub const WINDOW: Duration = Duration::from_secs(300);
const CAPACITY: usize = 512;

#[derive(Default)]
pub struct Sessions {
    pending: HashMap<String, (Instant, Flow)>,
    active: HashMap<String, Session>,
}
#[derive(Clone)]
pub struct Session {
    pub member: Arc<Member>,
    pub fleet: Option<Arc<super::fleet::Fleet>>,
    pub csrf: String,
    // Private, independent of both the browser cookie and the CSRF token.
    #[cfg(any(feature = "member", feature = "lifecycle"))]
    pub login: String,
    #[cfg(any(feature = "member", feature = "lifecycle"))]
    pub end: u64,
    deadline: Instant,
}

impl Session {
    pub fn remaining(&self) -> u64 {
        self.deadline
            .saturating_duration_since(Instant::now())
            .as_secs()
    }
}

fn token() -> Result<String, StatusCode> {
    let mut bytes = [0; 32];
    getrandom::fill(&mut bytes).map_err(|_| StatusCode::SERVICE_UNAVAILABLE)?;
    Ok(bytes.iter().map(|byte| format!("{byte:02x}")).collect())
}

pub fn set(name: &str, id: &str, ttl: Duration) -> HeaderValue {
    format!(
        "{name}={id}; Path=/; Max-Age={}; HttpOnly; Secure; SameSite=Lax",
        ttl.as_secs()
    )
    .parse()
    .expect("internal cookie syntax")
}

fn cookie<'a>(h: &'a HeaderMap, name: &str) -> Option<&'a str> {
    let mut found = None;
    for line in h.get_all("cookie") {
        for part in line.to_str().ok()?.split(';') {
            let Some((key, value)) = part.trim().split_once('=') else {
                continue;
            };
            if key == name && found.replace(value).is_some() {
                return None;
            }
        }
    }
    found
}

fn same(a: &str, b: &str) -> bool {
    bool::from(a.as_bytes().ct_eq(b.as_bytes()))
}

impl Sessions {
    pub fn start(&mut self, h: &HeaderMap, flow: Flow) -> Result<HeaderValue, StatusCode> {
        let now = Instant::now();
        self.pending.retain(|_, (expires, _)| *expires > now);
        if let Some(prior) = cookie(h, LOGIN) {
            self.pending.remove(prior);
        }
        // Pending redirects are cheap and unauthenticated. A burst of
        // abandoned logins must not lock out new users for the entire window.
        if self.pending.len() >= CAPACITY
            && let Some(oldest) = self
                .pending
                .iter()
                .min_by_key(|(_, (expiry, _))| *expiry)
                .map(|(id, _)| id.clone())
        {
            self.pending.remove(&oldest);
        }
        let id = token()?;
        let header = set(LOGIN, &id, WINDOW);
        self.pending.insert(id, (now + WINDOW, flow));
        Ok(header)
    }
    pub fn take(&mut self, h: &HeaderMap, state: &str) -> Option<Flow> {
        let key = cookie(h, LOGIN)?;
        let (expires, flow) = self.pending.get(key)?;
        if *expires <= Instant::now() || !same(flow.state.secret(), state) {
            return None;
        }
        self.pending.remove(key).map(|(_, flow)| flow)
    }
    pub fn open(
        &mut self,
        h: &HeaderMap,
        member: Arc<Member>,
        ttl: Duration,
        fleet: Option<Arc<super::fleet::Fleet>>,
    ) -> Result<HeaderValue, StatusCode> {
        let now = Instant::now();
        self.active.retain(|_, s| s.deadline > now);
        if let Some(prior) = cookie(h, SESSION) {
            self.active.remove(prior);
        }
        if self.active.len() >= CAPACITY {
            return Err(StatusCode::TOO_MANY_REQUESTS);
        }
        let id = token()?;
        let header = set(SESSION, &id, ttl);
        self.active.insert(
            id,
            Session {
                member,
                fleet,
                csrf: token()?,
                #[cfg(any(feature = "member", feature = "lifecycle"))]
                login: token()?,
                #[cfg(any(feature = "member", feature = "lifecycle"))]
                end: super::access::clock()?
                    .checked_add(ttl.as_secs())
                    .ok_or(StatusCode::SERVICE_UNAVAILABLE)?,
                deadline: now + ttl,
            },
        );
        Ok(header)
    }
    pub fn current(&self, h: &HeaderMap) -> Option<&Session> {
        self.active
            .get(cookie(h, SESSION)?)
            .filter(|s| s.deadline > Instant::now())
    }
    // A background tab can retain the prior session's UI when another tab
    // signs into a different account. Reject its stale binding on task reads.
    pub fn reader(&self, h: &HeaderMap) -> Result<Arc<Member>, StatusCode> {
        let session = self.current(h).ok_or(StatusCode::UNAUTHORIZED)?;
        if h.contains_key("x-cells-csrf")
            && !single(h, "x-cells-csrf").is_some_and(|token| same(token, &session.csrf))
        {
            return Err(StatusCode::UNAUTHORIZED);
        }
        Ok(session.member.clone())
    }
    pub fn bound(&self, h: &HeaderMap) -> Result<&Session, StatusCode> {
        let session = self.current(h).ok_or(StatusCode::UNAUTHORIZED)?;
        if !single(h, "x-cells-csrf").is_some_and(|token| same(token, &session.csrf)) {
            return Err(StatusCode::FORBIDDEN);
        }
        Ok(session)
    }
    pub fn logout(&mut self, h: &HeaderMap) -> Result<(), StatusCode> {
        self.bound(h)?;
        self.active.remove(cookie(h, SESSION).unwrap());
        if let Some(prior) = cookie(h, LOGIN) {
            self.pending.remove(prior);
        }
        Ok(())
    }
}
