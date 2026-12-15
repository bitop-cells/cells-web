//! Fleet access requires a signed group, a subject-specific grant and a
//! dedicated manager certificate. The personal member credential stays separate.
use super::*;
use axum::extract::DefaultBodyLimit;
use cells_web::{
    actions::{Intent, Management},
    cell_id,
    controller::Controller,
    hex_id, manager_identity,
};
use std::os::unix::fs::PermissionsExt;

#[derive(Clone, Copy, Debug, Deserialize, serde::Serialize, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub(super) enum Role {
    Operator,
    Admin,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Grant {
    role: Role,
    principal: String,
    dir: PathBuf,
    journal: PathBuf,
}
pub(super) struct Fleet {
    pub role: Role,
    pub client: Box<dyn Controller>,
    pub management: Management,
}

impl Grant {
    pub async fn load(
        self,
        dist: &std::path::Path,
        names: &mut HashSet<String>,
        dirs: &mut HashSet<PathBuf>,
    ) -> Result<Fleet, Box<dyn std::error::Error>> {
        let journal = self.journal.symlink_metadata()?;
        if !self.dir.is_absolute()
            || self.dir.join("key.der").canonicalize()?.starts_with(dist)
            || !self.journal.is_absolute()
            || !journal.is_dir()
            || journal.permissions().mode() & 0o077 != 0
            || self.journal.canonicalize()?.starts_with(dist)
            || !names.insert(self.principal.clone())
            || !dirs.insert(self.dir.canonicalize()?)
            || !dirs.insert(self.journal.canonicalize()?)
        {
            return Err("Invalid or duplicate fleet credential or private journal".into());
        }
        let fleet = Fleet {
            role: self.role,
            client: Box::new(Remote::load(self.dir)?),
            management: Management {
                principal: self.principal,
                journal: self.journal,
                dispatch: Default::default(),
            },
        };
        fleet
            .verify()
            .await
            .map_err(|_| "Unable to verify dedicated manager identity")?;
        Ok(fleet)
    }
}
impl Fleet {
    pub(super) async fn verify(&self) -> Result<Value, StatusCode> {
        let me = self.client.get("me").await?;
        if !manager_identity(&me, &self.management.principal) {
            return Err(StatusCode::FORBIDDEN);
        }
        Ok(me)
    }
    pub fn permits(&self, groups: &[String]) -> bool {
        let required = match self.role {
            Role::Operator => "cells-operators",
            Role::Admin => "cells-admins",
        };
        groups.iter().any(|g| g == required)
    }
}

fn access(app: &Portal, h: &HeaderMap) -> Result<Arc<Fleet>, StatusCode> {
    let sessions = app.sessions.lock().unwrap();
    let session = sessions.bound(h)?;
    session.fleet.clone().ok_or(StatusCode::FORBIDDEN)
}

async fn read(app: Shared, h: HeaderMap, path: &str) -> Reply {
    let fleet = access(&app, &h)?;
    let me = fleet.verify().await?;
    let data = if path == "me" {
        json!({"principal":fleet.management.principal,"kind":"user","role":"manager","max_cells":me["max_cells"],"fleet_role":fleet.role})
    } else {
        fleet.client.get(path).await?
    };
    access(&app, &h)?;
    if path.starts_with("operations/") && data["actor"] != fleet.management.principal {
        return Err(StatusCode::NOT_FOUND);
    }
    if let Some(id) = path.strip_prefix("cells/").filter(|id| cell_id(id))
        && data["id"] != id
    {
        return Err(StatusCode::BAD_GATEWAY);
    }
    Ok(Json(data))
}
// Admin only. An operator grant never reaches the private API here. Check the
// dedicated manager identity before the read and the same session after it.
async fn services(State(app): State<Shared>, h: HeaderMap) -> Reply {
    let admin = || {
        access(&app, &h).and_then(|fleet| match fleet.role {
            Role::Admin => Ok(fleet),
            Role::Operator => Err(StatusCode::FORBIDDEN),
        })
    };
    let fleet = admin()?;
    fleet.verify().await?;
    let inventory = cells_web::services::read(fleet.client.as_ref()).await?;
    if !Arc::ptr_eq(&admin()?, &fleet) {
        return Err(StatusCode::UNAUTHORIZED);
    }
    Ok(Json(inventory))
}
async fn cell(State(app): State<Shared>, h: HeaderMap, Path(id): Path<String>) -> Reply {
    if !cell_id(&id) {
        return Err(StatusCode::NOT_FOUND);
    }
    read(app, h, &format!("cells/{id}")).await
}
async fn metrics(State(app): State<Shared>, h: HeaderMap, Path(id): Path<String>) -> Reply {
    if !cell_id(&id) {
        return Err(StatusCode::NOT_FOUND);
    }
    read(app, h, &format!("cells/{id}/metrics")).await
}
async fn operation(State(app): State<Shared>, h: HeaderMap, Path(id): Path<String>) -> Reply {
    if !hex_id(&id) {
        return Err(StatusCode::NOT_FOUND);
    }
    read(app, h, &format!("operations/{id}")).await
}
async fn submit(State(app): State<Shared>, h: HeaderMap, Json(intent): Json<Intent>) -> Reply {
    let fleet = access(&app, &h)?;
    fleet.verify().await?;
    fleet
        .management
        .submit(
            fleet.client.as_ref(),
            intent,
            fleet.role == Role::Admin,
            || access(&app, &h).is_ok(),
        )
        .await
}
async fn shell(State(app): State<Shared>, req: Request, next: Next) -> Response {
    let permitted = {
        let sessions = app.sessions.lock().unwrap();
        sessions
            .current(req.headers())
            .is_some_and(|s| s.fleet.is_some())
    };
    if permitted {
        next.run(req).await
    } else {
        Redirect::to("/work").into_response()
    }
}
pub(super) fn routes(app: Shared, file: ServeFile) -> Router<Shared> {
    let router = Router::new()
        .route_service("/admin", file)
        .route_layer(middleware::from_fn_with_state(app, shell));
    #[cfg(feature = "policy")]
    let router = router.route(
        "/api/admin/runner-policy",
        get(policy::serve).post(policy::serve),
    );
    router
        .route(
            "/api/admin/me",
            get(async |State(app): State<Shared>, h: HeaderMap| read(app, h, "me").await),
        )
        .route(
            "/api/admin/overview",
            get(async |State(app): State<Shared>, h: HeaderMap| read(app, h, "overview").await),
        )
        .route("/api/admin/cells/{id}", get(cell))
        .route("/api/admin/cells/{id}/metrics", get(metrics))
        .route("/api/admin/operations/{id}", get(operation))
        .route("/api/admin/services", get(services))
        .route("/api/admin/actions", post(submit))
        .route(
            "/api/admin/cloud/{*rest}",
            get(cloud::admin_proxy)
                .post(cloud::admin_proxy)
                .patch(cloud::admin_proxy)
                .delete(cloud::admin_proxy),
        )
        .layer(DefaultBodyLimit::max(64 * 1024))
}
