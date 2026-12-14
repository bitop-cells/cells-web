//! OpenID Connect authorization code flow with S256 PKCE. Accept group membership only from
//! the verified ID token, never from the ingress or the browser.
use openidconnect::{
    AccessTokenHash, AdditionalClaims, AuthorizationCode, Client, ClientId, ClientSecret,
    CsrfToken, EmptyExtraTokenFields, EndpointMaybeSet, EndpointNotSet, EndpointSet, HttpRequest,
    HttpResponse, IdTokenFields, IssuerUrl, Nonce, OAuth2TokenResponse, PkceCodeChallenge,
    PkceCodeVerifier, RedirectUrl, Scope, StandardErrorResponse, StandardTokenResponse,
    TokenResponse, core::*, reqwest, url::Url,
};
use serde::{Deserialize, Serialize};
use std::{
    io,
    sync::Arc,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

const ALGORITHM: CoreJwsSigningAlgorithm = CoreJwsSigningAlgorithm::RsaSsaPkcs1V15Sha256;

#[derive(Debug, Clone, Deserialize, Serialize)]
pub(super) struct Membership {
    #[serde(default)]
    pub groups: Vec<String>,
}
impl AdditionalClaims for Membership {}

// Keep the group claim typed during signature and nonce verification.
type Token = StandardTokenResponse<
    IdTokenFields<
        Membership,
        EmptyExtraTokenFields,
        CoreGenderClaim,
        CoreJweContentEncryptionAlgorithm,
        CoreJwsSigningAlgorithm,
    >,
    CoreTokenType,
>;
type OidcClient = Client<
    Membership,
    CoreAuthDisplay,
    CoreGenderClaim,
    CoreJweContentEncryptionAlgorithm,
    CoreJsonWebKey,
    CoreAuthPrompt,
    StandardErrorResponse<CoreErrorResponseType>,
    Token,
    CoreTokenIntrospectionResponse,
    CoreRevocableToken,
    CoreRevocationErrorResponse,
    EndpointSet,
    EndpointNotSet,
    EndpointNotSet,
    EndpointNotSet,
    EndpointMaybeSet,
    EndpointMaybeSet,
>;

#[async_trait::async_trait]
pub(super) trait Network: Send + Sync {
    async fn request(&self, request: HttpRequest) -> io::Result<HttpResponse>;
}

struct Transport(Arc<dyn Network>);
impl<'a> openidconnect::AsyncHttpClient<'a> for Transport {
    type Error = io::Error;
    type Future = std::pin::Pin<Box<dyn Future<Output = io::Result<HttpResponse>> + Send + 'a>>;
    fn call(&'a self, r: HttpRequest) -> Self::Future {
        self.0.request(r)
    }
}

struct Https(reqwest::Client);
#[async_trait::async_trait]
impl Network for Https {
    async fn request(&self, request: HttpRequest) -> io::Result<HttpResponse> {
        let fail = |_| io::Error::other("Identity provider unreachable");
        let mut response = self
            .0
            .execute(request.try_into().map_err(fail)?)
            .await
            .map_err(fail)?;
        let mut reply = hyper::Response::builder().status(response.status());
        *reply.headers_mut().unwrap() = response.headers().clone();
        let mut bytes = Vec::new();
        while let Some(chunk) = response.chunk().await.map_err(fail)? {
            if bytes.len() + chunk.len() > 1024 * 1024 {
                return Err(io::Error::other("Identity response too large"));
            }
            bytes.extend_from_slice(&chunk);
        }
        reply.body(bytes).map_err(io::Error::other)
    }
}

pub(super) fn transport(
    ca_file: Option<&std::path::Path>,
) -> Result<Arc<dyn Network>, &'static str> {
    let mut builder = reqwest::Client::builder();
    if let Some(path) = ca_file {
        if !path.is_absolute() {
            return Err("Expected absolute issuer CA path");
        }
        let bytes = std::fs::read(path).map_err(|_| "Unable to read issuer CA")?;
        let ca = reqwest::Certificate::from_pem(&bytes).map_err(|_| "Invalid issuer CA")?;
        builder = builder.add_root_certificate(ca);
    }
    builder
        .no_proxy()
        .https_only(true)
        .redirect(reqwest::redirect::Policy::none())
        .timeout(Duration::from_secs(10))
        .build()
        .map(|v| Arc::new(Https(v)) as Arc<dyn Network>)
        .map_err(|_| "Identity client unavailable")
}

pub(super) fn https(value: &str) -> Result<Url, &'static str> {
    let url = Url::parse(value).map_err(|_| "Invalid HTTPS URL")?;
    if url.scheme() != "https"
        || url.host().is_none()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.query().is_some()
        || url.fragment().is_some()
    {
        return Err("Expected an HTTPS URL without credentials, query or fragment");
    }
    Ok(url)
}

pub(super) struct Provider {
    client: OidcClient,
    network: Transport,
}
pub(super) struct Flow {
    pub state: CsrfToken,
    nonce: Nonce,
    verifier: PkceCodeVerifier,
}
pub(super) struct Identity {
    pub subject: String,
    pub groups: Vec<String>,
    pub lifetime: Duration,
}
#[derive(Debug)]
pub(super) enum Failure {
    Invalid,
    Denied,
    Unavailable,
}

impl Provider {
    pub async fn discover(
        issuer: &str,
        origin: &str,
        id: String,
        secret: String,
        network: Arc<dyn Network>,
    ) -> Result<Self, &'static str> {
        let issuer_origin = https(issuer)?.origin();
        let issuer = IssuerUrl::new(issuer.to_owned()).map_err(|_| "Invalid issuer")?;
        // Discovery also loads the signing keys. Check the JWKS origin
        // before any fetch, even if metadata lists an unexpected URL.
        let fetch = |r: HttpRequest| {
            let allowed = https(&r.uri().to_string()).is_ok_and(|u| u.origin() == issuer_origin);
            let net = network.clone();
            async move {
                if !allowed {
                    return Err(io::Error::other("Unexpected issuer endpoint"));
                }
                net.request(r).await
            }
        };
        let metadata = CoreProviderMetadata::discover_async(issuer, &fetch)
            .await
            .map_err(|_| "OIDC discovery or signing key verification failed")?;
        let auth = metadata.authorization_endpoint();
        let token = metadata.token_endpoint().ok_or("Missing token endpoint")?;
        if https(auth.as_str())?.origin() != issuer_origin
            || https(token.as_str())?.origin() != issuer_origin
            || !metadata
                .id_token_signing_alg_values_supported()
                .contains(&ALGORITHM)
            || id.trim().is_empty()
            || secret.trim().is_empty()
        {
            return Err("Invalid client settings, endpoints or signing algorithm");
        }
        let redirect =
            RedirectUrl::new(format!("{origin}/auth/callback")).map_err(|_| "Invalid redirect")?;
        let client = OidcClient::from_provider_metadata(
            metadata,
            ClientId::new(id),
            Some(ClientSecret::new(secret)),
        )
        .set_redirect_uri(redirect);
        Ok(Self {
            client,
            network: Transport(network),
        })
    }

    pub fn begin(&self) -> (Url, Flow) {
        let (challenge, verifier) = PkceCodeChallenge::new_random_sha256();
        let (url, state, nonce) = self
            .client
            .authorize_url(
                CoreAuthenticationFlow::AuthorizationCode,
                CsrfToken::new_random,
                Nonce::new_random,
            )
            .add_scope(Scope::new("profile".into()))
            .set_pkce_challenge(challenge)
            .url();
        (
            url,
            Flow {
                state,
                nonce,
                verifier,
            },
        )
    }

    pub async fn finish(&self, flow: Flow, code: String) -> Result<Identity, Failure> {
        let token = self
            .client
            .exchange_code(AuthorizationCode::new(code))
            .map_err(|_| Failure::Unavailable)?
            .set_pkce_verifier(flow.verifier)
            .request_async(&self.network)
            .await
            .map_err(|err| match err {
                openidconnect::RequestTokenError::Request(_) => Failure::Unavailable,
                _ => Failure::Invalid,
            })?;
        let signed = token.id_token().ok_or(Failure::Invalid)?;
        let verifier = self
            .client
            .id_token_verifier()
            .set_allowed_algs([ALGORITHM]);
        let claims = signed
            .claims(&verifier, &flow.nonce)
            .map_err(|_| Failure::Invalid)?;
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(|_| Failure::Invalid)?
            .as_secs() as i64;
        if claims
            .authorized_party()
            .is_some_and(|p| p != self.client.client_id())
            || claims.audiences().len() != 1
            || claims.issue_time().timestamp() > now + 30
            || claims.issue_time().timestamp() < now - 330
        {
            return Err(Failure::Invalid);
        }
        if let Some(expected) = claims.access_token_hash() {
            let actual = AccessTokenHash::from_token(
                token.access_token(),
                signed.signing_alg().map_err(|_| Failure::Invalid)?,
                signed
                    .signing_key(&verifier)
                    .map_err(|_| Failure::Invalid)?,
            )
            .map_err(|_| Failure::Invalid)?;
            if &actual != expected {
                return Err(Failure::Invalid);
            }
        }
        if !claims
            .additional_claims()
            .groups
            .iter()
            .any(|v| v == "cells-users")
        {
            return Err(Failure::Denied);
        }
        let seconds = (claims.expiration().timestamp() - now).min(1800);
        if seconds < 1 {
            return Err(Failure::Invalid);
        }
        Ok(Identity {
            groups: claims.additional_claims().groups.clone(),
            subject: claims.subject().as_str().to_owned(),
            lifetime: Duration::from_secs(seconds as u64),
        })
    }
}
