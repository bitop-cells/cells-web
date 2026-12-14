//! Separate loopback-only viewer and single-user management modes.
use cells_web::{
    actions::{Intent, Management},
    cell_id, controller, hex_id, manager_identity,
};
mod session;
use axum::{
    Json, Router,
    extract::{DefaultBodyLimit, Path, Request, State},
    http::{HeaderMap, Method, StatusCode},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use controller::Controller;
use serde_json::{Value, json};
use session::Sessions;
use std::{
    env,
    path::PathBuf,
    sync::{Arc, Mutex},
};
use tower_http::services::ServeDir;

const VIEWER: &str = "127.0.0.1:7840";
const MANAGER: &str = "127.0.0.1:7841";

struct Manager {
    sessions: Arc<Mutex<Sessions>>,
    management: Management,
}
struct Console {
    controller: Box<dyn Controller>,
    manager: Option<Manager>,
    me: Value,
}
type Shared = Arc<Console>;
type Reply = Result<Json<Value>, StatusCode>;

fn single<'a>(headers: &'a HeaderMap, name: &str) -> Option<&'a str> {
    let mut values = headers.get_all(name).iter();
    let value = values.next()?.to_str().ok()?;
    values.next().is_none().then_some(value)
}
fn permitted(headers: &HeaderMap, bind: &str, api: bool, write: bool) -> bool {
    single(headers, "host") == Some(bind)
        && (!api
            || (single(headers, "x-cells-console") == Some("1")
                && (!headers.contains_key("sec-fetch-site")
                    || single(headers, "sec-fetch-site") == Some("same-origin"))))
        && ((!write && !headers.contains_key("origin"))
            || single(headers, "origin") == Some(format!("http://{bind}").as_str()))
}

async fn protect(State(state): State<Shared>, req: Request, next: Next) -> Response {
    let api = req.uri().path().starts_with("/api/");
    let bind = if state.manager.is_some() {
        MANAGER
    } else {
        VIEWER
    };
    let write = !matches!(*req.method(), Method::GET | Method::HEAD);
    let mut resp =
        if !permitted(req.headers(), bind, api, write) || (api && req.uri().query().is_some()) {
            StatusCode::FORBIDDEN.into_response()
        } else if api
            && let Some(m) = &state.manager
            && !(req.uri().path() == "/api/session" && req.method() == Method::POST)
            && !m.sessions.lock().unwrap().authorized(req.headers())
        {
            StatusCode::UNAUTHORIZED.into_response()
        } else {
            next.run(req).await
        };
    for (key, val) in [
        (
            "content-security-policy",
            "default-src 'self'; frame-ancestors 'none'; form-action 'none'; object-src 'none'; base-uri 'none'",
        ),
        ("cache-control", "no-store"),
        ("x-content-type-options", "nosniff"),
        ("cross-origin-resource-policy", "same-origin"),
        ("referrer-policy", "no-referrer"),
    ] {
        resp.headers_mut().insert(key, val.parse().unwrap());
    }
    resp
}
async fn pair(State(s): State<Shared>, h: HeaderMap) -> Reply {
    let m = s.manager.as_ref().ok_or(StatusCode::FORBIDDEN)?;
    let token = m
        .sessions
        .lock()
        .unwrap()
        .pair(&h)
        .ok_or(StatusCode::UNAUTHORIZED)?;
    Ok(Json(
        json!({"token":token,"expires_in":session::LIFETIME.as_secs()}),
    ))
}
async fn logout(State(s): State<Shared>, h: HeaderMap) -> StatusCode {
    if s.manager
        .as_ref()
        .is_some_and(|m| m.sessions.lock().unwrap().logout(&h))
    {
        StatusCode::NO_CONTENT
    } else {
        StatusCode::UNAUTHORIZED
    }
}
async fn submit(State(s): State<Shared>, h: HeaderMap, Json(intent): Json<Intent>) -> Reply {
    let m = s.manager.as_ref().ok_or(StatusCode::FORBIDDEN)?;
    m.management
        .submit(s.controller.as_ref(), intent, true, || {
            m.sessions.lock().unwrap().authorized(&h)
        })
        .await
}
async fn metrics(State(s): State<Shared>, Path(id): Path<String>) -> Reply {
    if !cell_id(&id) {
        return Err(StatusCode::BAD_REQUEST);
    }
    s.controller
        .get(&format!("cells/{id}/metrics"))
        .await
        .map(Json)
}
async fn cell_status(State(s): State<Shared>, Path(id): Path<String>) -> Reply {
    if !cell_id(&id) {
        return Err(StatusCode::BAD_REQUEST);
    }
    let cell = s.controller.get(&format!("cells/{id}")).await?;
    if cell["id"] != id {
        return Err(StatusCode::BAD_GATEWAY);
    }
    Ok(Json(cell))
}
async fn operation(State(s): State<Shared>, Path(key): Path<String>) -> Reply {
    if !hex_id(&key) {
        return Err(StatusCode::BAD_REQUEST);
    }
    s.controller
        .get(&format!("operations/{key}"))
        .await
        .map(Json)
}
// Manager mode only. Confirm the API identity before the read and the paired
// tab after it, so a revoked session cannot receive a reply already in flight.
async fn services(State(s): State<Shared>, h: HeaderMap) -> Reply {
    let m = s.manager.as_ref().ok_or(StatusCode::FORBIDDEN)?;
    let me = s.controller.get("me").await?;
    if !manager_identity(&me, &m.management.principal) {
        return Err(StatusCode::FORBIDDEN);
    }
    let inventory = cells_web::services::read(s.controller.as_ref()).await?;
    if !m.sessions.lock().unwrap().authorized(&h) {
        return Err(StatusCode::UNAUTHORIZED);
    }
    Ok(Json(inventory))
}
fn app(s: Shared) -> Router {
    let mut app = Router::new()
        .route(
            "/api/overview",
            get(async |State(s): State<Shared>| s.controller.get("overview").await.map(Json)),
        )
        .route(
            "/api/me",
            get(async |State(s): State<Shared>| Json(s.me.clone())),
        )
        .route("/api/cells/{id}/metrics", get(metrics));
    if s.manager.is_some() {
        app = app
            .route("/api/session", post(pair).delete(logout))
            .route("/api/actions", post(submit))
            .route("/api/cells/{id}", get(cell_status))
            .route("/api/operations/{key}", get(operation))
            .route("/api/services", get(services));
    }
    app.fallback_service(ServeDir::new("dist"))
        .layer(DefaultBodyLimit::max(4096))
        .layer(middleware::from_fn_with_state(s.clone(), protect))
        .with_state(s)
}
fn matches_identity(me: &Value, manager: Option<&str>) -> bool {
    match manager {
        None => me["role"] == "viewer",
        Some(name) => manager_identity(me, name),
    }
}

#[tokio::main]
async fn main() {
    let (bind, dir, principal) = match (
        env::var_os("CELLS_VIEWER_DIR"),
        env::var_os("CELLS_MANAGER_DIR"),
    ) {
        (Some(dir), None) => (VIEWER, dir, None),
        (None, Some(dir)) => (
            MANAGER,
            dir,
            Some(env::var("CELLS_MANAGER_PRINCIPAL").expect("set CELLS_MANAGER_PRINCIPAL")),
        ),
        _ => panic!("set exactly one of CELLS_VIEWER_DIR or CELLS_MANAGER_DIR"),
    };
    let controller =
        Box::new(controller::Remote::load(dir.into()).expect("load private API client"));
    let me = controller
        .get("me")
        .await
        .expect("cannot verify private API");
    assert!(
        matches_identity(&me, principal.as_deref()),
        "incorrect private API identity"
    );
    assert!(
        std::path::Path::new("dist/index.html").is_file(),
        "run npm run build first"
    );
    let listener = tokio::net::TcpListener::bind(bind).await.unwrap();
    println!("Console bound to http://{bind}");
    let manager = principal.map(|principal| {
        use std::os::unix::fs::PermissionsExt;
        let journal =
            PathBuf::from(env::var_os("CELLS_JOURNAL_DIR").expect("set CELLS_JOURNAL_DIR"));
        let meta = journal
            .symlink_metadata()
            .expect("create a private journal directory");
        assert!(
            journal.is_absolute() && meta.is_dir() && meta.permissions().mode() & 0o077 == 0,
            "use an absolute private journal directory"
        );
        Manager {
            management: Management {
                principal,
                journal,
                dispatch: Default::default(),
            },
            sessions: Sessions::terminal(),
        }
    });
    axum::serve(
        listener,
        app(Arc::new(Console {
            controller,
            manager,
            me,
        })),
    )
    .await
    .unwrap()
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn rejects_cross_origin_and_rebinding() {
        let mut h = HeaderMap::new();
        h.insert("host", VIEWER.parse().unwrap());
        assert!(!permitted(&h, VIEWER, true, false));
        h.insert("x-cells-console", "1".parse().unwrap());
        assert!(permitted(&h, VIEWER, true, false));
        assert!(!permitted(&h, MANAGER, true, false));
        h.insert("host", MANAGER.parse().unwrap());
        assert!(!permitted(&h, MANAGER, true, true));
        h.insert("origin", "http://127.0.0.1:7841".parse().unwrap());
        assert!(permitted(&h, MANAGER, true, true));
        h.append("origin", "https://cross.example".parse().unwrap());
        assert!(!permitted(&h, MANAGER, true, true));
        h.remove("origin");
        h.insert("sec-fetch-site", "cross-site".parse().unwrap());
        assert!(!permitted(&h, MANAGER, true, false));
        h.insert("host", "rebind.example".parse().unwrap());
        assert!(!permitted(&h, MANAGER, false, false));
    }
    #[test]
    fn roles_cannot_be_substituted() {
        let mut me = json!({"principal":"alice","kind":"user","role":"manager","max_cells":2});
        assert!(matches_identity(&me, Some("alice")));
        assert!(!matches_identity(&me, None));
        assert!(!matches_identity(&me, Some("bob")));
        me["kind"] = json!("service");
        assert!(!matches_identity(&me, Some("alice")));
        me["kind"] = json!("user");
        for role in ["runner", "operator", "viewer"] {
            me["role"] = json!(role);
            assert!(!matches_identity(&me, Some("alice")));
            assert_eq!(matches_identity(&me, None), role == "viewer");
        }
    }
    #[test]
    fn no_path_injection() {
        assert!(cell_id(&format!("c-{}", "a".repeat(32))));
        for s in ["../hosts", "c-0", "c-11111111111111111111111111111111/.."] {
            assert!(!cell_id(s))
        }
    }
}

#[cfg(test)]
mod http_tests;
