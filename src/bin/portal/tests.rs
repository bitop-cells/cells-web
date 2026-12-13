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

const ISSUER: &str = "https://auth.example.test/application/o/cells/";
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
                groups: vec![group.to_owned()],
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
            "/application/o/cells/.well-known/openid-configuration" => json!({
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
            _ if path == format!("/v1/tasks/{TASK}") => {
                Ok(json!({"task_owner":"alice","task_id":TASK}))
            }
            _ => panic!("unexpected controller path"),
        }
    }
}

struct App {
    routes: Router,
    issuer: Arc<Issuer>,
    _dir: tempfile::TempDir,
}
impl App {
    async fn new() -> Self {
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
                        principal: p.into(),
                        tasks: Box::new(Controller(p)),
                    }),
                )
            })
            .collect();
        let state = Arc::new(Portal {
            origin: ORIGIN.into(),
            provider: RwLock::new((Arc::new(provider), Instant::now())),
            ready: Default::default(),
            members,
            sessions: Mutex::default(),
        });
        let dir = tempfile::tempdir().unwrap();
        fs::write(dir.path().join("work.html"), "empty login shell").unwrap();
        Self {
            routes: router(state, dir.path().to_owned()),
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
        principal: "alice".into(),
        tasks: Box::new(Controller("alice")),
    });
    let mut headers = HeaderMap::new();
    let cookie = sessions.open(&headers, member, Duration::ZERO).unwrap();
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
