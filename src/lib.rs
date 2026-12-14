//! Shared, bounded fleet operations. Each transport authenticates its own sessions.
pub mod actions;
pub mod controller;
pub mod services;

pub fn hex_id(s: &str) -> bool {
    s.len() == 32
        && s.bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
}
pub fn cell_id(id: &str) -> bool {
    id.strip_prefix("c-").is_some_and(hex_id)
}

pub fn manager_identity(me: &serde_json::Value, name: &str) -> bool {
    cells_core::compute::label(name)
        && name != "operator"
        && me["principal"] == name
        && me["role"] == "manager"
        && me["kind"] == "user"
        && matches!(me["max_cells"].as_u64(), Some(1..=8))
}
