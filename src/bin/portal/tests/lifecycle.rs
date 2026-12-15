use super::*;
use cells_core::member::{
    PortalKey,
    lifecycle::{Action, Claim, Command, Offer},
};
use hyper::body::Frame;
use std::{
    pin::Pin,
    task::{Context, Poll, ready},
};
use tokio::sync::oneshot;

const VIEW: (&str, &str) = ("x-cells-view", "lifecycle");
const ORIGIN_HEADER: (&str, &str) = ("origin", ORIGIN);
const JSON: (&str, &str) = ("content-type", "application/json");
const CSRF: &str = "x-cells-csrf";
const ID: &str = "0123456789abcdef0123456789abcdef";
const CELL: &str = "c-ffeeddccbbaa99887766554433221100";

fn confirm() -> Value {
    json!({"op":"confirm","approval_id":ID,"cell_id":CELL,"generation":7,"action":"start"})
}

fn offer(at: u64) -> Offer {
    Offer {
        approval_id: ID.into(),
        agent: "dev".into(),
        cell_id: CELL.into(),
        generation: 7,
        action: Action::Start,
        expires_at: at + 15,
    }
}

type Edit = Box<dyn FnOnce(&mut Value) -> Result<(), StatusCode> + Send>;

#[derive(Default)]
struct Desk {
    seen: Mutex<Vec<Claim>>,
    edit: Mutex<Option<Edit>>,
}

impl Desk {
    // Even a rejected private reply must correspond to exactly one signed request.
    async fn rejected_once(
        &self,
        app: &App,
        cookie: &str,
        token: &str,
        input: Option<Value>,
        status: u16,
    ) {
        let (r, expected) = match input {
            None => (
                app.call(WORKSPACE, cookie, &[VIEW, (CSRF, token)]).await,
                json!({"op":"offers"}),
            ),
            Some(v) => (post(app, cookie, token, v.to_string()).await, v),
        };
        empty(r, status).await;
        let mut seen = self.seen.lock().unwrap();
        assert_eq!(seen.len(), 1);
        assert_eq!(json!(seen.pop().unwrap().command), expected);
    }
}

struct Agent(&'static str, Arc<Desk>);

#[async_trait::async_trait]
impl Tasks for Agent {
    async fn get(&self, path: &str) -> Result<Value, StatusCode> {
        assert_eq!(path, "/v1/me");
        Controller(self.0).get(path).await
    }

    // With both features enabled only logout should also use the access key.
    #[cfg(feature = "member")]
    async fn access(&self, wire: Vec<u8>) -> Result<Value, StatusCode> {
        let c = PortalKey::new(&[27; 32])
            .open(&wire, self.0, now())
            .unwrap();
        assert!(matches!(c.command, cells_core::member::Command::Logout {}));
        Ok(json!({"signed_out":true}))
    }

    async fn lifecycle(&self, wire: Vec<u8>) -> Result<Value, StatusCode> {
        let at = now();
        let c = PortalKey::new(&[29; 32])
            .open_lifecycle(&wire, self.0, at)
            .expect("lifecycle proof for the personal credential");
        let access_key = PortalKey::new(&[27; 32]);
        assert!(access_key.open_lifecycle(&wire, self.0, at).is_none());
        let mut reply = json!({"task_owner":self.0,"login":c.login,
            "request_id":c.request_id,"observed_at":c.issued_at});
        match c.command {
            Command::Offers {} => reply["offers"] = json!([offer(c.issued_at)]),
            Command::Confirm { .. } => {
                reply["offer"] = json!(offer(c.issued_at));
                reply["result"] = json!({"state":"running","generation":8});
            }
            Command::Logout {} => reply = json!({"signed_out":true}),
        }
        self.1.seen.lock().unwrap().push(c);
        let edit = self.1.edit.lock().unwrap().take();
        if let Some(edit) = edit {
            edit(&mut reply)?;
        }
        Ok(reply)
    }
}

async fn setup() -> (App, Arc<Desk>) {
    let desk = Arc::new(Desk::default());
    let app = App::with_tasks(None, |name| Box::new(Agent(name, desk.clone()))).await;
    (app, desk)
}

async fn request(
    app: &App,
    method: Method,
    cookie: &str,
    headers: &[(&str, &str)],
    data: impl Into<Body>,
) -> Response {
    let mut req = hyper::Request::builder()
        .method(method)
        .uri(WORKSPACE)
        .header("host", HOST);
    if !cookie.is_empty() {
        req = req.header("cookie", cookie);
    }
    for &(name, value) in headers {
        req = req.header(name, value);
    }
    let req = req.body(data.into()).unwrap();
    let r = app.routes.clone().oneshot(req).await.unwrap();
    assert_eq!(r.headers()["cache-control"], "no-store");
    r
}

async fn post(app: &App, cookie: &str, token: &str, data: impl Into<Body>) -> Response {
    let headers = [VIEW, ORIGIN_HEADER, (CSRF, token), JSON];
    request(app, Method::POST, cookie, &headers, data).await
}

async fn empty(r: Response, status: u16) {
    assert_eq!(r.status(), status);
    assert!(to_bytes(r.into_body(), 1024).await.unwrap().is_empty());
}

#[tokio::test]
async fn signed_offers_one_confirmation_and_logout_bind_the_private_login() {
    let (app, desk) = setup().await;
    let (a, token, info) = sign_in(&app, "alice").await;
    let (b, other, _) = sign_in(&app, "alice").await;
    let mut h = HeaderMap::new();
    h.insert("cookie", a.parse().unwrap());
    let state = app.state.clone();
    let login = {
        let sessions = state.sessions.lock().unwrap();
        sessions.current(&h).unwrap().login.clone()
    };
    let csrf = (CSRF, token.as_str());
    let list = app.call(WORKSPACE, &a, &[VIEW, csrf]).await;
    assert_eq!(list.headers()["vary"], VIEW.0);
    let list = body(list).await;
    let input = confirm().to_string();
    empty(post(&app, &a, &other, input.clone()).await, 403).await;
    let result = post(&app, &a, &token, format!("{input:<256}")).await;
    assert_eq!(result.headers()["vary"], VIEW.0);
    let result = body(result).await;
    *desk.edit.lock().unwrap() = Some(Box::new(move |_| {
        assert!(state.sessions.try_lock().unwrap().current(&h).is_none());
        Err(StatusCode::GATEWAY_TIMEOUT)
    }));
    let logout = app.call("/auth/logout", &a, &[ORIGIN_HEADER, csrf]).await;
    empty(logout, 204).await;
    empty(post(&app, &a, &token, input).await, 401).await;
    let second = body(app.call(WORKSPACE, &b, &[VIEW, (CSRF, &other)]).await).await;

    let seen = desk.seen.lock().unwrap();
    assert_eq!(seen.len(), 4);
    assert!(matches!(seen[0].command, Command::Offers {}));
    assert_eq!(json!(seen[1].command), confirm());
    assert!(matches!(seen[2].command, Command::Logout {}));
    assert!(matches!(seen[3].command, Command::Offers {}));
    assert!(seen[..3].iter().all(|c| c.login == login));
    assert_ne!(seen[3].login, login);
    let at = seen[0].issued_at;
    assert_eq!(list, json!({"observed_at":at,"offers":[offer(at)]}));
    let at = seen[1].issued_at;
    assert_eq!(
        result,
        json!({"observed_at":at,"offer":offer(at),"result":{"state":"running","generation":8}})
    );
    let public = json!([a, b, token, other, info, list, result, second]).to_string();
    let mut ids = HashSet::new();
    for c in seen.iter() {
        assert_eq!(c.owner, "alice");
        assert!(ids.insert(&c.request_id));
        assert!(!public.contains(&c.login) && !public.contains(&c.request_id));
    }
}

#[tokio::test]
async fn only_an_exact_bound_same_origin_request_can_dispatch() {
    let (app, desk) = setup().await;
    let (cookie, token, _) = sign_in(&app, "alice").await;
    let a = cookie.as_str();
    let csrf = (CSRF, token.as_str());
    for (who, mut headers, status) in [
        ("", vec![VIEW, csrf], 401),
        (a, vec![VIEW], 403),
        (a, vec![VIEW, (CSRF, "wrong")], 403),
        (a, vec![VIEW, csrf, csrf], 403),
        (a, vec![VIEW, csrf, ("sec-fetch-site", "cross-site")], 403),
        (a, vec![csrf, (VIEW.0, "Lifecycle")], 400),
        (a, vec![csrf, (VIEW.0, "lifecycle, access")], 400),
        (a, vec![csrf, VIEW, VIEW], 400),
        (a, vec![csrf, VIEW, STREAMS], 400),
    ] {
        empty(app.call(WORKSPACE, who, &headers).await, status).await;
        headers.extend([ORIGIN_HEADER, JSON]);
        let r = request(&app, Method::POST, who, &headers, confirm().to_string()).await;
        empty(r, status).await;
    }
    empty(app.call("/api/workspace?x", a, &[VIEW, csrf]).await, 403).await;
    let other = app.call("/api/workspace/lifecycle", a, &[VIEW, csrf]).await;
    empty(other, 404).await;
    empty(request(&app, Method::HEAD, a, &[VIEW, csrf], "").await, 405).await;
    for extra in [("content-length", "1"), ("transfer-encoding", "chunked")] {
        let r = request(&app, Method::GET, a, &[VIEW, csrf, extra], "x").await;
        empty(r, 400).await;
    }
    for (headers, status) in [
        (vec![ORIGIN_HEADER, csrf, JSON], 405),
        (vec![ORIGIN_HEADER, csrf, JSON, STREAMS], 405),
        (vec![ORIGIN_HEADER, csrf, JSON, (VIEW.0, "access")], 400),
        (vec![VIEW, csrf, JSON], 403),
        (
            vec![VIEW, csrf, JSON, ("origin", "https://evil.example.test")],
            403,
        ),
        (
            vec![VIEW, csrf, ORIGIN_HEADER, ("content-type", "text/plain")],
            415,
        ),
    ] {
        let r = request(&app, Method::POST, a, &headers, confirm().to_string()).await;
        empty(r, status).await;
    }
    assert!(desk.seen.lock().unwrap().is_empty());
}

#[tokio::test]
async fn missing_lifecycle_key_disables_both_methods() {
    let (mut app, desk) = setup().await;
    // Release the router's state handles before changing the fixture.
    app.routes = Router::new();
    Arc::get_mut(&mut app.state).unwrap().lifecycle_proof = None;
    app.routes = router(app.state.clone(), app._dir.path().to_owned());
    let (a, token, _) = sign_in(&app, "alice").await;
    empty(app.call(WORKSPACE, &a, &[VIEW, (CSRF, &token)]).await, 503).await;
    empty(post(&app, &a, &token, confirm().to_string()).await, 503).await;
    assert!(desk.seen.lock().unwrap().is_empty());
}

#[tokio::test]
async fn confirmation_requires_one_bounded_command_and_an_exact_offer_match() {
    let (app, desk) = setup().await;
    let (a, token, _) = sign_in(&app, "alice").await;
    let valid = confirm().to_string();
    for bad in [
        r#"{"op":"offers"}"#.into(),
        r#"{"op":"logout"}"#.into(),
        format!("[{valid}]"),
        valid.replace("start", "restart"),
        valid.replace(CELL, ID),
        valid.replace(ID, "short"),
        valid.replace(r#""generation":7"#, r#""generation":0"#),
        valid.replace('{', r#"{"action":"stop","#),
        valid.replace('{', r#"{"login":"spoofed","#),
    ] {
        empty(post(&app, &a, &token, bad).await, 400).await;
    }
    empty(post(&app, &a, &token, format!("{valid:<257}")).await, 413).await;
    assert!(desk.seen.lock().unwrap().is_empty());

    // The controller always returns the original offer, even for a different target.
    for (key, value) in [
        ("approval_id", json!("c".repeat(32))),
        ("cell_id", json!(format!("c-{ID}"))),
        ("generation", json!(6)),
        ("action", json!("delete")),
    ] {
        let mut input = confirm();
        input[key] = value;
        desk.rejected_once(&app, &a, &token, Some(input), 502).await;
    }
}

#[tokio::test]
async fn private_replies_must_match_and_uncertain_confirmations_are_never_retried() {
    let (app, desk) = setup().await;
    let (cookie, token, _) = sign_in(&app, "bob").await;
    for (input, path, key, value, status) in [
        (None, "", "task_owner", json!("alice"), 403),
        (None, "", "login", json!("a".repeat(64)), 502),
        (None, "/offers/0", "private", json!("internal"), 502),
        (Some(confirm()), "", "task_owner", json!("alice"), 403),
        (Some(confirm()), "", "task_owner", Value::Null, 403),
        (Some(confirm()), "", "login", json!("a".repeat(64)), 502),
        (
            Some(confirm()),
            "",
            "request_id",
            json!("b".repeat(32)),
            502,
        ),
        (Some(confirm()), "/result", "state", json!("unknown"), 502),
        (Some(confirm()), "/result", "generation", json!(7), 502),
        (
            Some(confirm()),
            "/result",
            "private",
            json!("internal"),
            502,
        ),
    ] {
        *desk.edit.lock().unwrap() = Some(Box::new(move |v| {
            v.pointer_mut(path).unwrap()[key] = value;
            Ok(())
        }));
        desk.rejected_once(&app, &cookie, &token, input, status)
            .await;
    }
    for code in [StatusCode::GATEWAY_TIMEOUT, StatusCode::BAD_GATEWAY] {
        *desk.edit.lock().unwrap() = Some(Box::new(move |_| Err(code)));
        desk.rejected_once(&app, &cookie, &token, Some(confirm()), code.as_u16())
            .await;
    }
}

// Signal the first body poll, then wait for the test to release the bytes.
struct Blocked(
    Option<oneshot::Sender<()>>,
    Option<oneshot::Receiver<Bytes>>,
);
impl hyper::body::Body for Blocked {
    type Data = Bytes;
    type Error = std::convert::Infallible;

    fn poll_frame(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, Self::Error>>> {
        if let Some(started) = self.0.take() {
            started.send(()).unwrap();
        }
        let Some(rx) = &mut self.1 else {
            return Poll::Ready(None);
        };
        let bytes = ready!(Pin::new(rx).poll(cx)).unwrap();
        self.1 = None;
        Poll::Ready(Some(Ok(Frame::data(bytes))))
    }
}

#[tokio::test]
async fn logout_while_the_post_body_is_blocked_prevents_dispatch() {
    let (app, desk) = setup().await;
    let (a, token, _) = sign_in(&app, "alice").await;
    let (started, reading) = oneshot::channel();
    let (send, receive) = oneshot::channel();
    let data = Body::new(Blocked(Some(started), Some(receive)));
    let (reply, ()) = tokio::join!(post(&app, &a, &token, data), async {
        reading.await.unwrap();
        let headers = [ORIGIN_HEADER, (CSRF, token.as_str())];
        empty(app.call("/auth/logout", &a, &headers).await, 204).await;
        send.send(Bytes::from(confirm().to_string())).unwrap();
    });
    empty(reply, 401).await;
    let seen = desk.seen.lock().unwrap();
    assert_eq!(seen.len(), 1);
    assert!(matches!(seen[0].command, Command::Logout {}));
}

#[tokio::test]
async fn expired_or_replaced_sessions_cannot_receive_a_reply_or_error() {
    let (app, desk) = setup().await;
    let member = app.state.members["subject-a"].clone();
    let expired = app
        .state
        .sessions
        .lock()
        .unwrap()
        .open(&HeaderMap::new(), member, Duration::ZERO, None)
        .unwrap();
    let cookie = expired.to_str().unwrap().split(';').next().unwrap();
    let get = app
        .call(WORKSPACE, cookie, &[VIEW, (CSRF, "expired")])
        .await;
    empty(get, 401).await;
    let r = post(&app, cookie, "expired", confirm().to_string()).await;
    empty(r, 401).await;
    assert!(desk.seen.lock().unwrap().is_empty());

    for (input, outcome) in [
        (None, Ok(())),
        (Some(confirm()), Ok(())),
        (Some(confirm()), Err(StatusCode::CONFLICT)),
    ] {
        let (a, token, _) = sign_in(&app, "alice").await;
        let state = app.state.clone();
        let mut h = HeaderMap::new();
        h.insert("cookie", a.parse().unwrap());
        *desk.edit.lock().unwrap() = Some(Box::new(move |_| {
            let member = state.members["subject-a"].clone();
            let mut sessions = state.sessions.lock().unwrap();
            sessions
                .open(&h, member, Duration::from_secs(60), None)
                .unwrap();
            outcome
        }));
        desk.rejected_once(&app, &a, &token, input, 401).await;
    }
}
