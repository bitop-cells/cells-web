use super::*;
use cells_core::member::policy::{Change, Claim, Command, PortalKey, Runner};
use cells_web::controller::Controller as FleetController;
use http_body_util::BodyExt;
use tokio::sync::oneshot;

const POLICY: &str = "/api/admin/runner-policy";
const MANAGER: &str = "alice-fleet";
const CSRF: &str = "x-cells-csrf";
const ORIGIN_HEADER: (&str, &str) = ("origin", ORIGIN);
const JSON: (&str, &str) = ("content-type", "application/json");

fn change(at: u64) -> Change {
    Change {
        observed_at: at,
        runner: Runner {
            name: "build-1".into(),
            owner: "bob".into(),
            network: "project".into(),
            maximum: 6,
            quota: 3,
            paused: false,
            used: 2,
            revision: 4,
        },
        quota: 5,
        paused: true,
    }
}

fn snapshot(at: u64, applied: bool) -> Value {
    let mut row = change(at).runner;
    let mut history = vec![];
    if applied {
        row.quota = 5;
        row.paused = true;
        row.revision = 9;
        history.push(json!({
            "runner":"build-1","revision":9,"at":at,"by":MANAGER,
            "previous_quota":3,"quota":5,"previous_paused":false,"paused":true,
            "used":2,"maximum":6
        }));
    }
    json!({"observed_at":at,"runners":[row],"history":history})
}

enum ReplyFault {
    Replace(&'static str, Value),
    Timeout,
    Hold(oneshot::Sender<()>, oneshot::Receiver<()>),
}

#[derive(Default)]
struct Log {
    checks: usize,
    claims: Vec<Claim>,
    wrong_manager: bool,
    next: Option<ReplyFault>,
}

#[derive(Clone, Default)]
struct Manager(Arc<Mutex<Log>>);

impl Manager {
    fn calls(&self) -> (usize, usize) {
        let log = self.0.lock().unwrap();
        (log.checks, log.claims.len())
    }
}

#[async_trait::async_trait]
impl FleetController for Manager {
    async fn send(
        &self,
        req: hyper::Request<Full<Bytes>>,
        seconds: u64,
    ) -> Result<Value, StatusCode> {
        assert_eq!(req.headers()["host"], NAME);
        for name in [
            "cookie",
            CSRF,
            "authorization",
            "origin",
            "idempotency-key",
            "x-cells-view",
        ] {
            assert!(!req.headers().contains_key(name), "{name}");
        }
        if req.uri() == "/v1/me" {
            let mut me = ManagerClient.send(req, seconds).await?;
            let mut log = self.0.lock().unwrap();
            log.checks += 1;
            if log.wrong_manager {
                me["principal"] = json!("alice");
            }
            return Ok(me);
        }
        assert_eq!(req.method(), Method::POST);
        assert_eq!(req.uri(), "/v1/admin/runner-policy");
        assert_eq!(req.headers()["content-type"], "application/json");
        assert_eq!(seconds, 5);
        let wire = req.into_body().collect().await.unwrap().to_bytes();
        let key = PortalKey::new(&[41; 32]);
        let at = now();
        let c = key.open_policy(&wire, MANAGER, at).expect("manager proof");
        assert!(key.open_policy(&wire, "alice", at).is_none());
        let view = snapshot(c.issued_at, matches!(c.command, Command::Apply { .. }));
        let mut reply = json!({
            "principal":MANAGER,"login":c.login,"request_id":c.request_id,"snapshot":view
        });
        let fault = {
            let mut log = self.0.lock().unwrap();
            log.claims.push(c);
            log.next.take()
        };
        match fault {
            Some(ReplyFault::Replace(path, v)) => *reply.pointer_mut(path).unwrap() = v,
            Some(ReplyFault::Timeout) => return Err(StatusCode::GATEWAY_TIMEOUT),
            Some(ReplyFault::Hold(sent, release)) => {
                sent.send(()).unwrap();
                release.await.unwrap();
            }
            None => {}
        }
        Ok(reply)
    }
}

async fn setup(role: fleet::Role) -> (App, Manager, tempfile::TempDir) {
    let manager = Manager::default();
    let tmp = tempfile::tempdir().unwrap();
    let app = App::with_grant(Some(Arc::new(fleet::Fleet {
        role,
        client: Box::new(manager.clone()),
        management: cells_web::actions::Management {
            principal: MANAGER.into(),
            journal: tmp.path().to_owned(),
            dispatch: Default::default(),
        },
    })))
    .await;
    (app, manager, tmp)
}

async fn request(
    app: &App,
    method: Method,
    cookie: &str,
    headers: &[(&str, &str)],
    data: impl Into<Body>,
) -> Response {
    let mut req = hyper::Request::builder()
        .uri(POLICY)
        .method(method)
        .header("host", HOST)
        .header("cookie", cookie);
    for &(name, value) in headers {
        req = req.header(name, value);
    }
    let req = req.body(data.into()).unwrap();
    let r = app.routes.clone().oneshot(req).await.unwrap();
    assert_eq!(r.headers()["cache-control"], "no-store");
    r
}

async fn post(app: &App, cookie: &str, token: &str, data: String) -> Response {
    let headers = [ORIGIN_HEADER, JSON, (CSRF, token)];
    request(app, Method::POST, cookie, &headers, data).await
}

async fn review(app: &App, cookie: &str, token: &str) -> Change {
    let view = body(app.call(POLICY, cookie, &[(CSRF, token)]).await).await;
    let at = view["observed_at"].as_u64().unwrap();
    assert_eq!(view, snapshot(at, false));
    change(at)
}

async fn empty(r: Response, status: u16) {
    assert_eq!(r.status(), status);
    assert!(to_bytes(r.into_body(), 1024).await.unwrap().is_empty());
}

#[tokio::test]
async fn members_and_operators_cannot_even_probe_the_manager() {
    for (role, code, expected) in [
        (fleet::Role::Operator, "ops", json!("operator")),
        (fleet::Role::Admin, "alice", Value::Null),
    ] {
        let (app, manager, _tmp) = setup(role).await;
        let (cookie, token, info) = sign_in(&app, code).await;
        assert_eq!(info["fleet_role"], expected);
        let get = app.call(POLICY, &cookie, &[(CSRF, &token)]).await;
        let set = post(&app, &cookie, &token, json!(change(now())).to_string()).await;
        assert_eq!(manager.calls(), (0, 0));
        empty(get, 403).await;
        empty(set, 403).await;
    }
}

#[tokio::test]
async fn only_bound_unambiguous_requests_reach_the_fleet() {
    let (app, manager, _tmp) = setup(fleet::Role::Admin).await;
    let (a, token, _) = sign_in(&app, "admin").await;
    let csrf = (CSRF, token.as_str());
    let input = json!(change(now())).to_string();
    for (mut headers, status) in [
        (vec![], 403),
        (vec![(CSRF, "wrong")], 403),
        (vec![csrf, csrf], 403),
        (vec![csrf, ("x-cells-view", "policy")], 400),
        (vec![csrf, ("idempotency-key", TASK)], 400),
    ] {
        empty(app.call(POLICY, &a, &headers).await, status).await;
        headers.extend([ORIGIN_HEADER, JSON]);
        let r = request(&app, Method::POST, &a, &headers, input.clone()).await;
        empty(r, status).await;
    }
    let query = format!("{POLICY}?runner=build-1");
    empty(app.call(&query, &a, &[csrf]).await, 403).await;
    for method in [Method::HEAD, Method::PUT] {
        empty(request(&app, method, &a, &[csrf], "").await, 405).await;
    }
    empty(request(&app, Method::GET, &a, &[csrf], "x").await, 400).await;
    let mut forged = json!(change(now()));
    forged["principal"] = json!(MANAGER);
    empty(post(&app, &a, &token, forged.to_string()).await, 400).await;
    empty(post(&app, &a, &token, format!("{input:<2049}")).await, 400).await;
    assert_eq!(manager.calls(), (0, 0));
}

#[tokio::test]
async fn applying_requires_a_review_of_the_exact_row_and_time() {
    let (app, manager, _tmp) = setup(fleet::Role::Admin).await;
    let (a, token, _) = sign_in(&app, "admin").await;
    let input = json!(change(now())).to_string();
    empty(post(&app, &a, &token, input).await, 409).await;
    assert_eq!(manager.calls(), (0, 0));

    // Each structurally valid substitution also spends the original review.
    for (path, value) in [
        ("/runner/name", json!("build-2")),
        ("/runner/revision", json!(5)),
        ("/observed_at", json!(now() - 1)),
    ] {
        let mut edit = json!(review(&app, &a, &token).await);
        let original = edit.to_string();
        *edit.pointer_mut(path).unwrap() = value;
        let before = manager.calls();
        empty(post(&app, &a, &token, edit.to_string()).await, 409).await;
        empty(post(&app, &a, &token, original).await, 409).await;
        assert_eq!(manager.calls(), before);
    }
}

#[tokio::test]
async fn signed_commands_bind_the_private_login_and_return_only_snapshots() {
    let (app, manager, _tmp) = setup(fleet::Role::Admin).await;
    let (a, token, first) = sign_in(&app, "admin").await;
    let (b, other, second) = sign_in(&app, "admin").await;
    assert_eq!(first["name"], second["name"]);
    assert_ne!(a, b);
    let mut h = HeaderMap::new();
    h.insert("cookie", a.parse().unwrap());
    let login = {
        let sessions = app.state.sessions.lock().unwrap();
        sessions.current(&h).unwrap().login.clone()
    };
    let edit = review(&app, &a, &token).await;
    let input = json!(edit).to_string();
    // Another login for this manager cannot use or consume the first review.
    empty(post(&app, &b, &other, input.clone()).await, 409).await;
    assert_eq!(manager.calls(), (1, 1));
    let result = body(post(&app, &a, &token, format!("{input:<2048}")).await).await;
    empty(post(&app, &a, &token, input).await, 409).await;
    assert_eq!(manager.calls(), (2, 2));
    let log = manager.0.lock().unwrap();
    let claims = &log.claims;
    assert_eq!(claims[0].command, Command::Inspect {});
    assert_eq!(claims[1].command, Command::Apply { change: edit });
    assert_eq!(result, snapshot(claims[1].issued_at, true));
    assert_ne!(claims[0].request_id, claims[1].request_id);
    let public = json!([a, token, first, result]).to_string();
    for c in claims {
        assert_eq!(c.principal, MANAGER);
        assert_eq!(c.login, login);
        assert_eq!(c.ends_at, c.issued_at + 5);
        assert!(!public.contains(&c.login) && !public.contains(&c.request_id));
    }
}

#[tokio::test]
async fn manager_identity_is_rechecked_before_applying() {
    let (app, manager, _tmp) = setup(fleet::Role::Admin).await;
    let (a, token, _) = sign_in(&app, "admin").await;
    let input = json!(review(&app, &a, &token).await).to_string();
    manager.0.lock().unwrap().wrong_manager = true;
    empty(post(&app, &a, &token, input.clone()).await, 403).await;
    empty(post(&app, &a, &token, input).await, 409).await;
    empty(app.call(POLICY, &a, &[(CSRF, &token)]).await, 403).await;
    assert_eq!(manager.calls(), (3, 1));
}

#[tokio::test]
async fn replayed_inspection_cannot_refresh_or_preserve_a_review() {
    let (app, manager, _tmp) = setup(fleet::Role::Admin).await;
    let (a, token, _) = sign_in(&app, "admin").await;
    let input = json!(review(&app, &a, &token).await).to_string();
    let id = manager.0.lock().unwrap().claims[0].request_id.clone();
    manager.0.lock().unwrap().next = Some(ReplyFault::Replace("/request_id", json!(id)));
    empty(app.call(POLICY, &a, &[(CSRF, &token)]).await, 502).await;
    empty(post(&app, &a, &token, input).await, 409).await;
    assert_eq!(manager.calls(), (2, 2));
}

#[tokio::test]
async fn uncertain_or_mismatched_replies_are_never_retried() {
    use ReplyFault::{Replace, Timeout};
    let (app, manager, _tmp) = setup(fleet::Role::Admin).await;
    let (a, token, _) = sign_in(&app, "admin").await;
    for fault in [
        Timeout,
        Replace("/principal", json!("alice")),
        Replace("/login", json!("b".repeat(64))),
        Replace("/request_id", json!("c".repeat(32))),
        Replace("/snapshot/runners/0/quota", json!(4)),
        Replace("/snapshot/history/0/by", json!("bob")),
        Replace("/snapshot/history/0/paused", json!("true")),
        Replace("/snapshot/history", json!([])),
    ] {
        let input = json!(review(&app, &a, &token).await).to_string();
        let before = manager.calls();
        manager.0.lock().unwrap().next = Some(fault);
        empty(post(&app, &a, &token, input.clone()).await, 502).await;
        empty(post(&app, &a, &token, input).await, 409).await;
        assert_eq!(manager.calls(), (before.0 + 1, before.1 + 1));
    }
}

#[tokio::test]
async fn logout_discards_an_in_flight_acknowledgement() {
    let (app, manager, _tmp) = setup(fleet::Role::Admin).await;
    let (a, token, _) = sign_in(&app, "admin").await;
    let input = json!(review(&app, &a, &token).await).to_string();
    let (sent, started) = oneshot::channel();
    let (release, wait) = oneshot::channel();
    manager.0.lock().unwrap().next = Some(ReplyFault::Hold(sent, wait));
    let applying = post(&app, &a, &token, input.clone());
    tokio::pin!(applying);
    tokio::select! {
        r = &mut applying => panic!("POST ended before dispatch: {}", r.status()),
        ready = started => ready.unwrap(),
    }
    let duplicate = tokio::time::timeout(Duration::from_secs(1), post(&app, &a, &token, input))
        .await
        .expect("a concurrent confirmation must not queue behind the first");
    empty(duplicate, 409).await;
    let headers = [ORIGIN_HEADER, (CSRF, token.as_str())];
    empty(app.call("/auth/logout", &a, &headers).await, 204).await;
    release.send(()).unwrap();
    empty(applying.await, 401).await;
    assert_eq!(manager.calls(), (2, 2));
}
