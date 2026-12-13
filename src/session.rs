//! One trusted workstation, one named manager, one paired tab at a time.
use axum::http::HeaderMap;
use std::{
    fs::OpenOptions,
    io::{BufRead, BufReader, Write},
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};
use subtle::ConstantTimeEq;

pub const LIFETIME: Duration = Duration::from_secs(30 * 60);
const PAIR_WINDOW: Duration = Duration::from_secs(120);

struct Grant {
    value: String,
    expires: Instant,
}

impl Grant {
    fn new(lifetime: Duration) -> Self {
        let mut bytes = [0u8; 16];
        getrandom::fill(&mut bytes).expect("OS randomness unavailable");
        Self {
            value: format!("{:032x}", u128::from_be_bytes(bytes)),
            expires: Instant::now() + lifetime,
        }
    }
    fn matches(&self, headers: &HeaderMap, prefix: &str) -> bool {
        Instant::now() < self.expires
            && super::single(headers, "authorization")
                .and_then(|v| v.strip_prefix(prefix))
                .is_some_and(|v| bool::from(self.value.as_bytes().ct_eq(v.as_bytes())))
    }
}

#[derive(Default)]
pub struct Sessions {
    pairing: Option<Grant>,
    active: Option<Grant>,
    failures: u8,
}

impl Sessions {
    pub(super) fn reset(&mut self) -> String {
        self.active = None;
        self.failures = 0;
        let grant = Grant::new(PAIR_WINDOW);
        let code = grant.value.clone();
        self.pairing = Some(grant);
        code
    }
    pub fn terminal() -> Arc<Mutex<Self>> {
        // Never write pairing secrets to redirected stdout or service logs.
        let mut tty = OpenOptions::new()
            .read(true)
            .write(true)
            .open("/dev/tty")
            .expect("management requires a local terminal");
        let state = Arc::new(Mutex::new(Self::default()));
        let shared = state.clone();
        let mut reader = BufReader::new(tty.try_clone().expect("access terminal"));
        let mut issue = move || {
            let code = shared.lock().unwrap().reset();
            writeln!(
                tty,
                "Pairing code (2 min): {code}\nPress Enter here to revoke access and issue a new code."
            )
        };
        issue().expect("write to terminal");
        std::thread::spawn(move || {
            while matches!(reader.read_line(&mut String::new()), Ok(n) if n > 0) {
                if issue().is_err() {
                    break;
                }
            }
            std::process::exit(1);
        });
        state
    }
    pub fn pair(&mut self, headers: &HeaderMap) -> Option<String> {
        if !self.pairing.as_ref()?.matches(headers, "Pair ") {
            self.failures += 1;
            if self.failures >= 5 {
                self.pairing = None;
            }
            return None;
        }
        self.pairing = None;
        let grant = Grant::new(LIFETIME);
        let token = grant.value.clone();
        self.active = Some(grant);
        Some(token)
    }
    pub fn authorized(&self, headers: &HeaderMap) -> bool {
        self.active
            .as_ref()
            .is_some_and(|s| s.matches(headers, "Bearer "))
    }
    pub fn logout(&mut self, headers: &HeaderMap) -> bool {
        if !self.authorized(headers) {
            return false;
        }
        self.active = None;
        true
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn header(prefix: &str, token: &str) -> HeaderMap {
        let mut h = HeaderMap::new();
        h.insert(
            "authorization",
            format!("{prefix} {token}").parse().unwrap(),
        );
        h
    }
    #[test]
    fn five_invalid_codes_require_a_terminal_reset() {
        let mut s = Sessions::default();
        let code = header("Pair", &s.reset());
        for _ in 0..5 {
            assert!(s.pair(&HeaderMap::new()).is_none());
        }
        assert!(s.pair(&code).is_none());
        let code = header("Pair", &s.reset());
        assert!(s.pair(&code).is_some());
    }
    #[test]
    fn one_time_pairing_expiry_logout_and_revocation() {
        let mut s = Sessions::default();
        let code = header("Pair", &s.reset());
        s.pairing.as_mut().unwrap().expires = Instant::now();
        assert!(s.pair(&code).is_none());
        let code = header("Pair", &s.reset());
        assert!(!s.authorized(&code));
        let token = header("Bearer", &s.pair(&code).unwrap());
        assert!(s.pair(&code).is_none());
        assert!(s.authorized(&token));
        assert!(!s.logout(&code));
        assert!(s.logout(&token));
        assert!(!s.authorized(&token));
        let code = header("Pair", &s.reset());
        let token = header("Bearer", &s.pair(&code).unwrap());
        s.active.as_mut().unwrap().expires = Instant::now();
        assert!(!s.authorized(&token));
        s.reset();
        assert!(!s.authorized(&token));
    }
}
