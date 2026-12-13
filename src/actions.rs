//! Browser input is data only. Build the private API request here.
use crate::{cell_id, controller::Controller, hex_id};
use axum::{
    Json,
    http::{Method, StatusCode},
};
use cells_core::compute::{Launch, label};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    fs::{File, OpenOptions},
    io::Write,
    os::unix::fs::OpenOptionsExt,
    path::Path,
};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Intent {
    request_id: String,
    confirm: String,
    action: Action,
}

#[derive(Deserialize)]
#[serde(tag = "verb", rename_all = "lowercase", deny_unknown_fields)]
enum Action {
    Create {
        name: String,
        class: String,
        image: String,
        network: String,
        ttl: u32,
        start: bool,
    },
    Start {
        id: String,
        generation: u64,
    },
    Stop {
        id: String,
        generation: u64,
    },
    Delete {
        id: String,
        generation: u64,
    },
    Drain {
        host: String,
    },
    Resume {
        host: String,
    },
}

pub struct Dispatch {
    pub method: Method,
    pub path: String,
    pub body: Value,
}

impl Intent {
    fn validate(&self) -> Result<Dispatch, StatusCode> {
        use Action::*;
        let invalid = StatusCode::BAD_REQUEST;
        if !hex_id(&self.request_id) {
            return Err(invalid);
        }
        let (target, method, path, body) = match &self.action {
            Create {
                name,
                class,
                image,
                network,
                ttl,
                start,
            } => {
                Launch::parse(
                    name,
                    &[
                        "--class",
                        class,
                        "--image",
                        image,
                        "--network",
                        network,
                        "--ttl",
                        &ttl.to_string(),
                    ],
                )
                .map_err(|_| invalid)?;
                (
                    name,
                    Method::POST,
                    "cells".into(),
                    json!({"name":name,"class":class,"image":image,"network":network,"ttl":ttl,"start":start,"trust":"private"}),
                )
            }
            Start { id, generation } | Stop { id, generation } | Delete { id, generation } => {
                if !cell_id(id) {
                    return Err(invalid);
                }
                let (method, suffix) = match self.action {
                    Start { .. } => (Method::POST, "/start"),
                    Stop { .. } => (Method::POST, "/stop"),
                    _ => (Method::DELETE, ""),
                };
                (
                    id,
                    method,
                    format!("cells/{id}{suffix}"),
                    json!({"generation":generation}),
                )
            }
            Drain { host } | Resume { host } => {
                if !label(host) {
                    return Err(invalid);
                }
                let op = if matches!(self.action, Drain { .. }) {
                    "drain"
                } else {
                    "resume"
                };
                (host, Method::POST, format!("hosts/{host}/{op}"), json!({}))
            }
        };
        if target != &self.confirm {
            return Err(invalid);
        }
        Ok(Dispatch { method, path, body })
    }

    fn current(&self, observed: &Value) -> bool {
        use Action::*;
        match &self.action {
            Drain { host } | Resume { host } => observed.as_array().is_some_and(|hosts| {
                hosts.iter().any(|h| {
                    h["host"] == *host
                        && h["error"].is_null()
                        && h["draining"] == matches!(self.action, Resume { .. })
                })
            }),
            Create { name, .. } => {
                observed["inventory_error"].is_null()
                    && observed["hosts"]
                        .as_array()
                        .is_some_and(|hosts| !hosts.is_empty())
                    && observed["cells"]
                        .as_array()
                        .is_some_and(|cells| !cells.iter().any(|c| c["name"] == *name))
            }
            Start { id, generation } | Stop { id, generation } | Delete { id, generation } => {
                observed["id"] == *id
                    && observed["generation"] == *generation
                    && observed["host"].as_str().is_some_and(label)
                    && observed["state"]
                        == if matches!(self.action, Stop { .. }) {
                            "running"
                        } else {
                            "stopped"
                        }
            }
        }
    }

    async fn preflight(&self, controller: &dyn Controller) -> Result<(), StatusCode> {
        use Action::*;
        let path = match &self.action {
            Drain { .. } | Resume { .. } => "hosts".into(),
            Create { .. } => "overview".into(),
            Start { id, .. } | Stop { id, .. } | Delete { id, .. } => format!("cells/{id}"),
        };
        // Read the exact owner for an existing Cell. A sibling outage must not
        // turn an incomplete fleet inventory into evidence about this target.
        let observed = controller
            .get(&path)
            .await
            .map_err(|_| StatusCode::FAILED_DEPENDENCY)?;
        if !self.current(&observed) {
            return Err(StatusCode::PRECONDITION_FAILED);
        }
        if matches!(self.action, Start { .. }) {
            let hosts = controller
                .get("hosts")
                .await
                .map_err(|_| StatusCode::FAILED_DEPENDENCY)?;
            if !hosts.as_array().is_some_and(|rows| {
                rows.iter().any(|h| {
                    h["host"] == observed["host"] && h["error"].is_null() && h["accepting"] == true
                })
            }) {
                return Err(StatusCode::PRECONDITION_FAILED);
            }
        }
        Ok(())
    }

    fn acknowledged(&self, result: &Value) -> bool {
        use Action::*;
        if result["request_id"] != self.request_id || !result["error"].is_null() {
            return false;
        }
        match &self.action {
            Create { name, start, .. } => {
                result["name"] == *name
                    && result["id"].as_str().is_some_and(cell_id)
                    && result["state"] == if *start { "running" } else { "stopped" }
            }
            Start { id, .. } => result["id"] == *id && result["state"] == "running",
            Stop { id, .. } => result["id"] == *id && result["state"] == "stopped",
            Delete { id, .. } => {
                result["id"] == *id
                    && result["state"] == "deleted"
                    && result["disk_removed"] == true
                    && result["unit_removed"] == true
            }
            Drain { host } | Resume { host } => {
                result["host"] == *host && result["draining"] == matches!(self.action, Drain { .. })
            }
        }
    }
}

// Fail closed on duplicate, full disk or an interrupted write. Never replay this file.
fn persist(dir: &Path, key: &str, principal: &str, command: &Dispatch) -> std::io::Result<()> {
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(dir.join(key))?;
    writeln!(
        file,
        "{}",
        json!({"actor":principal,"request_id":key,"method":command.method.as_str(),
        "path":command.path,"body":command.body,
        "at":std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_err(std::io::Error::other)?.as_secs()})
    )?;
    file.sync_all()?;
    File::open(dir)?.sync_all()
}

pub struct Management {
    pub principal: String,
    pub journal: std::path::PathBuf,
    pub dispatch: tokio::sync::Mutex<()>,
}
impl Management {
    pub async fn submit(
        &self,
        controller: &dyn Controller,
        intent: Intent,
        host_admission: bool,
        authorized: impl Fn() -> bool,
    ) -> Result<Json<Value>, StatusCode> {
        if !host_admission && matches!(intent.action, Action::Drain { .. } | Action::Resume { .. })
        {
            return Err(StatusCode::FORBIDDEN);
        }
        let command = intent.validate()?;
        let _exclusive = self.dispatch.try_lock().map_err(|_| StatusCode::LOCKED)?;
        intent.preflight(controller).await?;
        let key = &intent.request_id;
        let journal = self.journal.clone();
        let actor = self.principal.clone();
        let request_id = key.clone();
        let command = tokio::task::spawn_blocking(move || {
            persist(&journal, &request_id, &actor, &command).map(|()| command)
        })
        .await
        .map_err(|_| StatusCode::INSUFFICIENT_STORAGE)?
        .map_err(|e| {
            if e.kind() == std::io::ErrorKind::AlreadyExists {
                StatusCode::CONFLICT
            } else {
                StatusCode::INSUFFICIENT_STORAGE
            }
        })?;
        if !authorized() {
            return Err(StatusCode::UNAUTHORIZED);
        }
        let result = controller.mutate(&command, key).await?;
        if !intent.acknowledged(&result) {
            return Err(StatusCode::BAD_GATEWAY);
        }
        Ok(Json(json!({"request_id":key,"state":"ok"})))
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    fn intent(action: Value, confirm: &str) -> Result<Intent, serde_json::Error> {
        serde_json::from_value(
            json!({"request_id":"1".repeat(32),"confirm":confirm,"action":action}),
        )
    }
    #[test]
    fn fixed_routes_confirmation_and_generation() {
        let id = format!("c-{}", "b".repeat(32));
        let mut fleet = json!({"hosts":[{"host":"worker","accepting":true,"draining":false}],"cells":[{"id":id,"host":"worker","state":"stopped","generation":0}],"inventory_error":null});
        for (verb, method, suffix) in [
            ("start", Method::POST, "/start"),
            ("stop", Method::POST, "/stop"),
            ("delete", Method::DELETE, ""),
        ] {
            let action = json!({"verb":verb,"id":id,"generation":0});
            assert!(intent(action.clone(), "wrong").unwrap().validate().is_err());
            let i = intent(action, &id).unwrap();
            let d = i.validate().unwrap();
            assert_eq!(d.method, method);
            assert_eq!(d.path, format!("cells/{id}{suffix}"));
            assert_eq!(d.body, json!({"generation":0}));
            assert_eq!(i.current(&fleet["cells"][0]), verb != "stop");
        }
        let i = intent(json!({"verb":"delete","id":id,"generation":0}), &id).unwrap();
        fleet["cells"][0]["generation"] = json!(1);
        assert!(!i.current(&fleet["cells"][0]));
        let d = intent(json!({"verb":"drain","host":"worker"}), "worker").unwrap();
        assert!(d.current(&fleet["hosts"]));
        assert!(d.current(
            &json!([{"host":"down","error":"offline"},{"host":"worker","draining":false}])
        ));
        assert!(!d.current(&json!([{"host":"worker","error":"offline","draining":false}])));
        fleet["cells"] = Value::Null;
        assert!(!i.current(&fleet["cells"][0]));
        for bad in [
            json!({"verb":"exec","id":id,"command":"x"}),
            json!({"verb":"start","id":id}),
            json!({"verb":"resume","host":"worker","actor":"operator"}),
        ] {
            assert!(intent(bad, "worker").is_err());
        }
        assert!(
            intent(json!({"verb":"drain","host":"../me"}), "../me")
                .unwrap()
                .validate()
                .is_err()
        );
    }

    #[test]
    fn ack_requires_the_expected_request_target_and_outcome() {
        let id = format!("c-{}", "a".repeat(32));
        let delete = intent(json!({"verb":"delete","id":id,"generation":0}), &id).unwrap();
        let mut result = json!({"request_id":"1".repeat(32),"id":id,"state":"deleted","disk_removed":true,"unit_removed":true});
        assert!(delete.acknowledged(&result));
        for field in ["request_id", "id", "state", "disk_removed", "unit_removed"] {
            let mut incomplete = result.clone();
            incomplete.as_object_mut().unwrap().remove(field);
            assert!(!delete.acknowledged(&incomplete));
        }
        result["error"] = json!("unconfirmed");
        assert!(!delete.acknowledged(&result));
    }

    #[test]
    fn creation_is_private_and_intent_is_write_once() {
        let mut spec = json!({"verb":"create","name":"dev","class":"nano","image":"ubuntu","network":"none","ttl":300,"start":true});
        let i = intent(spec.clone(), "dev").unwrap();
        let d = i.validate().unwrap();
        assert_eq!(d.body["trust"], "private");
        spec["network"] = json!("nat");
        assert!(intent(spec, "dev").unwrap().validate().is_err());
        let dir = tempfile::tempdir().unwrap();
        persist(dir.path(), &i.request_id, "alice", &d).unwrap();
        assert!(persist(dir.path(), &i.request_id, "bob", &d).is_err());
        let entry: Value =
            serde_json::from_reader(File::open(dir.path().join(&i.request_id)).unwrap()).unwrap();
        assert_eq!(entry["actor"], "alice");
    }
}
