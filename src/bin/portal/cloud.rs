//! Authenticated proxy routes for the dynamic Cloud Platform APIs (Stages 08-10).
//!
//! Strictly allowlists control-plane paths, rejects traversal or query strings,
//! verifies the active portal session and CSRF token on every request, and
//! enforces role boundaries (admin-only mutations vs. member-scoped workspace).

use super::*;
use axum::body::Bytes as AxumBytes;

const MAX_CLOUD_BODY: usize = 64 * 1024;

fn valid_id(seg: &str) -> bool {
    !seg.is_empty()
        && seg.len() <= 64
        && seg
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-' || b == b'_')
}

/// Validates and maps an admin cloud subpath to its exact controller `/v1/...` URI.
pub(super) fn admin_controller_path(method: &Method, rest: &str) -> Option<String> {
    let segs: Vec<&str> = rest.split('/').filter(|s| !s.is_empty()).collect();
    if segs.is_empty() || segs.len() > 4 || rest.contains("..") {
        return None;
    }
    match (method, segs.as_slice()) {
        // Alerts (RC59)
        (&Method::GET, ["alerts"]) => Some("/v1/alerts".into()),
        (&Method::GET, ["alerts", "history"]) => Some("/v1/alerts/history".into()),
        (&Method::POST, ["alerts", "ack"]) => Some("/v1/alerts/ack".into()),
        (&Method::GET | &Method::POST, ["alerts", "rules"]) => {
            Some("/v1/admin/alerts/rules".into())
        }

        // Core dynamic control plane (RC62)
        (
            &Method::GET | &Method::POST,
            [kind @ ("policies" | "teams" | "users" | "agents" | "pools")],
        ) => Some(format!("/v1/admin/{kind}")),
        (
            &Method::DELETE,
            [
                kind @ ("policies" | "teams" | "users" | "agents" | "pools"),
                id,
            ],
        ) if valid_id(id) => Some(format!("/v1/admin/{kind}/{id}")),
        (&Method::GET, ["audit"]) => Some("/v1/admin/audit".into()),

        // Storage catalog (RC63)
        (&Method::GET, ["storage"]) => Some("/v1/admin/storage".into()),
        (
            &Method::GET | &Method::POST,
            [
                "storage",
                kind @ ("pools" | "volumes" | "snapshots" | "caches"),
            ],
        ) => Some(format!("/v1/admin/storage/{kind}")),
        (&Method::DELETE, ["storage", kind @ ("volumes" | "snapshots" | "caches"), id])
            if valid_id(id) =>
        {
            Some(format!("/v1/admin/storage/{kind}/{id}"))
        }
        (&Method::GET, ["storage", "orphans"]) => Some("/v1/admin/storage/orphans".into()),
        (&Method::POST, ["storage", "orphans", id, "reclaim"]) if valid_id(id) => {
            Some(format!("/v1/admin/storage/orphans/{id}/reclaim"))
        }

        // Images & launch templates catalog (RC64)
        (&Method::GET | &Method::POST, [kind @ ("images" | "templates")]) => {
            Some(format!("/v1/admin/{kind}"))
        }
        (&Method::DELETE, [kind @ ("images" | "templates"), id]) if valid_id(id) => {
            Some(format!("/v1/admin/{kind}/{id}"))
        }

        // Networking policies, WireGuard peers, meshes & backups (RC65)
        (&Method::GET | &Method::POST, ["network", "egress"]) => {
            Some("/v1/admin/network/egress".into())
        }
        (&Method::DELETE, ["network", "egress", id]) if valid_id(id) => {
            Some(format!("/v1/admin/network/egress/{id}"))
        }
        (&Method::GET | &Method::POST, ["network", "wireguard"]) => {
            Some("/v1/admin/network/wireguard".into())
        }
        (&Method::POST, ["network", "wireguard", action @ ("bootstrap" | "sync")]) => {
            Some(format!("/v1/admin/network/wireguard/{action}"))
        }
        (&Method::GET, ["network", "wireguard", host, "config"]) if valid_id(host) => {
            Some(format!("/v1/admin/network/wireguard/{host}/config"))
        }
        (&Method::DELETE, ["network", "wireguard", host]) if valid_id(host) => {
            Some(format!("/v1/admin/network/wireguard/{host}"))
        }
        (&Method::GET | &Method::POST, ["network", "meshes"]) => {
            Some("/v1/admin/network/meshes".into())
        }
        (&Method::DELETE, ["network", "meshes", id]) if valid_id(id) => {
            Some(format!("/v1/admin/network/meshes/{id}"))
        }
        (&Method::GET | &Method::POST, ["backups"]) => Some("/v1/admin/backups".into()),

        // Host join approvals (Stage 11 RC75)
        (&Method::GET, ["hosts", "pending"]) => Some("/v1/admin/hosts/pending".into()),
        (&Method::POST, ["hosts", host, action @ ("approve" | "reject")]) if valid_id(host) => {
            Some(format!("/v1/admin/hosts/{host}/{action}"))
        }

        // Long-running services & Gateway Ingress routes (Stage 12 RC78/RC80)
        (&Method::GET | &Method::POST, [kind @ ("services" | "ingress")]) => {
            Some(format!("/v1/admin/{kind}"))
        }
        (&Method::DELETE, [kind @ ("services" | "ingress"), id]) if valid_id(id) => {
            Some(format!("/v1/admin/{kind}/{id}"))
        }

        _ => None,
    }
}

/// Validates and maps a member workspace cloud subpath to its exact controller `/v1/workspace/...` URI.
pub(super) fn workspace_controller_path(method: &Method, rest: &str) -> Option<String> {
    let segs: Vec<&str> = rest.split('/').filter(|s| !s.is_empty()).collect();
    if segs.is_empty() || segs.len() > 4 || rest.contains("..") {
        return None;
    }
    match (method, segs.as_slice()) {
        // Effective policy & self-service agents (RC62 / RC73)
        (&Method::GET, ["policy"]) => Some("/v1/workspace/policy".into()),
        (&Method::GET | &Method::POST, ["agents"]) => Some("/v1/workspace/agents".into()),
        (&Method::DELETE, ["agents", id]) if valid_id(id) => {
            Some(format!("/v1/workspace/agents/{id}"))
        }

        // Personal storage (RC63 / RC72)
        (&Method::GET, ["storage"]) => Some("/v1/workspace/storage".into()),
        (
            &Method::GET | &Method::POST,
            ["storage", kind @ ("volumes" | "snapshots" | "caches")],
        ) => Some(format!("/v1/workspace/storage/{kind}")),
        (&Method::DELETE, ["storage", kind @ ("volumes" | "snapshots" | "caches"), id])
            if valid_id(id) =>
        {
            Some(format!("/v1/workspace/storage/{kind}/{id}"))
        }

        // Images & personal/shared templates (RC64 / RC70 / RC72)
        (&Method::GET, ["images"]) => Some("/v1/workspace/images".into()),
        (&Method::GET | &Method::POST, ["templates"]) => Some("/v1/workspace/templates".into()),
        (&Method::DELETE, ["templates", id]) if valid_id(id) => {
            Some(format!("/v1/workspace/templates/{id}"))
        }
        (&Method::POST, ["templates", id, "resolve"]) if valid_id(id) => {
            Some(format!("/v1/workspace/templates/{id}/resolve"))
        }

        // Member projects & networking (RC65 / RC72)
        (&Method::GET, ["network", "meshes"]) => Some("/v1/workspace/network/meshes".into()),
        (&Method::GET, ["network", "egress"]) => Some("/v1/workspace/network/egress".into()),

        // Member long-running services & Gateway Ingress routes (Stage 12 RC78/RC80)
        (&Method::GET | &Method::POST, [kind @ ("services" | "ingress")]) => {
            Some(format!("/v1/workspace/{kind}"))
        }
        (&Method::DELETE, [kind @ ("services" | "ingress"), id]) if valid_id(id) => {
            Some(format!("/v1/workspace/{kind}/{id}"))
        }

        _ => None,
    }
}

pub(super) async fn admin_proxy(
    State(app): State<Shared>,
    h: HeaderMap,
    method: Method,
    Path(rest): Path<String>,
    body: AxumBytes,
) -> Reply {
    if body.len() > MAX_CLOUD_BODY {
        return Err(StatusCode::PAYLOAD_TOO_LARGE);
    }
    let uri = admin_controller_path(&method, &rest).ok_or(StatusCode::NOT_FOUND)?;
    let fleet = {
        let sessions = app.sessions.lock().unwrap();
        let session = sessions.bound(&h)?;
        session.fleet.clone().ok_or(StatusCode::FORBIDDEN)?
    };
    if method != Method::GET && fleet.role != fleet::Role::Admin {
        return Err(StatusCode::FORBIDDEN);
    }
    fleet.verify().await?;
    let mut builder = hyper::Request::builder()
        .method(method)
        .uri(&uri)
        .header("host", NAME);
    if !body.is_empty() {
        builder = builder.header("content-type", "application/json");
    }
    if let Some(key) = single(&h, "idempotency-key")
        && cells_web::hex_id(key)
    {
        builder = builder.header("idempotency-key", key);
    }
    let req = builder
        .body(Full::new(Bytes::from(body.to_vec())))
        .map_err(|_| StatusCode::BAD_REQUEST)?;
    let data = fleet.client.send(req, 15).await?;
    Ok(Json(data))
}

pub(super) async fn workspace_proxy(
    State(app): State<Shared>,
    h: HeaderMap,
    method: Method,
    Path(rest): Path<String>,
    body: AxumBytes,
) -> Reply {
    if body.len() > MAX_CLOUD_BODY {
        return Err(StatusCode::PAYLOAD_TOO_LARGE);
    }
    let uri = workspace_controller_path(&method, &rest).ok_or(StatusCode::NOT_FOUND)?;
    let member = {
        let sessions = app.sessions.lock().unwrap();
        sessions.bound(&h)?.member.clone()
    };
    let data = member.tasks.cloud(method, &uri, body.to_vec()).await?;
    Ok(Json(data))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn allowlists_admin_and_workspace_cloud_paths_strictly() {
        assert_eq!(
            admin_controller_path(&Method::GET, "policies").as_deref(),
            Some("/v1/admin/policies")
        );
        assert_eq!(
            admin_controller_path(&Method::POST, "storage/orphans/disk-1/reclaim").as_deref(),
            Some("/v1/admin/storage/orphans/disk-1/reclaim")
        );
        assert_eq!(
            admin_controller_path(&Method::GET, "alerts").as_deref(),
            Some("/v1/alerts")
        );
        assert!(admin_controller_path(&Method::GET, "../secrets").is_none());
        assert!(admin_controller_path(&Method::DELETE, "policies/BAD/ID").is_none());

        assert_eq!(
            workspace_controller_path(&Method::GET, "policy").as_deref(),
            Some("/v1/workspace/policy")
        );
        assert_eq!(
            workspace_controller_path(&Method::POST, "templates/dev-1/resolve").as_deref(),
            Some("/v1/workspace/templates/dev-1/resolve")
        );
        assert!(workspace_controller_path(&Method::POST, "images").is_none());
        assert!(workspace_controller_path(&Method::GET, "audit").is_none());
    }
}
