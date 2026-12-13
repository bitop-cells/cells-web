//! Dedicated personal portal. No local console routes, manager state or operator keys.
mod portal;

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    portal::serve().await
}
