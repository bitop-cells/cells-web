#[cfg(any(feature = "member", feature = "lifecycle"))]
mod access;
mod cloud;
mod fleet;
mod identity;
#[cfg(feature = "insights")]
mod insights;
#[cfg(feature = "policy")]
mod policy;
#[cfg(feature = "previews")]
mod previews;
#[cfg(any(feature = "member", feature = "lifecycle", feature = "policy"))]
mod proof;
mod session;
mod streams;
mod workspace;

use axum::{
    Json, Router,
    extract::{Path, Query, Request, State},
    http::{HeaderMap, Method, StatusCode, header::SET_COOKIE},
    middleware::{self, Next},
    response::{IntoResponse, Redirect, Response},
    routing::{get, post},
};
use cells_core::{
    api_client::{NAME, Remote},
    compute::label,
};
use http_body_util::Full;
use hyper::body::Bytes;
use identity::{Failure, Provider};
use serde::Deserialize;
use serde_json::{Value, json};
use session::{LOGIN, SESSION, Sessions};
use std::{
    collections::{HashMap, HashSet},
    env, fs,
    net::SocketAddr,
    path::PathBuf,
    sync::{Arc, Mutex, RwLock},
    time::{Duration, Instant},
};
use tower_http::services::{ServeDir, ServeFile};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Config {
    origin: String,
    issuer: String,
    issuer_ca_file: Option<PathBuf>,
    client_id: String,
    client_secret_file: PathBuf,
    dist: PathBuf,
    listen: Option<SocketAddr>,
    members: Vec<Mapping>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Mapping {
    sub: String,
    fleet: Option<fleet::Grant>,
    principal: String,
    dir: PathBuf,
}

#[async_trait::async_trait]
trait Tasks: Send + Sync {
    #[cfg(feature = "lifecycle")]
    async fn lifecycle(&self, _proof: Vec<u8>) -> Result<Value, StatusCode> {
        Err(StatusCode::SERVICE_UNAVAILABLE)
    }
    async fn get(&self, path: &str) -> Result<Value, StatusCode>;
    async fn cloud(
        &self,
        _method: Method,
        _path: &str,
        _idempotency_key: Option<&str>,
        _body: Vec<u8>,
    ) -> Result<(StatusCode, Value), StatusCode> {
        Err(StatusCode::SERVICE_UNAVAILABLE)
    }
    #[cfg(feature = "member")]
    async fn access(&self, _proof: Vec<u8>) -> Result<Value, StatusCode> {
        Err(StatusCode::SERVICE_UNAVAILABLE)
    }
    #[cfg(feature = "previews")]
    async fn open_preview(&self, _preview_id: &str) -> Result<Value, StatusCode> {
        Err(StatusCode::SERVICE_UNAVAILABLE)
    }
}
#[cfg(feature = "previews")]
fn open_preview_request(preview_id: &str) -> Result<hyper::Request<Full<Bytes>>, StatusCode> {
    if !cells_web::hex_id(preview_id) {
        return Err(StatusCode::BAD_REQUEST);
    }
    let body = serde_json::to_vec(&json!({ "preview_id": preview_id }))
        .map_err(|_| StatusCode::BAD_REQUEST)?;
    hyper::Request::post("/v1/workspace/previews/open")
        .header("host", NAME)
        .header("content-type", "application/json")
        .body(Full::new(Bytes::from(body)))
        .map_err(|_| StatusCode::BAD_REQUEST)
}
#[async_trait::async_trait]
impl Tasks for Remote {
    #[cfg(feature = "lifecycle")]
    async fn lifecycle(&self, proof: Vec<u8>) -> Result<Value, StatusCode> {
        self.send(proof::request("/v1/workspace/lifecycle", proof)?, 18)
            .await
    }
    #[cfg(feature = "member")]
    async fn access(&self, proof: Vec<u8>) -> Result<Value, StatusCode> {
        self.send(proof::request("/v1/workspace/access", proof)?, 15)
            .await
    }
    async fn get(&self, path: &str) -> Result<Value, StatusCode> {
        let request = hyper::Request::get(path)
            .header("host", NAME)
            .body(Full::new(Bytes::new()))
            .map_err(|_| StatusCode::BAD_REQUEST)?;
        self.send(request, 15)
            .await
            .map_err(|status| match status.as_u16() {
                401 | 403 => StatusCode::FORBIDDEN,
                404 => StatusCode::NOT_FOUND,
                503 | 504 => status,
                _ => StatusCode::BAD_GATEWAY,
            })
    }
    async fn cloud(
        &self,
        method: Method,
        path: &str,
        idempotency_key: Option<&str>,
        body: Vec<u8>,
    ) -> Result<(StatusCode, Value), StatusCode> {
        let mut builder = hyper::Request::builder()
            .method(method)
            .uri(path)
            .header("host", NAME);
        if !body.is_empty() {
            builder = builder.header("content-type", "application/json");
        }
        if let Some(key) = idempotency_key {
            builder = builder.header("idempotency-key", key);
        }
        let request = builder
            .body(Full::new(Bytes::from(body)))
            .map_err(|_| StatusCode::BAD_REQUEST)?;
        self.send_json_response(request, 15).await
    }
    #[cfg(feature = "previews")]
    async fn open_preview(&self, preview_id: &str) -> Result<Value, StatusCode> {
        let request = open_preview_request(preview_id)?;
        self.send(request, 15)
            .await
            .map_err(|status| match status.as_u16() {
                401 | 403 => StatusCode::FORBIDDEN,
                404 => StatusCode::NOT_FOUND,
                409 => StatusCode::CONFLICT,
                410 => StatusCode::GONE,
                503 | 504 => status,
                _ => StatusCode::BAD_GATEWAY,
            })
    }
}
struct Member {
    principal: String,
    tasks: Box<dyn Tasks>,
    fleet: Option<Arc<fleet::Fleet>>,
}
impl Member {
    async fn verify(&self) -> Result<(), StatusCode> {
        let me = self.tasks.get("/v1/me").await?;
        if me["kind"] != "user"
            || me["role"] != "member"
            || me["principal"] != self.principal
            || me["task_owner"] != self.principal
        {
            return Err(StatusCode::FORBIDDEN);
        }
        Ok(())
    }
}
struct Portal {
    #[cfg(feature = "policy")]
    policy_proof: Option<cells_core::member::PortalKey>,
    #[cfg(feature = "lifecycle")]
    lifecycle_proof: Option<cells_core::member::PortalKey>,
    #[cfg(feature = "member")]
    access_proof: Option<cells_core::member::PortalKey>,
    origin: String,
    provider: RwLock<(Arc<Provider>, Instant)>,
    ready: tokio::sync::Mutex<Option<(Instant, StatusCode)>>,
    members: HashMap<String, Arc<Member>>,
    sessions: Mutex<Sessions>,
}
type Shared = Arc<Portal>;
type Reply = Result<Json<Value>, StatusCode>;

fn single<'a>(headers: &'a HeaderMap, name: &str) -> Option<&'a str> {
    let mut all = headers.get_all(name).iter();
    let value = all.next()?.to_str().ok()?;
    all.next().is_none().then_some(value)
}

fn allowed(req: &Request, origin: &str) -> bool {
    let h = req.headers();
    let path = req.uri().path();
    if matches!(path, "/healthz" | "/readyz") {
        return true;
    }
    if single(h, "host") != origin.strip_prefix("https://") {
        return false;
    }
    if path.starts_with("/api/") || path == "/auth/logout" {
        if req.uri().query().is_some()
            || (h.contains_key("sec-fetch-site")
                && single(h, "sec-fetch-site") != Some("same-origin"))
        {
            return false;
        }
        if (h.contains_key("origin")
            || matches!(*req.method(), Method::POST | Method::PATCH | Method::DELETE))
            && single(h, "origin") != Some(origin)
        {
            return false;
        }
    }
    true
}

async fn protect(State(app): State<Shared>, req: Request, next: Next) -> Response {
    let mut reply = if allowed(&req, &app.origin) {
        next.run(req).await
    } else {
        StatusCode::FORBIDDEN.into_response()
    };
    for (name, value) in [
        (
            "content-security-policy",
            "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; base-uri 'none'; object-src 'none'; frame-ancestors 'none'; form-action 'none'",
        ),
        ("cache-control", "no-store"),
        ("referrer-policy", "no-referrer"),
        ("x-content-type-options", "nosniff"),
        ("cross-origin-resource-policy", "same-origin"),
        ("x-frame-options", "DENY"),
    ] {
        reply.headers_mut().insert(name, value.parse().unwrap());
    }
    reply
}
impl Portal {
    fn current_provider(&self) -> Option<Arc<Provider>> {
        let (provider, loaded) = &*self.provider.read().unwrap();
        (loaded.elapsed() < Duration::from_secs(900)).then(|| provider.clone())
    }
}
async fn ready(State(app): State<Shared>) -> StatusCode {
    if app.current_provider().is_none() {
        return StatusCode::SERVICE_UNAVAILABLE;
    }
    // Coalesce probes. Never turn a public route into unbounded API traffic.
    let mut cache = app.ready.lock().await;
    if let Some((at, status)) = *cache
        && at.elapsed() < Duration::from_secs(15)
    {
        return status;
    }
    let member = app.members.values().next().expect("configured member");
    let status = match tokio::time::timeout(Duration::from_secs(3), member.verify()).await {
        Ok(Ok(())) => StatusCode::NO_CONTENT,
        _ => StatusCode::SERVICE_UNAVAILABLE,
    };
    *cache = Some((Instant::now(), status));
    status
}
async fn login(State(app): State<Shared>, h: HeaderMap) -> Result<Response, StatusCode> {
    let (url, flow) = app
        .current_provider()
        .ok_or(StatusCode::SERVICE_UNAVAILABLE)?
        .begin();
    let cookie = app.sessions.lock().unwrap().start(&h, flow)?;
    Ok(([(SET_COOKIE, cookie)], Redirect::to(url.as_str())).into_response())
}
#[derive(Deserialize)]
struct Callback {
    code: String,
    state: String,
    error: Option<String>,
}
async fn exchange(
    app: &Portal,
    h: &HeaderMap,
    cb: Callback,
) -> Result<hyper::header::HeaderValue, Failure> {
    if cb.error.is_some() || cb.code.is_empty() || cb.code.len() > 4096 {
        return Err(Failure::Invalid);
    }
    let flow = app
        .sessions
        .lock()
        .unwrap()
        .take(h, &cb.state)
        .ok_or(Failure::Invalid)?;
    let identity = app
        .current_provider()
        .ok_or(Failure::Unavailable)?
        .finish(flow, cb.code)
        .await?;
    let member = app.members.get(&identity.subject).ok_or(Failure::Denied)?;
    member.verify().await.map_err(|_| Failure::Unavailable)?;
    let fleet = member
        .fleet
        .as_ref()
        .filter(|f| f.permits(&identity.groups))
        .cloned();
    let result;
    #[cfg(any(feature = "member", feature = "lifecycle"))]
    let prior;
    {
        let mut sessions = app.sessions.lock().unwrap();
        #[cfg(any(feature = "member", feature = "lifecycle"))]
        {
            prior = sessions.current(h).cloned();
        }
        result = sessions.open_verified(h, member.clone(), identity.lifetime, fleet);
    }
    #[cfg(any(feature = "member", feature = "lifecycle"))]
    if let Some(s) = prior
        && result.is_ok()
    {
        access::cancel(app, &s).await
    }
    result.map_err(|status| {
        if status == StatusCode::UNAUTHORIZED {
            Failure::Invalid
        } else {
            Failure::Unavailable
        }
    })
}
async fn callback(
    State(app): State<Shared>,
    h: HeaderMap,
    query: Result<Query<Callback>, axum::extract::rejection::QueryRejection>,
) -> Response {
    let result = match query {
        Ok(Query(cb)) => exchange(&app, &h, cb).await,
        Err(_) => Err(Failure::Invalid),
    };
    let mut response = match result {
        Ok(cookie) => ([(SET_COOKIE, cookie)], Redirect::to("/work")).into_response(),
        Err(failure) => Redirect::to(match failure {
            Failure::Invalid => "/work?error=login",
            Failure::Denied => "/work?error=access",
            Failure::Unavailable => "/work?error=unavailable",
        })
        .into_response(),
    };
    response
        .headers_mut()
        .append(SET_COOKIE, session::set(LOGIN, "", Duration::ZERO));
    response
}
async fn session_info(State(app): State<Shared>, h: HeaderMap) -> Reply {
    let sessions = app.sessions.lock().unwrap();
    let s = sessions.current(&h).ok_or(StatusCode::UNAUTHORIZED)?;
    let role = s.fleet.as_ref().map(|f| f.role);
    Ok(Json(
        json!({"name":s.member.principal,"csrf":s.csrf,"admin":role==Some(fleet::Role::Admin),
        "fleet_role":role,"expires_in":s.remaining()}),
    ))
}
async fn renew_session(State(app): State<Shared>, h: HeaderMap) -> Result<Response, StatusCode> {
    let (cookie, s) = app.sessions.lock().unwrap().renew(&h)?;
    let role = s.fleet.as_ref().map(|f| f.role);
    Ok((
        [(SET_COOKIE, cookie)],
        Json(json!({
            "name": s.member.principal,
            "csrf": s.csrf,
            "admin": role == Some(fleet::Role::Admin),
            "fleet_role": role,
            "expires_in": s.remaining(),
        })),
    )
        .into_response())
}
async fn logout(State(app): State<Shared>, h: HeaderMap) -> Result<Response, StatusCode> {
    #[cfg(any(feature = "member", feature = "lifecycle"))]
    let prior;
    {
        let mut sessions = app.sessions.lock().unwrap();
        #[cfg(any(feature = "member", feature = "lifecycle"))]
        {
            prior = sessions.bound(&h)?.clone();
        }
        sessions.logout(&h)?;
    }
    #[cfg(any(feature = "member", feature = "lifecycle"))]
    access::cancel(&app, &prior).await;
    Ok((
        [(SET_COOKIE, session::set(SESSION, "", Duration::ZERO))],
        StatusCode::NO_CONTENT,
    )
        .into_response())
}
async fn read_task(app: Shared, h: HeaderMap, path: &str) -> Reply {
    let member = app.sessions.lock().unwrap().reader(&h)?;
    // Only a member response includes the certificate-derived task_owner.
    // Check it on every read, including after credential rotation.
    let mut result = member.tasks.get(path).await?;
    let owner = result.as_object_mut().and_then(|v| v.remove("task_owner"));
    if owner.as_ref().and_then(Value::as_str) != Some(member.principal.as_str()) {
        return Err(StatusCode::FORBIDDEN);
    }
    if !app
        .sessions
        .lock()
        .unwrap()
        .current(&h)
        .is_some_and(|s| Arc::ptr_eq(&s.member, &member))
    {
        return Err(StatusCode::UNAUTHORIZED);
    }
    Ok(Json(result))
}
async fn list(State(app): State<Shared>, h: HeaderMap) -> Reply {
    read_task(app, h, "/v1/tasks").await
}
fn check_id(id: &str) -> Result<(), StatusCode> {
    if id.len() != 32
        || !id
            .bytes()
            .all(|v| v.is_ascii_hexdigit() && !v.is_ascii_uppercase())
    {
        return Err(StatusCode::NOT_FOUND);
    }
    Ok(())
}
async fn older(State(app): State<Shared>, h: HeaderMap, Path(id): Path<String>) -> Reply {
    check_id(&id)?;
    read_task(app, h, &format!("/v1/tasks/before/{id}")).await
}
async fn detail(State(app): State<Shared>, h: HeaderMap, Path(id): Path<String>) -> Reply {
    check_id(&id)?;
    read_task(app, h, &format!("/v1/tasks/{id}")).await
}
fn router(app: Shared, dist: PathBuf) -> Router {
    let shell = ServeFile::new(dist.join("work.html"));
    let mut routes = Router::new();
    if app.members.values().any(|m| m.fleet.is_some()) {
        routes = routes.merge(fleet::routes(app.clone(), shell.clone()));
    }
    let workspace_route = get(workspace::read);
    #[cfg(any(feature = "previews", feature = "member", feature = "lifecycle"))]
    let workspace_route = workspace_route.post(workspace::action);
    routes
        .route_service("/", shell.clone())
        .route_service("/work", shell)
        .nest_service(
            "/assets",
            ServeDir::new(dist.join("assets")).append_index_html_on_directories(false),
        )
        .route("/healthz", get(|| async { StatusCode::NO_CONTENT }))
        .route("/readyz", get(ready))
        .route("/auth/login", get(login))
        .route("/auth/callback", get(callback))
        .route("/auth/logout", post(logout))
        .route("/api/session", get(session_info))
        .route("/api/session/renew", post(renew_session))
        .route("/api/tasks", get(list))
        .route("/api/tasks/{id}", get(detail))
        .route("/api/tasks/before/{id}", get(older))
        .route("/api/workspace", workspace_route)
        .route(
            "/api/workspace/cloud/{*rest}",
            get(cloud::workspace_proxy)
                .post(cloud::workspace_proxy)
                .patch(cloud::workspace_proxy)
                .delete(cloud::workspace_proxy),
        )
        .fallback(not_found)
        .layer(middleware::from_fn_with_state(app.clone(), protect))
        .with_state(app)
}

async fn not_found(req: axum::extract::Request) -> Response {
    let is_browser_get = req.method() == Method::GET
        && !req.uri().path().starts_with("/api/")
        && req
            .headers()
            .get(axum::http::header::ACCEPT)
            .and_then(|v| v.to_str().ok())
            .is_some_and(|v| v.contains("text/html"));
    if !is_browser_get {
        return StatusCode::NOT_FOUND.into_response();
    }
    let html = r#"<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Page not found · Bitop Cells</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#090d16;color:#e5edf7;font-family:system-ui,-apple-system,sans-serif}.card{max-width:420px;padding:28px;border-radius:12px;border:1px solid #223047;background:#101726;text-align:center}h1{margin:0 0 8px;font-size:20px}p{margin:0 0 20px;color:#9bb0cb;font-size:14px;line-height:1.5}a{display:inline-block;padding:9px 16px;border-radius:8px;background:#3b82f6;color:#fff;text-decoration:none;font-weight:600;font-size:14px}a:hover{background:#2563eb}</style></head><body><main class="card"><h1>Page not found</h1><p>The page you requested does not exist on this Bitop Cells portal.</p><a href="/work">Return to My work</a></main></body></html>"#;
    (
        StatusCode::NOT_FOUND,
        [(axum::http::header::CONTENT_TYPE, "text/html; charset=utf-8")],
        html,
    )
        .into_response()
}

// Only immutable, regular build output may be served. A symlink within
// ServeDir could otherwise make a separate secret mount reachable.
fn assets_ok(path: &std::path::Path) -> std::io::Result<bool> {
    if !path.symlink_metadata()?.is_dir() {
        return Ok(false);
    }
    for entry in fs::read_dir(path)? {
        let entry = entry?;
        let kind = entry.file_type()?;
        if !(kind.is_file() || kind.is_dir() && assets_ok(&entry.path())?) {
            return Ok(false);
        }
    }
    Ok(true)
}

pub async fn serve() -> Result<(), Box<dyn std::error::Error>> {
    let path = PathBuf::from(env::var_os("CELLS_PORTAL_CONFIG").ok_or("Set CELLS_PORTAL_CONFIG")?);
    if !path.is_absolute() {
        return Err("Provide an absolute configuration path".into());
    }
    let config: Config =
        serde_json::from_slice(&fs::read(&path)?).map_err(|_| "Invalid portal configuration")?;
    let dist = config.dist.canonicalize()?;
    if identity::https(&config.origin)?
        .origin()
        .ascii_serialization()
        != config.origin
        || !config.dist.is_absolute()
        || !dist.join("work.html").symlink_metadata()?.is_file()
        || !assets_ok(&dist.join("assets"))?
        || path.canonicalize()?.starts_with(&dist)
        || config.client_secret_file.canonicalize()?.starts_with(&dist)
        || !config.client_secret_file.is_absolute()
        || !(1..=32).contains(&config.members.len())
    {
        return Err("Invalid portal origin, distribution, secret path or member count".into());
    }
    let mut names = HashSet::new();
    let mut dirs = HashSet::new();
    let mut members = HashMap::new();
    for mapping in config.members {
        if mapping.sub.trim().is_empty()
            || mapping.sub.len() > 255
            || !mapping.dir.is_absolute()
            || mapping
                .dir
                .join("key.der")
                .canonicalize()?
                .starts_with(&dist)
            || !label(&mapping.principal)
            || members.contains_key(&mapping.sub)
            || !names.insert(mapping.principal.clone())
            || !dirs.insert(mapping.dir.canonicalize()?)
        {
            return Err("Invalid or duplicate member mapping".into());
        }
        let fleet = match mapping.fleet {
            Some(grant) => Some(Arc::new(grant.load(&dist, &mut names, &mut dirs).await?)),
            None => None,
        };
        let member = Member {
            fleet,
            principal: mapping.principal,
            tasks: Box::new(Remote::load(mapping.dir)?),
        };
        member
            .verify()
            .await
            .map_err(|_| "Unable to verify portal member")?;
        members.insert(mapping.sub, Arc::new(member));
    }
    let secret = fs::read_to_string(config.client_secret_file)
        .map_err(|_| "Unable to read OIDC client secret")?;
    let network = identity::transport(config.issuer_ca_file.as_deref())?;
    let origin = config.origin.clone();
    let discover = move || {
        let (origin, issuer, id, secret, net) = (
            origin.clone(),
            config.issuer.clone(),
            config.client_id.clone(),
            secret.trim().to_owned(),
            network.clone(),
        );
        async move { Provider::discover(&issuer, &origin, id, secret, net).await }
    };
    let provider = discover().await?;
    let portal = Arc::new(Portal {
        #[cfg(feature = "policy")]
        policy_proof: proof::load(&path, &dist, "policy-portal.key")?,
        #[cfg(feature = "member")]
        access_proof: proof::load(&path, &dist, "member-portal.key")?,
        #[cfg(feature = "lifecycle")]
        lifecycle_proof: proof::load(&path, &dist, "lifecycle-portal.key")?,

        origin: config.origin,
        provider: RwLock::new((Arc::new(provider), Instant::now())),
        ready: Default::default(),
        members,
        sessions: Mutex::default(),
    });
    let refresh = async {
        loop {
            tokio::time::sleep(Duration::from_secs(300)).await;
            match discover().await {
                Ok(next) => *portal.provider.write().unwrap() = (Arc::new(next), Instant::now()),
                Err(_) => eprintln!("OIDC metadata refresh failed"),
            }
        }
    };
    let listener =
        tokio::net::TcpListener::bind(config.listen.unwrap_or(([127, 0, 0, 1], 7850).into()))
            .await?;
    tokio::select! {
        result = axum::serve(listener,router(portal.clone(),dist)).into_future() => result?,
        () = refresh => unreachable!(),
    }
    Ok(())
}

#[cfg(test)]
mod tests;
