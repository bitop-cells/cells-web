//! Opt-in member workspace live previews: bounded listing and one-shot PNG
//! open through the personal member credential. Rebuild every reply from typed
//! fields so that nothing else from the private API can reach a browser.
use super::*;
use base64::{Engine as _, engine::general_purpose::STANDARD};
use cells_web::{cell_id, hex_id};
use http_body_util::{BodyExt, LengthLimitError, Limited};
use serde::Serialize;
use std::time::{SystemTime, UNIX_EPOCH};

const VIEW: &str = "x-cells-view";
const MAX_PREVIEWS: usize = 256;
const MAX_AGE: u64 = 5;
const MAX_SKEW: u64 = 5;
const MAX_TTL: u64 = 60;
const JS_MAX_SAFE_INTEGER: u64 = (1 << 53) - 1;
// Same upper bound as the task grant (end of year 9999).
const MAX_EPOCH: u64 = 253_402_300_799;
const BLOCKED_PORT: u16 = 3128;
const MAX_OPEN_BODY: usize = 256;
const MAX_PNG_BYTES: usize = 256 * 1024;
const MAX_PNG_B64_LEN: usize = MAX_PNG_BYTES.div_ceil(3) * 4;
const PNG_SIGNATURE: [u8; 8] = [0x89, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A];
const PNG_WIDTH: u32 = 960;
const PNG_HEIGHT: u32 = 540;

const CRC32_TABLE: [u32; 256] = {
    let mut table = [0u32; 256];
    let mut i = 0;
    while i < 256 {
        let mut c = i as u32;
        let mut k = 0;
        while k < 8 {
            if c & 1 != 0 {
                c = 0xEDB8_8320 ^ (c >> 1);
            } else {
                c >>= 1;
            }
            k += 1;
        }
        table[i] = c;
        i += 1;
    }
    table
};

fn crc32(bytes: &[u8]) -> u32 {
    let mut crc = 0xFFFF_FFFF_u32;
    for &b in bytes {
        crc = CRC32_TABLE[((crc ^ u32::from(b)) & 0xFF) as usize] ^ (crc >> 8);
    }
    !crc
}

struct OpenRequest {
    preview_id: String,
}

// Reject positional arrays, duplicate keys, unknown fields and missing fields
// directly during JSON parsing.
impl<'de> Deserialize<'de> for OpenRequest {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct OpenVisitor;

        impl<'de> serde::de::Visitor<'de> for OpenVisitor {
            type Value = OpenRequest;

            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("a JSON object with only preview_id")
            }

            fn visit_map<A: serde::de::MapAccess<'de>>(
                self,
                mut map: A,
            ) -> Result<Self::Value, A::Error> {
                let mut preview_id: Option<String> = None;
                while let Some(key) = map.next_key::<String>()? {
                    if key != "preview_id" {
                        return Err(serde::de::Error::unknown_field(&key, &["preview_id"]));
                    }
                    if preview_id.is_some() {
                        return Err(serde::de::Error::duplicate_field("preview_id"));
                    }
                    preview_id = Some(map.next_value()?);
                }
                let preview_id =
                    preview_id.ok_or_else(|| serde::de::Error::missing_field("preview_id"))?;
                Ok(OpenRequest { preview_id })
            }
        }

        deserializer.deserialize_map(OpenVisitor)
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ListSnapshot {
    task_owner: String,
    observed_at: u64,
    previews: Vec<Preview>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct OpenSnapshot {
    task_owner: String,
    observed_at: u64,
    preview: Preview,
    png: String,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Preview {
    preview_id: String,
    agent: String,
    cell_id: String,
    generation: u64,
    port: u16,
    expires_at: u64,
}

#[derive(Serialize)]
struct PreviewList {
    observed_at: u64,
    previews: Vec<Preview>,
}

#[derive(Serialize)]
struct OpenedPreview {
    observed_at: u64,
    preview: Preview,
    png: String,
}

fn fresh_observed(observed: u64, now: u64) -> bool {
    observed > 0
        && observed <= now.saturating_add(MAX_SKEW)
        && now <= observed.saturating_add(MAX_AGE)
        && observed <= MAX_EPOCH
}

fn valid_preview(p: &Preview, owner: &str, observed: u64) -> bool {
    hex_id(&p.preview_id)
        && label(&p.agent)
        && p.agent != "operator"
        && p.agent != owner
        && cell_id(&p.cell_id)
        && (1..=JS_MAX_SAFE_INTEGER).contains(&p.generation)
        && p.port >= 1024
        && p.port != BLOCKED_PORT
        && p.expires_at
            .checked_sub(observed)
            .is_some_and(|ttl| (1..=MAX_TTL).contains(&ttl))
        && p.expires_at <= MAX_EPOCH
}

fn list_shape_ok(reply: &Value) -> bool {
    let Some(root) = reply.as_object() else {
        return false;
    };
    let Some(previews) = root.get("previews").and_then(Value::as_array) else {
        return false;
    };
    previews.iter().all(Value::is_object)
}

fn open_shape_ok(reply: &Value) -> bool {
    reply
        .as_object()
        .and_then(|root| root.get("preview"))
        .is_some_and(Value::is_object)
}

fn valid_png(bytes: &[u8]) -> bool {
    if bytes.len() > MAX_PNG_BYTES || !bytes.starts_with(&PNG_SIGNATURE) {
        return false;
    }
    let mut pos = PNG_SIGNATURE.len();
    let mut saw_ihdr = false;
    let mut idat_bytes = 0usize;
    let mut saw_iend = false;

    while pos < bytes.len() {
        let Some(header_end) = pos.checked_add(8) else {
            return false;
        };
        let Some(header) = bytes.get(pos..header_end) else {
            return false;
        };
        let len = u32::from_be_bytes([header[0], header[1], header[2], header[3]]) as usize;
        let kind = &header[4..8];
        let Some(data_end) = header_end.checked_add(len) else {
            return false;
        };
        let Some(chunk_end) = data_end.checked_add(4) else {
            return false;
        };
        if chunk_end > bytes.len() {
            return false;
        }
        let crc_bytes = &bytes[data_end..chunk_end];
        let expected_crc =
            u32::from_be_bytes([crc_bytes[0], crc_bytes[1], crc_bytes[2], crc_bytes[3]]);
        if crc32(&bytes[pos + 4..data_end]) != expected_crc {
            return false;
        }
        let data = &bytes[header_end..data_end];
        pos = chunk_end;

        if !saw_ihdr {
            if kind != b"IHDR" || data.len() != 13 {
                return false;
            }
            let width = u32::from_be_bytes([data[0], data[1], data[2], data[3]]);
            let height = u32::from_be_bytes([data[4], data[5], data[6], data[7]]);
            if width != PNG_WIDTH
                || height != PNG_HEIGHT
                || data[8] != 8
                || data[9] != 2
                || data[10] != 0
                || data[11] != 0
                || data[12] != 0
            {
                return false;
            }
            saw_ihdr = true;
            continue;
        }

        match kind {
            b"IDAT" => {
                idat_bytes = idat_bytes.saturating_add(data.len());
            }
            b"IEND" => {
                if !data.is_empty() || idat_bytes == 0 || pos != bytes.len() {
                    return false;
                }
                saw_iend = true;
                break;
            }
            _ => return false,
        }
    }

    saw_ihdr && idat_bytes > 0 && saw_iend && pos == bytes.len()
}

fn valid_png_b64(encoded: &str) -> bool {
    if encoded.is_empty() || encoded.len() > MAX_PNG_B64_LEN || !encoded.len().is_multiple_of(4) {
        return false;
    }
    let Ok(bytes) = STANDARD.decode(encoded) else {
        return false;
    };
    if bytes.len() > MAX_PNG_BYTES || STANDARD.encode(&bytes) != encoded {
        return false;
    }
    valid_png(&bytes)
}

/// `Err(FORBIDDEN)` for another owner, `Err(BAD_GATEWAY)` for anything else
/// that is not one complete, current preview listing.
pub(super) fn checked_list(reply: Value, owner: &str, now: u64) -> Result<Value, StatusCode> {
    if !list_shape_ok(&reply) {
        return Err(StatusCode::BAD_GATEWAY);
    }
    let mut snapshot: ListSnapshot =
        serde_json::from_value(reply).map_err(|_| StatusCode::BAD_GATEWAY)?;
    if snapshot.task_owner != owner {
        return Err(StatusCode::FORBIDDEN);
    }
    let observed = snapshot.observed_at;
    let mut cells = HashSet::new();
    let valid = fresh_observed(observed, now)
        && snapshot.previews.len() <= MAX_PREVIEWS
        && snapshot
            .previews
            .windows(2)
            .all(|w| w[0].preview_id < w[1].preview_id)
        && snapshot
            .previews
            .iter()
            .all(|p| valid_preview(p, owner, observed) && cells.insert(p.cell_id.as_str()));
    drop(cells);
    if !valid {
        return Err(StatusCode::BAD_GATEWAY);
    }
    // Validate the full snapshot first, then hide previews that expired in transit.
    snapshot.previews.retain(|p| p.expires_at > now);
    serde_json::to_value(PreviewList {
        observed_at: observed,
        previews: snapshot.previews,
    })
    .map_err(|_| StatusCode::BAD_GATEWAY)
}

/// `Err(FORBIDDEN)` for another owner, `Err(CONFLICT)` if a valid preview
/// expired in transit, `Err(BAD_GATEWAY)` for any malformed or mismatched reply.
fn checked_open(
    reply: Value,
    owner: &str,
    requested_id: &str,
    now: u64,
) -> Result<Value, StatusCode> {
    if !open_shape_ok(&reply) {
        return Err(StatusCode::BAD_GATEWAY);
    }
    let snapshot: OpenSnapshot =
        serde_json::from_value(reply).map_err(|_| StatusCode::BAD_GATEWAY)?;
    if snapshot.task_owner != owner {
        return Err(StatusCode::FORBIDDEN);
    }
    let observed = snapshot.observed_at;
    if !fresh_observed(observed, now)
        || snapshot.preview.preview_id != requested_id
        || !valid_preview(&snapshot.preview, owner, observed)
        || !valid_png_b64(&snapshot.png)
    {
        return Err(StatusCode::BAD_GATEWAY);
    }
    if snapshot.preview.expires_at <= now {
        return Err(StatusCode::CONFLICT);
    }
    serde_json::to_value(OpenedPreview {
        observed_at: observed,
        preview: snapshot.preview,
        png: snapshot.png,
    })
    .map_err(|_| StatusCode::BAD_GATEWAY)
}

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

async fn open_inner(app: Shared, h: HeaderMap, body: axum::body::Body) -> Reply {
    match single(&h, VIEW) {
        Some("previews") => {}
        None if !h.contains_key(VIEW) => return Err(StatusCode::METHOD_NOT_ALLOWED),
        Some("streams") => return Err(StatusCode::METHOD_NOT_ALLOWED),
        _ => return Err(StatusCode::BAD_REQUEST),
    }
    let member = app.sessions.lock().unwrap().bound(&h)?.member.clone();
    if !is_json_content_type(&h) {
        return Err(StatusCode::UNSUPPORTED_MEDIA_TYPE);
    }
    if h.contains_key("content-length") {
        let Some(len) = single(&h, "content-length").and_then(|v| v.parse::<usize>().ok()) else {
            return Err(StatusCode::BAD_REQUEST);
        };
        if len > MAX_OPEN_BODY {
            return Err(StatusCode::PAYLOAD_TOO_LARGE);
        }
    }
    let bytes = tokio::time::timeout(
        Duration::from_secs(2),
        Limited::new(body, MAX_OPEN_BODY).collect(),
    )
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
    let req: OpenRequest = serde_json::from_slice(&bytes).map_err(|_| StatusCode::BAD_REQUEST)?;
    if !hex_id(&req.preview_id) {
        return Err(StatusCode::BAD_REQUEST);
    }
    // A partial request must not retain the authority of a logged-out
    // session. Fence the single-use action as well as its response.
    let still_bound = || {
        app.sessions
            .lock()
            .unwrap()
            .bound(&h)
            .is_ok_and(|s| Arc::ptr_eq(&s.member, &member))
    };
    if !still_bound() {
        return Err(StatusCode::UNAUTHORIZED);
    }
    let reply =
        member
            .tasks
            .open_preview(&req.preview_id)
            .await
            .map_err(|status| match status {
                StatusCode::CONFLICT | StatusCode::GONE | StatusCode::NOT_FOUND => {
                    StatusCode::CONFLICT
                }
                StatusCode::FORBIDDEN | StatusCode::UNAUTHORIZED => StatusCode::SERVICE_UNAVAILABLE,
                StatusCode::SERVICE_UNAVAILABLE | StatusCode::GATEWAY_TIMEOUT => status,
                _ => StatusCode::BAD_GATEWAY,
            })?;
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|_| StatusCode::BAD_GATEWAY)?
        .as_secs();
    let opened = checked_open(reply, &member.principal, &req.preview_id, now)?;
    // The session may have expired or been logged out while the open was in flight.
    if !still_bound() {
        return Err(StatusCode::UNAUTHORIZED);
    }
    Ok(Json(opened))
}

pub(super) async fn open(
    State(app): State<Shared>,
    h: HeaderMap,
    body: axum::body::Body,
) -> Response {
    let result = open_inner(app, h, body).await;
    ([("vary", VIEW)], result).into_response()
}

#[cfg(test)]
fn test_png_chunk(kind: &[u8; 4], data: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(12 + data.len());
    out.extend_from_slice(&(data.len() as u32).to_be_bytes());
    out.extend_from_slice(kind);
    out.extend_from_slice(data);
    let crc = crc32(&out[4..]);
    out.extend_from_slice(&crc.to_be_bytes());
    out
}

#[cfg(test)]
fn test_png_bytes(idat: &[u8]) -> Vec<u8> {
    let mut png = PNG_SIGNATURE.to_vec();
    let mut ihdr = Vec::with_capacity(13);
    ihdr.extend_from_slice(&PNG_WIDTH.to_be_bytes());
    ihdr.extend_from_slice(&PNG_HEIGHT.to_be_bytes());
    ihdr.extend_from_slice(&[8, 2, 0, 0, 0]);
    png.extend_from_slice(&test_png_chunk(b"IHDR", &ihdr));
    png.extend_from_slice(&test_png_chunk(b"IDAT", idat));
    png.extend_from_slice(&test_png_chunk(b"IEND", &[]));
    png
}

#[cfg(test)]
pub(super) fn test_png_b64() -> String {
    STANDARD.encode(test_png_bytes(&[
        0x78, 0x9c, 0x03, 0x00, 0x00, 0x00, 0x00, 0x01,
    ]))
}

#[cfg(test)]
mod tests {
    use super::*;

    const NOW: u64 = 1_800_000_000;

    fn preview_id(n: usize) -> String {
        format!("{n:032x}")
    }

    fn cid(n: usize) -> String {
        format!("c-{n:032x}")
    }

    fn preview(n: usize, owner: &str, observed_at: u64) -> Value {
        json!({
            "preview_id": preview_id(n),
            "agent": format!("{owner}-agent"),
            "cell_id": cid(n),
            "generation": 1,
            "port": 8080,
            "expires_at": observed_at + 30,
        })
    }

    fn list_reply(owner: &str, observed_at: u64, previews: Vec<Value>) -> Value {
        json!({
            "task_owner": owner,
            "observed_at": observed_at,
            "previews": previews,
        })
    }

    fn open_reply(owner: &str, observed_at: u64, item: Value, png: String) -> Value {
        json!({
            "task_owner": owner,
            "observed_at": observed_at,
            "preview": item,
            "png": png,
        })
    }

    fn stripped(mut reply: Value) -> Value {
        reply.as_object_mut().unwrap().remove("task_owner").unwrap();
        reply
    }

    #[test]
    fn crc32_matches_known_iend_vector() {
        assert_eq!(crc32(b"IEND"), 0xAE42_6082);
    }

    #[test]
    fn open_request_parses_only_strict_single_preview_id_object() {
        let id = preview_id(1);
        let ok = format!(r#"{{"preview_id":"{id}"}}"#);
        let parsed: OpenRequest = serde_json::from_slice(ok.as_bytes()).unwrap();
        assert_eq!(parsed.preview_id, id);
        assert!(hex_id(&parsed.preview_id));

        for bad in [
            format!(r#"{{"preview_id":"{id}","preview_id":"{id}"}}"#),
            format!(r#"{{"preview_id":"{id}","extra":1}}"#),
            format!(r#"["{id}"]"#),
            "{}".into(),
            "null".into(),
            r#"{"preview_id":123}"#.into(),
            r#"{"preview_id":null}"#.into(),
            format!(r#"{{"preview_id":"{id}"}} trailing"#),
        ] {
            assert!(
                serde_json::from_slice::<OpenRequest>(bad.as_bytes()).is_err(),
                "{bad}"
            );
        }
    }

    #[test]
    fn list_strips_owner_checks_bounds_and_hides_expired_in_transit() {
        let empty = list_reply("alice", NOW, vec![]);
        assert_eq!(
            checked_list(empty, "alice", NOW),
            Ok(json!({"observed_at": NOW, "previews": []}))
        );

        let mut p1 = preview(1, "alice", NOW);
        p1["port"] = json!(1024);
        p1["generation"] = json!(1);
        p1["expires_at"] = json!(NOW + 1);
        let mut p2 = preview(2, "alice", NOW);
        p2["port"] = json!(65535);
        p2["generation"] = json!(JS_MAX_SAFE_INTEGER);
        p2["expires_at"] = json!(NOW + MAX_TTL);
        let reply = list_reply("alice", NOW, vec![p1, p2]);
        assert_eq!(
            checked_list(reply.clone(), "alice", NOW),
            Ok(stripped(reply))
        );

        // Clock skew +/- 5s.
        let skew_past = list_reply(
            "alice",
            NOW - MAX_SKEW,
            vec![preview(1, "alice", NOW - MAX_SKEW)],
        );
        assert_eq!(
            checked_list(skew_past.clone(), "alice", NOW),
            Ok(stripped(skew_past))
        );
        let skew_future = list_reply(
            "alice",
            NOW + MAX_SKEW,
            vec![preview(1, "alice", NOW + MAX_SKEW)],
        );
        assert_eq!(
            checked_list(skew_future.clone(), "alice", NOW),
            Ok(stripped(skew_future))
        );

        // Max cardinality 256 sorted ascending.
        let full = list_reply(
            "alice",
            NOW,
            (0..MAX_PREVIEWS)
                .map(|i| preview(i, "alice", NOW))
                .collect(),
        );
        assert_eq!(checked_list(full.clone(), "alice", NOW), Ok(stripped(full)));

        // Valid previews expiring in transit are hidden after validating all rows.
        let observed = NOW - 3;
        let mut expired = preview(1, "alice", observed);
        expired["expires_at"] = json!(NOW);
        let mut live = preview(2, "alice", observed);
        live["expires_at"] = json!(NOW + 1);
        let in_transit = list_reply("alice", observed, vec![expired, live.clone()]);
        assert_eq!(
            checked_list(in_transit, "alice", NOW),
            Ok(json!({"observed_at": observed, "previews": [live]}))
        );

        // Invalid row that would be hidden in transit still fails the whole list.
        let mut bad_expired = preview(1, "alice", observed);
        bad_expired["expires_at"] = json!(NOW);
        bad_expired["port"] = json!(BLOCKED_PORT);
        assert_eq!(
            checked_list(
                list_reply("alice", observed, vec![bad_expired]),
                "alice",
                NOW
            ),
            Err(StatusCode::BAD_GATEWAY)
        );
    }

    #[test]
    fn list_rejects_wrong_owner_malformed_unsorted_and_duplicate_cells() {
        for owner in ["bob", "Alice", "", "alice-agent"] {
            let reply = list_reply(owner, NOW, vec![preview(1, "alice", NOW)]);
            assert_eq!(
                checked_list(reply, "alice", NOW),
                Err(StatusCode::FORBIDDEN),
                "{owner}"
            );
        }

        let mut dup_cell = preview(2, "alice", NOW);
        dup_cell["cell_id"] = json!(cid(1));
        let mut bad_port_3128 = preview(1, "alice", NOW);
        bad_port_3128["port"] = json!(3128);
        let mut bad_port_low = preview(1, "alice", NOW);
        bad_port_low["port"] = json!(1023);
        let mut owner_agent = preview(1, "alice", NOW);
        owner_agent["agent"] = json!("alice");
        let mut operator_agent = preview(1, "alice", NOW);
        operator_agent["agent"] = json!("operator");
        let mut bad_gen_zero = preview(1, "alice", NOW);
        bad_gen_zero["generation"] = json!(0);
        let mut bad_gen_hi = preview(1, "alice", NOW);
        bad_gen_hi["generation"] = json!(JS_MAX_SAFE_INTEGER + 1);
        let mut bad_exp_zero = preview(1, "alice", NOW);
        bad_exp_zero["expires_at"] = json!(NOW);
        let mut bad_exp_hi = preview(1, "alice", NOW);
        bad_exp_hi["expires_at"] = json!(NOW + MAX_TTL + 1);
        let mut extra = preview(1, "alice", NOW);
        extra["host"] = json!("worker");

        let too_many = list_reply(
            "alice",
            NOW,
            (0..=MAX_PREVIEWS)
                .map(|i| preview(i, "alice", NOW))
                .collect(),
        );
        let bad_replies = [
            Value::Null,
            json!(["alice", NOW, []]),
            list_reply(
                "alice",
                NOW,
                vec![json!([
                    preview_id(1),
                    "alice-agent",
                    cid(1),
                    1,
                    8080,
                    NOW + 10
                ])],
            ),
            list_reply("alice", NOW - MAX_AGE - 1, vec![]),
            list_reply("alice", NOW + MAX_SKEW + 1, vec![]),
            list_reply(
                "alice",
                NOW,
                vec![preview(2, "alice", NOW), preview(1, "alice", NOW)],
            ),
            list_reply(
                "alice",
                NOW,
                vec![preview(1, "alice", NOW), preview(1, "alice", NOW)],
            ),
            list_reply("alice", NOW, vec![preview(1, "alice", NOW), dup_cell]),
            list_reply("alice", NOW, vec![bad_port_3128]),
            list_reply("alice", NOW, vec![bad_port_low]),
            list_reply("alice", NOW, vec![owner_agent]),
            list_reply("alice", NOW, vec![operator_agent]),
            list_reply("alice", NOW, vec![bad_gen_zero]),
            list_reply("alice", NOW, vec![bad_gen_hi]),
            list_reply("alice", NOW, vec![bad_exp_zero]),
            list_reply("alice", NOW, vec![bad_exp_hi]),
            list_reply("alice", NOW, vec![extra]),
            too_many,
        ];
        for reply in bad_replies {
            assert_eq!(
                checked_list(reply.clone(), "alice", NOW),
                Err(StatusCode::BAD_GATEWAY),
                "{reply}"
            );
        }
    }

    #[test]
    fn open_validates_id_owner_expiry_and_strict_png() {
        let id = preview_id(1);
        let png = test_png_b64();
        let reply = open_reply("alice", NOW, preview(1, "alice", NOW), png.clone());
        assert_eq!(
            checked_open(reply.clone(), "alice", &id, NOW),
            Ok(stripped(reply))
        );

        // Wrong owner fails with 403.
        let wrong_owner = open_reply("bob", NOW, preview(1, "bob", NOW), png.clone());
        assert_eq!(
            checked_open(wrong_owner, "alice", &id, NOW),
            Err(StatusCode::FORBIDDEN)
        );

        // Requested ID mismatch fails with 502.
        let mismatched = open_reply("alice", NOW, preview(2, "alice", NOW), png.clone());
        assert_eq!(
            checked_open(mismatched, "alice", &id, NOW),
            Err(StatusCode::BAD_GATEWAY)
        );

        // Valid preview that expired in transit is denied on POST.
        let observed = NOW - 3;
        let mut expired = preview(1, "alice", observed);
        expired["expires_at"] = json!(NOW);
        let expired_reply = open_reply("alice", observed, expired, png.clone());
        assert_eq!(
            checked_open(expired_reply, "alice", &id, NOW),
            Err(StatusCode::CONFLICT)
        );

        // Exact 256 KiB decoded PNG passes; 256 KiB + 1 byte fails.
        let overhead = test_png_bytes(&[]).len();
        let max_idat = vec![0u8; MAX_PNG_BYTES - overhead];
        let max_png = STANDARD.encode(test_png_bytes(&max_idat));
        assert!(valid_png_b64(&max_png));
        let over_idat = vec![0u8; MAX_PNG_BYTES - overhead + 1];
        let over_png = STANDARD.encode(test_png_bytes(&over_idat));
        assert!(!valid_png_b64(&over_png));

        // Multiple IDAT chunks are allowed.
        let mut multi_idat = PNG_SIGNATURE.to_vec();
        let mut ihdr = Vec::new();
        ihdr.extend_from_slice(&PNG_WIDTH.to_be_bytes());
        ihdr.extend_from_slice(&PNG_HEIGHT.to_be_bytes());
        ihdr.extend_from_slice(&[8, 2, 0, 0, 0]);
        multi_idat.extend_from_slice(&test_png_chunk(b"IHDR", &ihdr));
        multi_idat.extend_from_slice(&test_png_chunk(b"IDAT", &[1, 2, 3]));
        multi_idat.extend_from_slice(&test_png_chunk(b"IDAT", &[4, 5, 6]));
        multi_idat.extend_from_slice(&test_png_chunk(b"IEND", &[]));
        assert!(valid_png_b64(&STANDARD.encode(&multi_idat)));

        // Non-canonical base64 cases: unpadded, whitespace, URL-safe, non-zero trailing bits.
        let one_pad_png = test_png_bytes(&[0xFB, 0xFF, 0xFE, 0x01, 0x02]);
        assert_eq!(one_pad_png.len() % 3, 2);
        let canon = STANDARD.encode(&one_pad_png);
        assert!(canon.ends_with('='));
        assert!(!canon.ends_with("=="));
        assert!(canon.contains('+') || canon.contains('/'));
        assert!(valid_png_b64(&canon));
        let unpadded = canon.trim_end_matches('=').to_owned();
        assert!(!valid_png_b64(&unpadded));
        let with_nl = format!("{canon}\n");
        assert!(!valid_png_b64(&with_nl));
        let url_safe = canon.replace('+', "-").replace('/', "_");
        assert_ne!(url_safe, canon);
        assert!(!valid_png_b64(&url_safe));
        // Flip the lowest unused padding bit in the character before '=' (IEND CRC ends in 0x82 -> 'I').
        let mut non_canon = canon.into_bytes();
        let idx = non_canon.len() - 2;
        assert_eq!(non_canon[idx], b'I');
        non_canon[idx] = b'J';
        let non_canon = String::from_utf8(non_canon).unwrap();
        assert!(!valid_png_b64(&non_canon));

        // Malformed PNG structural cases.
        let base_png = test_png_bytes(&[1, 2, 3]);
        let mut bad_sig = base_png.clone();
        bad_sig[0] = 0x00;
        let mut bad_crc = base_png.clone();
        *bad_crc.last_mut().unwrap() ^= 1;
        let mut trailing = base_png.clone();
        trailing.push(0);

        let build_ihdr = |w: u32, h: u32, tail: &[u8]| {
            let mut d = Vec::new();
            d.extend_from_slice(&w.to_be_bytes());
            d.extend_from_slice(&h.to_be_bytes());
            d.extend_from_slice(tail);
            let mut p = PNG_SIGNATURE.to_vec();
            p.extend_from_slice(&test_png_chunk(b"IHDR", &d));
            p.extend_from_slice(&test_png_chunk(b"IDAT", &[1, 2, 3]));
            p.extend_from_slice(&test_png_chunk(b"IEND", &[]));
            p
        };

        let mut ancillary = PNG_SIGNATURE.to_vec();
        ancillary.extend_from_slice(&test_png_chunk(b"IHDR", &ihdr));
        ancillary.extend_from_slice(&test_png_chunk(b"tEXt", b"k\0v"));
        ancillary.extend_from_slice(&test_png_chunk(b"IDAT", &[1, 2, 3]));
        ancillary.extend_from_slice(&test_png_chunk(b"IEND", &[]));

        let mut no_idat = PNG_SIGNATURE.to_vec();
        no_idat.extend_from_slice(&test_png_chunk(b"IHDR", &ihdr));
        no_idat.extend_from_slice(&test_png_chunk(b"IEND", &[]));

        let mut non_empty_iend = PNG_SIGNATURE.to_vec();
        non_empty_iend.extend_from_slice(&test_png_chunk(b"IHDR", &ihdr));
        non_empty_iend.extend_from_slice(&test_png_chunk(b"IDAT", &[1, 2, 3]));
        non_empty_iend.extend_from_slice(&test_png_chunk(b"IEND", &[0]));

        let mut missing_iend = PNG_SIGNATURE.to_vec();
        missing_iend.extend_from_slice(&test_png_chunk(b"IHDR", &ihdr));
        missing_iend.extend_from_slice(&test_png_chunk(b"IDAT", &[1, 2, 3]));

        for bad in [
            bad_sig,
            bad_crc,
            trailing,
            build_ihdr(961, 540, &[8, 2, 0, 0, 0]),
            build_ihdr(960, 541, &[8, 2, 0, 0, 0]),
            build_ihdr(960, 540, &[16, 2, 0, 0, 0]),
            build_ihdr(960, 540, &[8, 6, 0, 0, 0]),
            build_ihdr(960, 540, &[8, 2, 1, 0, 0]),
            build_ihdr(960, 540, &[8, 2, 0, 1, 0]),
            build_ihdr(960, 540, &[8, 2, 0, 0, 1]),
            build_ihdr(960, 540, &[8, 2, 0, 0]),
            ancillary,
            no_idat,
            test_png_bytes(&[]),
            non_empty_iend,
            missing_iend,
        ] {
            let b64 = STANDARD.encode(&bad);
            assert!(
                !valid_png_b64(&b64),
                "unexpectedly accepted PNG of len {}",
                bad.len()
            );
            let reply = open_reply("alice", NOW, preview(1, "alice", NOW), b64);
            assert_eq!(
                checked_open(reply, "alice", &id, NOW),
                Err(StatusCode::BAD_GATEWAY)
            );
        }

        // Positional preview array and extra fields fail.
        for bad_reply in [
            json!(["alice", NOW, preview(1, "alice", NOW), png]),
            json!({
                "task_owner": "alice",
                "observed_at": NOW,
                "preview": [id, "alice-agent", cid(1), 1, 8080, NOW + 30],
                "png": png,
            }),
            json!({
                "task_owner": "alice",
                "observed_at": NOW,
                "preview": preview(1, "alice", NOW),
                "png": png,
                "extra": true,
            }),
        ] {
            assert_eq!(
                checked_open(bad_reply, "alice", &id, NOW),
                Err(StatusCode::BAD_GATEWAY)
            );
        }
    }
}
