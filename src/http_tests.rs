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
