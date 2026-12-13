//! Local-only console for a trusted single-user workstation.
mod controller;
use axum::{
    Json, Router,
    extract::{Path, Request, State},
    http::{HeaderMap, StatusCode},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::get,
};
use controller::Controller;
use std::sync::Arc;
use tower_http::services::ServeDir;

const BIND: &str = "127.0.0.1:7840";

fn permitted(headers: &HeaderMap, api: bool) -> bool {
    let value = |k: &str| headers.get(k).and_then(|h| h.to_str().ok());
    value("host") == Some(BIND)
        && (!api
            || (value("x-cells-console") == Some("1")
                && value("sec-fetch-site").is_none_or(|v| v == "same-origin")))
        && (!headers.contains_key("origin") || value("origin") == Some("http://127.0.0.1:7840"))
}
async fn protect(req: Request, next: Next) -> Response {
    if !permitted(req.headers(), req.uri().path().starts_with("/api/")) {
        return StatusCode::FORBIDDEN.into_response();
    }
    let mut resp = next.run(req).await;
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
type Shared = Arc<Controller>;
type Reply = Result<Json<serde_json::Value>, StatusCode>;

async fn overview(State(c): State<Shared>) -> Reply {
    c.get("overview").await.map(Json)
}
fn cell_id(id: &str) -> bool {
    id.strip_prefix("c-").is_some_and(|s| {
        s.len() == 32
            && s.bytes()
                .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
    })
}
async fn metrics(State(c): State<Shared>, Path(id): Path<String>) -> Reply {
    if !cell_id(&id) {
        return Err(StatusCode::BAD_REQUEST);
    }
    c.get(&format!("cells/{id}/metrics")).await.map(Json)
}
#[tokio::main]
async fn main() {
    let c = Arc::new(Controller::load());
    let me = c.get("me").await.expect("cannot verify private API");
    assert_eq!(me["role"], "viewer", "only viewer credentials allowed");
    assert!(
        std::path::Path::new("dist/index.html").is_file(),
        "run npm run build first"
    );
    let app = Router::new()
        .route("/api/overview", get(overview))
        .route("/api/me", get(async move || Json(me)))
        .route("/api/cells/{id}/metrics", get(metrics))
        .fallback_service(ServeDir::new("dist"))
        .layer(middleware::from_fn(protect))
        .with_state(c);
    let listener = tokio::net::TcpListener::bind(BIND).await.unwrap();
    println!("Viewer ready: http://{BIND}");
    axum::serve(listener, app).await.unwrap()
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn rejects_cross_origin_and_rebinding() {
        let mut h = HeaderMap::new();
        h.insert("host", BIND.parse().unwrap());
        assert!(!permitted(&h, true));
        h.insert("x-cells-console", "1".parse().unwrap());
        assert!(permitted(&h, true));
        h.insert("origin", "https://cross.example".parse().unwrap());
        assert!(!permitted(&h, true));
        h.remove("origin");
        h.insert("host", "rebind.example".parse().unwrap());
        assert!(!permitted(&h, false));
    }
    #[test]
    fn no_path_injection() {
        assert!(cell_id(&format!("c-{}", "a".repeat(32))));
        for s in ["../hosts", "c-0", "c-11111111111111111111111111111/.."] {
            assert!(!cell_id(s))
        }
    }
}
