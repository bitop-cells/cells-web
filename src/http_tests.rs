//! Exercise the actual Axum routes with a private API double. No sockets or credentials.
use super::*;
use axum::body::{Body, Bytes, to_bytes};
use http_body_util::{BodyExt, Full};
use tower::ServiceExt;

struct Fake {
    writes: Arc<Mutex<Vec<String>>>,
    journal: PathBuf,
}
#[async_trait::async_trait]
impl Controller for Fake {
    async fn send(&self, req: hyper::Request<Full<Bytes>>, _: u64) -> Result<Value, StatusCode> {
        assert!(!req.headers().contains_key("authorization"));
        assert!(!req.headers().contains_key("origin"));
        let id = format!("c-{}", "0".repeat(32));
        if req.uri().path() == format!("/v1/cells/{id}") {
            assert_eq!(req.method(), Method::GET);
            return Ok(json!({"host":"worker","state":"stopped","generation":3,"id":id}));
        }
        if req.uri().path() == "/v1/hosts" {
            assert_eq!(req.method(), Method::GET);
            return Ok(
                json!([{"host":"worker","draining":false,"accepting":true},{"host":"other","error":"offline"}]),
            );
        }
        if req.uri().path() == format!("/v1/cells/{id}/start") {
            assert_eq!(req.method(), Method::POST);
            let key = req.headers()["idempotency-key"]
                .to_str()
                .unwrap()
                .to_owned();
            assert!(self.journal.join(&key).is_file());
            assert_eq!(
                req.into_body().collect().await.unwrap().to_bytes(),
                r#"{"generation":3}"#
            );
            self.writes.lock().unwrap().push(key.clone());
            return Ok(json!({"request_id":key,"host":"worker","id":id,"state":"running"}));
        }
        assert_eq!(req.uri().path(), "/v1/hosts/worker/drain");
        assert_eq!(req.method(), Method::POST);
        let key = req.headers()["idempotency-key"]
            .to_str()
            .unwrap()
            .to_owned();
        assert!(self.journal.join(&key).is_file());
        assert_eq!(req.into_body().collect().await.unwrap().to_bytes(), "{}");
        self.writes.lock().unwrap().push(key.clone());
        Ok(json!({"request_id":key,"host":"worker","draining":true}))
    }
}
fn request(bind: &str, method: Method, path: &str, auth: &str, body: Value) -> Request {
    Request::builder()
        .uri(path)
        .method(method)
        .header("host", bind)
        .header("origin", format!("http://{bind}"))
        .header("x-cells-console", "1")
        .header("authorization", auth)
        .header("content-type", "application/json")
        .body(Body::from(body.to_string()))
        .unwrap()
}

#[tokio::test]
async fn viewer_has_no_write_routes() {
    let router = app(Arc::new(Console {
        controller: Box::new(Fake {
            writes: Default::default(),
            journal: PathBuf::new(),
        }),
        manager: None,
        me: json!({"role":"viewer"}),
    }));
    for path in ["/api/session", "/api/actions"] {
        let r = router
            .clone()
            .oneshot(request(
                VIEWER,
                Method::POST,
                path,
                "Bearer fake",
                json!({}),
            ))
            .await
            .unwrap();
        assert!(matches!(
            r.status(),
            StatusCode::METHOD_NOT_ALLOWED | StatusCode::NOT_FOUND
        ));
    }
}

#[tokio::test]
async fn unpaired_origin_replay_duplicate_and_revoked_writes_cannot_dispatch() {
    let tmp = tempfile::tempdir().unwrap();
    let sessions = Arc::new(Mutex::new(Sessions::default()));
    let code = sessions.lock().unwrap().reset();
    let writes = Arc::new(Mutex::new(Vec::new()));
    let state = Arc::new(Console {
        controller: Box::new(Fake {
            writes: writes.clone(),
            journal: tmp.path().into(),
        }),
        manager: Some(Manager {
            sessions,
            management: Management {
                principal: "alice".into(),
                journal: tmp.path().into(),
                dispatch: Default::default(),
            },
        }),
        me: json!({"principal":"alice","role":"manager"}),
    });
    let router = app(state.clone());
    let call = async |r: Request| router.clone().oneshot(r).await.unwrap();
    let submit = |auth: &str| {
        request(
            MANAGER,
            Method::POST,
            "/api/actions",
            auth,
            json!({"request_id":"a".repeat(32),"confirm":"worker","action":{"verb":"drain","host":"worker"}}),
        )
    };
    assert_eq!(call(submit("Bearer fake")).await.status(), 401);
    assert_eq!(
        call(request(MANAGER, Method::GET, "/api/me", "", Value::Null))
            .await
            .status(),
        401
    );
    let pair = || {
        request(
            MANAGER,
            Method::POST,
            "/api/session",
            &format!("Pair {code}"),
            Value::Null,
        )
    };
    let paired = call(pair()).await;
    assert_eq!(paired.status(), 200);
    assert_eq!(paired.headers()["cache-control"], "no-store");
    assert_eq!(call(pair()).await.status(), 401);
    let session: Value =
        serde_json::from_slice(&to_bytes(paired.into_body(), 4096).await.unwrap()).unwrap();
    let auth = format!("Bearer {}", session["token"].as_str().unwrap());
    let mut cross = submit(&auth);
    cross
        .headers_mut()
        .insert("origin", "http://127.0.0.1:7840".parse().unwrap());
    assert_eq!(call(cross).await.status(), 403);
    let mut duplicate = submit(&auth);
    duplicate
        .headers_mut()
        .append("authorization", auth.parse().unwrap());
    assert_eq!(call(duplicate).await.status(), 401);
    let lock = state
        .manager
        .as_ref()
        .unwrap()
        .management
        .dispatch
        .lock()
        .await;
    assert_eq!(call(submit(&auth)).await.status(), 423);
    drop(lock);
    assert!(writes.lock().unwrap().is_empty());
    assert_eq!(call(submit(&auth)).await.status(), 200);
    assert_eq!(call(submit(&auth)).await.status(), 409);
    let id = format!("c-{}", "0".repeat(32));
    let start = |generation: u64| {
        request(
            MANAGER,
            Method::POST,
            "/api/actions",
            &auth,
            json!({"request_id":"b".repeat(32),"confirm":id,"action":{"verb":"start","id":id,"generation":generation}}),
        )
    };
    assert_eq!(call(start(2)).await.status(), 412);
    assert!(!tmp.path().join("b".repeat(32)).exists());
    assert_eq!(call(start(3)).await.status(), 200);
    assert_eq!(
        call(request(
            MANAGER,
            Method::DELETE,
            "/api/session",
            &auth,
            Value::Null
        ))
        .await
        .status(),
        204
    );
    assert_eq!(call(submit(&auth)).await.status(), 401);
    assert_eq!(*writes.lock().unwrap(), ["a".repeat(32), "b".repeat(32)]);
}

fn now() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs()
}
fn inventory(observed_at: u64) -> Value {
    json!({"observed_at":observed_at,"services":[
        {"cell_id":format!("c-{}","0".repeat(32)),"host":"worker","port":8080,"expires_at":observed_at+600,"access":"unused"},
        {"cell_id":format!("c-{}","1".repeat(32)),"host":"other","port":3001,"expires_at":observed_at+60,"access":"consumed"},
    ]})
}
struct Registry {
    me: Value,
    reply: Value,
    revoke: Option<Arc<Mutex<Sessions>>>,
    reads: Arc<Mutex<Vec<String>>>,
}
#[async_trait::async_trait]
impl Controller for Registry {
    async fn send(&self, req: hyper::Request<Full<Bytes>>, _: u64) -> Result<Value, StatusCode> {
        let path = req.uri().path().to_owned();
        assert_eq!(req.method(), Method::GET);
        assert!(req.uri().query().is_none());
        assert!(!req.headers().contains_key("authorization"));
        assert!(
            req.into_body()
                .collect()
                .await
                .unwrap()
                .to_bytes()
                .is_empty()
        );
        self.reads.lock().unwrap().push(path.clone());
        match path.as_str() {
            "/v1/me" => Ok(self.me.clone()),
            "/v1/services" => {
                if let Some(sessions) = &self.revoke {
                    sessions.lock().unwrap().reset();
                }
                Ok(self.reply.clone())
            }
            _ => panic!("request outside the service inventory"),
        }
    }
}
struct Paired {
    router: Router,
    auth: String,
    reads: Arc<Mutex<Vec<String>>>,
}
impl Paired {
    async fn new(me: Value, reply: Value, revoke: bool) -> Self {
        let sessions = Arc::new(Mutex::new(Sessions::default()));
        let code = sessions.lock().unwrap().reset();
        let reads = Arc::new(Mutex::new(Vec::new()));
        let router = app(Arc::new(Console {
            controller: Box::new(Registry {
                me: me.clone(),
                reply,
                revoke: revoke.then(|| sessions.clone()),
                reads: reads.clone(),
            }),
            manager: Some(Manager {
                sessions,
                management: Management {
                    principal: "alice".into(),
                    journal: PathBuf::new(),
                    dispatch: Default::default(),
                },
            }),
            me,
        }));
        let paired = router
            .clone()
            .oneshot(request(
                MANAGER,
                Method::POST,
                "/api/session",
                &format!("Pair {code}"),
                Value::Null,
            ))
            .await
            .unwrap();
        let session: Value =
            serde_json::from_slice(&to_bytes(paired.into_body(), 4096).await.unwrap()).unwrap();
        Self {
            router,
            auth: format!("Bearer {}", session["token"].as_str().unwrap()),
            reads,
        }
    }
    async fn get(&self, path: &str, auth: &str) -> Response {
        let mut req = request(MANAGER, Method::GET, path, auth, Value::Null);
        req.headers_mut().remove("origin");
        let reply = self.router.clone().oneshot(req).await.unwrap();
        assert_eq!(reply.headers()["cache-control"], "no-store");
        reply
    }
}
fn manager() -> Value {
    json!({"principal":"alice","kind":"user","role":"manager","max_cells":2})
}

#[tokio::test]
async fn paired_manager_reads_exact_service_inventory() {
    let expected = inventory(now());
    let console = Paired::new(manager(), expected.clone(), false).await;
    for (path, auth, status) in [
        ("/api/services", "", 401),
        ("/api/services", "Bearer fake", 401),
        (
            "/api/services",
            &format!("Pair {}", &console.auth[7..]),
            401,
        ),
        ("/api/services?host=worker", console.auth.as_str(), 403),
        ("/api/services/worker", console.auth.as_str(), 404),
    ] {
        assert_eq!(console.get(path, auth).await.status(), status, "{path}");
    }
    for method in [Method::POST, Method::PUT, Method::DELETE] {
        let write = request(MANAGER, method, "/api/services", &console.auth, json!({}));
        assert_eq!(
            console
                .router
                .clone()
                .oneshot(write)
                .await
                .unwrap()
                .status(),
            405
        );
    }
    let mut cross = request(
        MANAGER,
        Method::GET,
        "/api/services",
        &console.auth,
        Value::Null,
    );
    cross
        .headers_mut()
        .insert("origin", "http://127.0.0.1:7840".parse().unwrap());
    assert_eq!(
        console
            .router
            .clone()
            .oneshot(cross)
            .await
            .unwrap()
            .status(),
        403
    );
    assert!(console.reads.lock().unwrap().is_empty());
    let reply = console.get("/api/services", &console.auth).await;
    assert_eq!(reply.status(), 200);
    let body: Value =
        serde_json::from_slice(&to_bytes(reply.into_body(), 65536).await.unwrap()).unwrap();
    assert_eq!(body, expected);
    assert_eq!(*console.reads.lock().unwrap(), ["/v1/me", "/v1/services"]);
}

#[tokio::test]
async fn viewer_has_no_service_inventory() {
    let reads = Arc::new(Mutex::new(Vec::new()));
    let router = app(Arc::new(Console {
        controller: Box::new(Registry {
            me: json!({"role":"viewer"}),
            reply: inventory(now()),
            revoke: None,
            reads: reads.clone(),
        }),
        manager: None,
        me: json!({"role":"viewer"}),
    }));
    for auth in ["", "Bearer fake"] {
        let mut req = request(VIEWER, Method::GET, "/api/services", auth, Value::Null);
        req.headers_mut().remove("origin");
        assert_eq!(router.clone().oneshot(req).await.unwrap().status(), 404);
    }
    assert!(reads.lock().unwrap().is_empty());
}

#[tokio::test]
async fn service_inventory_fails_closed_on_identity_session_and_data() {
    for role in ["viewer", "operator", "runner", "member"] {
        let mut me = manager();
        me["role"] = json!(role);
        let console = Paired::new(me, inventory(now()), false).await;
        let reply = console.get("/api/services", &console.auth).await;
        assert_eq!(reply.status(), 403, "{role}");
        assert_eq!(*console.reads.lock().unwrap(), ["/v1/me"]);
    }
    let mut other = manager();
    other["principal"] = json!("bob");
    let console = Paired::new(other, inventory(now()), false).await;
    assert_eq!(
        console.get("/api/services", &console.auth).await.status(),
        403
    );

    // The terminal revokes the tab while the private API reply is in flight.
    let console = Paired::new(manager(), inventory(now()), true).await;
    let reply = console.get("/api/services", &console.auth).await;
    assert_eq!(reply.status(), 401);
    assert!(to_bytes(reply.into_body(), 4096).await.unwrap().is_empty());

    let mut extra = inventory(now());
    extra["services"][0]["token"] = json!("private");
    let mut address = inventory(now());
    address["services"][1]["host"] = json!("10.0.0.7");
    let mut privileged = inventory(now());
    privileged["services"][1]["port"] = json!(1023);
    let mut many = inventory(now());
    many["services"] = json!(vec![many["services"][0].clone(); 257]);
    for reply in [
        inventory(now() - 3600),
        inventory(now() + 3600),
        extra,
        address,
        privileged,
        many,
        json!({"error":"offline"}),
        json!([]),
    ] {
        let console = Paired::new(manager(), reply.clone(), false).await;
        let got = console.get("/api/services", &console.auth).await;
        assert_eq!(got.status(), 502, "{reply}");
        assert!(to_bytes(got.into_body(), 4096).await.unwrap().is_empty());
    }
}
