//! Real discovery, signed ID tokens, one-time code state and the Axum router.
//! Only the two outbound network boundaries are replaced by isolated fixtures.
use super::*;
use axum::body::{Body, to_bytes};
use chrono::Utc;
use openidconnect::{
    AccessToken, Audience, HttpRequest, HttpResponse, IdToken, IdTokenClaims, IssuerUrl,
    JsonWebKeyId, Nonce, PkceCodeChallenge, PkceCodeVerifier, PrivateSigningKey, StandardClaims,
    SubjectIdentifier,
    core::*,
    url::{Url, form_urlencoded},
};
use rsa::pkcs1::EncodeRsaPrivateKey;
use std::{io, sync::OnceLock};
use tower::ServiceExt;

const ISSUER: &str = "https://auth.example.test/";
const ORIGIN: &str = "https://cells.example.test";
const HOST: &str = "cells.example.test";
const CLIENT: &str = "test-client";
const TASK: &str = "123456789012345678901234567890ab";

fn key() -> &'static CoreRsaPrivateSigningKey {
    static KEY: OnceLock<CoreRsaPrivateSigningKey> = OnceLock::new();
    KEY.get_or_init(|| {
        let key = rsa::RsaPrivateKey::new(&mut rand::rngs::OsRng, 2048).unwrap();
        let pem = key.to_pkcs1_pem(rsa::pkcs1::LineEnding::LF).unwrap();
        CoreRsaPrivateSigningKey::from_pem(&pem, Some(JsonWebKeyId::new("fixture".into()))).unwrap()
    })
}

#[derive(Default)]
struct Issuer {
    expected: Mutex<Option<(String, String)>>,
    unexpected_jwks: bool,
}
impl Issuer {
    fn token(&self, body: &[u8]) -> Value {
        let params: HashMap<_, _> = form_urlencoded::parse(body).into_owned().collect();
        let (nonce, challenge) = self.expected.lock().unwrap().take().unwrap();
        let computed = PkceCodeChallenge::from_code_verifier_sha256(&PkceCodeVerifier::new(
            params["code_verifier"].clone(),
        ));
        assert_eq!(computed.as_str(), challenge);
        assert_eq!(params["grant_type"], "authorization_code");
        assert_eq!(params["redirect_uri"], format!("{ORIGIN}/auth/callback"));
        let code = params["code"].as_str();
        let sub = match code {
            "unknown" => "unmapped",
            "bob" => "subject-b",
            _ => "subject-a",
        };
        let group = if code == "wrong-group" {
            "cells-admins"
        } else {
            "cells-users"
        };
        let aud = if code == "wrong-aud" { "other" } else { CLIENT };
        let issuer = if code == "wrong-iss" {
            "https://evil.example.test/"
        } else {
            ISSUER
        };
        let nonce = if code == "wrong-nonce" {
            "stale".into()
        } else {
            nonce
        };
        let lifetime = if code == "expired" { -10 } else { 300 };
        let claims = IdTokenClaims::new(
            IssuerUrl::new(issuer.into()).unwrap(),
            vec![Audience::new(aud.into())],
            Utc::now() + chrono::Duration::seconds(lifetime),
            Utc::now(),
            StandardClaims::<CoreGenderClaim>::new(SubjectIdentifier::new(sub.into())),
            identity::Membership {
                groups: match code {
                    "admin" | "bob" => vec![group.to_owned(), "cells-admins".into()],
                    "ops" => vec![group.to_owned(), "cells-operators".into()],
                    _ => vec![group.to_owned()],
                },
            },
        )
        .set_nonce(Some(Nonce::new(nonce)));
        let token: IdToken<_, _, CoreJweContentEncryptionAlgorithm, _> = IdToken::new(
            claims,
            key(),
            CoreJwsSigningAlgorithm::RsaSsaPkcs1V15Sha256,
            Some(&AccessToken::new("test-access".into())),
            None,
        )
        .unwrap();
        let mut signed = token.to_string();
        if code == "bad-signature" {
            let i = signed.rfind('.').unwrap() + 1;
            let replace = if signed.as_bytes()[i] == b'A' {
                "Z"
            } else {
                "A"
            };
            signed.replace_range(i..i + 1, replace);
        }
        json!({"access_token":"test-access","token_type":"Bearer","id_token":signed})
    }
}
#[async_trait::async_trait]
impl identity::Network for Issuer {
    async fn request(&self, r: HttpRequest) -> io::Result<HttpResponse> {
        let body = match r.uri().path() {
            "/.well-known/openid-configuration" => json!({
                "issuer":ISSUER,
                "authorization_endpoint":"https://auth.example.test/authorize",
                "token_endpoint":"https://auth.example.test/token",
                "jwks_uri":if self.unexpected_jwks {"https://evil.example.test/keys"} else {"https://auth.example.test/keys"},
                "response_types_supported":["code"],"subject_types_supported":["public"],
                "id_token_signing_alg_values_supported":["RS256"],
            }),
            "/keys" => {
                assert_eq!(r.uri().host(), Some("auth.example.test"));
                json!({"keys":[key().as_verification_key()]})
            }
            "/token" => {
                assert_eq!(r.method(), Method::POST);
                assert!(
                    r.headers()["authorization"]
                        .to_str()
                        .unwrap()
                        .starts_with("Basic ")
                );
                self.token(r.body())
            }
            _ => panic!("unexpected identity provider route"),
        };
        Ok(hyper::Response::builder()
            .header("content-type", "application/json")
            .body(serde_json::to_vec(&body).unwrap())
            .unwrap())
    }
}

struct Controller(&'static str);
#[async_trait::async_trait]
impl Tasks for Controller {
    async fn get(&self, path: &str) -> Result<Value, StatusCode> {
        match path {
            "/v1/me" => {
                Ok(json!({"principal":self.0,"kind":"user","role":"member","task_owner":self.0}))
            }
            "/v1/tasks" => Ok(json!({"task_owner":self.0,"tasks":[self.0]})),
            "/v1/workspace/observed" => Ok(workspace(self.0, now())),
            "/v1/workspace/streams" => Ok(
                json!({"task_owner":self.0,"observed_at":now(),"agents":[{"name":format!("{}-agent",self.0),"projects":[]}]}),
            ),
            _ if path == format!("/v1/tasks/{TASK}") => {
                Ok(json!({"task_owner":"alice","task_id":TASK}))
            }
            _ => panic!("unexpected controller path"),
        }
    }
}

struct App {
    routes: Router,
    state: Shared,
    issuer: Arc<Issuer>,
    _dir: tempfile::TempDir,
}
impl App {
    async fn new() -> Self {
        Self::with_grant(None).await
    }
    async fn with_grant(grant: Option<Arc<fleet::Fleet>>) -> Self {
        Self::with_tasks(grant, |p| Box::new(Controller(p))).await
    }
    async fn with_tasks(
        grant: Option<Arc<fleet::Fleet>>,
        tasks: impl Fn(&'static str) -> Box<dyn Tasks>,
    ) -> Self {
        let issuer = Arc::new(Issuer::default());
        let provider = Provider::discover(
            ISSUER,
            ORIGIN,
            CLIENT.into(),
            "in-memory".into(),
            issuer.clone(),
        )
        .await
        .unwrap();
        let members = [("subject-a", "alice"), ("subject-b", "bob")]
            .into_iter()
            .map(|(s, p)| {
                (
                    s.to_owned(),
                    Arc::new(Member {
                        fleet: if p == "alice" { grant.clone() } else { None },
                        principal: p.into(),
                        tasks: tasks(p),
                    }),
                )
            })
            .collect();
        let state = Arc::new(Portal {
            #[cfg(feature = "policy")]
            policy_proof: Some(cells_core::member::PortalKey::new(&[41; 32])),
            #[cfg(feature = "member")]
            access_proof: Some(cells_core::member::PortalKey::new(&[27; 32])),
            #[cfg(feature = "lifecycle")]
            lifecycle_proof: Some(cells_core::member::PortalKey::new(&[29; 32])),
            origin: ORIGIN.into(),
            provider: RwLock::new((Arc::new(provider), Instant::now())),
            ready: Default::default(),
            members,
            sessions: Mutex::default(),
        });
        let dir = tempfile::tempdir().unwrap();
        fs::write(dir.path().join("work.html"), "empty login shell").unwrap();
        Self {
            routes: router(state.clone(), dir.path().to_owned()),
            state,
            issuer,
            _dir: dir,
        }
    }
    async fn call(&self, path: &str, cookie: &str, headers: &[(&str, &str)]) -> Response {
        let method = if path == "/auth/logout" {
            Method::POST
        } else {
            Method::GET
        };
        let mut req = hyper::Request::builder()
            .uri(path)
            .method(method)
            .header("host", HOST);
        if !cookie.is_empty() {
            req = req.header("cookie", cookie);
        }
        for &(k, v) in headers {
            req = req.header(k, v);
        }
        let reply = self
            .routes
            .clone()
            .oneshot(req.body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(reply.headers()["cache-control"], "no-store");
        assert_eq!(reply.headers()["referrer-policy"], "no-referrer");
        reply
    }
    async fn begin(&self) -> (String, String) {
        let resp = self.call("/auth/login", "", &[]).await;
        assert_eq!(resp.status(), StatusCode::SEE_OTHER);
        let location = Url::parse(resp.headers()["location"].to_str().unwrap()).unwrap();
        let q: HashMap<_, _> = location.query_pairs().into_owned().collect();
        assert_eq!(q["redirect_uri"], format!("{ORIGIN}/auth/callback"));
        assert_eq!(q["response_type"], "code");
        assert_eq!(q["code_challenge_method"], "S256");
        *self.issuer.expected.lock().unwrap() =
            Some((q["nonce"].clone(), q["code_challenge"].clone()));
        (q["state"].clone(), get_cookie(resp, LOGIN))
    }
    async fn exchange(&self, code: &str) -> Response {
        let (state, cookie) = self.begin().await;
        self.call(
            &format!("/auth/callback?code={code}&state={state}"),
            &cookie,
            &[],
        )
        .await
    }
}
fn get_cookie(resp: Response, name: &str) -> String {
    let raw = resp
        .headers()
        .get_all(SET_COOKIE)
        .iter()
        .find_map(|h| {
            h.to_str()
                .ok()
                .filter(|v| v.starts_with(&format!("{name}=")))
        })
        .unwrap();
    for flag in ["Secure", "HttpOnly", "SameSite=Lax", "Path=/"] {
        assert!(raw.contains(flag));
    }
    assert!(!raw.contains("Domain="));
    raw.split(';').next().unwrap().to_owned()
}
async fn body(resp: Response) -> Value {
    assert_eq!(resp.status(), 200);
    serde_json::from_slice(&to_bytes(resp.into_body(), 16384).await.unwrap()).unwrap()
}

#[tokio::test]
async fn signed_code_flow_is_one_use_scoped_and_revocable() {
    let app = App::new().await;
    assert_eq!(app.call("/work", "", &[]).await.status(), 200);
    assert_eq!(app.call("/admin", "", &[]).await.status(), 404);
    assert_eq!(app.call("/api/admin/me", "", &[]).await.status(), 404);
    assert_eq!(
        app.call("/api/tasks", "", &[("x-authentik-username", "alice")])
            .await
            .status(),
        401
    );
    assert_eq!(
        app.call("/api/session", "", &[("host", "attacker.example.test")])
            .await
            .status(),
        403
    );
    let (state, cookie) = app.begin().await;
    let cb = format!("/auth/callback?code=alice&state={state}");
    for (path, c) in [
        (cb.as_str(), ""),
        ("/auth/callback?code=alice&state=bad", cookie.as_str()),
    ] {
        assert_eq!(
            app.call(path, c, &[]).await.headers()["location"],
            "/work?error=login"
        );
    }
    let success = app.call(&cb, &cookie, &[]).await;
    assert_eq!(success.headers()["location"], "/work");
    let alice = get_cookie(success, SESSION);
    assert_eq!(
        app.call(&cb, &cookie, &[]).await.headers()["location"],
        "/work?error=login"
    );
    let bob = get_cookie(app.exchange("bob").await, SESSION);
    let me = body(app.call("/api/session", &alice, &[]).await).await;
    assert_eq!(me["name"], "alice");
    assert_eq!(me["admin"], false);
    assert_eq!(
        body(app.call("/api/tasks", &alice, &[]).await).await,
        json!({"tasks":["alice"]})
    );
    assert_eq!(
        body(app.call("/api/tasks", &bob, &[]).await).await,
        json!({"tasks":["bob"]})
    );
    let detail = format!("/api/tasks/{TASK}");
    assert_eq!(
        body(app.call(&detail, &alice, &[]).await).await,
        json!({"task_id":TASK})
    );
    assert_eq!(app.call(&detail, &bob, &[]).await.status(), 403);
    assert_eq!(
        app.call("/api/tasks?owner=alice", &bob, &[]).await.status(),
        403
    );
    assert_eq!(
        app.call("/api/tasks", &alice, &[("sec-fetch-site", "cross-site")])
            .await
            .status(),
        403
    );
    assert_eq!(
        app.call("/api/tasks", &format!("{alice}; {bob}"), &[])
            .await
            .status(),
        401
    );
    assert_eq!(app.call("/api/overview", &alice, &[]).await.status(), 404);
    let csrf = ("x-cells-csrf", me["csrf"].as_str().unwrap());
    assert_eq!(app.call("/api/tasks", &alice, &[csrf]).await.status(), 200);
    assert_eq!(app.call("/api/tasks", &bob, &[csrf]).await.status(), 401);
    assert_eq!(
        app.call("/auth/logout", &alice, &[csrf]).await.status(),
        403
    );
    assert_eq!(
        app.call("/auth/logout", &alice, &[("origin", ORIGIN)])
            .await
            .status(),
        403
    );
    assert_eq!(
        app.call("/auth/logout", &bob, &[("origin", ORIGIN), csrf])
            .await
            .status(),
        403
    );
    assert_eq!(
        app.call("/auth/logout", &alice, &[("origin", ORIGIN), csrf])
            .await
            .status(),
        204
    );
    assert_eq!(app.call("/api/tasks", &alice, &[]).await.status(), 401);
    assert_eq!(app.call("/api/tasks", &bob, &[]).await.status(), 200);
}

#[tokio::test]
async fn rejects_wrong_identity_and_out_of_origin_keys() {
    assert!(identity::transport(None).is_ok());
    assert!(
        Provider::discover(
            ISSUER,
            ORIGIN,
            CLIENT.into(),
            "fixture".into(),
            Arc::new(Issuer {
                unexpected_jwks: true,
                ..Default::default()
            })
        )
        .await
        .is_err()
    );
    let app = App::new().await;
    for code in [
        "bad-signature",
        "wrong-iss",
        "wrong-aud",
        "expired",
        "wrong-nonce",
        "wrong-group",
        "unknown",
    ] {
        let r = app.exchange(code).await;
        let expected = if matches!(code, "wrong-group" | "unknown") {
            "/work?error=access"
        } else {
            "/work?error=login"
        };
        assert_eq!(r.headers()["location"], expected, "{code}");
        assert!(
            r.headers()
                .get_all(SET_COOKIE)
                .iter()
                .all(|entry| !entry.to_str().unwrap().starts_with(SESSION))
        );
    }
}

#[test]
fn rejects_untrusted_files_and_insecure_issuer() {
    let dir = tempfile::tempdir().unwrap();
    let assets = dir.path().join("assets");
    fs::create_dir(&assets).unwrap();
    fs::write(assets.join("app.js"), "").unwrap();
    assert!(assets_ok(&assets).unwrap());
    std::os::unix::fs::symlink(dir.path(), assets.join("link")).unwrap();
    assert!(!assets_ok(&assets).unwrap());
    for url in [
        "http://auth.example.test/",
        "https://user@auth.example.test/",
        "https://auth.example.test/?leak=1",
    ] {
        assert!(identity::https(url).is_err());
    }
    assert!(identity::transport(Some(std::path::Path::new("relative"))).is_err());
}

#[test]
fn expired_sessions_fail_closed() {
    let mut sessions = Sessions::default();
    let member = Arc::new(Member {
        fleet: None,
        principal: "alice".into(),
        tasks: Box::new(Controller("alice")),
    });
    let mut headers = HeaderMap::new();
    // The private account check can complete after token validation.
    // A login with less than one whole second left cannot issue a cookie.
    let wall = std::time::SystemTime::now();
    let limit = session::Lifetime::bounded(Instant::now(), wall, wall + Duration::from_millis(900))
        .unwrap();
    assert_eq!(
        sessions.open_verified(&headers, member.clone(), limit, None),
        Err(StatusCode::UNAUTHORIZED)
    );
    let cookie = sessions
        .open(&headers, member, Duration::ZERO, None)
        .unwrap();
    headers.insert("cookie", cookie);
    assert!(sessions.current(&headers).is_none());
}

#[tokio::test]
async fn abandoned_logins_cannot_lock_out_new_sessions() {
    let app = App::new().await;
    assert_eq!(
        app.call("/readyz", "", &[]).await.status(),
        StatusCode::NO_CONTENT
    );
    let first = app.begin().await;
    for _ in 0..512 {
        app.begin().await;
    }
    let replay = app
        .call(
            &format!("/auth/callback?code=alice&state={}", first.0),
            &first.1,
            &[],
        )
        .await;
    assert_eq!(replay.headers()["location"], "/work?error=login");
    assert_eq!(app.exchange("alice").await.headers()["location"], "/work");
}

struct ManagerClient;
#[async_trait::async_trait]
impl cells_web::controller::Controller for ManagerClient {
    async fn send(&self, req: hyper::Request<Full<Bytes>>, _: u64) -> Result<Value, StatusCode> {
        assert_eq!(req.method(), Method::GET);
        assert!(!req.headers().contains_key("cookie"));
        assert!(!req.headers().contains_key("x-cells-csrf"));
        match req.uri().path() {
            "/v1/me" => {
                Ok(json!({"principal":"alice-fleet","kind":"user","role":"manager","max_cells":1}))
            }
            "/v1/overview" => Ok(json!({"hosts":[]})),
            _ if req.uri().path() == format!("/v1/operations/{TASK}") => {
                Ok(json!({"actor":"other","request_id":TASK}))
            }
            _ => panic!("request outside expected fleet reads"),
        }
    }
}
#[tokio::test]
async fn fleet_requires_both_a_signed_group_and_an_explicit_grant() {
    let tmp = tempfile::tempdir().unwrap();
    let app = App::with_grant(Some(Arc::new(fleet::Fleet {
        role: fleet::Role::Admin,
        client: Box::new(ManagerClient),
        management: cells_web::actions::Management {
            principal: "alice-fleet".into(),
            journal: tmp.path().to_owned(),
            dispatch: Default::default(),
        },
    })))
    .await;
    for code in ["alice", "bob", "ops", "admin"] {
        let cookie = get_cookie(app.exchange(code).await, SESSION);
        let info = body(app.call("/api/session", &cookie, &[]).await).await;
        let permitted = code == "admin";
        assert_eq!(info["admin"], permitted);
        let csrf = ("x-cells-csrf", info["csrf"].as_str().unwrap());
        assert_eq!(
            app.call("/admin", &cookie, &[]).await.status(),
            if permitted { 200 } else { 303 }
        );
        assert_eq!(
            app.call(
                "/api/admin/overview",
                &cookie,
                &[csrf, ("x-authentik-groups", "cells-admins")]
            )
            .await
            .status(),
            if permitted { 200 } else { 403 }
        );
        if permitted {
            assert_eq!(
                body(app.call("/api/admin/me", &cookie, &[csrf]).await).await["principal"],
                "alice-fleet"
            );
            assert_eq!(
                body(app.call("/api/tasks", &cookie, &[csrf]).await).await["tasks"],
                json!(["alice"])
            );
            for headers in [
                vec![],
                vec![csrf, csrf],
                vec![("x-cells-csrf", "wrong")],
                vec![csrf, ("sec-fetch-site", "cross-site")],
            ] {
                assert_eq!(
                    app.call("/api/admin/overview", &cookie, &headers)
                        .await
                        .status(),
                    403
                );
            }
            for path in [
                format!("/api/admin/operations/{TASK}"),
                "/api/admin/cells/invalid".into(),
                "/api/admin/exec".into(),
            ] {
                assert_eq!(app.call(&path, &cookie, &[csrf]).await.status(), 404);
            }
            assert_eq!(
                app.call("/auth/logout", &cookie, &[csrf, ("origin", ORIGIN)])
                    .await
                    .status(),
                204
            );
            assert_eq!(
                app.call("/api/admin/me", &cookie, &[csrf]).await.status(),
                401
            );
        }
    }
}

fn now() -> u64 {
    Utc::now().timestamp() as u64
}
fn inventory(observed_at: u64) -> Value {
    json!({"observed_at":observed_at,"services":[
        {"cell_id":format!("c-{}","0".repeat(32)),"host":"worker","port":8080,"expires_at":observed_at+600,"access":"unused"},
        {"cell_id":format!("c-{}","1".repeat(32)),"host":"other","port":3001,"expires_at":observed_at+60,"access":"consumed"},
    ]})
}
type Hook = Box<dyn FnOnce() + Send>;
#[derive(Clone)]
struct Registry {
    me: Arc<Mutex<Value>>,
    reply: Arc<Mutex<Value>>,
    during: Arc<Mutex<Option<Hook>>>,
    reads: Arc<Mutex<Vec<String>>>,
}
impl Registry {
    fn new() -> Self {
        Self {
            me: Arc::new(Mutex::new(
                json!({"principal":"alice-fleet","kind":"user","role":"manager","max_cells":1}),
            )),
            reply: Arc::new(Mutex::new(inventory(now()))),
            during: Default::default(),
            reads: Default::default(),
        }
    }
    async fn app(&self, role: fleet::Role) -> (App, tempfile::TempDir) {
        let tmp = tempfile::tempdir().unwrap();
        let app = App::with_grant(Some(Arc::new(fleet::Fleet {
            role,
            client: Box::new(self.clone()),
            management: cells_web::actions::Management {
                principal: "alice-fleet".into(),
                journal: tmp.path().to_owned(),
                dispatch: Default::default(),
            },
        })))
        .await;
        (app, tmp)
    }
    fn take_reads(&self) -> Vec<String> {
        std::mem::take(&mut *self.reads.lock().unwrap())
    }
}
#[async_trait::async_trait]
impl cells_web::controller::Controller for Registry {
    async fn send(&self, req: hyper::Request<Full<Bytes>>, _: u64) -> Result<Value, StatusCode> {
        assert_eq!(req.method(), Method::GET);
        assert!(req.uri().query().is_none());
        for name in ["cookie", "x-cells-csrf", "authorization"] {
            assert!(!req.headers().contains_key(name));
        }
        self.reads.lock().unwrap().push(req.uri().path().to_owned());
        match req.uri().path() {
            "/v1/me" => Ok(self.me.lock().unwrap().clone()),
            "/v1/services" => {
                if let Some(hook) = self.during.lock().unwrap().take() {
                    hook();
                }
                Ok(self.reply.lock().unwrap().clone())
            }
            _ => panic!("request outside the service inventory"),
        }
    }
}
async fn sign_in(app: &App, code: &str) -> (String, String, Value) {
    let cookie = get_cookie(app.exchange(code).await, SESSION);
    let info = body(app.call("/api/session", &cookie, &[]).await).await;
    let csrf = info["csrf"].as_str().unwrap().to_owned();
    (cookie, csrf, info)
}
const SERVICES: &str = "/api/admin/services";

#[tokio::test]
async fn only_a_bound_admin_reads_the_exact_service_inventory() {
    let registry = Registry::new();
    let (app, _tmp) = registry.app(fleet::Role::Admin).await;
    assert_eq!(app.call(SERVICES, "", &[]).await.status(), 401);
    // A member, an unmapped admin group and the wrong fleet group have no grant.
    for code in ["alice", "bob", "ops"] {
        let (cookie, csrf, info) = sign_in(&app, code).await;
        assert_eq!(info["fleet_role"], Value::Null);
        for headers in [
            vec![("x-cells-csrf", csrf.as_str())],
            vec![
                ("x-cells-csrf", csrf.as_str()),
                ("x-authentik-groups", "cells-admins"),
            ],
        ] {
            assert_eq!(app.call(SERVICES, &cookie, &headers).await.status(), 403);
        }
    }
    let (admin, csrf, _) = sign_in(&app, "admin").await;
    let (_, other_csrf, _) = sign_in(&app, "admin").await;
    let csrf = ("x-cells-csrf", csrf.as_str());
    for headers in [
        vec![],
        vec![csrf, csrf],
        vec![("x-cells-csrf", other_csrf.as_str())],
        vec![csrf, ("sec-fetch-site", "cross-site")],
        vec![csrf, ("origin", "https://evil.example.test")],
    ] {
        assert_eq!(app.call(SERVICES, &admin, &headers).await.status(), 403);
    }
    for path in [
        "/api/admin/services?host=worker".to_owned(),
        format!("{SERVICES}/worker"),
        "/api/services".to_owned(),
    ] {
        assert!(matches!(
            app.call(&path, &admin, &[csrf]).await.status().as_u16(),
            403 | 404
        ));
    }
    for method in [Method::POST, Method::DELETE] {
        let write = hyper::Request::builder()
            .uri(SERVICES)
            .method(method)
            .header("host", HOST)
            .header("origin", ORIGIN)
            .header("cookie", &admin)
            .header(csrf.0, csrf.1)
            .body(Body::empty())
            .unwrap();
        assert_eq!(
            app.routes.clone().oneshot(write).await.unwrap().status(),
            405
        );
    }
    // Only the startup-free login path has touched the fleet credential so far.
    assert!(registry.take_reads().is_empty());
    // Sign-ins can outlast the five-second inventory freshness window.
    // Model the snapshot taken at the authorized read.
    let expected = inventory(now());
    *registry.reply.lock().unwrap() = expected.clone();
    assert_eq!(
        body(app.call(SERVICES, &admin, &[csrf]).await).await,
        expected
    );
    assert_eq!(registry.take_reads(), ["/v1/me", "/v1/services"]);
}

#[tokio::test]
async fn operator_grant_cannot_read_service_inventory() {
    let registry = Registry::new();
    let (app, _tmp) = registry.app(fleet::Role::Operator).await;
    let (cookie, csrf, info) = sign_in(&app, "ops").await;
    assert_eq!(info["fleet_role"], "operator");
    assert_eq!(info["admin"], false);
    let csrf = ("x-cells-csrf", csrf.as_str());
    assert_eq!(app.call("/admin", &cookie, &[]).await.status(), 200);
    assert_eq!(app.call(SERVICES, &cookie, &[csrf]).await.status(), 403);
    assert!(registry.take_reads().is_empty());
    let (cookie, csrf, info) = sign_in(&app, "admin").await;
    assert_eq!(info["fleet_role"], Value::Null);
    assert_eq!(
        app.call(SERVICES, &cookie, &[("x-cells-csrf", &csrf)])
            .await
            .status(),
        403
    );
    assert!(registry.take_reads().is_empty());
}

#[tokio::test]
async fn admin_service_inventory_fails_closed_on_identity_session_and_data() {
    let registry = Registry::new();
    let (app, _tmp) = registry.app(fleet::Role::Admin).await;
    let (cookie, token, _) = sign_in(&app, "admin").await;
    let csrf = ("x-cells-csrf", token.as_str());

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
        *registry.reply.lock().unwrap() = reply.clone();
        let got = app.call(SERVICES, &cookie, &[csrf]).await;
        assert_eq!(got.status(), 502, "{reply}");
        assert!(to_bytes(got.into_body(), 4096).await.unwrap().is_empty());
    }
    *registry.reply.lock().unwrap() = inventory(now());
    assert_eq!(app.call(SERVICES, &cookie, &[csrf]).await.status(), 200);
    registry.take_reads();

    // The dedicated certificate no longer maps to the granted manager.
    for (field, value) in [
        ("role", "operator"),
        ("role", "member"),
        ("principal", "alice"),
        ("kind", "service"),
    ] {
        let original = registry.me.lock().unwrap().clone();
        registry.me.lock().unwrap()[field] = json!(value);
        assert_eq!(
            app.call(SERVICES, &cookie, &[csrf]).await.status(),
            403,
            "{field}"
        );
        assert_eq!(registry.take_reads(), ["/v1/me"]);
        *registry.me.lock().unwrap() = original;
    }

    // Another tab signs out while the private API reply is in flight.
    let state = app.state.clone();
    let mut headers = HeaderMap::new();
    headers.insert("cookie", cookie.parse().unwrap());
    headers.insert("x-cells-csrf", token.parse().unwrap());
    *registry.during.lock().unwrap() = Some(Box::new(move || {
        state.sessions.lock().unwrap().logout(&headers).unwrap()
    }));
    let stale = app.call(SERVICES, &cookie, &[csrf]).await;
    assert_eq!(stale.status(), 401);
    assert!(to_bytes(stale.into_body(), 4096).await.unwrap().is_empty());
    assert_eq!(app.call(SERVICES, &cookie, &[csrf]).await.status(), 401);
}

const WORKSPACE: &str = "/api/workspace";
const STREAMS: (&str, &str) = ("x-cells-view", "streams");
fn workspace(owner: &str, observed_at: u64) -> Value {
    json!({"task_owner":owner,"observed_at":observed_at,"agents":[
        {"name":format!("{owner}-agent"),"quota":1,"used":2,"cells":[
            {"id":format!("c-{}","a".repeat(32)),"name":"sandbox-0123456789ab","created_at":observed_at - 30},
        ]},
    ]})
}
fn stripped(mut reply: Value) -> Value {
    reply.as_object_mut().unwrap().remove("task_owner").unwrap();
    reply
}
#[derive(Default)]
struct Desk {
    legacy: Mutex<bool>,
    reply: Mutex<Option<Value>>,
    during: Mutex<Option<Hook>>,
    reads: Mutex<Vec<String>>,
}
struct DeskTasks(&'static str, Arc<Desk>);
#[async_trait::async_trait]
impl Tasks for DeskTasks {
    async fn get(&self, path: &str) -> Result<Value, StatusCode> {
        self.1
            .reads
            .lock()
            .unwrap()
            .push(format!("{}:{path}", self.0));
        match path {
            "/v1/me" => {
                Ok(json!({"principal":self.0,"kind":"user","role":"member","task_owner":self.0}))
            }
            "/v1/workspace/observed" | "/v1/workspace/streams" => {
                if *self.1.legacy.lock().unwrap() {
                    return Err(StatusCode::FORBIDDEN);
                }
                if let Some(hook) = self.1.during.lock().unwrap().take() {
                    hook();
                }
                let reply = self.1.reply.lock().unwrap().clone();
                Ok(reply.unwrap_or_else(|| workspace(self.0, now())))
            }
            _ => panic!("request outside the member workspace"),
        }
    }
}
impl Desk {
    async fn app() -> (App, Arc<Self>) {
        let desk = Arc::new(Self::default());
        let shared = desk.clone();
        let app = App::with_tasks(None, move |p| Box::new(DeskTasks(p, shared.clone()))).await;
        (app, desk)
    }
    fn take_reads(&self) -> Vec<String> {
        std::mem::take(&mut *self.reads.lock().unwrap())
    }
}

#[tokio::test]
async fn member_reads_only_their_own_workspace_behind_the_session() {
    let (app, desk) = Desk::app().await;
    assert_eq!(app.call(WORKSPACE, "", &[]).await.status(), 401);
    let (alice, token, _) = sign_in(&app, "alice").await;
    let (bob, bob_token, _) = sign_in(&app, "bob").await;
    desk.take_reads();
    let csrf = ("x-cells-csrf", token.as_str());
    let got = body(app.call(WORKSPACE, &alice, &[csrf]).await).await;
    let expected = stripped(workspace("alice", got["observed_at"].as_u64().unwrap()));
    assert_eq!(got, expected);
    assert_eq!(desk.take_reads(), ["alice:/v1/workspace/observed"]);
    assert_eq!(app.call(WORKSPACE, &alice, &[]).await.status(), 403);
    let got = body(
        app.call(WORKSPACE, &bob, &[("x-cells-csrf", &bob_token)])
            .await,
    )
    .await;
    assert_eq!(got["agents"][0]["name"], "bob-agent");
    assert_eq!(desk.take_reads(), ["bob:/v1/workspace/observed"]);

    // Nothing below reaches the controller.
    for (cookie, headers) in [
        ("", vec![csrf]),
        (alice.as_str(), vec![("x-cells-csrf", bob_token.as_str())]),
        (alice.as_str(), vec![csrf, csrf]),
        ("", vec![("x-authentik-username", "alice")]),
        (bob.as_str(), vec![csrf]),
    ] {
        assert_eq!(app.call(WORKSPACE, cookie, &headers).await.status(), 401);
    }
    assert_eq!(
        app.call(WORKSPACE, &format!("{alice}; {bob}"), &[])
            .await
            .status(),
        401
    );
    for headers in [
        vec![csrf, ("sec-fetch-site", "cross-site")],
        vec![csrf, ("origin", "https://evil.example.test")],
        vec![csrf, ("host", "attacker.example.test")],
    ] {
        assert_eq!(app.call(WORKSPACE, &alice, &headers).await.status(), 403);
    }
    for path in [
        format!("{WORKSPACE}?owner=bob"),
        format!("{WORKSPACE}?"),
        format!("{WORKSPACE}/bob"),
        "/api/workspaces".into(),
    ] {
        assert!(matches!(
            app.call(&path, &alice, &[csrf]).await.status().as_u16(),
            403 | 404
        ));
    }
    let request = |method: Method, length: Option<&str>, chunked: bool, content: &'static str| {
        let mut req = hyper::Request::builder()
            .uri(WORKSPACE)
            .method(method)
            .header("host", HOST)
            .header("origin", ORIGIN)
            .header("cookie", &alice)
            .header(csrf.0, csrf.1);
        if let Some(length) = length {
            req = req.header("content-length", length);
        }
        if chunked {
            req = req.header("transfer-encoding", "chunked");
        }
        req.body(Body::from(content)).unwrap()
    };
    for req in [
        request(Method::GET, Some("2"), false, "{}"),
        request(Method::GET, None, true, "{}"),
        request(Method::GET, Some("0"), true, ""),
    ] {
        assert_eq!(app.routes.clone().oneshot(req).await.unwrap().status(), 400);
    }
    for method in [Method::POST, Method::PUT, Method::DELETE] {
        let req = request(method, None, false, "");
        assert_eq!(app.routes.clone().oneshot(req).await.unwrap().status(), 405);
    }
    assert!(desk.take_reads().is_empty());
    let req = request(Method::GET, Some("0"), false, "");
    assert_eq!(app.routes.clone().oneshot(req).await.unwrap().status(), 200);
    assert_eq!(desk.take_reads(), ["alice:/v1/workspace/observed"]);
}

#[tokio::test]
async fn member_workspace_fails_closed_on_owner_data_and_session() {
    let (app, desk) = Desk::app().await;
    let (alice, token, _) = sign_in(&app, "alice").await;
    let csrf = ("x-cells-csrf", token.as_str());
    *desk.legacy.lock().unwrap() = true;
    assert_eq!(app.call(WORKSPACE, &alice, &[csrf]).await.status(), 503);
    *desk.legacy.lock().unwrap() = false;
    let set = |reply: Value| *desk.reply.lock().unwrap() = Some(reply);

    // Another member's snapshot is never shown, even well formed.
    for owner in ["bob", "alice-agent", ""] {
        set(workspace(owner, now()));
        let got = app.call(WORKSPACE, &alice, &[csrf]).await;
        assert_eq!(got.status(), 403, "{owner}");
        assert!(to_bytes(got.into_body(), 4096).await.unwrap().is_empty());
    }
    let mut extra = workspace("alice", now());
    extra["agents"][0]["cells"][0]["host"] = json!("worker");
    let mut bad_name = workspace("alice", now());
    bad_name["agents"][0]["cells"][0]["name"] = json!("sandbox-0123");
    let mut bad_quota = workspace("alice", now());
    bad_quota["agents"][0]["quota"] = json!(9);
    let mut many = workspace("alice", now());
    many["agents"][0]["cells"] = json!(vec![many["agents"][0]["cells"][0].clone(); 9]);
    let mut unowned = workspace("alice", now());
    unowned.as_object_mut().unwrap().remove("task_owner");
    for reply in [
        workspace("alice", now() - 3600),
        workspace("alice", now() + 3600),
        extra,
        bad_name,
        bad_quota,
        many,
        unowned,
        json!({"error":"offline"}),
        json!([]),
    ] {
        set(reply.clone());
        let got = app.call(WORKSPACE, &alice, &[csrf]).await;
        assert_eq!(got.status(), 502, "{reply}");
        assert!(to_bytes(got.into_body(), 4096).await.unwrap().is_empty());
    }
    // A lowered quota below the reserved and listed count is still current data.
    let mut lowered = workspace("alice", now());
    lowered["agents"][0]["used"] = json!(5);
    set(lowered.clone());
    assert_eq!(
        body(app.call(WORKSPACE, &alice, &[csrf]).await).await,
        stripped(lowered)
    );
    *desk.reply.lock().unwrap() = None;
    desk.take_reads();

    // Another tab signs out while the reply is in flight.
    let state = app.state.clone();
    let mut headers = HeaderMap::new();
    headers.insert("cookie", alice.parse().unwrap());
    headers.insert("x-cells-csrf", token.parse().unwrap());
    *desk.during.lock().unwrap() = Some(Box::new(move || {
        state.sessions.lock().unwrap().logout(&headers).unwrap()
    }));
    let stale = app.call(WORKSPACE, &alice, &[csrf]).await;
    assert_eq!(stale.status(), 401);
    assert!(to_bytes(stale.into_body(), 4096).await.unwrap().is_empty());
    assert_eq!(app.call(WORKSPACE, &alice, &[csrf]).await.status(), 401);
    assert_eq!(desk.take_reads(), ["alice:/v1/workspace/observed"]);
}

#[tokio::test]
async fn fleet_grant_reads_workspace_only_through_the_member_credential() {
    let registry = Registry::new();
    let (app, _tmp) = registry.app(fleet::Role::Admin).await;
    let (admin, token, info) = sign_in(&app, "admin").await;
    assert_eq!(info["fleet_role"], "admin");
    registry.take_reads();
    let got = body(
        app.call(WORKSPACE, &admin, &[("x-cells-csrf", &token)])
            .await,
    )
    .await;
    assert_eq!(got["agents"][0]["name"], "alice-agent");
    assert!(got.get("task_owner").is_none());
    let streams = body(
        app.call(WORKSPACE, &admin, &[("x-cells-csrf", &token), STREAMS])
            .await,
    )
    .await;
    assert_eq!(
        streams["agents"],
        json!([{"name":"alice-agent","projects":[]}])
    );
    assert!(streams.get("task_owner").is_none());
    // The fleet manager certificate is never used for the member workspace.
    assert!(registry.take_reads().is_empty());
}

#[tokio::test]
async fn stream_selection_is_exact_and_cannot_replace_inventory() {
    let (app, desk) = Desk::app().await;
    let (cookie, token, _) = sign_in(&app, "alice").await;
    let csrf = ("x-cells-csrf", token.as_str());
    desk.take_reads();
    for bad in [
        "",
        "Streams",
        "streams, streams",
        "streams,bob",
        "/v1/me",
        "assignments",
    ] {
        let response = app
            .call(WORKSPACE, &cookie, &[csrf, (STREAMS.0, bad)])
            .await;
        assert_eq!(response.status(), 400, "{bad}");
    }
    for extra in [STREAMS, ("X-Cells-View", "other")] {
        assert_eq!(
            app.call(WORKSPACE, &cookie, &[csrf, STREAMS, extra])
                .await
                .status(),
            400
        );
    }
    for extra in [
        ("sec-fetch-site", "cross-site"),
        ("origin", "https://other.example.test"),
    ] {
        assert_eq!(
            app.call(WORKSPACE, &cookie, &[csrf, STREAMS, extra])
                .await
                .status(),
            403
        );
    }
    for (method, length, code) in [
        (Method::HEAD, "0", 405),
        (Method::POST, "0", 405),
        (Method::GET, "1", 400),
    ] {
        let request = hyper::Request::builder()
            .uri(WORKSPACE)
            .method(method)
            .header("host", HOST)
            .header("origin", ORIGIN)
            .header("cookie", &cookie)
            .header(csrf.0, csrf.1)
            .header(STREAMS.0, STREAMS.1)
            .header("content-length", length)
            .body(Body::from(if length == "1" { "x" } else { "" }))
            .unwrap();
        assert_eq!(
            app.routes.clone().oneshot(request).await.unwrap().status(),
            code
        );
    }
    assert_eq!(
        app.call("/api/workspace/streams", &cookie, &[csrf])
            .await
            .status(),
        404
    );
    assert!(desk.take_reads().is_empty());

    let inventory = app.call(WORKSPACE, &cookie, &[csrf]).await;
    assert_eq!(inventory.headers()["vary"], STREAMS.0);
    assert!(body(inventory).await["agents"][0].get("cells").is_some());
    // An older upstream or a mismatched reply cannot turn an inventory into an observation.
    let mismatch = app.call(WORKSPACE, &cookie, &[csrf, STREAMS]).await;
    assert_eq!(mismatch.status(), 502);
    assert_eq!(mismatch.headers()["vary"], STREAMS.0);
    *desk.legacy.lock().unwrap() = true;
    assert_eq!(
        app.call(WORKSPACE, &cookie, &[csrf, STREAMS])
            .await
            .status(),
        503
    );
    assert_eq!(
        desk.take_reads(),
        [
            "alice:/v1/workspace/observed",
            "alice:/v1/workspace/streams",
            "alice:/v1/workspace/streams"
        ]
    );
}

#[tokio::test]
async fn streams_bind_the_private_read_to_the_member_and_live_session() {
    let (app, desk) = Desk::app().await;
    assert_eq!(app.call(WORKSPACE, "", &[STREAMS]).await.status(), 401);
    let (cookie, token, _) = sign_in(&app, "alice").await;
    let csrf = ("x-cells-csrf", token.as_str());
    desk.take_reads();
    assert_eq!(app.call(WORKSPACE, &cookie, &[STREAMS]).await.status(), 403);
    assert_eq!(
        app.call(&format!("{WORKSPACE}?owner=bob"), &cookie, &[csrf, STREAMS])
            .await
            .status(),
        403
    );
    assert!(desk.take_reads().is_empty());
    let at = now();
    let reply = json!({"task_owner":"alice","observed_at":at,"agents":[{"name":"alice-agent","projects":[
        {"name":"api","revision":2,"state":"confirmed","open":0,"expires_at":at+30},
        {"name":"web","revision":1,"state":"unconfirmed","open":null,"expires_at":at+30}
    ]}]});
    let set = |data: Value| *desk.reply.lock().unwrap() = Some(data);
    set(reply.clone());
    assert_eq!(
        body(app.call(WORKSPACE, &cookie, &[csrf, STREAMS]).await).await,
        stripped(reply.clone())
    );
    assert_eq!(desk.take_reads(), ["alice:/v1/workspace/streams"]);
    let mut other = reply.clone();
    other["task_owner"] = json!("bob");
    set(other);
    let denied = app.call(WORKSPACE, &cookie, &[csrf, STREAMS]).await;
    assert_eq!(denied.status(), 403);
    assert!(to_bytes(denied.into_body(), 4096).await.unwrap().is_empty());
    let mut leaked = reply.clone();
    leaked["agents"][0]["projects"][0]["host"] = json!("hidden-worker");
    set(leaked);
    assert_eq!(
        app.call(WORKSPACE, &cookie, &[csrf, STREAMS])
            .await
            .status(),
        502
    );
    set(reply);
    let state = app.state.clone();
    let mut headers = HeaderMap::new();
    headers.insert("cookie", cookie.parse().unwrap());
    headers.insert("x-cells-csrf", token.parse().unwrap());
    *desk.during.lock().unwrap() = Some(Box::new(move || {
        state.sessions.lock().unwrap().logout(&headers).unwrap()
    }));
    let stale = app.call(WORKSPACE, &cookie, &[csrf, STREAMS]).await;
    assert_eq!(stale.status(), 401);
    assert!(to_bytes(stale.into_body(), 4096).await.unwrap().is_empty());
    assert_eq!(
        app.call(WORKSPACE, &cookie, &[csrf, STREAMS])
            .await
            .status(),
        401
    );
    assert_eq!(desk.take_reads(), ["alice:/v1/workspace/streams"; 3]);
}

#[cfg(feature = "previews")]
mod preview_tests {
    use super::*;
    use http_body_util::BodyExt;

    const PREVIEWS: (&str, &str) = ("x-cells-view", "previews");
    const PID: &str = "0123456789abcdef0123456789abcdef";

    #[tokio::test]
    async fn stalled_or_logged_out_body_cannot_spend_a_grant() {
        struct Stalled;
        impl hyper::body::Body for Stalled {
            type Data = Bytes;
            type Error = std::convert::Infallible;

            fn poll_frame(
                self: std::pin::Pin<&mut Self>,
                _: &mut std::task::Context<'_>,
            ) -> std::task::Poll<Option<Result<hyper::body::Frame<Bytes>, Self::Error>>>
            {
                std::task::Poll::Pending
            }
        }

        let (app, desk) = PreviewDesk::app().await;
        let (cookie, token) = short_session(&app, "subject-a", Duration::from_secs(30));
        let headers = [
            ("origin", ORIGIN),
            ("x-cells-csrf", token.as_str()),
            PREVIEWS,
            ("content-type", "application/json"),
        ];
        desk.take_calls();
        let timeout = post_workspace(&app, WORKSPACE, &cookie, &headers, Body::new(Stalled)).await;
        assert_eq!(timeout.status(), StatusCode::REQUEST_TIMEOUT);
        let state = app.state.clone();
        let mut h = HeaderMap::new();
        h.insert("cookie", cookie.parse().unwrap());
        h.insert("x-cells-csrf", token.parse().unwrap());
        let body = Full::new(Bytes::from(json!({"preview_id": PID}).to_string())).map_frame(
            move |frame| {
                state.sessions.lock().unwrap().logout(&h).unwrap();
                frame
            },
        );
        let reply = post_workspace(&app, WORKSPACE, &cookie, &headers, Body::new(body)).await;
        assert_eq!(reply.status(), StatusCode::UNAUTHORIZED);
        assert!(desk.take_calls().is_empty());
    }

    fn preview_item(owner: &str, id: &str, cell_hex: char, expires_at: u64) -> Value {
        json!({
            "preview_id": id,
            "agent": format!("{owner}-agent"),
            "cell_id": format!("c-{}", cell_hex.to_string().repeat(32)),
            "generation": 1,
            "port": 8080,
            "expires_at": expires_at,
        })
    }

    fn preview_list_reply(owner: &str, observed_at: u64) -> Value {
        json!({
            "task_owner": owner,
            "observed_at": observed_at,
            "previews": [preview_item(owner, PID, 'a', observed_at + 30)],
        })
    }

    fn preview_open_reply(owner: &str, observed_at: u64, id: &str) -> Value {
        json!({
            "task_owner": owner,
            "observed_at": observed_at,
            "preview": preview_item(owner, id, 'a', observed_at + 30),
            "png": previews::test_png_b64(),
        })
    }

    #[derive(Default)]
    struct PreviewDesk {
        list_result: Mutex<Option<Result<Value, StatusCode>>>,
        open_result: Mutex<Option<Result<Value, StatusCode>>>,
        during: Mutex<Option<Hook>>,
        calls: Mutex<Vec<String>>,
    }

    struct PreviewTasks(&'static str, Arc<PreviewDesk>);

    #[async_trait::async_trait]
    impl Tasks for PreviewTasks {
        async fn get(&self, path: &str) -> Result<Value, StatusCode> {
            self.1
                .calls
                .lock()
                .unwrap()
                .push(format!("{}:GET:{path}", self.0));
            match path {
                "/v1/me" => Ok(
                    json!({"principal":self.0,"kind":"user","role":"member","task_owner":self.0}),
                ),
                "/v1/workspace/previews" => {
                    if let Some(hook) = self.1.during.lock().unwrap().take() {
                        hook();
                    }
                    self.1
                        .list_result
                        .lock()
                        .unwrap()
                        .clone()
                        .unwrap_or_else(|| Ok(preview_list_reply(self.0, now())))
                }
                _ => panic!("unexpected GET path: {path}"),
            }
        }

        async fn open_preview(&self, preview_id: &str) -> Result<Value, StatusCode> {
            self.1
                .calls
                .lock()
                .unwrap()
                .push(format!("{}:POST:{preview_id}", self.0));
            if let Some(hook) = self.1.during.lock().unwrap().take() {
                hook();
            }
            self.1
                .open_result
                .lock()
                .unwrap()
                .clone()
                .unwrap_or_else(|| Ok(preview_open_reply(self.0, now(), preview_id)))
        }
    }

    impl PreviewDesk {
        async fn app() -> (App, Arc<Self>) {
            let desk = Arc::new(Self::default());
            let shared = desk.clone();
            let app =
                App::with_tasks(None, move |p| Box::new(PreviewTasks(p, shared.clone()))).await;
            (app, desk)
        }

        fn take_calls(&self) -> Vec<String> {
            std::mem::take(&mut *self.calls.lock().unwrap())
        }
    }

    async fn post_workspace(
        app: &App,
        uri: &str,
        cookie: &str,
        headers: &[(&str, &str)],
        payload: impl Into<Body>,
    ) -> Response {
        let mut req = hyper::Request::builder()
            .uri(uri)
            .method(Method::POST)
            .header("host", HOST);
        if !cookie.is_empty() {
            req = req.header("cookie", cookie);
        }
        for &(k, v) in headers {
            req = req.header(k, v);
        }
        let reply = app
            .routes
            .clone()
            .oneshot(req.body(payload.into()).unwrap())
            .await
            .unwrap();
        assert_eq!(reply.headers()["cache-control"], "no-store");
        assert_eq!(reply.headers()["referrer-policy"], "no-referrer");
        reply
    }

    fn short_session(app: &App, subject: &str, ttl: Duration) -> (String, String) {
        let member = app.state.members[subject].clone();
        let mut headers = HeaderMap::new();
        let set_cookie = app
            .state
            .sessions
            .lock()
            .unwrap()
            .open(&headers, member, ttl, None)
            .unwrap();
        let cookie = set_cookie
            .to_str()
            .unwrap()
            .split(';')
            .next()
            .unwrap()
            .to_owned();
        headers.insert("cookie", cookie.parse().unwrap());
        let csrf = app
            .state
            .sessions
            .lock()
            .unwrap()
            .current(&headers)
            .unwrap()
            .csrf
            .clone();
        (cookie, csrf)
    }

    #[tokio::test]
    async fn open_preview_request_shape_and_default_trait_fail_closed() {
        let req = open_preview_request(PID).unwrap();
        assert_eq!(req.method(), Method::POST);
        assert_eq!(req.uri(), "/v1/workspace/previews/open");
        assert_eq!(req.headers()["host"], NAME);
        assert_eq!(req.headers()["content-type"], "application/json");
        for forbidden in ["idempotency-key", "cookie", "x-cells-csrf", "authorization"] {
            assert!(!req.headers().contains_key(forbidden), "{forbidden}");
        }
        let raw = req.into_body().collect().await.unwrap().to_bytes();
        let parsed: Value = serde_json::from_slice(&raw).unwrap();
        assert_eq!(parsed, json!({"preview_id": PID}));
        assert_eq!(
            open_preview_request("not-hex").unwrap_err(),
            StatusCode::BAD_REQUEST
        );

        // Default Tasks::open_preview on Controller mock fails closed with 503.
        let app = App::new().await;
        let (cookie, token, _) = sign_in(&app, "alice").await;
        let payload = format!(r#"{{"preview_id":"{PID}"}}"#);
        let resp = post_workspace(
            &app,
            WORKSPACE,
            &cookie,
            &[
                ("origin", ORIGIN),
                ("x-cells-csrf", &token),
                PREVIEWS,
                ("content-type", "application/json"),
            ],
            payload,
        )
        .await;
        assert_eq!(resp.status(), 503);
        assert_eq!(resp.headers()["vary"], PREVIEWS.0);
        assert!(to_bytes(resp.into_body(), 4096).await.unwrap().is_empty());
    }

    #[tokio::test]
    async fn previews_list_enforces_selector_validation_and_session() {
        let (app, desk) = PreviewDesk::app().await;
        assert_eq!(app.call(WORKSPACE, "", &[PREVIEWS]).await.status(), 401);
        let (cookie, token, _) = sign_in(&app, "alice").await;
        let csrf = ("x-cells-csrf", token.as_str());
        desk.take_calls();

        for bad in ["Previews", "previews, previews", "previews,streams"] {
            let r = app
                .call(WORKSPACE, &cookie, &[csrf, (PREVIEWS.0, bad)])
                .await;
            assert_eq!(r.status(), 400, "{bad}");
            assert_eq!(r.headers()["vary"], PREVIEWS.0);
        }
        assert_eq!(
            app.call(WORKSPACE, &cookie, &[csrf, PREVIEWS, PREVIEWS])
                .await
                .status(),
            400
        );
        assert_eq!(
            app.call(WORKSPACE, &cookie, &[PREVIEWS]).await.status(),
            403
        );
        assert_eq!(
            app.call("/api/workspace/previews", &cookie, &[csrf])
                .await
                .status(),
            404
        );
        assert_eq!(
            app.call("/api/workspace/previews/open", &cookie, &[csrf])
                .await
                .status(),
            404
        );
        let head = hyper::Request::builder()
            .uri(WORKSPACE)
            .method(Method::HEAD)
            .header("host", HOST)
            .header("cookie", &cookie)
            .header(csrf.0, csrf.1)
            .header(PREVIEWS.0, PREVIEWS.1)
            .body(Body::empty())
            .unwrap();
        assert_eq!(
            app.routes.clone().oneshot(head).await.unwrap().status(),
            405
        );
        assert!(desk.take_calls().is_empty());

        // Valid GET hides expired-in-transit items and strips task_owner.
        let at = now();
        let observed = at - 2;
        let expired_id = "00000000000000000000000000000001";
        let live_id = "00000000000000000000000000000002";
        *desk.list_result.lock().unwrap() = Some(Ok(json!({
            "task_owner": "alice",
            "observed_at": observed,
            "previews": [
                preview_item("alice", expired_id, '1', at),
                preview_item("alice", live_id, '2', at + 10),
            ],
        })));
        let resp = app.call(WORKSPACE, &cookie, &[csrf, PREVIEWS]).await;
        assert_eq!(resp.headers()["vary"], PREVIEWS.0);
        let got = body(resp).await;
        assert!(got.get("task_owner").is_none());
        assert_eq!(
            got,
            json!({
                "observed_at": observed,
                "previews": [preview_item("alice", live_id, '2', at + 10)],
            })
        );
        assert_eq!(desk.take_calls(), ["alice:GET:/v1/workspace/previews"]);

        // Upstream denial maps to 503 without leaking data.
        *desk.list_result.lock().unwrap() = Some(Err(StatusCode::FORBIDDEN));
        let denied = app.call(WORKSPACE, &cookie, &[csrf, PREVIEWS]).await;
        assert_eq!(denied.status(), 503);
        assert!(to_bytes(denied.into_body(), 4096).await.unwrap().is_empty());

        // Session expiry in flight fails closed with 401.
        *desk.list_result.lock().unwrap() = None;
        let (short_cookie, short_csrf) =
            short_session(&app, "subject-a", Duration::from_millis(80));
        *desk.during.lock().unwrap() = Some(Box::new(|| {
            std::thread::sleep(Duration::from_millis(120));
        }));
        let expired = app
            .call(
                WORKSPACE,
                &short_cookie,
                &[("x-cells-csrf", &short_csrf), PREVIEWS],
            )
            .await;
        assert_eq!(expired.status(), 401);
        assert!(
            to_bytes(expired.into_body(), 4096)
                .await
                .unwrap()
                .is_empty()
        );

        // Logout in flight fails closed with 401.
        let state = app.state.clone();
        let mut logout_headers = HeaderMap::new();
        logout_headers.insert("cookie", cookie.parse().unwrap());
        logout_headers.insert("x-cells-csrf", token.parse().unwrap());
        *desk.during.lock().unwrap() = Some(Box::new(move || {
            state
                .sessions
                .lock()
                .unwrap()
                .logout(&logout_headers)
                .unwrap();
        }));
        let logged_out = app.call(WORKSPACE, &cookie, &[csrf, PREVIEWS]).await;
        assert_eq!(logged_out.status(), 401);
        assert!(
            to_bytes(logged_out.into_body(), 4096)
                .await
                .unwrap()
                .is_empty()
        );
    }

    #[tokio::test]
    async fn previews_open_enforces_origin_csrf_body_validation_refusals_and_session() {
        let (app, desk) = PreviewDesk::app().await;
        let (cookie, token, _) = sign_in(&app, "alice").await;
        let (_, bob_token, _) = sign_in(&app, "bob").await;
        desk.take_calls();

        let valid_body = format!(r#"{{"preview_id":"{PID}"}}"#);
        let origin = ("origin", ORIGIN);
        let csrf = ("x-cells-csrf", token.as_str());
        let json_ct = ("content-type", "application/json");

        // Selector enforcement on POST /api/workspace.
        for (extra, expected) in [
            (vec![], 405),
            (vec![STREAMS], 405),
            (vec![(PREVIEWS.0, "Previews")], 400),
            (vec![(PREVIEWS.0, "previews, previews")], 400),
            (vec![PREVIEWS, PREVIEWS], 400),
        ] {
            let mut hdrs = vec![origin, csrf, json_ct];
            hdrs.extend(extra);
            let r = post_workspace(&app, WORKSPACE, &cookie, &hdrs, valid_body.clone()).await;
            assert_eq!(r.status(), expected);
            assert_eq!(r.headers()["vary"], PREVIEWS.0);
        }

        // Auth, CSRF, and same-origin enforcement.
        assert_eq!(
            post_workspace(
                &app,
                WORKSPACE,
                "",
                &[origin, csrf, PREVIEWS, json_ct],
                valid_body.clone()
            )
            .await
            .status(),
            401
        );
        for (uri, hdrs) in [
            (WORKSPACE, vec![csrf, PREVIEWS, json_ct]),
            (
                WORKSPACE,
                vec![
                    ("origin", "https://evil.example.test"),
                    csrf,
                    PREVIEWS,
                    json_ct,
                ],
            ),
            (
                WORKSPACE,
                vec![
                    origin,
                    ("sec-fetch-site", "cross-site"),
                    csrf,
                    PREVIEWS,
                    json_ct,
                ],
            ),
            ("/api/workspace?x=1", vec![origin, csrf, PREVIEWS, json_ct]),
            (WORKSPACE, vec![origin, PREVIEWS, json_ct]),
            (
                WORKSPACE,
                vec![
                    origin,
                    ("x-cells-csrf", bob_token.as_str()),
                    PREVIEWS,
                    json_ct,
                ],
            ),
            (WORKSPACE, vec![origin, csrf, csrf, PREVIEWS, json_ct]),
        ] {
            assert_eq!(
                post_workspace(&app, uri, &cookie, &hdrs, valid_body.clone())
                    .await
                    .status(),
                403,
                "{uri}"
            );
        }

        // Content-Type enforcement.
        for bad_ct in [
            vec![],
            vec![("content-type", "text/plain")],
            vec![("content-type", "application/x-www-form-urlencoded")],
            vec![("content-type", "application/json; charset=latin1")],
            vec![json_ct, json_ct],
        ] {
            let mut hdrs = vec![origin, csrf, PREVIEWS];
            hdrs.extend(bad_ct);
            let r = post_workspace(&app, WORKSPACE, &cookie, &hdrs, valid_body.clone()).await;
            assert_eq!(r.status(), 415);
            assert_eq!(r.headers()["vary"], PREVIEWS.0);
        }

        // Strict JSON body and 256-byte limit enforcement.
        for bad_body in [
            format!(r#"{{"preview_id":"{PID}","preview_id":"{PID}"}}"#),
            format!(r#"{{"preview_id":"{PID}","extra":1}}"#),
            format!(r#"["{PID}"]"#),
            r#"{"preview_id":"0123456789ABCDEF0123456789abcdef"}"#.to_owned(),
            r#"{"preview_id":"short"}"#.to_owned(),
            "{}".to_owned(),
            "".to_owned(),
        ] {
            let r = post_workspace(
                &app,
                WORKSPACE,
                &cookie,
                &[origin, csrf, PREVIEWS, json_ct],
                bad_body.clone(),
            )
            .await;
            assert_eq!(r.status(), 400, "{bad_body}");
            assert_eq!(r.headers()["vary"], PREVIEWS.0);
        }
        let oversized = format!(r#"{{"preview_id":"{PID}"}}{}"#, " ".repeat(256));
        assert!(oversized.len() > 256);
        let r = post_workspace(
            &app,
            WORKSPACE,
            &cookie,
            &[origin, csrf, PREVIEWS, json_ct],
            oversized,
        )
        .await;
        assert_eq!(r.status(), 413);
        assert_eq!(r.headers()["vary"], PREVIEWS.0);

        // Nothing rejected above reached the controller.
        assert!(desk.take_calls().is_empty());

        // Valid open returns stripped payload, Vary header, and calls controller once.
        let r = post_workspace(
            &app,
            WORKSPACE,
            &cookie,
            &[
                origin,
                csrf,
                PREVIEWS,
                ("content-type", "application/json; charset=utf-8"),
            ],
            valid_body.clone(),
        )
        .await;
        assert_eq!(r.headers()["vary"], PREVIEWS.0);
        let got = body(r).await;
        assert!(got.get("task_owner").is_none());
        assert_eq!(got["preview"]["preview_id"], PID);
        assert_eq!(got["png"], previews::test_png_b64());
        assert_eq!(desk.take_calls(), [format!("alice:POST:{PID}")]);

        // Upstream denial/replay/error mapping with empty body and no retries.
        for (upstream, expected) in [
            (StatusCode::FORBIDDEN, 503),
            (StatusCode::UNAUTHORIZED, 503),
            (StatusCode::CONFLICT, 409),
            (StatusCode::GONE, 409),
            (StatusCode::NOT_FOUND, 409),
            (StatusCode::SERVICE_UNAVAILABLE, 503),
            (StatusCode::GATEWAY_TIMEOUT, 504),
            (StatusCode::INTERNAL_SERVER_ERROR, 502),
        ] {
            *desk.open_result.lock().unwrap() = Some(Err(upstream));
            let r = post_workspace(
                &app,
                WORKSPACE,
                &cookie,
                &[origin, csrf, PREVIEWS, json_ct],
                valid_body.clone(),
            )
            .await;
            assert_eq!(r.status(), expected, "{upstream}");
            assert_eq!(r.headers()["vary"], PREVIEWS.0);
            assert!(to_bytes(r.into_body(), 4096).await.unwrap().is_empty());
            assert_eq!(desk.take_calls(), [format!("alice:POST:{PID}")]);
        }

        // Wrong owner, mismatched ID, expired-in-transit POST, bad PNG fail closed.
        let at = now();
        let mut expired = preview_open_reply("alice", at - 3, PID);
        expired["preview"]["expires_at"] = json!(at);
        let mut bad_png = preview_open_reply("alice", at, PID);
        bad_png["png"] = json!("not-valid-png");
        for (reply, expected) in [
            (preview_open_reply("bob", at, PID), 403),
            (
                preview_open_reply("alice", at, "fedcba9876543210fedcba9876543210"),
                502,
            ),
            (expired, 409),
            (bad_png, 502),
        ] {
            *desk.open_result.lock().unwrap() = Some(Ok(reply));
            let r = post_workspace(
                &app,
                WORKSPACE,
                &cookie,
                &[origin, csrf, PREVIEWS, json_ct],
                valid_body.clone(),
            )
            .await;
            assert_eq!(r.status(), expected);
            assert!(to_bytes(r.into_body(), 4096).await.unwrap().is_empty());
        }
        *desk.open_result.lock().unwrap() = None;
        desk.take_calls();

        // Session expiry in flight denies returning the PNG.
        let (short_cookie, short_csrf) =
            short_session(&app, "subject-a", Duration::from_millis(80));
        *desk.during.lock().unwrap() = Some(Box::new(|| {
            std::thread::sleep(Duration::from_millis(120));
        }));
        let expired = post_workspace(
            &app,
            WORKSPACE,
            &short_cookie,
            &[origin, ("x-cells-csrf", &short_csrf), PREVIEWS, json_ct],
            valid_body.clone(),
        )
        .await;
        assert_eq!(expired.status(), 401);
        assert!(
            to_bytes(expired.into_body(), 4096)
                .await
                .unwrap()
                .is_empty()
        );

        // Logout in flight denies returning the PNG.
        let state = app.state.clone();
        let mut logout_headers = HeaderMap::new();
        logout_headers.insert("cookie", cookie.parse().unwrap());
        logout_headers.insert("x-cells-csrf", token.parse().unwrap());
        *desk.during.lock().unwrap() = Some(Box::new(move || {
            state
                .sessions
                .lock()
                .unwrap()
                .logout(&logout_headers)
                .unwrap();
        }));
        let logged_out = post_workspace(
            &app,
            WORKSPACE,
            &cookie,
            &[origin, csrf, PREVIEWS, json_ct],
            valid_body,
        )
        .await;
        assert_eq!(logged_out.status(), 401);
        assert!(
            to_bytes(logged_out.into_body(), 4096)
                .await
                .unwrap()
                .is_empty()
        );
    }
}

#[tokio::test]
async fn session_renewal_extends_valid_session_and_rejects_invalid_requests() {
    let app = App::new().await;
    let post_renew = |cookie: &str, headers: &[(&str, &str)]| {
        let routes = app.routes.clone();
        let mut req = hyper::Request::builder()
            .uri("/api/session/renew")
            .method(Method::POST)
            .header("host", HOST);
        if !cookie.is_empty() {
            req = req.header("cookie", cookie);
        }
        for &(k, v) in headers {
            req = req.header(k, v);
        }
        async move {
            routes
                .oneshot(req.body(Body::empty()).unwrap())
                .await
                .unwrap()
        }
    };

    // Open a short-lived valid session (120s) for alice.
    let member = app.state.members["subject-a"].clone();
    let cookie = {
        let mut sessions = app.state.sessions.lock().unwrap();
        let header = sessions
            .open(&HeaderMap::new(), member, Duration::from_secs(120), None)
            .unwrap();
        header
            .to_str()
            .unwrap()
            .split(';')
            .next()
            .unwrap()
            .to_owned()
    };
    let info = body(app.call("/api/session", &cookie, &[]).await).await;
    let csrf = info["csrf"].as_str().unwrap().to_owned();
    let initial_ttl = info["expires_in"].as_u64().unwrap();
    assert!(initial_ttl <= 120);

    // Missing or wrong Origin is rejected (403).
    assert_eq!(
        post_renew(&cookie, &[("x-cells-csrf", &csrf)])
            .await
            .status(),
        403
    );
    assert_eq!(
        post_renew(
            &cookie,
            &[
                ("origin", "https://evil.example.test"),
                ("x-cells-csrf", &csrf)
            ]
        )
        .await
        .status(),
        403
    );

    // Missing or wrong CSRF is rejected (403).
    assert_eq!(
        post_renew(&cookie, &[("origin", ORIGIN)]).await.status(),
        403
    );
    assert_eq!(
        post_renew(&cookie, &[("origin", ORIGIN), ("x-cells-csrf", "wrong")])
            .await
            .status(),
        403
    );

    // Missing or unknown cookie is rejected (401).
    assert_eq!(
        post_renew("", &[("origin", ORIGIN), ("x-cells-csrf", &csrf)])
            .await
            .status(),
        401
    );
    assert_eq!(
        post_renew(
            &format!("{SESSION}=unknown"),
            &[("origin", ORIGIN), ("x-cells-csrf", &csrf)]
        )
        .await
        .status(),
        401
    );

    // Valid authenticated request extends the session up to MAX_SESSION_TTL (1800s).
    let renewed = post_renew(&cookie, &[("origin", ORIGIN), ("x-cells-csrf", &csrf)]).await;
    assert_eq!(renewed.status(), 200);
    let set_cookie = renewed
        .headers()
        .get(SET_COOKIE)
        .unwrap()
        .to_str()
        .unwrap()
        .to_owned();
    assert!(set_cookie.starts_with(&cookie));
    assert!(set_cookie.contains("Max-Age=1800"));
    let renewed_json: Value =
        serde_json::from_slice(&to_bytes(renewed.into_body(), 16384).await.unwrap()).unwrap();
    assert_eq!(renewed_json["name"], "alice");
    assert_eq!(renewed_json["csrf"], csrf);
    assert!(renewed_json["expires_in"].as_u64().unwrap() > 1700);

    // Expired session is strictly rejected (401) and never resurrected.
    let expired_member = app.state.members["subject-a"].clone();
    let expired_cookie = {
        let mut sessions = app.state.sessions.lock().unwrap();
        let header = sessions
            .open(
                &HeaderMap::new(),
                expired_member,
                Duration::from_millis(20),
                None,
            )
            .unwrap();
        header
            .to_str()
            .unwrap()
            .split(';')
            .next()
            .unwrap()
            .to_owned()
    };
    tokio::time::sleep(Duration::from_millis(40)).await;
    assert_eq!(
        post_renew(
            &expired_cookie,
            &[("origin", ORIGIN), ("x-cells-csrf", &csrf)]
        )
        .await
        .status(),
        401
    );
}

#[cfg(feature = "member")]
#[path = "tests/access.rs"]
mod member_tests;

#[cfg(feature = "lifecycle")]
#[path = "tests/lifecycle.rs"]
mod lifecycle_tests;

#[cfg(feature = "policy")]
mod policy;
