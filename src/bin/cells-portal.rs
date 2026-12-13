//! Personal portal with optional subject-bound fleet administration.
mod portal;

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    portal::serve().await
}
