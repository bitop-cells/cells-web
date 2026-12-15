//! Opaque host-only cookies. The browser never receives an ID or access token.
use super::{Member, identity::Flow, single};
use axum::http::{HeaderMap, HeaderValue, StatusCode};
use std::{
    collections::HashMap,
    sync::Arc,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use subtle::ConstantTimeEq;

pub const LOGIN: &str = "__Host-cells-login";
pub const SESSION: &str = "__Host-cells-session";
pub const WINDOW: Duration = Duration::from_secs(300);
pub const MAX_SESSION_TTL: Duration = Duration::from_secs(1800);
const MAX_RENEWAL_SPAN: Duration = Duration::from_secs(8 * 3600);
const CAPACITY: usize = 512;

// Anchor both limits when the signed identity is verified, before the
// private account lookup. A slow lookup or a clock correction must never
// grant additional time to a browser or its short-lived portal proofs.
#[derive(Clone, Copy)]
pub(super) struct Lifetime {
    deadline: Instant,
    expires: SystemTime,
    max_deadline: Instant,
    max_expires: SystemTime,
}

impl Lifetime {
    pub(super) fn from_token(exp: i64) -> Option<Self> {
        let expires = UNIX_EPOCH.checked_add(Duration::from_secs(exp.try_into().ok()?))?;
        Self::bounded(Instant::now(), SystemTime::now(), expires)
    }
    pub(super) fn bounded(start: Instant, wall: SystemTime, expires: SystemTime) -> Option<Self> {
        let ttl = expires.duration_since(wall).ok()?.min(MAX_SESSION_TTL);
        Some(Self {
            deadline: start.checked_add(ttl)?,
            expires: wall.checked_add(ttl)?,
            max_deadline: start.checked_add(MAX_RENEWAL_SPAN)?,
            max_expires: wall.checked_add(MAX_RENEWAL_SPAN)?,
        })
    }
    fn left(self, now: Instant, wall: SystemTime) -> Duration {
        self.deadline
            .saturating_duration_since(now)
            .min(self.expires.duration_since(wall).unwrap_or_default())
    }
    fn remaining(self) -> Duration {
        self.left(Instant::now(), SystemTime::now())
    }
    fn renew(&mut self, now: Instant, wall: SystemTime) -> Option<Duration> {
        if self.left(now, wall).is_zero() {
            return None;
        }
        let max_left = self
            .max_deadline
            .saturating_duration_since(now)
            .min(self.max_expires.duration_since(wall).unwrap_or_default());
        let ttl = MAX_SESSION_TTL.min(max_left);
        if ttl.as_secs() == 0 {
            return None;
        }
        self.deadline = now.checked_add(ttl)?;
        self.expires = wall.checked_add(ttl)?;
        Some(ttl)
    }
}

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
    #[cfg(any(feature = "member", feature = "lifecycle", feature = "policy"))]
    pub login: String,
    #[cfg(any(feature = "member", feature = "lifecycle", feature = "policy"))]
    pub end: u64,
    #[cfg(feature = "policy")]
    pub review: Arc<tokio::sync::Mutex<super::policy::Review>>,
    lifetime: Lifetime,
}

impl Session {
    pub fn remaining(&self) -> u64 {
        self.lifetime.remaining().as_secs()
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
    #[cfg(test)]
    pub fn open(
        &mut self,
        h: &HeaderMap,
        member: Arc<Member>,
        ttl: Duration,
        fleet: Option<Arc<super::fleet::Fleet>>,
    ) -> Result<HeaderValue, StatusCode> {
        let now = Instant::now();
        let wall = SystemTime::now();
        self.insert(
            h,
            member,
            Lifetime {
                deadline: now + ttl,
                expires: wall + ttl,
                max_deadline: now + MAX_RENEWAL_SPAN,
                max_expires: wall + MAX_RENEWAL_SPAN,
            },
            fleet,
        )
    }
    pub(super) fn open_verified(
        &mut self,
        h: &HeaderMap,
        member: Arc<Member>,
        lifetime: Lifetime,
        fleet: Option<Arc<super::fleet::Fleet>>,
    ) -> Result<HeaderValue, StatusCode> {
        if lifetime.remaining().as_secs() == 0 {
            return Err(StatusCode::UNAUTHORIZED);
        }
        self.insert(h, member, lifetime, fleet)
    }
    fn insert(
        &mut self,
        h: &HeaderMap,
        member: Arc<Member>,
        lifetime: Lifetime,
        fleet: Option<Arc<super::fleet::Fleet>>,
    ) -> Result<HeaderValue, StatusCode> {
        let now = Instant::now();
        let wall = SystemTime::now();
        self.active
            .retain(|_, s| !s.lifetime.left(now, wall).is_zero());
        if let Some(prior) = cookie(h, SESSION) {
            self.active.remove(prior);
        }
        if self.active.len() >= CAPACITY {
            return Err(StatusCode::TOO_MANY_REQUESTS);
        }
        let id = token()?;
        let header = set(SESSION, &id, lifetime.remaining());
        self.active.insert(
            id,
            Session {
                member,
                fleet,
                csrf: token()?,
                #[cfg(feature = "policy")]
                review: Default::default(),
                #[cfg(any(feature = "member", feature = "lifecycle", feature = "policy"))]
                login: token()?,
                #[cfg(any(feature = "member", feature = "lifecycle", feature = "policy"))]
                end: lifetime
                    .expires
                    .duration_since(UNIX_EPOCH)
                    .map_err(|_| StatusCode::SERVICE_UNAVAILABLE)?
                    .as_secs(),
                lifetime,
            },
        );
        Ok(header)
    }
    pub fn current(&self, h: &HeaderMap) -> Option<&Session> {
        self.active
            .get(cookie(h, SESSION)?)
            .filter(|s| !s.lifetime.remaining().is_zero())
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
    pub fn renew(&mut self, h: &HeaderMap) -> Result<(HeaderValue, Session), StatusCode> {
        self.bound(h)?;
        let id = cookie(h, SESSION)
            .ok_or(StatusCode::UNAUTHORIZED)?
            .to_owned();
        let now = Instant::now();
        let wall = SystemTime::now();
        let session = self.active.get_mut(&id).ok_or(StatusCode::UNAUTHORIZED)?;
        let ttl = session
            .lifetime
            .renew(now, wall)
            .ok_or(StatusCode::UNAUTHORIZED)?;
        #[cfg(any(feature = "member", feature = "lifecycle", feature = "policy"))]
        {
            session.end = session
                .lifetime
                .expires
                .duration_since(UNIX_EPOCH)
                .map_err(|_| StatusCode::SERVICE_UNAVAILABLE)?
                .as_secs();
        }
        let header = set(SESSION, &id, ttl);
        Ok((header, session.clone()))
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

#[test]
fn account_verification_time_is_charged_to_the_signed_lifetime() {
    let start = Instant::now();
    let wall = UNIX_EPOCH + Duration::from_secs(1_800_000_000);
    let after = Duration::from_secs(12);
    let exp = wall + Duration::from_secs(15);
    let login = Lifetime::bounded(start, wall, exp).unwrap();
    assert_eq!(
        login.left(start + after, wall + after),
        Duration::from_secs(3)
    );
    assert_eq!(
        login.left(start + after, wall - after),
        Duration::from_secs(3)
    );
    assert!(login.left(start + after, exp).is_zero());
    assert!(login.left(start + Duration::from_secs(15), wall).is_zero());
    let longer = Lifetime::bounded(start, wall, wall + Duration::from_secs(7200)).unwrap();
    assert_eq!(
        longer.left(start + after, wall + after),
        Duration::from_secs(1788)
    );
    assert!(Lifetime::bounded(start, exp, wall).is_none());
}

#[test]
fn lifetime_renew_extends_active_session_and_rejects_expired_or_capped() {
    let start = Instant::now();
    let wall = UNIX_EPOCH + Duration::from_secs(1_800_000_000);
    let mut active = Lifetime::bounded(start, wall, wall + Duration::from_secs(120)).unwrap();

    // Active session can be extended up to MAX_SESSION_TTL.
    let ttl = active
        .renew(
            start + Duration::from_secs(60),
            wall + Duration::from_secs(60),
        )
        .unwrap();
    assert_eq!(ttl, MAX_SESSION_TTL);
    assert_eq!(
        active.left(
            start + Duration::from_secs(60),
            wall + Duration::from_secs(60)
        ),
        MAX_SESSION_TTL
    );

    // Renewal past the absolute span cap is clamped or rejected.
    let near_cap = MAX_RENEWAL_SPAN - Duration::from_secs(100);
    let mut capped = Lifetime {
        deadline: start + near_cap + Duration::from_secs(60),
        expires: wall + near_cap + Duration::from_secs(60),
        max_deadline: start + MAX_RENEWAL_SPAN,
        max_expires: wall + MAX_RENEWAL_SPAN,
    };
    let clamped = capped.renew(start + near_cap, wall + near_cap).unwrap();
    assert_eq!(clamped, Duration::from_secs(100));

    // Expired session cannot be renewed.
    let mut expired = Lifetime::bounded(start, wall, wall + Duration::from_secs(60)).unwrap();
    assert!(
        expired
            .renew(
                start + Duration::from_secs(61),
                wall + Duration::from_secs(61)
            )
            .is_none()
    );
}
