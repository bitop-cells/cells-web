//! Member workspace project stream observations: one fixed read through the
//! personal member credential. Rebuild the reply from typed fields so that
//! nothing else from the private API can reach a browser.
use super::*;
use serde::Serialize;

const AGENTS: usize = 32;
const PROJECTS: usize = 8;
const MAX_AGE: u64 = 5;
const MAX_SKEW: u64 = 5;
const MAX_TTL: u64 = 300;
const MAX_OPEN: u8 = 16;
const JS_MAX_SAFE_INTEGER: u64 = (1 << 53) - 1;
// Same upper bound as the task grant (end of year 9999).
const MAX_EPOCH: u64 = 253_402_300_799;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Snapshot {
    task_owner: String,
    observed_at: u64,
    agents: Vec<Agent>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Agent {
    name: String,
    projects: Vec<Project>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Project {
    name: String,
    revision: u64,
    expires_at: u64,
    state: StreamState,
    #[serde(deserialize_with = "deserialize_open")]
    open: Option<u8>,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "lowercase")]
enum StreamState {
    Confirmed,
    Unconfirmed,
}

#[derive(Serialize)]
struct Streams {
    observed_at: u64,
    agents: Vec<Agent>,
}

// Require an explicit field (`null` or integer). Serde otherwise defaults a
// missing `Option<T>` to `None`.
fn deserialize_open<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<u8>, D::Error> {
    Option::<u8>::deserialize(deserializer)
}

// Reject positional struct representations, externally tagged enum maps, and
// missing `open` fields before typed Serde deserialization.
fn shape_ok(reply: &Value) -> bool {
    let Some(root) = reply.as_object() else {
        return false;
    };
    let Some(agents) = root.get("agents").and_then(Value::as_array) else {
        return false;
    };
    agents.iter().all(|agent| {
        let Some(agent) = agent.as_object() else {
            return false;
        };
        let Some(projects) = agent.get("projects").and_then(Value::as_array) else {
            return false;
        };
        projects.iter().all(|project| {
            let Some(project) = project.as_object() else {
                return false;
            };
            project.get("state").is_some_and(Value::is_string) && project.contains_key("open")
        })
    })
}

fn valid_project(p: &Project, observed: u64) -> bool {
    cells_core::project::label(&p.name)
        && (1..=JS_MAX_SAFE_INTEGER).contains(&p.revision)
        && p.expires_at
            .checked_sub(observed)
            .is_some_and(|ttl| (1..=MAX_TTL).contains(&ttl))
        && p.expires_at <= MAX_EPOCH
        && match p.state {
            StreamState::Confirmed => p.open.is_none_or(|n| n <= MAX_OPEN),
            StreamState::Unconfirmed => p.open.is_none(),
        }
}

fn valid_agent(a: &Agent, owner: &str, observed: u64) -> bool {
    cells_core::compute::label(&a.name)
        && a.name != "operator"
        && a.name != owner
        && a.projects.len() <= PROJECTS
        && a.projects.windows(2).all(|w| w[0].name < w[1].name)
        && a.projects.iter().all(|p| valid_project(p, observed))
}

/// `Err(FORBIDDEN)` for another owner, `Err(BAD_GATEWAY)` for anything else
/// that is not one complete, current snapshot.
fn checked(reply: Value, owner: &str, now: u64) -> Result<Value, StatusCode> {
    if !shape_ok(&reply) {
        return Err(StatusCode::BAD_GATEWAY);
    }
    let mut snapshot: Snapshot =
        serde_json::from_value(reply).map_err(|_| StatusCode::BAD_GATEWAY)?;
    if snapshot.task_owner != owner {
        return Err(StatusCode::FORBIDDEN);
    }
    let observed = snapshot.observed_at;
    let fresh = observed > 0
        && observed <= now.saturating_add(MAX_SKEW)
        && now <= observed.saturating_add(MAX_AGE)
        && observed <= MAX_EPOCH;
    if !fresh
        || snapshot.agents.len() > AGENTS
        || !snapshot.agents.windows(2).all(|w| w[0].name < w[1].name)
        || !snapshot
            .agents
            .iter()
            .all(|a| valid_agent(a, owner, observed))
    {
        return Err(StatusCode::BAD_GATEWAY);
    }
    // Validate the full snapshot first, then drop projects whose expiry passed
    // in transit.
    for agent in &mut snapshot.agents {
        agent.projects.retain(|p| p.expires_at > now);
    }
    serde_json::to_value(Streams {
        observed_at: observed,
        agents: snapshot.agents,
    })
    .map_err(|_| StatusCode::BAD_GATEWAY)
}

pub(super) async fn read(State(app): State<Shared>, h: HeaderMap) -> Reply {
    workspace::member_read(app, h, "/v1/workspace/streams", checked).await
}

#[cfg(test)]
mod tests {
    use super::*;

    const NOW: u64 = 1_800_000_000;
    fn project(name: &str, revision: u64, expires_at: u64, state: &str, open: Option<u8>) -> Value {
        json!({
            "name": name,
            "revision": revision,
            "expires_at": expires_at,
            "state": state,
            "open": open,
        })
    }

    fn snapshot_for(owner: &str, observed_at: u64) -> Value {
        json!({
            "task_owner": owner,
            "observed_at": observed_at,
            "agents": [
                {
                    "name": format!("{owner}-agent"),
                    "projects": [
                        project("api", 1, observed_at + 10, "confirmed", Some(0)),
                        project("db", 2, observed_at + 60, "confirmed", None),
                        project("web", JS_MAX_SAFE_INTEGER, observed_at + MAX_TTL, "unconfirmed", None),
                    ],
                },
                {
                    "name": format!("{owner}-batch"),
                    "projects": [
                        project("api", 3, observed_at + 30, "confirmed", Some(MAX_OPEN)),
                    ],
                },
                {
                    "name": format!("{owner}-idle"),
                    "projects": [],
                },
            ],
        })
    }

    fn snapshot() -> Value {
        snapshot_for("alice", NOW)
    }

    fn stripped(mut reply: Value) -> Value {
        reply.as_object_mut().unwrap().remove("task_owner").unwrap();
        reply
    }

    #[test]
    fn strips_owner_and_keeps_exact_typed_fields() {
        let mut reply = snapshot();
        reply["agents"][0]["projects"][0]["expires_at"] = json!(NOW + 1);
        assert_eq!(checked(reply.clone(), "alice", NOW), Ok(stripped(reply)));

        // Clock skew within the 5s window in both directions.
        let mut skew_past = json!({
            "task_owner": "alice",
            "observed_at": NOW,
            "agents": [{
                "name": "a".repeat(32),
                "projects": [project(&"p".repeat(31), 1, NOW + MAX_AGE + 1, "confirmed", Some(2))],
            }],
        });
        assert_eq!(
            checked(skew_past.clone(), "alice", NOW + MAX_AGE),
            Ok(stripped(skew_past.clone()))
        );
        skew_past["agents"][0]["projects"][0]["expires_at"] = json!(NOW + 1);
        assert_eq!(
            checked(skew_past.clone(), "alice", NOW - MAX_SKEW),
            Ok(stripped(skew_past))
        );

        let empty = json!({"task_owner": "alice", "observed_at": NOW, "agents": []});
        assert_eq!(
            checked(empty, "alice", NOW),
            Ok(json!({"observed_at": NOW, "agents": []}))
        );

        // Maximum cardinality: 32 sorted agents, 8 sorted projects per agent.
        let agents: Vec<Value> = (0..AGENTS)
            .map(|i| {
                let projects: Vec<Value> = (0..PROJECTS)
                    .map(|j| {
                        project(
                            &format!("proj-{j}"),
                            (j + 1) as u64,
                            NOW + 60,
                            "confirmed",
                            Some(j as u8),
                        )
                    })
                    .collect();
                json!({"name": format!("runner-{i:02}"), "projects": projects})
            })
            .collect();
        let full = json!({"task_owner": "alice", "observed_at": NOW, "agents": agents});
        assert_eq!(checked(full.clone(), "alice", NOW), Ok(stripped(full)));
    }

    #[test]
    fn drops_projects_whose_valid_expiry_passed_in_transit() {
        let observed = NOW - 3;
        let reply = json!({
            "task_owner": "alice",
            "observed_at": observed,
            "agents": [
                {
                    "name": "alice-agent",
                    "projects": [
                        project("alpha", 1, NOW - 1, "confirmed", Some(2)),
                        project("beta", 2, NOW, "unconfirmed", None),
                        project("gamma", 3, NOW + 1, "confirmed", None),
                    ],
                },
                {
                    "name": "alice-batch",
                    "projects": [
                        project("solo", 1, NOW, "confirmed", Some(0)),
                    ],
                },
            ],
        });
        assert_eq!(
            checked(reply, "alice", NOW),
            Ok(json!({
                "observed_at": observed,
                "agents": [
                    {
                        "name": "alice-agent",
                        "projects": [project("gamma", 3, NOW + 1, "confirmed", None)],
                    },
                    {
                        "name": "alice-batch",
                        "projects": [],
                    },
                ],
            }))
        );

        // Invalid rows that would be dropped in transit still fail the whole snapshot.
        let bad_in_transit = [
            json!({
                "task_owner": "alice",
                "observed_at": observed,
                "agents": [{
                    "name": "alice-agent",
                    "projects": [project("alpha", 1, NOW, "unconfirmed", Some(0))],
                }],
            }),
            json!({
                "task_owner": "alice",
                "observed_at": observed,
                "agents": [{
                    "name": "alice-agent",
                    "projects": [project("alpha", 1, NOW, "confirmed", Some(MAX_OPEN + 1))],
                }],
            }),
            json!({
                "task_owner": "alice",
                "observed_at": observed,
                "agents": [{
                    "name": "alice-agent",
                    "projects": [
                        project("zeta", 1, NOW, "confirmed", Some(0)),
                        project("alpha", 2, NOW + 60, "confirmed", Some(0)),
                    ],
                }],
            }),
            json!({
                "task_owner": "alice",
                "observed_at": observed,
                "agents": [{
                    "name": "alice-agent",
                    "projects": (0..=PROJECTS)
                        .map(|i| project(&format!("p-{i}"), 1, NOW, "confirmed", Some(0)))
                        .collect::<Vec<_>>(),
                }],
            }),
        ];
        for reply in bad_in_transit {
            assert_eq!(
                checked(reply.clone(), "alice", NOW),
                Err(StatusCode::BAD_GATEWAY),
                "{reply}"
            );
        }
    }

    #[test]
    fn rejects_another_owner() {
        for owner in ["bob", "Alice", "", "alice ", "alice-agent"] {
            let mut reply = snapshot();
            reply["task_owner"] = json!(owner);
            assert_eq!(
                checked(reply, "alice", NOW),
                Err(StatusCode::FORBIDDEN),
                "{owner}"
            );
        }
    }

    #[test]
    fn rejects_malformed_positional_extra_unsorted_and_out_of_range_snapshots() {
        let edit = |f: &dyn Fn(&mut Value)| {
            let mut v = snapshot();
            f(&mut v);
            v
        };
        let mut replies = vec![
            Value::Null,
            json!([]),
            json!({"error": "offline"}),
            // Positional representations at snapshot, agent and project levels.
            json!(["alice", NOW, []]),
            edit(&|v| v["agents"] = json!([["alice-agent", []]])),
            edit(&|v| {
                v["agents"][0]["projects"] = json!([["api", 1, NOW + 60, "confirmed", 1]]);
            }),
            // Externally tagged enum variants for state.
            edit(&|v| v["agents"][0]["projects"][0]["state"] = json!({"confirmed": null})),
            edit(&|v| v["agents"][0]["projects"][2]["state"] = json!({"unconfirmed": null})),
            // Missing top-level, agent, and project fields (including open).
            edit(&|v| {
                v.as_object_mut().unwrap().remove("task_owner");
            }),
            edit(&|v| v["task_owner"] = Value::Null),
            edit(&|v| {
                v.as_object_mut().unwrap().remove("observed_at");
            }),
            edit(&|v| {
                v.as_object_mut().unwrap().remove("agents");
            }),
            edit(&|v| v["agents"] = json!({})),
            edit(&|v| {
                v["agents"][0].as_object_mut().unwrap().remove("name");
            }),
            edit(&|v| {
                v["agents"][0].as_object_mut().unwrap().remove("projects");
            }),
            edit(&|v| v["agents"][0]["projects"] = Value::Null),
            edit(&|v| {
                v["agents"][0]["projects"][0]
                    .as_object_mut()
                    .unwrap()
                    .remove("open");
            }),
            edit(&|v| {
                v["agents"][0]["projects"][2]
                    .as_object_mut()
                    .unwrap()
                    .remove("open");
            }),
            // Extra fields at every level.
            edit(&|v| v["hosts"] = json!([])),
            edit(&|v| v["agents"][0]["quota"] = json!(2)),
            edit(&|v| v["agents"][0]["host"] = json!("worker")),
            edit(&|v| v["agents"][0]["projects"][0]["rules"] = json!([])),
            edit(&|v| v["agents"][0]["projects"][0]["host"] = json!("worker")),
            edit(&|v| v["agents"][0]["projects"][0]["task_owner"] = json!("alice")),
            // Snapshot timestamp bounds and types.
            edit(&|v| v["observed_at"] = json!(NOW - MAX_AGE - 1)),
            edit(&|v| v["observed_at"] = json!(NOW + MAX_SKEW + 1)),
            edit(&|v| v["observed_at"] = json!(0)),
            edit(&|v| v["observed_at"] = json!(u64::MAX)),
            edit(&|v| v["observed_at"] = json!(NOW as f64)),
            edit(&|v| v["observed_at"] = json!(NOW.to_string())),
            edit(&|v| v["observed_at"] = json!(-1)),
            // Agent labels, duplicates, ordering, and cardinality.
            edit(&|v| v["agents"][0]["name"] = json!("Alice-agent")),
            edit(&|v| v["agents"][0]["name"] = json!("")),
            edit(&|v| v["agents"][0]["name"] = json!("1runner")),
            edit(&|v| v["agents"][0]["name"] = json!("-runner")),
            edit(&|v| v["agents"][0]["name"] = json!("runner-")),
            edit(&|v| v["agents"][0]["name"] = json!("runner_1")),
            edit(&|v| v["agents"][0]["name"] = json!("a".repeat(33))),
            edit(&|v| v["agents"][0]["name"] = json!("alice")),
            edit(&|v| v["agents"][1]["name"] = json!("alice-agent")),
            edit(&|v| {
                let agents = v["agents"].as_array_mut().unwrap();
                agents.swap(0, 1);
            }),
            edit(&|v| {
                v["agents"] = (0..=AGENTS)
                    .map(|i| json!({"name": format!("runner-{i:02}"), "projects": []}))
                    .collect();
            }),
            // Project names, duplicates, ordering, and cardinality.
            edit(&|v| v["agents"][0]["projects"][0]["name"] = json!("")),
            edit(&|v| v["agents"][0]["projects"][0]["name"] = json!("1api")),
            edit(&|v| v["agents"][0]["projects"][0]["name"] = json!("Api")),
            edit(&|v| v["agents"][0]["projects"][0]["name"] = json!("-api")),
            edit(&|v| v["agents"][0]["projects"][0]["name"] = json!("api-")),
            edit(&|v| v["agents"][0]["projects"][0]["name"] = json!("api_1")),
            edit(&|v| v["agents"][0]["projects"][0]["name"] = json!("api.1")),
            edit(&|v| v["agents"][0]["projects"][0]["name"] = json!("a".repeat(32))),
            edit(&|v| v["agents"][0]["projects"][1]["name"] = json!("api")),
            edit(&|v| {
                let projects = v["agents"][0]["projects"].as_array_mut().unwrap();
                projects.swap(0, 1);
            }),
            edit(&|v| {
                v["agents"][2]["projects"] = (0..=PROJECTS)
                    .map(|i| project(&format!("proj-{i}"), 1, NOW + 60, "confirmed", Some(0)))
                    .collect();
            }),
            // Revision bounds and types.
            edit(&|v| v["agents"][0]["projects"][0]["revision"] = json!(0)),
            edit(&|v| v["agents"][0]["projects"][0]["revision"] = json!(JS_MAX_SAFE_INTEGER + 1)),
            edit(&|v| v["agents"][0]["projects"][0]["revision"] = json!(u64::MAX)),
            edit(&|v| v["agents"][0]["projects"][0]["revision"] = json!(-1)),
            edit(&|v| v["agents"][0]["projects"][0]["revision"] = json!(1.0)),
            edit(&|v| v["agents"][0]["projects"][0]["revision"] = json!("1")),
            edit(&|v| v["agents"][0]["projects"][0]["revision"] = Value::Null),
            // Expiry bounds relative to observed_at and types.
            edit(&|v| v["agents"][0]["projects"][0]["expires_at"] = json!(NOW)),
            edit(&|v| v["agents"][0]["projects"][0]["expires_at"] = json!(NOW - 1)),
            edit(&|v| v["agents"][0]["projects"][0]["expires_at"] = json!(NOW + MAX_TTL + 1)),
            edit(&|v| v["agents"][0]["projects"][0]["expires_at"] = json!(u64::MAX)),
            edit(&|v| v["agents"][0]["projects"][0]["expires_at"] = json!((NOW + 10) as f64)),
            edit(&|v| v["agents"][0]["projects"][0]["expires_at"] = json!((NOW + 10).to_string())),
            edit(&|v| v["agents"][0]["projects"][0]["expires_at"] = Value::Null),
            edit(&|v| {
                v["observed_at"] = json!(NOW + MAX_SKEW);
                v["agents"][0]["projects"] =
                    json!([project("api", 1, NOW + MAX_SKEW, "confirmed", Some(0)),]);
            }),
            // State and open constraints.
            edit(&|v| v["agents"][0]["projects"][0]["state"] = json!("Confirmed")),
            edit(&|v| v["agents"][0]["projects"][0]["state"] = json!("open")),
            edit(&|v| v["agents"][0]["projects"][0]["state"] = Value::Null),
            edit(&|v| v["agents"][0]["projects"][0]["open"] = json!(MAX_OPEN + 1)),
            edit(&|v| v["agents"][0]["projects"][0]["open"] = json!(256)),
            edit(&|v| v["agents"][0]["projects"][0]["open"] = json!(-1)),
            edit(&|v| v["agents"][0]["projects"][0]["open"] = json!(1.0)),
            edit(&|v| v["agents"][0]["projects"][0]["open"] = json!("1")),
            edit(&|v| v["agents"][0]["projects"][0]["open"] = json!(false)),
            edit(&|v| v["agents"][0]["projects"][0]["open"] = json!([])),
            edit(&|v| v["agents"][0]["projects"][2]["open"] = json!(0)),
            edit(&|v| v["agents"][0]["projects"][2]["open"] = json!(1)),
            edit(&|v| v["agents"][0]["projects"][2]["open"] = json!(MAX_OPEN)),
        ];
        for field in ["name", "revision", "expires_at", "state"] {
            let mut missing = snapshot();
            missing["agents"][0]["projects"][0]
                .as_object_mut()
                .unwrap()
                .remove(field);
            replies.push(missing);
        }
        for reply in replies {
            assert_eq!(
                checked(reply.clone(), "alice", NOW),
                Err(StatusCode::BAD_GATEWAY),
                "{reply}"
            );
        }
        // Expiry past MAX_EPOCH is rejected even if portal clock is at MAX_EPOCH.
        let past_epoch = json!({
            "task_owner": "alice",
            "observed_at": MAX_EPOCH,
            "agents": [{
                "name": "alice-agent",
                "projects": [project("api", 1, MAX_EPOCH + 1, "confirmed", Some(0))],
            }],
        });
        assert_eq!(
            checked(past_epoch, "alice", MAX_EPOCH),
            Err(StatusCode::BAD_GATEWAY)
        );
    }
}
