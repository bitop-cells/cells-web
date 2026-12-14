//! The member's own agent workspace: the dedicated runners the member's
//! task identity owns, their quotas and their listed sandboxes. One fixed
//! read through the personal member credential. Rebuild the reply from typed
//! fields so that nothing else from the private API can reach a browser.
use super::*;
use cells_web::cell_id;
use serde::Serialize;
use std::time::{SystemTime, UNIX_EPOCH};

const AGENTS: usize = 32;
/// Listed sandboxes per runner. The controller never lists more.
const LISTED: usize = 8;
const QUOTA: std::ops::RangeInclusive<u8> = 1..=8;
const MAX_AGE: u64 = 5;
const MAX_SKEW: u64 = 5;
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
    quota: u8,
    /// Includes pending reservations that are not listed, and may exceed a
    /// quota that was lowered after the reservations were made.
    used: u16,
    cells: Vec<Cell>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Cell {
    id: String,
    name: String,
    created_at: u64,
}

#[derive(Serialize)]
struct Workspace {
    observed_at: u64,
    agents: Vec<Agent>,
}

/// The launch name is `sandbox-` and twelve lowercase hex digits.
fn sandbox_name(s: &str) -> bool {
    s.strip_prefix("sandbox-").is_some_and(|k| {
        k.len() == 12
            && k.bytes()
                .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase())
    })
}

/// `Err(FORBIDDEN)` for another owner, `Err(BAD_GATEWAY)` for anything else
/// that is not one complete, current snapshot.
fn checked(reply: Value, owner: &str, now: u64) -> Result<Value, StatusCode> {
    let snapshot: Snapshot = serde_json::from_value(reply).map_err(|_| StatusCode::BAD_GATEWAY)?;
    if snapshot.task_owner != owner {
        return Err(StatusCode::FORBIDDEN);
    }
    let observed = snapshot.observed_at;
    let fresh = observed <= now.saturating_add(MAX_SKEW)
        && now <= observed.saturating_add(MAX_AGE)
        && observed <= MAX_EPOCH;
    let (mut agents, mut ids, mut names) = (HashSet::new(), HashSet::new(), HashSet::new());
    let mut cell = |c: &Cell| {
        cell_id(&c.id)
            && sandbox_name(&c.name)
            && (1..=observed).contains(&c.created_at)
            && ids.insert(c.id.clone())
            && names.insert(c.name.clone())
    };
    let mut agent = |a: &Agent| {
        label(&a.name)
            && a.name != owner
            && agents.insert(a.name.clone())
            && QUOTA.contains(&a.quota)
            && a.cells.len() <= LISTED
            && usize::from(a.used) >= a.cells.len()
            && a.cells.iter().all(&mut cell)
    };
    if !fresh || snapshot.agents.len() > AGENTS || !snapshot.agents.iter().all(&mut agent) {
        return Err(StatusCode::BAD_GATEWAY);
    }
    serde_json::to_value(Workspace {
        observed_at: observed,
        agents: snapshot.agents,
    })
    .map_err(|_| StatusCode::BAD_GATEWAY)
}

pub(super) async fn read(State(app): State<Shared>, h: HeaderMap) -> Reply {
    // A read carries no body. Reject one rather than ignore it.
    if h.contains_key("transfer-encoding") || h.get_all("content-length").iter().any(|v| v != "0") {
        return Err(StatusCode::BAD_REQUEST);
    }
    let member = app.sessions.lock().unwrap().reader(&h)?;
    if !h.contains_key("x-cells-csrf") {
        return Err(StatusCode::FORBIDDEN);
    }
    // A controller predating workspace reads denies unknown member paths.
    // Keep task access independent. An explicit owner mismatch below still
    // terminates this session.
    let reply = member.tasks.get("/v1/workspace").await.map_err(|status| {
        if status == StatusCode::FORBIDDEN {
            StatusCode::SERVICE_UNAVAILABLE
        } else {
            status
        }
    })?;
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|_| StatusCode::BAD_GATEWAY)?
        .as_secs();
    let workspace = checked(reply, &member.principal, now)?;
    // The session may have ended while the reply was in flight.
    if !app
        .sessions
        .lock()
        .unwrap()
        .current(&h)
        .is_some_and(|s| Arc::ptr_eq(&s.member, &member))
    {
        return Err(StatusCode::UNAUTHORIZED);
    }
    Ok(Json(workspace))
}

#[cfg(test)]
mod tests {
    use super::*;

    const NOW: u64 = 1_800_000_000;
    fn id(c: char) -> String {
        format!("c-{}", c.to_string().repeat(32))
    }
    fn name(c: char) -> String {
        format!("sandbox-{}", c.to_string().repeat(12))
    }
    fn snapshot() -> Value {
        json!({"task_owner":"alice","observed_at":NOW,"agents":[
            {"name":"alice-agent","quota":2,"used":3,"cells":[
                {"id":id('a'),"name":name('a'),"created_at":NOW - 60},
                {"id":id('b'),"name":name('b'),"created_at":NOW},
            ]},
            {"name":"alice-batch","quota":8,"used":0,"cells":[]},
        ]})
    }

    #[test]
    fn strips_owner_and_keeps_exact_typed_fields() {
        let mut expected = snapshot();
        expected.as_object_mut().unwrap().remove("task_owner");
        assert_eq!(checked(snapshot(), "alice", NOW), Ok(expected.clone()));
        // Clock skew within the window either way.
        assert!(checked(snapshot(), "alice", NOW + MAX_AGE).is_ok());
        assert!(checked(snapshot(), "alice", NOW - MAX_SKEW).is_ok());
        let empty = json!({"task_owner":"alice","observed_at":NOW,"agents":[]});
        assert_eq!(
            checked(empty, "alice", NOW),
            Ok(json!({"observed_at":NOW,"agents":[]}))
        );
        // Maximum cardinality.
        let mut full = snapshot();
        full["agents"] = (0..AGENTS)
            .map(|i| {
                let cells: Vec<Value> = (0..LISTED)
                    .map(|j| {
                        let k = format!("{:012x}", i * LISTED + j);
                        json!({"id":format!("c-{}{k}","0".repeat(20)),"name":format!("sandbox-{k}"),"created_at":NOW})
                    })
                    .collect();
                json!({"name":format!("runner-{i}"),"quota":1,"used":20,"cells":cells})
            })
            .collect();
        assert!(checked(full, "alice", NOW).is_ok());
    }

    #[test]
    fn rejects_another_owner() {
        for owner in ["bob", "Alice", "", "alice "] {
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
    fn rejects_anything_but_one_complete_current_snapshot() {
        let edit = |f: &dyn Fn(&mut Value)| {
            let mut v = snapshot();
            f(&mut v);
            v
        };
        let cell = || json!({"id":id('c'),"name":name('c'),"created_at":NOW});
        let replies = [
            json!(null),
            json!([]),
            json!({"error":"offline"}),
            edit(&|v| {
                v.as_object_mut().unwrap().remove("task_owner");
            }),
            edit(&|v| v["task_owner"] = json!(null)),
            edit(&|v| {
                v.as_object_mut().unwrap().remove("observed_at");
            }),
            edit(&|v| {
                v.as_object_mut().unwrap().remove("agents");
            }),
            edit(&|v| v["agents"] = json!({})),
            edit(&|v| v["hosts"] = json!([])),
            edit(&|v| v["agents"][0]["host"] = json!("worker")),
            edit(&|v| v["agents"][0]["cells"][0]["address"] = json!("10.0.0.7")),
            edit(&|v| v["agents"][0]["cells"][0]["request_id"] = json!("0".repeat(32))),
            // Stale, future and malformed snapshot times.
            edit(&|v| v["observed_at"] = json!(NOW - MAX_AGE - 1)),
            edit(&|v| v["observed_at"] = json!(NOW + MAX_SKEW + 1)),
            edit(&|v| v["observed_at"] = json!(NOW as f64 + 0.5)),
            edit(&|v| v["observed_at"] = json!(NOW.to_string())),
            edit(&|v| v["observed_at"] = json!(-1)),
            // Runner names.
            edit(&|v| v["agents"][0]["name"] = json!("Alice-agent")),
            edit(&|v| v["agents"][0]["name"] = json!("")),
            edit(&|v| v["agents"][0]["name"] = json!("1runner")),
            edit(&|v| v["agents"][0]["name"] = json!("runner-")),
            edit(&|v| v["agents"][0]["name"] = json!("a".repeat(33))),
            edit(&|v| v["agents"][0]["name"] = json!("alice")),
            edit(&|v| v["agents"][1]["name"] = json!("alice-agent")),
            // Quota and usage.
            edit(&|v| v["agents"][0]["quota"] = json!(0)),
            edit(&|v| v["agents"][0]["quota"] = json!(9)),
            edit(&|v| v["agents"][0]["quota"] = json!(-1)),
            edit(&|v| v["agents"][0]["quota"] = json!(2.0)),
            edit(&|v| v["agents"][0]["used"] = json!(1)),
            edit(&|v| v["agents"][0]["used"] = json!(-1)),
            edit(&|v| v["agents"][0]["used"] = json!(null)),
            edit(&|v| v["agents"][0]["used"] = json!(70000)),
            // Cells.
            edit(&|v| {
                v["agents"][0]["cells"][0]["id"] = json!("c-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
            }),
            edit(&|v| v["agents"][0]["cells"][0]["id"] = json!(name('a'))),
            edit(&|v| v["agents"][0]["cells"][0]["id"] = json!(format!("c-{}", "a".repeat(31)))),
            edit(&|v| v["agents"][0]["cells"][0]["name"] = json!("sandbox-ABCDEFabcdef")),
            edit(&|v| v["agents"][0]["cells"][0]["name"] = json!("sandbox-aaaaaaaaaaa")),
            edit(&|v| v["agents"][0]["cells"][0]["name"] = json!("sandbox-aaaaaaaaaaaaa")),
            edit(&|v| v["agents"][0]["cells"][0]["name"] = json!("job-aaaaaaaaaaaa")),
            edit(&|v| v["agents"][0]["cells"][0]["name"] = json!("sandbox-gggggggggggg")),
            edit(&|v| v["agents"][0]["cells"][0]["created_at"] = json!(0)),
            edit(&|v| v["agents"][0]["cells"][0]["created_at"] = json!(NOW + 1)),
            edit(&|v| v["agents"][0]["cells"][0]["created_at"] = json!(null)),
            edit(&|v| v["agents"][0]["cells"] = json!(null)),
            // Duplicates, within one runner and across runners.
            edit(&|v| v["agents"][0]["cells"][1]["id"] = json!(id('a'))),
            edit(&|v| v["agents"][0]["cells"][1]["name"] = json!(name('a'))),
            edit(&|v| {
                v["agents"][1]["used"] = json!(1);
                v["agents"][1]["cells"] = json!([{"id":id('a'),"name":name('c'),"created_at":NOW}]);
            }),
            edit(&|v| {
                v["agents"][1]["used"] = json!(1);
                v["agents"][1]["cells"] = json!([{"id":id('c'),"name":name('a'),"created_at":NOW}]);
            }),
            // Cardinality.
            edit(&|v| {
                v["agents"][1]["used"] = json!(9);
                v["agents"][1]["cells"] = (0..=LISTED)
                    .map(|i| {
                        let c = char::from_digit(i as u32, 16).unwrap();
                        json!({"id":id(c),"name":name(c),"created_at":NOW})
                    })
                    .collect();
            }),
            edit(&|v| {
                v["agents"] = (0..=AGENTS)
                    .map(|i| json!({"name":format!("runner-{i}"),"quota":1,"used":0,"cells":[]}))
                    .collect();
            }),
            edit(&|v| v["agents"][1]["cells"] = json!([cell()])),
        ];
        for reply in replies {
            assert_eq!(
                checked(reply.clone(), "alice", NOW),
                Err(StatusCode::BAD_GATEWAY),
                "{reply}"
            );
        }
    }
}
