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
        (&Method::POST, ["agents", id, "bundle"]) if valid_id(id) => {
            Some(format!("/v1/admin/agents/{id}/bundle"))
        }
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
        (&Method::POST, ["storage", "volumes", id, action @ ("attach" | "detach")])
            if valid_id(id) =>
        {
            Some(format!("/v1/admin/storage/volumes/{id}/{action}"))
        }
        (&Method::POST, ["storage", "snapshots", id, "restore"]) if valid_id(id) => {
            Some(format!("/v1/admin/storage/snapshots/{id}/restore"))
        }
        (&Method::GET, ["storage", "orphans"]) => Some("/v1/admin/storage/orphans".into()),
        (&Method::POST, ["storage", "orphans", "scan"]) => {
            Some("/v1/admin/storage/orphans/scan".into())
        }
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

        // Networking policies, WireGuard peers, meshes & backups (RC65 / RC85)
        (&Method::GET | &Method::POST, ["network", "egress"]) => {
            Some("/v1/admin/network/egress".into())
        }
        (&Method::POST, ["network", "egress", "sync"]) => {
            Some("/v1/admin/network/egress/sync".into())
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

        // Host join tokens & approvals (Stage 11 RC75 / RC89)
        (&Method::GET | &Method::POST, ["hosts", "tokens"]) => {
            Some("/v1/admin/hosts/tokens".into())
        }
        (&Method::DELETE, ["hosts", "tokens", id]) if valid_id(id) => {
            Some(format!("/v1/admin/hosts/tokens/{id}"))
        }
        (&Method::GET, ["hosts", "pending"]) => Some("/v1/admin/hosts/pending".into()),
        (&Method::POST, ["hosts", host, action @ ("approve" | "reject")]) if valid_id(host) => {
            Some(format!("/v1/admin/hosts/{host}/{action}"))
        }

        // Long-running services & Gateway Ingress routes (Stage 12 RC78/RC80)
        (&Method::GET | &Method::POST, [kind @ ("services" | "ingress")]) => {
            Some(format!("/v1/admin/{kind}"))
        }
        (&Method::GET, ["services", "reconciler-status"]) => {
            Some("/v1/admin/services/reconciler-status".into())
        }
        (&Method::GET, ["ingress", "gateway-config"]) => {
            Some("/v1/admin/ingress/gateway-config".into())
        }
        (&Method::PATCH, ["services", id]) if valid_id(id) => {
            Some(format!("/v1/admin/services/{id}"))
        }
        (&Method::DELETE, [kind @ ("services" | "ingress"), id]) if valid_id(id) => {
            Some(format!("/v1/admin/{kind}/{id}"))
        }

        // Cloud Policy Engine: IAM/Cedar policies & simulator (RC105)
        (&Method::GET | &Method::POST, ["iam", "policies"]) => {
            Some("/v1/admin/iam/policies".into())
        }
        (&Method::GET | &Method::DELETE, ["iam", "policies", id]) if valid_id(id) => {
            Some(format!("/v1/admin/iam/policies/{id}"))
        }
        (&Method::POST, ["iam", "simulate"]) => Some("/v1/admin/iam/simulate".into()),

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
        // Effective policy, direct member Cell launch & self-service agents (RC62 / RC73 / RC86 / RC91)
        (&Method::GET, ["policy"]) => Some("/v1/workspace/policy".into()),
        (&Method::POST, ["cells"]) => Some("/v1/workspace/cells".into()),
        (&Method::GET | &Method::POST, ["agents"]) => Some("/v1/workspace/agents".into()),
        (&Method::DELETE, ["agents", id]) if valid_id(id) => {
            Some(format!("/v1/workspace/agents/{id}"))
        }
        (&Method::POST, ["agents", id, "bundle"]) if valid_id(id) => {
            Some(format!("/v1/workspace/agents/{id}/bundle"))
        }

        // Personal storage (RC63 / RC72)
        (&Method::GET, ["storage"]) => Some("/v1/workspace/storage".into()),
        (&Method::GET, ["storage", "pools"]) => Some("/v1/workspace/storage/pools".into()),
        (
            &Method::GET | &Method::POST,
            ["storage", kind @ ("volumes" | "snapshots" | "caches")],
        ) => Some(format!("/v1/workspace/storage/{kind}")),
        (&Method::DELETE, ["storage", kind @ ("volumes" | "snapshots" | "caches"), id])
            if valid_id(id) =>
        {
            Some(format!("/v1/workspace/storage/{kind}/{id}"))
        }
        (&Method::POST, ["storage", "volumes", id, action @ ("attach" | "detach")])
            if valid_id(id) =>
        {
            Some(format!("/v1/workspace/storage/volumes/{id}/{action}"))
        }
        (&Method::POST, ["storage", "snapshots", id, "restore"]) if valid_id(id) => {
            Some(format!("/v1/workspace/storage/snapshots/{id}/restore"))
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
        (&Method::PATCH, ["services", id]) if valid_id(id) => {
            Some(format!("/v1/workspace/services/{id}"))
        }
        (&Method::DELETE, [kind @ ("services" | "ingress"), id]) if valid_id(id) => {
            Some(format!("/v1/workspace/{kind}/{id}"))
        }

        // Member read-only effective IAM/Cedar policies (RC105)
        (&Method::GET, ["iam", "effective"]) => Some("/v1/workspace/iam/effective".into()),

        _ => None,
    }
}

type CloudReply = (StatusCode, Json<Value>);

fn cloud_err(status: StatusCode, msg: &str) -> CloudReply {
    (status, Json(json!({ "error": msg })))
}

fn status_message(status: StatusCode) -> &'static str {
    match status {
        StatusCode::BAD_REQUEST => "Invalid request",
        StatusCode::UNAUTHORIZED => "Session expired. Please sign in again.",
        StatusCode::FORBIDDEN => "You do not have permission for this action.",
        StatusCode::NOT_FOUND => "Resource or endpoint not found.",
        StatusCode::CONFLICT => "Request conflicts with existing state or policy.",
        StatusCode::PAYLOAD_TOO_LARGE => "Request body exceeds maximum allowed size.",
        StatusCode::TOO_MANY_REQUESTS => "Quota or rate limit exceeded.",
        StatusCode::GATEWAY_TIMEOUT => "Control plane timed out.",
        StatusCode::SERVICE_UNAVAILABLE => "Control plane is temporarily unavailable.",
        _ => "Control plane request failed.",
    }
}

pub(super) async fn admin_proxy(
    State(app): State<Shared>,
    h: HeaderMap,
    method: Method,
    Path(rest): Path<String>,
    body: AxumBytes,
) -> CloudReply {
    if body.len() > MAX_CLOUD_BODY {
        return cloud_err(
            StatusCode::PAYLOAD_TOO_LARGE,
            status_message(StatusCode::PAYLOAD_TOO_LARGE),
        );
    }
    let Some(uri) = admin_controller_path(&method, &rest) else {
        return cloud_err(StatusCode::NOT_FOUND, "Unknown admin cloud endpoint");
    };
    let fleet = {
        let sessions = app.sessions.lock().unwrap();
        let session = match sessions.bound(&h) {
            Ok(s) => s,
            Err(status) => return cloud_err(status, status_message(status)),
        };
        match session.fleet.clone() {
            Some(f) => f,
            None => return cloud_err(StatusCode::FORBIDDEN, "Admin role required"),
        }
    };
    if method != Method::GET && fleet.role != fleet::Role::Admin {
        return cloud_err(StatusCode::FORBIDDEN, "Admin write permissions required");
    }
    if let Err(status) = fleet.verify().await {
        return cloud_err(status, status_message(status));
    }
    let mut builder = hyper::Request::builder()
        .method(method.clone())
        .uri(&uri)
        .header("host", NAME);
    if !body.is_empty() {
        builder = builder.header("content-type", "application/json");
    }
    if method != Method::GET
        && !uri.ends_with("/resolve")
        && let Some(key) = single(&h, "idempotency-key")
        && cells_web::hex_id(key)
    {
        builder = builder.header("idempotency-key", key);
    }
    let req = match builder.body(Full::new(Bytes::from(body.to_vec()))) {
        Ok(r) => r,
        Err(_) => return cloud_err(StatusCode::BAD_REQUEST, "Malformed request"),
    };
    match fleet.client.send_json(req, 15).await {
        Ok((status, data)) => (status, Json(data)),
        Err(status) => cloud_err(status, status_message(status)),
    }
}

pub(super) async fn workspace_proxy(
    State(app): State<Shared>,
    h: HeaderMap,
    method: Method,
    Path(rest): Path<String>,
    body: AxumBytes,
) -> CloudReply {
    if body.len() > MAX_CLOUD_BODY {
        return cloud_err(
            StatusCode::PAYLOAD_TOO_LARGE,
            status_message(StatusCode::PAYLOAD_TOO_LARGE),
        );
    }
    let Some(uri) = workspace_controller_path(&method, &rest) else {
        return cloud_err(StatusCode::NOT_FOUND, "Unknown workspace cloud endpoint");
    };
    let member = {
        let sessions = app.sessions.lock().unwrap();
        match sessions.bound(&h) {
            Ok(s) => s.member.clone(),
            Err(status) => return cloud_err(status, status_message(status)),
        }
    };
    let idempotency_key = if method != Method::GET && !uri.ends_with("/resolve") {
        single(&h, "idempotency-key").filter(|key| cells_web::hex_id(key))
    } else {
        None
    };
    match member
        .tasks
        .cloud(method, &uri, idempotency_key, body.to_vec())
        .await
    {
        Ok((status, data)) => (status, Json(data)),
        Err(status) => cloud_err(status, status_message(status)),
    }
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
        assert_eq!(
            admin_controller_path(&Method::GET, "hosts/tokens").as_deref(),
            Some("/v1/admin/hosts/tokens")
        );
        assert_eq!(
            admin_controller_path(&Method::POST, "hosts/tokens").as_deref(),
            Some("/v1/admin/hosts/tokens")
        );
        assert_eq!(
            admin_controller_path(&Method::DELETE, "hosts/tokens/jt_0123abcd").as_deref(),
            Some("/v1/admin/hosts/tokens/jt_0123abcd")
        );
        assert_eq!(
            admin_controller_path(&Method::GET, "hosts/pending").as_deref(),
            Some("/v1/admin/hosts/pending")
        );
        assert_eq!(
            admin_controller_path(&Method::POST, "hosts/worker-01/approve").as_deref(),
            Some("/v1/admin/hosts/worker-01/approve")
        );
        assert_eq!(
            admin_controller_path(&Method::POST, "hosts/worker-01/reject").as_deref(),
            Some("/v1/admin/hosts/worker-01/reject")
        );
        assert!(admin_controller_path(&Method::DELETE, "hosts/tokens/BAD/ID").is_none());
        assert_eq!(
            admin_controller_path(&Method::POST, "agents/coding-agent-1/bundle").as_deref(),
            Some("/v1/admin/agents/coding-agent-1/bundle")
        );
        assert_eq!(
            admin_controller_path(&Method::POST, "network/egress/sync").as_deref(),
            Some("/v1/admin/network/egress/sync")
        );
        assert!(admin_controller_path(&Method::GET, "agents/coding-agent-1/bundle").is_none());
        assert!(admin_controller_path(&Method::POST, "agents/BAD/bundle").is_none());
        assert!(admin_controller_path(&Method::GET, "../secrets").is_none());
        assert!(admin_controller_path(&Method::DELETE, "policies/BAD/ID").is_none());

        assert_eq!(
            workspace_controller_path(&Method::GET, "policy").as_deref(),
            Some("/v1/workspace/policy")
        );
        assert_eq!(
            workspace_controller_path(&Method::POST, "agents/coding-agent-1/bundle").as_deref(),
            Some("/v1/workspace/agents/coding-agent-1/bundle")
        );
        assert!(workspace_controller_path(&Method::GET, "agents/coding-agent-1/bundle").is_none());
        assert!(workspace_controller_path(&Method::POST, "agents/../bundle").is_none());
        assert_eq!(
            workspace_controller_path(&Method::POST, "templates/dev-1/resolve").as_deref(),
            Some("/v1/workspace/templates/dev-1/resolve")
        );
        assert!(workspace_controller_path(&Method::POST, "images").is_none());
        assert!(workspace_controller_path(&Method::GET, "audit").is_none());

        // IAM/Cedar Policy Engine & Simulator routes (RC105)
        assert_eq!(
            admin_controller_path(&Method::GET, "iam/policies").as_deref(),
            Some("/v1/admin/iam/policies")
        );
        assert_eq!(
            admin_controller_path(&Method::POST, "iam/policies").as_deref(),
            Some("/v1/admin/iam/policies")
        );
        assert_eq!(
            admin_controller_path(&Method::GET, "iam/policies/org-scp-1").as_deref(),
            Some("/v1/admin/iam/policies/org-scp-1")
        );
        assert_eq!(
            admin_controller_path(&Method::DELETE, "iam/policies/org-scp-1").as_deref(),
            Some("/v1/admin/iam/policies/org-scp-1")
        );
        assert_eq!(
            admin_controller_path(&Method::POST, "iam/simulate").as_deref(),
            Some("/v1/admin/iam/simulate")
        );
        assert!(admin_controller_path(&Method::GET, "iam/simulate").is_none());
        assert!(admin_controller_path(&Method::DELETE, "iam/policies/BAD/ID").is_none());
        assert!(admin_controller_path(&Method::GET, "iam/../secrets").is_none());

        assert_eq!(
            workspace_controller_path(&Method::GET, "iam/effective").as_deref(),
            Some("/v1/workspace/iam/effective")
        );
        assert!(workspace_controller_path(&Method::POST, "iam/effective").is_none());
        assert!(workspace_controller_path(&Method::GET, "iam/policies").is_none());
        assert!(workspace_controller_path(&Method::POST, "iam/simulate").is_none());

        // RC91 / RC92 allowlisted member launch, storage restore/attach/scan & service/ingress status routes.
        assert_eq!(
            workspace_controller_path(&Method::POST, "cells").as_deref(),
            Some("/v1/workspace/cells")
        );
        assert!(workspace_controller_path(&Method::GET, "cells").is_none());
        assert!(workspace_controller_path(&Method::DELETE, "cells/c-1").is_none());

        assert_eq!(
            workspace_controller_path(&Method::POST, "storage/snapshots/snap-1/restore").as_deref(),
            Some("/v1/workspace/storage/snapshots/snap-1/restore")
        );
        assert!(
            workspace_controller_path(&Method::GET, "storage/snapshots/snap-1/restore").is_none()
        );
        assert!(
            workspace_controller_path(&Method::POST, "storage/snapshots/BAD/restore").is_none()
        );
        assert_eq!(
            workspace_controller_path(&Method::POST, "storage/volumes/vol-1/attach").as_deref(),
            Some("/v1/workspace/storage/volumes/vol-1/attach")
        );
        assert_eq!(
            workspace_controller_path(&Method::POST, "storage/volumes/vol-1/detach").as_deref(),
            Some("/v1/workspace/storage/volumes/vol-1/detach")
        );
        assert_eq!(
            workspace_controller_path(&Method::PATCH, "services/svc-1").as_deref(),
            Some("/v1/workspace/services/svc-1")
        );

        assert_eq!(
            admin_controller_path(&Method::POST, "storage/orphans/scan").as_deref(),
            Some("/v1/admin/storage/orphans/scan")
        );
        assert!(admin_controller_path(&Method::GET, "storage/orphans/scan").is_none());
        assert_eq!(
            admin_controller_path(&Method::POST, "storage/snapshots/snap-1/restore").as_deref(),
            Some("/v1/admin/storage/snapshots/snap-1/restore")
        );
        assert_eq!(
            admin_controller_path(&Method::GET, "services/reconciler-status").as_deref(),
            Some("/v1/admin/services/reconciler-status")
        );
        assert!(admin_controller_path(&Method::POST, "services/reconciler-status").is_none());
        assert_eq!(
            admin_controller_path(&Method::GET, "ingress/gateway-config").as_deref(),
            Some("/v1/admin/ingress/gateway-config")
        );
        assert!(admin_controller_path(&Method::POST, "ingress/gateway-config").is_none());
        assert_eq!(
            admin_controller_path(&Method::PATCH, "services/svc-1").as_deref(),
            Some("/v1/admin/services/svc-1")
        );
    }
}
