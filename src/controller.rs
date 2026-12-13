use axum::http::StatusCode;
use http_body_util::{BodyExt, Empty, Limited};
use hyper::{Request, body::Bytes, client::conn::http1};
use hyper_util::rt::TokioIo;
use serde_json::Value;
use std::{
    collections::BTreeMap,
    env, fs,
    net::SocketAddr,
    path::PathBuf,
    sync::Arc,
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

pub struct Controller {
    dir: PathBuf,
    target: SocketAddr,
    slots: Semaphore,
}

type Error = Box<dyn std::error::Error + Send + Sync>;
const NAME: &str = "controller.cells.internal";

impl Controller {
    pub fn load() -> Self {
        Self {
            dir: env::var_os("CELLS_VIEWER_DIR")
                .expect("set CELLS_VIEWER_DIR")
                .into(),
            target: env::var("CELLS_API_ADDRESS")
                .expect("set CELLS_API_ADDRESS")
                .parse()
                .expect("use IP:port"),
            slots: Semaphore::new(3),
        }
    }
    pub async fn get(&self, path: &str) -> Result<Value, StatusCode> {
        let _slot = self
            .slots
            .try_acquire()
            .map_err(|_| StatusCode::TOO_MANY_REQUESTS)?;
        timeout(Duration::from_secs(15), self.request(path))
            .await
            .map_err(|_| StatusCode::GATEWAY_TIMEOUT)?
            .map_err(|_| StatusCode::BAD_GATEWAY)
    }
    // Re-read the public activation calendar at every handshake, including the server pin.
    fn config(&self) -> Result<ClientConfig, Error> {
        let mut provider = aws_lc_rs::default_provider();
        provider.kx_groups = vec![aws_lc_rs::kx_group::X25519MLKEM768];
        let mut roots = RootCertStore::empty();
        roots.add(CertificateDer::from(fs::read(self.dir.join("ca.der"))?))?;
        let mut calendar: BTreeMap<String, Vec<(u64, Vec<u8>)>> =
            serde_json::from_slice(&fs::read(self.dir.join("rotation.json"))?)?;
        let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs();
        let leaf = calendar
            .remove("cert")
            .ok_or("no client calendar")?
            .into_iter()
            .rev()
            .find(|e| e.0 <= now)
            .map(|e| Ok(e.1))
            .unwrap_or_else(|| fs::read(self.dir.join("cert.der")))?;
        let key = PrivatePkcs8KeyDer::from(fs::read(self.dir.join("key.der"))?);
        let mut cfg = ClientConfig::builder_with_provider(Arc::new(provider))
            .with_protocol_versions(&[&rustls::version::TLS13])?
            .with_root_certificates(roots)
            .with_client_auth_cert(vec![CertificateDer::from(leaf)], key.into())?;
        cfg.resumption = rustls::client::Resumption::disabled();
        cfg.alpn_protocols = vec![b"http/1.1".to_vec()];
        Ok(cfg)
    }
    async fn request(&self, path: &str) -> Result<Value, Error> {
        let tls = TlsConnector::from(Arc::new(self.config()?))
            .connect(NAME.try_into()?, TcpStream::connect(self.target).await?)
            .await?;
        let peer = tls.get_ref().1;
        let leaf = peer
            .peer_certificates()
            .and_then(|p| p.first())
            .ok_or("no leaf")?;
        if peer.alpn_protocol() != Some(b"http/1.1")
            || !cells_core::link::pinned(
                &self.dir,
                "server",
                &fs::read(self.dir.join("server.der"))?,
                leaf.as_ref(),
            )?
        {
            return Err("controller identity mismatch".into());
        }
        let (mut sender, connection) = http1::handshake(TokioIo::new(tls)).await?;
        let read = async {
            let req = Request::get(format!("/v1/{path}"))
                .header("host", NAME)
                .body(Empty::<Bytes>::new())?;
            let resp = sender.send_request(req).await?;
            if !resp.status().is_success() {
                return Err::<Value, Error>("controller rejected request".into());
            }
            let bytes = Limited::new(resp.into_body(), 1 << 20)
                .collect()
                .await?
                .to_bytes();
            Ok(serde_json::from_slice(&bytes)?)
        };
        tokio::pin!(read);
        tokio::select! {biased; result=&mut read=>result, result=connection=>{result?;read.await}}
    }
}
