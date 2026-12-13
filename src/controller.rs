use cells_core::api_client::NAME;
pub use cells_core::api_client::Remote;
use http_body_util::Full;
use hyper::{Request, StatusCode, body::Bytes};
use serde_json::Value;

#[async_trait::async_trait]
pub trait Controller: Send + Sync {
    async fn send(&self, req: Request<Full<Bytes>>, seconds: u64) -> Result<Value, StatusCode>;
    async fn get(&self, path: &str) -> Result<Value, StatusCode> {
        let req = Request::get(format!("/v1/{path}"))
            .header("host", NAME)
            .body(Full::new(Bytes::new()))
            .map_err(|_| StatusCode::BAD_REQUEST)?;
        self.send(req, 15).await
    }

    async fn mutate(
        &self,
        action: &crate::actions::Dispatch,
        key: &str,
    ) -> Result<Value, StatusCode> {
        let req = Request::builder()
            .method(action.method.clone())
            .uri(format!("/v1/{}", action.path))
            .header("host", NAME)
            .header("idempotency-key", key)
            .header("content-type", "application/json")
            .body(Full::new(Bytes::from(action.body.to_string())))
            .map_err(|_| StatusCode::BAD_REQUEST)?;
        self.send(req, 115).await
    }
}

#[async_trait::async_trait]
impl Controller for Remote {
    async fn send(&self, req: Request<Full<Bytes>>, seconds: u64) -> Result<Value, StatusCode> {
        Remote::send(self, req, seconds).await
    }
}
