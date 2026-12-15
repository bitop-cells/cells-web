//! Single-cell member workspace insights: recent lifecycle events and current
//! resource metrics for one selected sandbox. One fixed read through the
//! personal member credential. Rebuild the reply from typed fields so that
//! nothing else from the private API can reach a browser.
use super::*;
use cells_web::cell_id;
use serde::Serialize;
use std::time::{SystemTime, UNIX_EPOCH};

const CELL_HEADER: &str = "x-cells-cell";
const MAX_EVENTS: usize = 20;
const MAX_AGE: u64 = 5;
const MAX_SKEW: u64 = 5;
const MAX_METRICS_SNAPSHOT_AGE: u64 = 5;
const MAX_METRICS_PORTAL_AGE: u64 = 10;
const MAX_METRICS_TTL: u64 = 86_405;
const JS_MAX_SAFE_INTEGER: u64 = (1 << 53) - 1;
// Same upper bound as the task grant (end of year 9999).
const MAX_EPOCH: u64 = 253_402_300_799;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Snapshot {
    task_owner: String,
    observed_at: u64,
    agent: String,
    cell_id: String,
    name: String,
    created_at: u64,
    events: Vec<Event>,
    truncated: bool,
    #[serde(deserialize_with = "deserialize_metrics")]
    metrics: Option<Metrics>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Event {
    at: u64,
    verb: EventVerb,
    state: EventState,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "lowercase")]
enum EventVerb {
    Create,
    Run,
    Start,
    Stop,
    Delete,
    Exec,
    Put,
    Get,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "lowercase")]
enum EventState {
    Ok,
    Dispatched,
    Unconfirmed,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Metrics {
    generation: u64,
    observed_at: u64,
    expires_at: u64,
    cpu_usage_ns: u64,
    host_memory_bytes: u64,
    host_tasks: u64,
}

#[derive(Serialize)]
struct Insights {
    observed_at: u64,
    agent: String,
    cell_id: String,
    name: String,
    created_at: u64,
    events: Vec<Event>,
    truncated: bool,
    metrics: Option<Metrics>,
}

// Require an explicit field (`null` or object). Serde otherwise defaults a
// missing `Option<T>` to `None`.
fn deserialize_metrics<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<Metrics>, D::Error> {
    Option::<Metrics>::deserialize(deserializer)
}

/// The launch name is `sandbox-` and twelve lowercase hex digits.
fn sandbox_name(s: &str) -> bool {
    s.strip_prefix("sandbox-").is_some_and(|k| {
        k.len() == 12
            && k.bytes()
                .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase())
    })
}

// Reject positional struct representations, externally tagged enum maps, and
// missing or non-object `metrics` fields before typed Serde deserialization.
fn shape_ok(reply: &Value) -> bool {
    let Some(root) = reply.as_object() else {
        return false;
    };
    let Some(events) = root.get("events").and_then(Value::as_array) else {
        return false;
    };
    if !matches!(
        root.get("metrics"),
        Some(Value::Null) | Some(Value::Object(_))
    ) {
        return false;
    }
    events.iter().all(|event| {
        let Some(event) = event.as_object() else {
            return false;
        };
        event.get("verb").is_some_and(Value::is_string)
            && event.get("state").is_some_and(Value::is_string)
    })
}

fn valid_event(event: &Event, created_at: u64, observed_at: u64) -> bool {
    (created_at..=observed_at).contains(&event.at)
}

fn valid_metrics(m: &Metrics, created_at: u64, observed_at: u64) -> bool {
    (1..=JS_MAX_SAFE_INTEGER).contains(&m.generation)
        && (created_at..=observed_at).contains(&m.observed_at)
        && observed_at <= m.observed_at.saturating_add(MAX_METRICS_SNAPSHOT_AGE)
        && m.expires_at > observed_at
        && m.expires_at <= m.observed_at.saturating_add(MAX_METRICS_TTL)
        && m.expires_at <= MAX_EPOCH
        && m.cpu_usage_ns <= JS_MAX_SAFE_INTEGER
        && m.host_memory_bytes <= JS_MAX_SAFE_INTEGER
        && m.host_tasks <= JS_MAX_SAFE_INTEGER
}

fn metrics_live(m: &Metrics, now: u64) -> bool {
    m.expires_at > now && now <= m.observed_at.saturating_add(MAX_METRICS_PORTAL_AGE)
}

/// `Err(FORBIDDEN)` for another owner, `Err(BAD_GATEWAY)` for anything else
/// that is not one complete, current cell insights snapshot.
fn checked(
    reply: Value,
    owner: &str,
    expected_cell_id: &str,
    now: u64,
) -> Result<Value, StatusCode> {
    if !shape_ok(&reply) {
        return Err(StatusCode::BAD_GATEWAY);
    }
    let snapshot: Snapshot = serde_json::from_value(reply).map_err(|_| StatusCode::BAD_GATEWAY)?;
    if snapshot.task_owner != owner {
        return Err(StatusCode::FORBIDDEN);
    }
    let observed = snapshot.observed_at;
    let fresh = observed > 0
        && observed <= now.saturating_add(MAX_SKEW)
        && now <= observed.saturating_add(MAX_AGE)
        && observed <= MAX_EPOCH;
    let valid_agent =
        label(&snapshot.agent) && snapshot.agent != "operator" && snapshot.agent != owner;
    let valid_cell = cell_id(&snapshot.cell_id)
        && snapshot.cell_id == expected_cell_id
        && sandbox_name(&snapshot.name)
        && (1..=observed).contains(&snapshot.created_at);
    let valid_events = snapshot.events.len() <= MAX_EVENTS
        && (!snapshot.truncated || snapshot.events.len() == MAX_EVENTS)
        && snapshot
            .events
            .iter()
            .all(|e| valid_event(e, snapshot.created_at, observed));
    let valid_sample = snapshot
        .metrics
        .as_ref()
        .is_none_or(|m| valid_metrics(m, snapshot.created_at, observed));
    if !fresh || !valid_agent || !valid_cell || !valid_events || !valid_sample {
        return Err(StatusCode::BAD_GATEWAY);
    }
    // Validate the full snapshot first, then omit a sample that expired in
    // transit or is older than 10s at the portal as explicit null.
    let metrics = snapshot.metrics.filter(|m| metrics_live(m, now));
    serde_json::to_value(Insights {
        observed_at: observed,
        agent: snapshot.agent,
        cell_id: snapshot.cell_id,
        name: snapshot.name,
        created_at: snapshot.created_at,
        events: snapshot.events,
        truncated: snapshot.truncated,
        metrics,
    })
    .map_err(|_| StatusCode::BAD_GATEWAY)
}

pub(super) async fn read(app: Shared, h: HeaderMap) -> Reply {
    // A read carries no body. Reject one rather than ignore it.
    if h.contains_key("transfer-encoding")
        || (h.contains_key("content-length") && single(&h, "content-length") != Some("0"))
    {
        return Err(StatusCode::BAD_REQUEST);
    }
    let member = app.sessions.lock().unwrap().reader(&h)?;
    if !h.contains_key("x-cells-csrf") {
        return Err(StatusCode::FORBIDDEN);
    }
    let selected = single(&h, CELL_HEADER)
        .filter(|id| cell_id(id))
        .ok_or(StatusCode::BAD_REQUEST)?;
    let session_live = || {
        app.sessions
            .lock()
            .unwrap()
            .current(&h)
            .is_some_and(|s| Arc::ptr_eq(&s.member, &member))
            .then_some(())
            .ok_or(StatusCode::UNAUTHORIZED)
    };
    let response = member
        .tasks
        .get(&format!("/v1/workspace/insights/{selected}"))
        .await;
    // The session may have ended while the reply was in flight.
    session_live()?;
    // A controller predating insights reads denies unknown member paths.
    // Keep task access independent; a missing or unowned cell maps to 404.
    let reply = response.map_err(|status| match status {
        StatusCode::UNAUTHORIZED | StatusCode::FORBIDDEN | StatusCode::SERVICE_UNAVAILABLE => {
            StatusCode::SERVICE_UNAVAILABLE
        }
        StatusCode::NOT_FOUND => StatusCode::NOT_FOUND,
        StatusCode::GATEWAY_TIMEOUT => StatusCode::GATEWAY_TIMEOUT,
        _ => StatusCode::BAD_GATEWAY,
    })?;
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|_| StatusCode::BAD_GATEWAY)?
        .as_secs();
    let insights = checked(reply, &member.principal, selected, now)?;
    session_live()?;
    Ok(Json(insights))
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::body::{Body, to_bytes};
    use openidconnect::{
        HttpRequest, HttpResponse, JsonWebKeyId, PrivateSigningKey, core::CoreRsaPrivateSigningKey,
    };
    use rsa::pkcs1::EncodeRsaPrivateKey;
    use std::{io, sync::OnceLock};
    use tower::ServiceExt;

    const NOW: u64 = 1_800_000_000;
    const CELL_A: &str = "c-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    const CELL_B: &str = "c-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
    const NAME_A: &str = "sandbox-0123456789ab";
    const ISSUER: &str = "https://auth.example.test/";
    const ORIGIN: &str = "https://cells.example.test";
    const HOST: &str = "cells.example.test";
    const WORKSPACE: &str = "/api/workspace";
    const INSIGHTS: (&str, &str) = ("x-cells-view", "insights");

    fn event(at: u64, verb: &str, state: &str) -> Value {
        json!({ "at": at, "verb": verb, "state": state })
    }

    fn metrics_value(observed_at: u64, expires_at: u64) -> Value {
        json!({
            "generation": 1,
            "observed_at": observed_at,
            "expires_at": expires_at,
            "cpu_usage_ns": 123_456_789,
            "host_memory_bytes": 67_108_864,
            "host_tasks": 4,
        })
    }

    fn snapshot_for(owner: &str, cell: &str, observed_at: u64) -> Value {
        json!({
            "task_owner": owner,
            "observed_at": observed_at,
            "agent": format!("{owner}-agent"),
            "cell_id": cell,
            "name": NAME_A,
            "created_at": observed_at - 60,
            "events": [
                event(observed_at - 10, "exec", "ok"),
                event(observed_at - 2, "put", "dispatched"),
                event(observed_at - 20, "get", "unconfirmed"),
                event(observed_at - 60, "create", "ok"),
            ],
            "truncated": false,
            "metrics": metrics_value(observed_at - 1, observed_at + 60),
        })
    }

    fn snapshot() -> Value {
        snapshot_for("alice", CELL_A, NOW)
    }

    fn stripped(mut reply: Value) -> Value {
        reply.as_object_mut().unwrap().remove("task_owner").unwrap();
        reply
    }

    fn wall_now() -> u64 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_secs()
    }

    #[test]
    fn strips_owner_and_preserves_exact_typed_fields() {
        let reply = snapshot();
        assert_eq!(
            checked(reply.clone(), "alice", CELL_A, NOW),
            Ok(stripped(reply))
        );

        // Clock skew within the 5s window in both directions, plus unsorted
        // timestamps across all valid verbs and states.
        let mut all_verbs = snapshot();
        all_verbs["events"] = json!([
            event(NOW - 5, "create", "ok"),
            event(NOW, "run", "dispatched"),
            event(NOW - 60, "start", "unconfirmed"),
            event(NOW - 1, "stop", "ok"),
            event(NOW - 30, "delete", "dispatched"),
            event(NOW - 10, "exec", "unconfirmed"),
            event(NOW - 2, "put", "ok"),
            event(NOW - 40, "get", "ok"),
        ]);
        all_verbs["metrics"] = json!({
            "generation": JS_MAX_SAFE_INTEGER,
            "observed_at": NOW - MAX_METRICS_SNAPSHOT_AGE,
            "expires_at": NOW - MAX_METRICS_SNAPSHOT_AGE + MAX_METRICS_TTL,
            "cpu_usage_ns": JS_MAX_SAFE_INTEGER,
            "host_memory_bytes": JS_MAX_SAFE_INTEGER,
            "host_tasks": JS_MAX_SAFE_INTEGER,
        });
        assert_eq!(
            checked(all_verbs.clone(), "alice", CELL_A, NOW),
            Ok(stripped(all_verbs.clone()))
        );
        // Snapshot at NOW, portal at NOW + 5 (metrics age at portal = 10s, still kept).
        assert_eq!(
            checked(all_verbs.clone(), "alice", CELL_A, NOW + MAX_AGE),
            Ok(stripped(all_verbs))
        );

        // Snapshot at NOW + 5, portal at NOW, explicit null metrics, 0 events.
        let mut null_metrics = snapshot_for("alice", CELL_A, NOW + MAX_SKEW);
        null_metrics["events"] = json!([]);
        null_metrics["metrics"] = Value::Null;
        assert_eq!(
            checked(null_metrics.clone(), "alice", CELL_A, NOW),
            Ok(stripped(null_metrics))
        );

        // Exactly 20 events with truncated=false and truncated=true, plus
        // zero resource values and metrics.observed_at == created_at.
        let mut twenty = snapshot();
        twenty["created_at"] = json!(NOW);
        twenty["events"] = (0..MAX_EVENTS)
            .map(|_| event(NOW, "exec", "ok"))
            .collect::<Vec<_>>()
            .into();
        twenty["metrics"] = json!({
            "generation": 1,
            "observed_at": NOW,
            "expires_at": NOW + 1,
            "cpu_usage_ns": 0,
            "host_memory_bytes": 0,
            "host_tasks": 0,
        });
        twenty["truncated"] = json!(false);
        assert_eq!(
            checked(twenty.clone(), "alice", CELL_A, NOW),
            Ok(stripped(twenty.clone()))
        );
        twenty["truncated"] = json!(true);
        assert_eq!(
            checked(twenty.clone(), "alice", CELL_A, NOW),
            Ok(stripped(twenty))
        );
    }

    #[test]
    fn omits_valid_metrics_expired_in_transit_or_stale_at_portal_as_explicit_null() {
        let observed = NOW - 3;
        for expires_at in [observed + 1, NOW - 1, NOW] {
            let mut reply = snapshot_for("alice", CELL_A, observed);
            reply["metrics"] = metrics_value(observed - 1, expires_at);
            let mut expected = stripped(reply.clone());
            expected["metrics"] = Value::Null;
            assert_eq!(
                checked(reply, "alice", CELL_A, NOW),
                Ok(expected),
                "expires_at={expires_at}"
            );
        }

        // Direct portal-age cutoff check: 10s kept, 11s omitted; expires_at == now omitted.
        let sample = Metrics {
            generation: 1,
            observed_at: NOW - MAX_METRICS_PORTAL_AGE,
            expires_at: NOW + 1,
            cpu_usage_ns: 0,
            host_memory_bytes: 0,
            host_tasks: 0,
        };
        assert!(metrics_live(&sample, NOW));
        assert!(!metrics_live(&sample, NOW + 1));

        // Malformed metrics that also expired in transit still fail the whole snapshot.
        for bad in [
            json!({
                "generation": 0,
                "observed_at": observed - 1,
                "expires_at": NOW,
                "cpu_usage_ns": 0,
                "host_memory_bytes": 0,
                "host_tasks": 0,
            }),
            json!({
                "generation": 1,
                "observed_at": observed - MAX_METRICS_SNAPSHOT_AGE - 1,
                "expires_at": NOW,
                "cpu_usage_ns": 0,
                "host_memory_bytes": 0,
                "host_tasks": 0,
            }),
            json!({
                "generation": 1,
                "observed_at": observed - 1,
                "expires_at": NOW,
                "cpu_usage_ns": JS_MAX_SAFE_INTEGER + 1,
                "host_memory_bytes": 0,
                "host_tasks": 0,
            }),
            json!({
                "generation": 1,
                "observed_at": observed - 1,
                "expires_at": NOW,
                "cpu_usage_ns": 0,
                "host_memory_bytes": 0,
                "host_tasks": 0,
                "host": "worker-1",
            }),
        ] {
            let mut reply = snapshot_for("alice", CELL_A, observed);
            reply["metrics"] = bad.clone();
            assert_eq!(
                checked(reply, "alice", CELL_A, NOW),
                Err(StatusCode::BAD_GATEWAY),
                "{bad}"
            );
        }
    }

    #[test]
    fn rejects_another_owner() {
        for owner in ["bob", "Alice", "", "alice ", "alice-agent"] {
            let mut reply = snapshot();
            reply["task_owner"] = json!(owner);
            assert_eq!(
                checked(reply, "alice", CELL_A, NOW),
                Err(StatusCode::FORBIDDEN),
                "{owner}"
            );
        }
    }

    #[test]
    fn rejects_malformed_positional_extra_and_out_of_range_snapshots() {
        let edit = |f: &dyn Fn(&mut Value)| {
            let mut v = snapshot();
            f(&mut v);
            v
        };
        let mut replies = vec![
            Value::Null,
            json!([]),
            json!({"error": "offline"}),
            // Positional struct representations at root, event, and metrics levels.
            json!([
                "alice",
                NOW,
                "alice-agent",
                CELL_A,
                NAME_A,
                NOW - 60,
                [],
                false,
                null
            ]),
            edit(&|v| v["events"] = json!([[NOW - 10, "exec", "ok"]])),
            edit(&|v| v["metrics"] = json!([1, NOW - 1, NOW + 60, 0, 0, 0])),
            // Externally tagged enum maps for verb and state.
            edit(&|v| v["events"][0]["verb"] = json!({"exec": null})),
            edit(&|v| v["events"][0]["state"] = json!({"ok": null})),
            // Extra keys at every level (no worker strings/paths/errors).
            edit(&|v| v["host"] = json!("worker-1")),
            edit(&|v| v["path"] = json!("/var/lib/cells")),
            edit(&|v| v["error"] = json!("raw worker error")),
            edit(&|v| v["events"][0]["seq"] = json!(1)),
            edit(&|v| v["events"][0]["host"] = json!("worker-1")),
            edit(&|v| v["metrics"]["host"] = json!("worker-1")),
            edit(&|v| v["metrics"]["cgroup"] = json!("/sys/fs/cgroup/cell")),
            // Observed timestamp bounds and types.
            edit(&|v| v["observed_at"] = json!(NOW - MAX_AGE - 1)),
            edit(&|v| v["observed_at"] = json!(NOW + MAX_SKEW + 1)),
            edit(&|v| v["observed_at"] = json!(0)),
            edit(&|v| v["observed_at"] = json!(u64::MAX)),
            edit(&|v| v["observed_at"] = json!(NOW as f64)),
            edit(&|v| v["observed_at"] = json!(NOW.to_string())),
            edit(&|v| v["observed_at"] = json!(-1)),
            // Agent constraints: valid label, non-operator, distinct from owner.
            edit(&|v| v["agent"] = json!("operator")),
            edit(&|v| v["agent"] = json!("alice")),
            edit(&|v| v["agent"] = json!("Alice-agent")),
            edit(&|v| v["agent"] = json!("")),
            edit(&|v| v["agent"] = json!("1runner")),
            edit(&|v| v["agent"] = json!("-runner")),
            edit(&|v| v["agent"] = json!("runner-")),
            edit(&|v| v["agent"] = json!("runner_1")),
            edit(&|v| v["agent"] = json!("a".repeat(33))),
            // Selected cell_id and sandbox-12hex name.
            edit(&|v| v["cell_id"] = json!(CELL_B)),
            edit(&|v| v["cell_id"] = json!("c-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")),
            edit(&|v| v["cell_id"] = json!(format!("c-{}", "a".repeat(31)))),
            edit(&|v| v["name"] = json!("sandbox-ABCDEFabcdef")),
            edit(&|v| v["name"] = json!("sandbox-aaaaaaaaaaa")),
            edit(&|v| v["name"] = json!("sandbox-aaaaaaaaaaaaa")),
            edit(&|v| v["name"] = json!("job-aaaaaaaaaaaa")),
            edit(&|v| v["name"] = json!("sandbox-gggggggggggg")),
            // created_at bounds and types.
            edit(&|v| v["created_at"] = json!(0)),
            edit(&|v| v["created_at"] = json!(NOW + 1)),
            edit(&|v| v["created_at"] = json!(-1)),
            edit(&|v| v["created_at"] = json!((NOW - 60) as f64)),
            edit(&|v| v["created_at"] = Value::Null),
            // Events cardinality, truncated rule, bounds, verbs, and states.
            edit(&|v| v["events"] = Value::Null),
            edit(&|v| v["events"] = json!({})),
            edit(&|v| v["truncated"] = json!(true)),
            edit(&|v| {
                v["events"] = (0..MAX_EVENTS - 1)
                    .map(|_| event(NOW - 1, "exec", "ok"))
                    .collect();
                v["truncated"] = json!(true);
            }),
            edit(&|v| {
                v["events"] = (0..=MAX_EVENTS)
                    .map(|_| event(NOW - 1, "exec", "ok"))
                    .collect();
                v["truncated"] = json!(true);
            }),
            edit(&|v| {
                v["events"] = (0..=MAX_EVENTS)
                    .map(|_| event(NOW - 1, "exec", "ok"))
                    .collect();
                v["truncated"] = json!(false);
            }),
            edit(&|v| v["truncated"] = json!(0)),
            edit(&|v| v["truncated"] = Value::Null),
            edit(&|v| v["events"][0]["at"] = json!(NOW - 61)),
            edit(&|v| v["events"][0]["at"] = json!(NOW + 1)),
            edit(&|v| v["events"][0]["at"] = json!(0)),
            edit(&|v| v["events"][0]["at"] = json!((NOW - 10) as f64)),
            edit(&|v| v["events"][0]["verb"] = json!("Exec")),
            edit(&|v| v["events"][0]["verb"] = json!("kill")),
            edit(&|v| v["events"][0]["verb"] = json!("")),
            edit(&|v| v["events"][0]["verb"] = Value::Null),
            edit(&|v| v["events"][0]["state"] = json!("Ok")),
            edit(&|v| v["events"][0]["state"] = json!("failed")),
            edit(&|v| v["events"][0]["state"] = json!("confirmed")),
            edit(&|v| v["events"][0]["state"] = Value::Null),
            // Metrics non-object / malformed values and bounds.
            edit(&|v| v["metrics"] = json!(false)),
            edit(&|v| v["metrics"] = json!(0)),
            edit(&|v| v["metrics"] = json!({})),
            edit(&|v| v["metrics"]["generation"] = json!(0)),
            edit(&|v| v["metrics"]["generation"] = json!(JS_MAX_SAFE_INTEGER + 1)),
            edit(&|v| v["metrics"]["generation"] = json!(u64::MAX)),
            edit(&|v| v["metrics"]["generation"] = json!(1.0)),
            edit(&|v| v["metrics"]["generation"] = json!("1")),
            edit(&|v| v["metrics"]["generation"] = json!(-1)),
            edit(&|v| v["metrics"]["observed_at"] = json!(NOW + 1)),
            edit(&|v| v["metrics"]["observed_at"] = json!(NOW - MAX_METRICS_SNAPSHOT_AGE - 1)),
            edit(&|v| {
                v["created_at"] = json!(NOW - 2);
                v["events"] = json!([]);
                v["metrics"]["observed_at"] = json!(NOW - 3);
            }),
            edit(&|v| v["metrics"]["expires_at"] = json!(NOW)),
            edit(&|v| v["metrics"]["expires_at"] = json!(NOW - 1)),
            edit(&|v| v["metrics"]["expires_at"] = json!(NOW - 1 + MAX_METRICS_TTL + 1)),
            edit(&|v| v["metrics"]["cpu_usage_ns"] = json!(JS_MAX_SAFE_INTEGER + 1)),
            edit(&|v| v["metrics"]["cpu_usage_ns"] = json!(-1)),
            edit(&|v| v["metrics"]["cpu_usage_ns"] = json!(1.0)),
            edit(&|v| v["metrics"]["host_memory_bytes"] = json!(JS_MAX_SAFE_INTEGER + 1)),
            edit(&|v| v["metrics"]["host_memory_bytes"] = json!(-1)),
            edit(&|v| v["metrics"]["host_memory_bytes"] = json!("0")),
            edit(&|v| v["metrics"]["host_tasks"] = json!(JS_MAX_SAFE_INTEGER + 1)),
            edit(&|v| v["metrics"]["host_tasks"] = json!(-1)),
            edit(&|v| v["metrics"]["host_tasks"] = Value::Null),
        ];

        for field in [
            "task_owner",
            "observed_at",
            "agent",
            "cell_id",
            "name",
            "created_at",
            "events",
            "truncated",
            "metrics",
        ] {
            let mut missing = snapshot();
            missing.as_object_mut().unwrap().remove(field);
            replies.push(missing);
        }
        for field in ["at", "verb", "state"] {
            let mut missing = snapshot();
            missing["events"][0].as_object_mut().unwrap().remove(field);
            replies.push(missing);
        }
        for field in [
            "generation",
            "observed_at",
            "expires_at",
            "cpu_usage_ns",
            "host_memory_bytes",
            "host_tasks",
        ] {
            let mut missing = snapshot();
            missing["metrics"].as_object_mut().unwrap().remove(field);
            replies.push(missing);
        }

        for reply in replies {
            assert_eq!(
                checked(reply.clone(), "alice", CELL_A, NOW),
                Err(StatusCode::BAD_GATEWAY),
                "{reply}"
            );
        }

        // Epoch bounds: observed_at == 0 rejected even near epoch 0, and
        // observed_at / expires_at past MAX_EPOCH rejected even at MAX_EPOCH.
        let mut zero_obs = snapshot();
        zero_obs["observed_at"] = json!(0);
        zero_obs["created_at"] = json!(0);
        zero_obs["events"] = json!([]);
        zero_obs["metrics"] = Value::Null;
        assert_eq!(
            checked(zero_obs, "alice", CELL_A, 3),
            Err(StatusCode::BAD_GATEWAY)
        );

        let mut past_obs = snapshot_for("alice", CELL_A, MAX_EPOCH + 1);
        past_obs["metrics"] = Value::Null;
        assert_eq!(
            checked(past_obs, "alice", CELL_A, MAX_EPOCH),
            Err(StatusCode::BAD_GATEWAY)
        );

        let mut past_exp = snapshot_for("alice", CELL_A, MAX_EPOCH);
        past_exp["metrics"] = metrics_value(MAX_EPOCH, MAX_EPOCH + 1);
        assert_eq!(
            checked(past_exp, "alice", CELL_A, MAX_EPOCH),
            Err(StatusCode::BAD_GATEWAY)
        );
    }

    // --- Route & handler integration tests behind `protect` ---

    fn test_key() -> &'static CoreRsaPrivateSigningKey {
        static KEY: OnceLock<CoreRsaPrivateSigningKey> = OnceLock::new();
        KEY.get_or_init(|| {
            let key = rsa::RsaPrivateKey::new(&mut rand::rngs::OsRng, 2048).unwrap();
            let pem = key.to_pkcs1_pem(rsa::pkcs1::LineEnding::LF).unwrap();
            CoreRsaPrivateSigningKey::from_pem(&pem, Some(JsonWebKeyId::new("fixture".into())))
                .unwrap()
        })
    }

    struct StubIssuer;
    #[async_trait::async_trait]
    impl identity::Network for StubIssuer {
        async fn request(&self, r: HttpRequest) -> io::Result<HttpResponse> {
            let body = match r.uri().path() {
                "/.well-known/openid-configuration" => json!({
                    "issuer": ISSUER,
                    "authorization_endpoint": "https://auth.example.test/authorize",
                    "token_endpoint": "https://auth.example.test/token",
                    "jwks_uri": "https://auth.example.test/keys",
                    "response_types_supported": ["code"],
                    "subject_types_supported": ["public"],
                    "id_token_signing_alg_values_supported": ["RS256"],
                }),
                "/keys" => json!({"keys": [test_key().as_verification_key()]}),
                other => panic!("unexpected issuer route: {other}"),
            };
            Ok(hyper::Response::builder()
                .header("content-type", "application/json")
                .body(serde_json::to_vec(&body).unwrap())
                .unwrap())
        }
    }

    struct ForbiddenFleet;
    #[async_trait::async_trait]
    impl cells_web::controller::Controller for ForbiddenFleet {
        async fn send(
            &self,
            req: hyper::Request<Full<Bytes>>,
            _: u64,
        ) -> Result<Value, StatusCode> {
            panic!(
                "fleet credential must never be used for insights: {}",
                req.uri()
            )
        }
    }

    type Hook = Box<dyn FnOnce() + Send>;

    #[derive(Default)]
    struct InsightsDesk {
        result: Mutex<Option<Result<Value, StatusCode>>>,
        during: Mutex<Option<Hook>>,
        reads: Mutex<Vec<String>>,
    }

    impl InsightsDesk {
        fn take_reads(&self) -> Vec<String> {
            std::mem::take(&mut *self.reads.lock().unwrap())
        }
    }

    struct InsightsTasks(&'static str, Arc<InsightsDesk>);
    #[async_trait::async_trait]
    impl Tasks for InsightsTasks {
        async fn get(&self, path: &str) -> Result<Value, StatusCode> {
            self.1
                .reads
                .lock()
                .unwrap()
                .push(format!("{}:{path}", self.0));
            if let Some(hook) = self.1.during.lock().unwrap().take() {
                hook();
            }
            if let Some(res) = self.1.result.lock().unwrap().clone() {
                return res;
            }
            let cell = path
                .strip_prefix("/v1/workspace/insights/")
                .expect("insights path");
            Ok(snapshot_for(self.0, cell, wall_now()))
        }
    }

    struct TestApp {
        routes: Router,
        state: Shared,
        desk: Arc<InsightsDesk>,
        _tmp: tempfile::TempDir,
    }

    impl TestApp {
        async fn new() -> Self {
            let provider = Provider::discover(
                ISSUER,
                ORIGIN,
                "test-client".into(),
                "in-memory".into(),
                Arc::new(StubIssuer),
            )
            .await
            .unwrap();
            let desk = Arc::new(InsightsDesk::default());
            let tmp = tempfile::tempdir().unwrap();
            let fleet = Arc::new(fleet::Fleet {
                role: fleet::Role::Admin,
                client: Box::new(ForbiddenFleet),
                management: cells_web::actions::Management {
                    principal: "alice-fleet".into(),
                    journal: tmp.path().to_owned(),
                    dispatch: Default::default(),
                },
            });
            let members = [
                ("subject-a", "alice", Some(fleet)),
                ("subject-b", "bob", None),
            ]
            .into_iter()
            .map(|(sub, principal, grant)| {
                (
                    sub.to_owned(),
                    Arc::new(Member {
                        principal: principal.into(),
                        tasks: Box::new(InsightsTasks(principal, desk.clone())),
                        fleet: grant,
                    }),
                )
            })
            .collect();
            let state = Arc::new(Portal {
                #[cfg(feature = "policy")]
                policy_proof: None,
                #[cfg(feature = "member")]
                access_proof: None,
                #[cfg(feature = "lifecycle")]
                lifecycle_proof: None,
                origin: ORIGIN.into(),
                provider: RwLock::new((Arc::new(provider), Instant::now())),
                ready: Default::default(),
                members,
                sessions: Mutex::default(),
            });

            async fn dispatch(State(app): State<Shared>, method: Method, h: HeaderMap) -> Response {
                const VIEW: &str = "x-cells-view";
                let result = match single(&h, VIEW) {
                    Some("insights") if method == Method::GET => read(app, h).await,
                    Some("insights") => Err(StatusCode::METHOD_NOT_ALLOWED),
                    _ => Err(StatusCode::BAD_REQUEST),
                };
                ([("vary", VIEW)], result).into_response()
            }

            let routes = Router::new()
                .route(WORKSPACE, get(dispatch).post(dispatch))
                .layer(middleware::from_fn_with_state(state.clone(), protect))
                .with_state(state.clone());

            Self {
                routes,
                state,
                desk,
                _tmp: tmp,
            }
        }

        fn open_session(&self, subject: &str, ttl: Duration) -> (String, String) {
            let member = self.state.members[subject].clone();
            let fleet = member.fleet.clone();
            let mut headers = HeaderMap::new();
            let set_cookie = self
                .state
                .sessions
                .lock()
                .unwrap()
                .open(&headers, member, ttl, fleet)
                .unwrap();
            let cookie = set_cookie
                .to_str()
                .unwrap()
                .split(';')
                .next()
                .unwrap()
                .to_owned();
            headers.insert("cookie", cookie.parse().unwrap());
            let csrf = self
                .state
                .sessions
                .lock()
                .unwrap()
                .current(&headers)
                .unwrap()
                .csrf
                .clone();
            (cookie, csrf)
        }

        async fn call(
            &self,
            method: Method,
            uri: &str,
            cookie: &str,
            headers: &[(&str, &str)],
            body: Body,
        ) -> Response {
            let mut req = hyper::Request::builder()
                .uri(uri)
                .method(method)
                .header("host", HOST);
            if !cookie.is_empty() {
                req = req.header("cookie", cookie);
            }
            for &(k, v) in headers {
                req = req.header(k, v);
            }
            let reply = self
                .routes
                .clone()
                .oneshot(req.body(body).unwrap())
                .await
                .unwrap();
            assert_eq!(reply.headers()["cache-control"], "no-store");
            assert_eq!(reply.headers()["referrer-policy"], "no-referrer");
            reply
        }
    }

    #[tokio::test]
    async fn route_enforces_cell_header_body_session_csrf_and_personal_credential() {
        let app = TestApp::new().await;
        let (alice, alice_csrf) = app.open_session("subject-a", Duration::from_secs(60));
        let (bob, bob_csrf) = app.open_session("subject-b", Duration::from_secs(60));
        let csrf = ("x-cells-csrf", alice_csrf.as_str());
        let cell = (CELL_HEADER, CELL_A);

        // Unauthenticated and bad/duplicate CSRF fail closed before reaching controller.
        for (cookie, headers) in [
            ("", vec![INSIGHTS, cell]),
            ("", vec![INSIGHTS]),
            (
                alice.as_str(),
                vec![INSIGHTS, cell, ("x-cells-csrf", bob_csrf.as_str())],
            ),
            (alice.as_str(), vec![INSIGHTS, cell, csrf, csrf]),
            (bob.as_str(), vec![INSIGHTS, cell, csrf]),
        ] {
            let r = app
                .call(Method::GET, WORKSPACE, cookie, &headers, Body::empty())
                .await;
            assert_eq!(r.status(), StatusCode::UNAUTHORIZED);
        }
        assert_eq!(
            app.call(
                Method::GET,
                WORKSPACE,
                &format!("{alice}; {bob}"),
                &[INSIGHTS, cell, csrf],
                Body::empty(),
            )
            .await
            .status(),
            StatusCode::UNAUTHORIZED
        );

        // Missing CSRF and cross-site / query / wrong-origin requests fail with 403.
        for (uri, headers) in [
            (WORKSPACE, vec![INSIGHTS, cell]),
            (
                WORKSPACE,
                vec![INSIGHTS, cell, csrf, ("sec-fetch-site", "cross-site")],
            ),
            (
                WORKSPACE,
                vec![
                    INSIGHTS,
                    cell,
                    csrf,
                    ("origin", "https://evil.example.test"),
                ],
            ),
            ("/api/workspace?cell=1", vec![INSIGHTS, cell, csrf]),
        ] {
            let r = app
                .call(Method::GET, uri, &alice, &headers, Body::empty())
                .await;
            assert_eq!(r.status(), StatusCode::FORBIDDEN, "{uri}");
        }

        // Exactly one valid X-Cells-Cell header is required.
        for headers in [
            vec![INSIGHTS, csrf],
            vec![INSIGHTS, csrf, (CELL_HEADER, "")],
            vec![
                INSIGHTS,
                csrf,
                (CELL_HEADER, "c-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"),
            ],
            vec![
                INSIGHTS,
                csrf,
                (CELL_HEADER, "c-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"),
            ],
            vec![
                INSIGHTS,
                csrf,
                (CELL_HEADER, "c-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"),
            ],
            vec![
                INSIGHTS,
                csrf,
                (CELL_HEADER, "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"),
            ],
            vec![INSIGHTS, csrf, (CELL_HEADER, "../me")],
            vec![
                INSIGHTS,
                csrf,
                (
                    CELL_HEADER,
                    "c-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa, c-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                ),
            ],
            vec![INSIGHTS, csrf, cell, cell],
            vec![INSIGHTS, csrf, cell, (CELL_HEADER, CELL_B)],
        ] {
            let r = app
                .call(Method::GET, WORKSPACE, &alice, &headers, Body::empty())
                .await;
            assert_eq!(r.status(), StatusCode::BAD_REQUEST);
        }

        // Request bodies on GET are rejected; non-GET methods are 405.
        for (headers, body) in [
            (
                vec![INSIGHTS, csrf, cell, ("content-length", "2")],
                Body::from("{}"),
            ),
            (
                vec![INSIGHTS, csrf, cell, ("transfer-encoding", "chunked")],
                Body::from("{}"),
            ),
            (
                vec![
                    INSIGHTS,
                    csrf,
                    cell,
                    ("content-length", "0"),
                    ("transfer-encoding", "chunked"),
                ],
                Body::empty(),
            ),
            (
                vec![
                    INSIGHTS,
                    csrf,
                    cell,
                    ("content-length", "0"),
                    ("content-length", "0"),
                ],
                Body::empty(),
            ),
        ] {
            let r = app
                .call(Method::GET, WORKSPACE, &alice, &headers, body)
                .await;
            assert_eq!(r.status(), StatusCode::BAD_REQUEST);
        }
        for method in [Method::HEAD, Method::POST] {
            let r = app
                .call(
                    method,
                    WORKSPACE,
                    &alice,
                    &[("origin", ORIGIN), INSIGHTS, csrf, cell],
                    Body::empty(),
                )
                .await;
            assert_eq!(r.status(), StatusCode::METHOD_NOT_ALLOWED);
        }
        assert!(app.desk.take_reads().is_empty());

        // Valid GET (even with Content-Length: 0) uses personal member credential
        // (never fleet, even though alice holds an Admin fleet grant), strips
        // task_owner, and calls the exact controller path once.
        let r = app
            .call(
                Method::GET,
                WORKSPACE,
                &alice,
                &[INSIGHTS, csrf, cell, ("content-length", "0")],
                Body::empty(),
            )
            .await;
        assert_eq!(r.status(), StatusCode::OK);
        let got: Value =
            serde_json::from_slice(&to_bytes(r.into_body(), 16384).await.unwrap()).unwrap();
        assert!(got.get("task_owner").is_none());
        assert_eq!(got["cell_id"], CELL_A);
        assert_eq!(got["agent"], "alice-agent");
        assert_eq!(got["name"], NAME_A);
        assert_eq!(
            app.desk.take_reads(),
            [format!("alice:/v1/workspace/insights/{CELL_A}")]
        );

        // Bob reads through bob's credential only.
        let r = app
            .call(
                Method::GET,
                WORKSPACE,
                &bob,
                &[INSIGHTS, ("x-cells-csrf", &bob_csrf), (CELL_HEADER, CELL_B)],
                Body::empty(),
            )
            .await;
        assert_eq!(r.status(), StatusCode::OK);
        let got: Value =
            serde_json::from_slice(&to_bytes(r.into_body(), 16384).await.unwrap()).unwrap();
        assert_eq!(got["agent"], "bob-agent");
        assert_eq!(got["cell_id"], CELL_B);
        assert_eq!(
            app.desk.take_reads(),
            [format!("bob:/v1/workspace/insights/{CELL_B}")]
        );
    }

    #[tokio::test]
    async fn route_maps_errors_and_rechecks_session_in_flight() {
        let app = TestApp::new().await;
        let (alice, alice_csrf) = app.open_session("subject-a", Duration::from_secs(60));
        let csrf = ("x-cells-csrf", alice_csrf.as_str());
        let cell = (CELL_HEADER, CELL_A);

        // Upstream status mapping with empty response bodies (no raw worker errors).
        for (upstream, expected) in [
            (StatusCode::NOT_FOUND, StatusCode::NOT_FOUND),
            (StatusCode::FORBIDDEN, StatusCode::SERVICE_UNAVAILABLE),
            (StatusCode::UNAUTHORIZED, StatusCode::SERVICE_UNAVAILABLE),
            (
                StatusCode::SERVICE_UNAVAILABLE,
                StatusCode::SERVICE_UNAVAILABLE,
            ),
            (StatusCode::GATEWAY_TIMEOUT, StatusCode::GATEWAY_TIMEOUT),
            (StatusCode::INTERNAL_SERVER_ERROR, StatusCode::BAD_GATEWAY),
            (StatusCode::BAD_REQUEST, StatusCode::BAD_GATEWAY),
            (StatusCode::CONFLICT, StatusCode::BAD_GATEWAY),
        ] {
            *app.desk.result.lock().unwrap() = Some(Err(upstream));
            let r = app
                .call(
                    Method::GET,
                    WORKSPACE,
                    &alice,
                    &[INSIGHTS, csrf, cell],
                    Body::empty(),
                )
                .await;
            assert_eq!(r.status(), expected, "{upstream}");
            assert!(to_bytes(r.into_body(), 4096).await.unwrap().is_empty());
            assert_eq!(
                app.desk.take_reads(),
                [format!("alice:/v1/workspace/insights/{CELL_A}")]
            );
        }

        // Wrong owner in 200 payload -> 403; mismatched cell_id or extra field -> 502.
        let now = wall_now();
        let mut leaked = snapshot_for("alice", CELL_A, now);
        leaked["worker_error"] = json!("/internal/path");
        for (payload, expected) in [
            (snapshot_for("bob", CELL_A, now), StatusCode::FORBIDDEN),
            (snapshot_for("alice", CELL_B, now), StatusCode::BAD_GATEWAY),
            (leaked, StatusCode::BAD_GATEWAY),
        ] {
            *app.desk.result.lock().unwrap() = Some(Ok(payload));
            let r = app
                .call(
                    Method::GET,
                    WORKSPACE,
                    &alice,
                    &[INSIGHTS, csrf, cell],
                    Body::empty(),
                )
                .await;
            assert_eq!(r.status(), expected);
            assert!(to_bytes(r.into_body(), 4096).await.unwrap().is_empty());
        }
        *app.desk.result.lock().unwrap() = None;
        app.desk.take_reads();

        // Session expiry in flight fails closed with 401.
        let (short_cookie, short_csrf) = app.open_session("subject-a", Duration::from_millis(80));
        *app.desk.during.lock().unwrap() = Some(Box::new(|| {
            std::thread::sleep(Duration::from_millis(120));
        }));
        let expired = app
            .call(
                Method::GET,
                WORKSPACE,
                &short_cookie,
                &[INSIGHTS, ("x-cells-csrf", &short_csrf), cell],
                Body::empty(),
            )
            .await;
        assert_eq!(expired.status(), StatusCode::UNAUTHORIZED);
        assert!(
            to_bytes(expired.into_body(), 4096)
                .await
                .unwrap()
                .is_empty()
        );

        // Logout in flight fails closed with 401 (even if upstream returned 404).
        let state = app.state.clone();
        let mut logout_headers = HeaderMap::new();
        logout_headers.insert("cookie", alice.parse().unwrap());
        logout_headers.insert("x-cells-csrf", alice_csrf.parse().unwrap());
        *app.desk.result.lock().unwrap() = Some(Err(StatusCode::NOT_FOUND));
        *app.desk.during.lock().unwrap() = Some(Box::new(move || {
            state
                .sessions
                .lock()
                .unwrap()
                .logout(&logout_headers)
                .unwrap();
        }));
        let logged_out = app
            .call(
                Method::GET,
                WORKSPACE,
                &alice,
                &[INSIGHTS, csrf, cell],
                Body::empty(),
            )
            .await;
        assert_eq!(logged_out.status(), StatusCode::UNAUTHORIZED);
        assert!(
            to_bytes(logged_out.into_body(), 4096)
                .await
                .unwrap()
                .is_empty()
        );
        assert_eq!(app.desk.take_reads().len(), 2);
    }
}
