use super::*;
use cells_core::member::{Claim, Command, PortalKey};
use http_body_util::BodyExt;

const VIEW: (&str, &str) = ("x-cells-view", "access");
const A: &str = "0123456789abcdef0123456789abcdef";

#[derive(Default)]
struct Desk {
    seen: Mutex<Vec<Claim>>,
    during: Mutex<Option<Box<dyn FnOnce() + Send>>>,
    fail: Mutex<Option<StatusCode>>,
    foreign: Mutex<bool>,
}
struct Agent(&'static str, Arc<Desk>);

#[async_trait::async_trait]
impl Tasks for Agent {
    async fn get(&self, path: &str) -> Result<Value, StatusCode> {
        Controller(self.0).get(path).await
    }
    async fn access(&self, wire: Vec<u8>) -> Result<Value, StatusCode> {
        let c = PortalKey::new(&[27; 32])
            .open(&wire, self.0, now())
            .expect("personal credential and portal proof");
        let owner = if *self.1.foreign.lock().unwrap() {
            "other"
        } else {
            self.0
        };
        let reply = match c.command {
            Command::Offers {} => json!({"task_owner":owner,"request_id":c.request_id,
                "observed_at":now(),"offers":[]}),
            Command::ConnectFiles { .. } => json!({"task_owner":owner,"request_id":c.request_id,
                "observed_at":now(),"offer":{"access_id":A,"agent":"dev","cell_id":format!("c-{A}"),
                "generation":1,"access":"files","expires_at":now()+15,"attached":true},"result":{}}),
            Command::Logout {} => json!({"signed_out":true}),
            _ => panic!("unexpected action"),
        };
        self.1.seen.lock().unwrap().push(c);
        if let Some(hook) = self.1.during.lock().unwrap().take() {
            hook()
        }
        if let Some(code) = *self.1.fail.lock().unwrap() {
            return Err(code);
        }
        Ok(reply)
    }
}
async fn setup() -> (App, Arc<Desk>) {
    let d = Arc::new(Desk::default());
    let app = App::with_tasks(None, |name| Box::new(Agent(name, d.clone()))).await;
    (app, d)
}
fn connect() -> String {
    json!({"action":"connect_files","access_id":A,"attachment":"b".repeat(32)}).to_string()
}

async fn post(
    app: &App,
    cookie: &str,
    csrf: &str,
    extra: &[(&str, &str)],
    payload: impl Into<Body>,
) -> Response {
    let mut req = hyper::Request::post(WORKSPACE)
        .header("host", HOST)
        .header("origin", ORIGIN)
        .header("cookie", cookie)
        .header("x-cells-csrf", csrf)
        .header("x-cells-view", "access")
        .header("content-type", "application/json");
    for &(k, v) in extra {
        req = req.header(k, v)
    }
    let v = app
        .routes
        .clone()
        .oneshot(req.body(payload.into()).unwrap())
        .await
        .unwrap();
    assert_eq!(v.headers()["cache-control"], "no-store");
    v
}

#[tokio::test]
async fn member_proof_is_unique_per_login_and_private_on_both_methods() {
    let (app, d) = setup().await;
    let (a, csrf, info) = sign_in(&app, "alice").await;
    let (b, other, _) = sign_in(&app, "alice").await;
    let list = app
        .call(WORKSPACE, &a, &[VIEW, ("x-cells-csrf", &csrf)])
        .await;
    assert_eq!(list.headers()["vary"], "x-cells-view");
    let listing = body(list).await;
    assert_eq!(listing["offers"], json!([]));
    let first = body(post(&app, &a, &csrf, &[], connect()).await).await;
    assert_eq!(first["offer"]["access_id"], A);
    assert_eq!(first["result"], json!({}));
    let second = body(post(&app, &b, &other, &[], connect()).await).await;
    assert_eq!(
        app.call(
            "/auth/logout",
            &a,
            &[("origin", ORIGIN), ("x-cells-csrf", &csrf)]
        )
        .await
        .status(),
        204
    );
    assert_eq!(post(&app, &a, &csrf, &[], connect()).await.status(), 401);
    let seen = d.seen.lock().unwrap();
    assert_eq!(seen.len(), 4);
    assert_eq!(seen[0].login, seen[1].login);
    assert_ne!(seen[1].login, seen[2].login);
    assert_eq!(seen[3].login, seen[0].login);
    assert!(matches!(seen[3].command, Command::Logout {}));
    assert_eq!(
        seen.iter()
            .map(|c| &c.request_id)
            .collect::<HashSet<_>>()
            .len(),
        4
    );
    let public = json!([info, listing, first, second]).to_string();
    for c in seen.iter() {
        assert_ne!(c.login, csrf);
        assert!(
            !a.contains(&c.login) && !public.contains(&c.login) && !public.contains(&c.request_id)
        );
    }
}

#[tokio::test]
async fn exact_selector_and_shape_are_required_before_any_private_request() {
    let (app, d) = setup().await;
    let (a, token, _) = sign_in(&app, "alice").await;
    assert_eq!(app.call(WORKSPACE, &a, &[VIEW]).await.status(), 403);
    assert_eq!(
        app.call("/api/workspace?a", &a, &[VIEW, ("x-cells-csrf", &token)])
            .await
            .status(),
        403
    );
    assert_eq!(post(&app, &a, "wrong", &[], connect()).await.status(), 403);
    for (header, status) in [
        (VIEW, 400),
        (("origin", ORIGIN), 403),
        (("x-cells-view", "streams"), 400),
        (("x-cells-csrf", token.as_str()), 403),
        (("content-type", "text/plain"), 415),
    ] {
        assert_eq!(
            post(&app, &a, &token, &[header], connect()).await.status(),
            status
        );
    }
    for data in [
        r#"{"action":"offers"}"#,
        r#"{"action":"logout"}"#,
        "{}",
        "[]",
    ] {
        assert_eq!(post(&app, &a, &token, &[], data).await.status(), 400);
    }
    assert_eq!(
        post(&app, &a, &token, &[], "a".repeat(8193)).await.status(),
        413
    );
    assert!(d.seen.lock().unwrap().is_empty());
    *d.foreign.lock().unwrap() = true;
    let reply = post(&app, &a, &token, &[], connect()).await;
    assert_eq!(reply.status(), 403);
    assert!(to_bytes(reply.into_body(), 1024).await.unwrap().is_empty());
}

fn expire(app: &App, cookie: &str, token: &str) -> impl FnOnce() + Send + Sync + use<> {
    let state = app.state.clone();
    let mut h = HeaderMap::new();
    h.insert("cookie", cookie.parse().unwrap());
    h.insert("x-cells-csrf", token.parse().unwrap());
    move || state.sessions.lock().unwrap().logout(&h).unwrap()
}

#[tokio::test]
async fn logout_fences_dispatch_and_suppresses_both_reply_and_error() {
    let (app, d) = setup().await;
    let (a, token, _) = sign_in(&app, "alice").await;
    let during = expire(&app, &a, &token);
    let mut hook = Some(during);
    let data = Full::new(Bytes::from(connect())).map_frame(move |frame| {
        hook.take().unwrap()();
        frame
    });
    assert_eq!(
        post(&app, &a, &token, &[], Body::new(data)).await.status(),
        401
    );
    assert!(d.seen.lock().unwrap().is_empty());
    for refusal in [None, Some(StatusCode::CONFLICT)] {
        let (a, token, _) = sign_in(&app, "alice").await;
        *d.during.lock().unwrap() = Some(Box::new(expire(&app, &a, &token)));
        *d.fail.lock().unwrap() = refusal;
        let response = post(&app, &a, &token, &[], connect()).await;
        assert_eq!(response.status(), 401);
        assert!(
            to_bytes(response.into_body(), 1024)
                .await
                .unwrap()
                .is_empty()
        );
    }
    assert_eq!(d.seen.lock().unwrap().len(), 2);
}
