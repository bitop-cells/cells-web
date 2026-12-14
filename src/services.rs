//! Read-only service inventory. Rebuild the reply from typed fields so that
//! nothing else from the private API can reach a browser.
use crate::{cell_id, controller::Controller};
use cells_core::compute::label;
use hyper::StatusCode;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{
    collections::HashSet,
    time::{SystemTime, UNIX_EPOCH},
};

const LIMIT: usize = 256;
const MAX_AGE: u64 = 5;
const MAX_SKEW: u64 = 5;
// Same upper bound as the task grant (end of year 9999).
const MAX_EPOCH: u64 = 253_402_300_799;

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Inventory {
    observed_at: u64,
    services: Vec<Service>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Service {
    cell_id: String,
    host: String,
    port: u16,
    expires_at: u64,
    access: Access,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "lowercase")]
enum Access {
    Unused,
    Consumed,
}

fn checked(reply: Value, now: u64) -> Option<Value> {
    let mut inventory: Inventory = serde_json::from_value(reply).ok()?;
    let fresh = inventory.observed_at <= now.saturating_add(MAX_SKEW)
        && now <= inventory.observed_at.saturating_add(MAX_AGE);
    let mut cells = HashSet::new();
    let valid = |s: &Service| {
        cell_id(&s.cell_id)
            && label(&s.host)
            && s.port >= 1024
            && s.expires_at > inventory.observed_at
            && s.expires_at <= MAX_EPOCH
            && cells.insert(s.cell_id.clone())
    };
    if !fresh || inventory.services.len() > LIMIT || !inventory.services.iter().all(valid) {
        return None;
    }
    // Do not advertise access that ended in transit. Validate the full
    // snapshot first, including rows we will omit.
    inventory.services.retain(|s| s.expires_at > now);
    serde_json::to_value(inventory).ok()
}

/// The caller authenticates the browser session before and after this read.
pub async fn read(controller: &dyn Controller) -> Result<Value, StatusCode> {
    let reply = controller.get("services").await?;
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|_| StatusCode::BAD_GATEWAY)?
        .as_secs();
    // A stale or malformed inventory is not evidence about any service.
    checked(reply, now).ok_or(StatusCode::BAD_GATEWAY)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const NOW: u64 = 1_800_000_000;
    fn service() -> Value {
        json!({"cell_id":format!("c-{}","a".repeat(32)),"host":"worker","port":8080,"expires_at":NOW+600,"access":"unused"})
    }
    fn listing(services: Vec<Value>) -> Value {
        json!({"observed_at":NOW,"services":services})
    }

    #[test]
    fn exact_fields_pass_unchanged() {
        let mut consumed = service();
        consumed["access"] = json!("consumed");
        consumed["cell_id"] = json!(format!("c-{}", "b".repeat(32)));
        for reply in [
            listing(vec![]),
            listing(vec![service(), consumed]),
            full_page(LIMIT),
        ] {
            assert_eq!(checked(reply.clone(), NOW), Some(reply));
        }
    }

    #[test]
    fn approved_nonprivileged_ports_pass_unchanged() {
        for port in [1024, 3001, 8080, 65535] {
            let mut entry = service();
            entry["port"] = json!(port);
            let reply = listing(vec![entry]);
            assert_eq!(checked(reply.clone(), NOW), Some(reply));
        }
    }

    fn full_page(count: usize) -> Value {
        listing(
            (0..count)
                .map(|n| {
                    let mut entry = service();
                    entry["cell_id"] = json!(format!("c-{n:032x}"));
                    entry
                })
                .collect(),
        )
    }

    #[test]
    fn remove_access_that_ended_in_transit() {
        let mut ending = service();
        ending["expires_at"] = json!(NOW + 1);
        assert_eq!(
            checked(listing(vec![ending]), NOW + 1),
            Some(listing(vec![]))
        );
    }

    #[test]
    fn stale_or_future_observations_fail_closed() {
        let at = |observed: u64| {
            let mut reply = listing(vec![service()]);
            reply["observed_at"] = json!(observed);
            checked(reply, NOW).is_some()
        };
        assert!(at(NOW - MAX_AGE));
        assert!(at(NOW + MAX_SKEW));
        assert!(!at(NOW - MAX_AGE - 1));
        assert!(!at(NOW + MAX_SKEW + 1));
        assert!(!at(0));
        assert!(!at(u64::MAX));
    }

    #[test]
    fn malformed_extra_and_oversized_data_is_rejected() {
        let id = format!("c-{}", "a".repeat(32));
        let mut bad = vec![
            Value::Null,
            json!([]),
            json!({"services":[]}),
            json!({"observed_at":NOW}),
            json!({"observed_at":NOW,"services":{}}),
            json!({"observed_at":NOW as f64 + 0.5,"services":[]}),
            json!({"observed_at":NOW.to_string(),"services":[]}),
            json!({"observed_at":NOW,"services":[],"inventory_error":null}),
            listing(vec![Value::Null]),
            listing(vec![service(), service()]),
            full_page(LIMIT + 1),
        ];
        for (field, values) in [
            (
                "cell_id",
                vec![
                    json!("a".repeat(32)),
                    json!(format!("c-{}", "A".repeat(32))),
                    json!(format!("{id}/..")),
                    json!(1),
                ],
            ),
            (
                "host",
                vec![
                    json!(""),
                    json!("Worker"),
                    json!("10.0.0.1"),
                    json!("worker.example"),
                    json!("<b>"),
                    json!("w".repeat(33)),
                    Value::Null,
                ],
            ),
            (
                "port",
                vec![
                    json!(1023),
                    json!(0),
                    json!(65536),
                    json!(-1),
                    json!(8080.5),
                    json!("8080"),
                ],
            ),
            (
                "expires_at",
                vec![
                    json!(NOW),
                    json!(NOW - 1),
                    json!(0),
                    json!(-1),
                    json!(1.5),
                    json!(MAX_EPOCH + 1),
                    json!("soon"),
                ],
            ),
            (
                "access",
                vec![json!("revoked"), json!("Unused"), json!(true), Value::Null],
            ),
        ] {
            let mut missing = service();
            missing.as_object_mut().unwrap().remove(field);
            bad.push(listing(vec![missing]));
            for value in values {
                let mut wrong = service();
                wrong[field] = value;
                bad.push(listing(vec![wrong]));
            }
        }
        for extra in ["token", "url", "owner", "name"] {
            let mut leaking = service();
            leaking[extra] = json!("private");
            bad.push(listing(vec![leaking]));
        }
        for reply in bad {
            assert_eq!(checked(reply.clone(), NOW), None, "{reply}");
        }
    }
}
