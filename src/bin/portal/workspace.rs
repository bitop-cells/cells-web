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
const MAX_OBSERVATION_AGE: u64 = 35;
const MAX_SKEW: u64 = 5;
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
    #[serde(
        default,
        deserialize_with = "deserialize_observation",
        skip_serializing_if = "Option::is_none"
    )]
    observation: Option<Observation>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Observation {
    state: CellState,
    generation: u64,
    expires_at: u64,
    observed_at: u64,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "lowercase")]
enum CellState {
    Running,
    Stopped,
}

// Only an absent field defaults to None. Require an object with a string state
// since Serde also accepts positional structs and externally tagged variants.
fn deserialize_observation<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<Observation>, D::Error> {
    let value = Value::deserialize(deserializer)?;
    if !value.get("state").is_some_and(Value::is_string) {
        return Err(serde::de::Error::custom("invalid cell observation"));
    }
    serde_json::from_value(value)
        .map(Some)
        .map_err(serde::de::Error::custom)
}

impl Observation {
    fn valid(&self, created_at: u64, snapshot_at: u64, now: u64) -> bool {
        (1..=JS_MAX_SAFE_INTEGER).contains(&self.generation)
            && self.observed_at >= created_at
            && self.observed_at <= now.saturating_add(MAX_SKEW)
            && now <= self.observed_at.saturating_add(MAX_OBSERVATION_AGE)
            && self.expires_at > self.observed_at.max(snapshot_at).max(now)
            && self.expires_at <= MAX_EPOCH
    }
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
            && c.observation
                .as_ref()
                .is_none_or(|o| o.valid(c.created_at, observed, now))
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

pub(super) async fn read(State(app): State<Shared>, method: Method, h: HeaderMap) -> Response {
    // The gateway allows only the exact workspace path. An absent selector
    // preserves the original inventory read. Reject ambiguous selectors even
    // if the proxy combined them into one comma-separated field.
    // Validate the selector before authentication so a signed-out gateway
    // check can detect a stripped header (400 for invalid, 401 for absent).
    const VIEW: &str = "x-cells-view";
    #[cfg(feature = "insights")]
    if h.contains_key("x-cells-cell") && single(&h, VIEW) != Some("insights") {
        return ([("vary", VIEW)], StatusCode::BAD_REQUEST).into_response();
    }
    let result = match single(&h, VIEW) {
        None if !h.contains_key(VIEW) => {
            member_read(app, h, "/v1/workspace/observed", checked).await
        }
        Some("streams") if method == Method::GET => {
            member_read(app, h, "/v1/workspace/streams", streams::checked).await
        }
        Some("streams") => Err(StatusCode::METHOD_NOT_ALLOWED),
        #[cfg(feature = "insights")]
        Some("insights") if method == Method::GET => {
            return (
                [("vary", "x-cells-view, x-cells-cell")],
                insights::read(app, h).await,
            )
                .into_response();
        }
        #[cfg(feature = "insights")]
        Some("insights") => Err(StatusCode::METHOD_NOT_ALLOWED),
        #[cfg(feature = "lifecycle")]
        Some("lifecycle") if method == Method::GET => {
            access::View::Lifecycle.run(app, h, None).await
        }
        #[cfg(feature = "lifecycle")]
        Some("lifecycle") => Err(StatusCode::METHOD_NOT_ALLOWED),
        #[cfg(feature = "member")]
        Some("access") if method == Method::GET => access::View::Access.run(app, h, None).await,
        #[cfg(feature = "member")]
        Some("access") => Err(StatusCode::METHOD_NOT_ALLOWED),
        #[cfg(feature = "previews")]
        Some("previews") if method == Method::GET => {
            member_read(app, h, "/v1/workspace/previews", previews::checked_list).await
        }
        #[cfg(feature = "previews")]
        Some("previews") => Err(StatusCode::METHOD_NOT_ALLOWED),
        _ => Err(StatusCode::BAD_REQUEST),
    };
    ([("vary", VIEW)], result).into_response()
}

// Both views bind a fixed path and its validator at the call site.
// A browser cannot supply the controller path or choose a credential.
async fn member_read(
    app: Shared,
    h: HeaderMap,
    path: &'static str,
    checked: fn(Value, &str, u64) -> Result<Value, StatusCode>,
) -> Reply {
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
    let reply = member.tasks.get(path).await.map_err(|status| {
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

#[cfg(any(feature = "previews", feature = "member", feature = "lifecycle"))]
fn is_json_content_type(h: &HeaderMap) -> bool {
    let Some(raw) = single(h, "content-type") else {
        return false;
    };
    let mut parts = raw.split(';');
    let Some(media) = parts.next() else {
        return false;
    };
    if !media.trim().eq_ignore_ascii_case("application/json") {
        return false;
    }
    match parts.next() {
        None => true,
        Some(param) => {
            parts.next().is_none()
                && param.trim().split_once('=').is_some_and(|(k, v)| {
                    k.eq_ignore_ascii_case("charset") && v.eq_ignore_ascii_case("utf-8")
                })
        }
    }
}

#[cfg(any(feature = "previews", feature = "member", feature = "lifecycle"))]
pub(super) async fn json_body(
    h: &HeaderMap,
    body: axum::body::Body,
    limit: usize,
) -> Result<Bytes, StatusCode> {
    use http_body_util::{BodyExt, LengthLimitError, Limited};
    if !is_json_content_type(h) {
        return Err(StatusCode::UNSUPPORTED_MEDIA_TYPE);
    }
    if h.contains_key("content-length") {
        let Some(len) = single(h, "content-length").and_then(|v| v.parse::<usize>().ok()) else {
            return Err(StatusCode::BAD_REQUEST);
        };
        if len > limit {
            return Err(StatusCode::PAYLOAD_TOO_LARGE);
        }
    }
    let bytes = tokio::time::timeout(Duration::from_secs(2), Limited::new(body, limit).collect())
        .await
        .map_err(|_| StatusCode::REQUEST_TIMEOUT)?
        .map_err(|err| {
            if err.downcast_ref::<LengthLimitError>().is_some() {
                StatusCode::PAYLOAD_TOO_LARGE
            } else {
                StatusCode::BAD_REQUEST
            }
        })?
        .to_bytes();
    Ok(bytes)
}

#[cfg(any(feature = "previews", feature = "member", feature = "lifecycle"))]
pub(super) async fn action(
    State(app): State<Shared>,
    h: HeaderMap,
    body: axum::body::Body,
) -> Response {
    const VIEW: &str = "x-cells-view";
    #[cfg(feature = "insights")]
    if h.contains_key("x-cells-cell") {
        return ([("vary", VIEW)], StatusCode::BAD_REQUEST).into_response();
    }
    let result = match single(&h, VIEW) {
        #[cfg(feature = "lifecycle")]
        Some("lifecycle") => access::View::Lifecycle.run(app, h, Some(body)).await,
        #[cfg(feature = "member")]
        Some("access") => access::View::Access.run(app, h, Some(body)).await,
        #[cfg(feature = "previews")]
        Some("previews") => previews::open(app, h, body).await,
        Some("streams") => Err(StatusCode::METHOD_NOT_ALLOWED),
        None if !h.contains_key(VIEW) => Err(StatusCode::METHOD_NOT_ALLOWED),
        _ => Err(StatusCode::BAD_REQUEST),
    };
    ([("vary", VIEW)], result).into_response()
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

    fn observation() -> Value {
        json!({"state":"running","generation":1,"expires_at":NOW + 60,"observed_at":NOW})
    }

    fn with_observation(value: Value) -> Value {
        let mut reply = snapshot();
        reply["agents"][0]["cells"][0]["observation"] = value;
        reply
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
    fn preserves_only_present_observations_and_strips_owner() {
        let mut reply = with_observation(json!({
            "state":"running","generation":1,"expires_at":NOW + 1,"observed_at":NOW - 35
        }));
        // The other cell still omits observation, including on serialization.
        let mut expected = reply.clone();
        expected.as_object_mut().unwrap().remove("task_owner");
        assert_eq!(checked(reply.clone(), "alice", NOW), Ok(expected));
        assert_eq!(
            checked(reply.clone(), "bob", NOW),
            Err(StatusCode::FORBIDDEN)
        );

        reply["agents"][0]["cells"][1]["observation"] = json!({
            "state":"stopped","generation":9_007_199_254_740_991_u64,
            "expires_at":MAX_EPOCH,"observed_at":NOW + 5
        });
        let mut expected = reply.clone();
        expected.as_object_mut().unwrap().remove("task_owner");
        assert_eq!(checked(reply, "alice", NOW), Ok(expected));
    }

    #[test]
    fn rejects_malformed_or_stale_observations() {
        let mut bad = vec![
            Value::Null,
            json!(false),
            json!({}),
            json!(["running", 1, NOW + 60, NOW]),
        ];
        for extra in ["host", "address", "task_owner", "request_id"] {
            let mut value = observation();
            value[extra] = json!("private");
            bad.push(value);
        }
        for (field, values) in [
            (
                "state",
                vec![json!("Running"), json!("paused"), json!({"running":null})],
            ),
            (
                "generation",
                vec![
                    json!("1"),
                    json!(1.0),
                    json!(9_007_199_254_740_992_u64),
                    json!(u64::MAX),
                ],
            ),
            (
                "observed_at",
                vec![
                    json!(NOW.to_string()),
                    json!(NOW as f64),
                    json!(NOW - 36),
                    json!(NOW + 6),
                    json!(u64::MAX),
                ],
            ),
            (
                "expires_at",
                vec![
                    json!((NOW + 60).to_string()),
                    json!((NOW + 60) as f64),
                    json!(NOW),
                    json!(MAX_EPOCH + 1),
                ],
            ),
        ] {
            let mut missing = observation();
            missing.as_object_mut().unwrap().remove(field);
            bad.push(missing);
            let invalid = [Value::Null, json!(0), json!(-1), json!(true)];
            for value in values.into_iter().chain(invalid) {
                let mut wrong = observation();
                wrong[field] = value;
                bad.push(wrong);
            }
        }
        for value in bad {
            assert_eq!(
                checked(with_observation(value.clone()), "alice", NOW),
                Err(StatusCode::BAD_GATEWAY),
                "{value}"
            );
        }
    }

    #[test]
    fn measures_observation_age_and_skew_at_the_portal() {
        // The workspace snapshot remains fresh in both cases.
        for (observed, now) in [(NOW - 35, NOW + 1), (NOW + 5, NOW - 1)] {
            let mut value = observation();
            value["observed_at"] = json!(observed);
            let reply = with_observation(value);
            assert!(checked(reply.clone(), "alice", NOW).is_ok());
            assert_eq!(checked(reply, "alice", now), Err(StatusCode::BAD_GATEWAY));
        }
    }

    #[test]
    fn checks_each_observation_against_creation_and_expiry() {
        let mut reply = with_observation(observation());
        reply["agents"][0]["cells"][1]["observation"] = observation();
        // The second observation is exactly at creation.
        assert!(checked(reply.clone(), "alice", NOW).is_ok());
        reply["agents"][0]["cells"][1]["observation"]["observed_at"] = json!(NOW - 1);
        assert_eq!(checked(reply, "alice", NOW), Err(StatusCode::BAD_GATEWAY));

        // Expiry must be after the observation, snapshot and local read,
        // even when those clocks differ within the tolerated skew.
        for (observed, snapshot_at, now) in [
            (NOW + 1, NOW, NOW),
            (NOW, NOW + 1, NOW),
            (NOW, NOW, NOW + 1),
        ] {
            let mut value = observation();
            value["observed_at"] = json!(observed);
            value["expires_at"] = json!(NOW + 1);
            let mut reply = with_observation(value);
            reply["observed_at"] = json!(snapshot_at);
            assert_eq!(checked(reply, "alice", now), Err(StatusCode::BAD_GATEWAY));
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
