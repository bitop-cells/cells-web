use axum::http::StatusCode;
use http_body_util::{BodyExt, Full, Limited};
use hyper::{Request, body::Bytes, client::conn::http1};
use hyper_util::rt::TokioIo;
use serde_json::Value;
use std::{
    collections::BTreeMap,
    env, fs,
    net::SocketAddr,
    path::PathBuf,
    sync::{Arc, Mutex},
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use tokio::{net::TcpStream, sync::Semaphore, time::timeout};
use tokio_rustls::{
    TlsConnector,
    rustls::{
        self, ClientConfig, RootCertStore,
        crypto::aws_lc_rs,
        pki_types::{CertificateDer, PrivatePkcs8KeyDer},
    },
};

// Reuse only the client configuration. Each request still performs a full
// handshake and validates the peer against the current public pin calendar.
struct Identity {
    root: Vec<u8>,
    leaf: Vec<u8>,
    config: Arc<ClientConfig>,
}
struct Credentials {
    key: PrivatePkcs8KeyDer<'static>,
    cached: Mutex<Option<Identity>>,
}

pub struct Remote {
    dir: PathBuf,
    target: SocketAddr,
    credentials: Arc<Credentials>,
    slots: Semaphore,
}

type Error = Box<dyn std::error::Error + Send + Sync>;
const NAME: &str = "controller.cells.internal";

impl Remote {
    pub fn load(dir: PathBuf) -> Self {
        Self {
            // A credential directory swap must never change the authenticated user.
            credentials: Arc::new(Credentials {
                key: PrivatePkcs8KeyDer::from(
                    fs::read(dir.join("key.der")).expect("read client key"),
                ),
                cached: Mutex::new(None),
            }),
            dir,
            target: env::var("CELLS_API_ADDRESS")
                .expect("set CELLS_API_ADDRESS")
                .parse()
                .expect("use IP:port"),
            slots: Semaphore::new(3),
        }
    }
    fn config(
        dir: &std::path::Path,
        credentials: &Credentials,
    ) -> Result<Arc<ClientConfig>, Error> {
        let root = fs::read(dir.join("ca.der"))?;
        let mut calendar: BTreeMap<String, Vec<(u64, Vec<u8>)>> =
            serde_json::from_slice(&fs::read(dir.join("rotation.json"))?)?;
        let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs();
        let leaf = calendar
            .remove("cert")
            .ok_or("no client calendar")?
            .into_iter()
            .rev()
            .find(|e| e.0 <= now)
            .map(|e| Ok(e.1))
            .unwrap_or_else(|| fs::read(dir.join("cert.der")))?;
        let mut cached = credentials
            .cached
            .lock()
            .map_err(|_| "client config unavailable")?;
        if let Some(id) = cached.as_ref()
            && id.root == root
            && id.leaf == leaf
        {
            return Ok(id.config.clone());
        }
        let mut provider = aws_lc_rs::default_provider();
        provider.kx_groups = vec![aws_lc_rs::kx_group::X25519MLKEM768];
        let mut roots = RootCertStore::empty();
        roots.add(CertificateDer::from(root.clone()))?;
        let mut cfg = ClientConfig::builder_with_provider(Arc::new(provider))
            .with_protocol_versions(&[&rustls::version::TLS13])?
            .with_root_certificates(roots)
            .with_client_auth_cert(
                vec![CertificateDer::from(leaf.clone())],
                credentials.key.clone_key().into(),
            )?;
        cfg.resumption = rustls::client::Resumption::disabled();
        cfg.alpn_protocols = vec![b"http/1.1".to_vec()];
        let config = Arc::new(cfg);
        *cached = Some(Identity {
            root,
            leaf,
            config: config.clone(),
        });
        Ok(config)
    }
    async fn request(&self, req: Request<Full<Bytes>>) -> Result<Result<Value, StatusCode>, Error> {
        let dir = self.dir.clone();
        let credentials = self.credentials.clone();
        let config =
            tokio::task::spawn_blocking(move || Self::config(&dir, &credentials)).await??;
        let tls = TlsConnector::from(config)
            .connect(NAME.try_into()?, TcpStream::connect(self.target).await?)
            .await?;
        let peer = tls.get_ref().1;
        let leaf = peer
            .peer_certificates()
            .and_then(|p| p.first())
            .ok_or("no leaf")?;
        let dir = self.dir.clone();
        let leaf = leaf.clone();
        if peer.alpn_protocol() != Some(b"http/1.1")
            || !tokio::task::spawn_blocking(move || {
                cells_core::link::pinned(
                    &dir,
                    "server",
                    &fs::read(dir.join("server.der"))?,
                    leaf.as_ref(),
                )
            })
            .await??
        {
            return Err("controller identity mismatch".into());
        }
        let (mut sender, connection) = http1::handshake(TokioIo::new(tls)).await?;
        let read = async {
            let resp = sender.send_request(req).await?;
            if !resp.status().is_success() {
                return Ok::<_, Error>(Err(resp.status()));
            }
            let bytes = Limited::new(resp.into_body(), 1 << 20)
                .collect()
                .await?
                .to_bytes();
            Ok(Ok(serde_json::from_slice(&bytes)?))
        };
        tokio::pin!(read);
        tokio::select! {biased; result=&mut read=>result, result=connection=>{result?;read.await}}
    }
}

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
        // Manager submissions already hold the single dispatch permit.
        let _slot = if req.method() == hyper::Method::GET {
            Some(
                timeout(Duration::from_secs(2), self.slots.acquire())
                    .await
                    .map_err(|_| StatusCode::SERVICE_UNAVAILABLE)?
                    .map_err(|_| StatusCode::SERVICE_UNAVAILABLE)?,
            )
        } else {
            None
        };
        timeout(Duration::from_secs(seconds), self.request(req))
            .await
            .map_err(|_| StatusCode::GATEWAY_TIMEOUT)?
            .map_err(|_| StatusCode::BAD_GATEWAY)?
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cached_config_never_masks_calendar_or_issuer_changes() {
        // Synthetic cache entry. No certificates, sockets or real signing keys needed.
        let dir = tempfile::tempdir().unwrap();
        let config = Arc::new(
            ClientConfig::builder_with_provider(Arc::new(aws_lc_rs::default_provider()))
                .with_protocol_versions(&[&rustls::version::TLS13])
                .unwrap()
                .with_root_certificates(RootCertStore::empty())
                .with_no_client_auth(),
        );
        let credentials = Credentials {
            key: PrivatePkcs8KeyDer::from(Vec::new()),
            cached: Mutex::new(Some(Identity {
                root: vec![1],
                leaf: vec![2],
                config: config.clone(),
            })),
        };
        let root = dir.path().join("ca.der");
        let calendar = dir.path().join("rotation.json");
        fs::write(&root, [1]).unwrap();
        fs::write(dir.path().join("cert.der"), [2]).unwrap();
        fs::write(&calendar, br#"{"cert":[[9999999999,[3]]]}"#).unwrap();
        assert!(Arc::ptr_eq(
            &config,
            &Remote::config(dir.path(), &credentials).unwrap()
        ));
        fs::write(&calendar, br#"{"cert":[[1,[3]]]}"#).unwrap();
        assert!(Remote::config(dir.path(), &credentials).is_err());
        fs::write(&calendar, br#"{"cert":[[1,[2]]]}"#).unwrap();
        fs::write(&root, [4]).unwrap();
        assert!(Remote::config(dir.path(), &credentials).is_err());
        fs::write(&root, [1]).unwrap();
        fs::write(&calendar, b"invalid").unwrap();
        assert!(Remote::config(dir.path(), &credentials).is_err());
    }
}
