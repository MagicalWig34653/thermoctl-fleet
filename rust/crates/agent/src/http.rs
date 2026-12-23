//! The agent's HTTP calls (replaces `httpx` and `agent/transport.py`), as
//! blocking calls on threads like the Python agent's.
//!
//! Fleet is reached over HTTPS only, with ordinary certificate checking:
//! trusted authority, name, validity. There is no certificate pinning and no
//! way to switch checking off. No proxy from the environment, no redirects.

use std::fmt;
use std::path::{Path, PathBuf};
use std::sync::{Arc, LazyLock, Mutex};
use std::time::Duration;

use reqwest::header::{HeaderMap, HeaderValue};
use reqwest::{Method, Url};

use crate::endpoints::{FleetConnection, PathRole};
use crate::sync::lock;

pub const DEFAULT_TIMEOUT: Duration = Duration::from_secs(10);
/// Uploads get this much time per 16 KiB on top of the default.
const UPLOAD_CHUNK: u64 = 16 * 1024;

static RUNTIME: LazyLock<Option<tokio::runtime::Runtime>> = LazyLock::new(|| {
    tokio::runtime::Builder::new_multi_thread()
        .worker_threads(1)
        .enable_all()
        .build()
        .ok()
});

fn runtime() -> Result<&'static tokio::runtime::Runtime, HttpError> {
    RUNTIME
        .as_ref()
        .ok_or_else(|| HttpError::Transport("the network runtime did not start".into()))
}

#[derive(Debug)]
pub enum HttpError {
    /// Nothing usable came back: connection, TLS, timeout, protocol, or a
    /// local file of the request body.
    Transport(String),
}

impl fmt::Display for HttpError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        let Self::Transport(message) = self;
        formatter.write_str(message)
    }
}

impl std::error::Error for HttpError {}

/// The cause without the URL, which may carry a cloud-chosen id.
fn transport(error: reqwest::Error) -> HttpError {
    let error = error.without_url();
    let mut message = error.to_string();
    let mut source = std::error::Error::source(&error);
    while let Some(cause) = source {
        message = format!("{message}: {cause}");
        source = cause.source();
    }
    HttpError::Transport(message)
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct InvalidFleetAddress(pub String);

impl fmt::Display for InvalidFleetAddress {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(&self.0)
    }
}

impl std::error::Error for InvalidFleetAddress {}

/// Which certificate authorities count. Checking is the same either way.
#[derive(Debug, Clone, Default)]
pub enum Trust {
    /// The system's trust store (`SSL_CERT_FILE` overrides it, as for Python).
    #[default]
    System,
    /// Only these authorities (PEM); for tests.
    Only(Vec<u8>),
}

/// An `https://` address with a host.
pub fn parse_fleet_address(address: &str) -> Result<Url, InvalidFleetAddress> {
    Url::parse(address)
        .ok()
        .filter(|url| url.scheme() == "https" && url.host_str().is_some_and(|h| !h.is_empty()))
        .ok_or_else(|| {
            InvalidFleetAddress(format!(
                "fleet address must be an https:// URL, got '{address}' -- see \
                 docs/specification.md sections 3 and 4."
            ))
        })
}

fn builder() -> reqwest::ClientBuilder {
    static PROVIDER: LazyLock<()> = LazyLock::new(|| {
        // An error means that a provider is already installed.
        let _ = rustls::crypto::aws_lc_rs::default_provider().install_default();
    });
    LazyLock::force(&PROVIDER);
    reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .connect_timeout(DEFAULT_TIMEOUT)
        .pool_idle_timeout(Duration::from_secs(5))
}

fn build(builder: reqwest::ClientBuilder) -> Result<reqwest::Client, InvalidFleetAddress> {
    builder
        .build()
        .map_err(|error| InvalidFleetAddress(format!("no HTTP client: {}", transport(error))))
}

fn fleet_client(trust: &Trust) -> Result<reqwest::Client, InvalidFleetAddress> {
    let mut builder = builder().https_only(true);
    if let Trust::Only(pem) = trust {
        let certificates = reqwest::Certificate::from_pem_bundle(pem)
            .map_err(|_| InvalidFleetAddress("unreadable certificate authority".into()))?;
        builder = builder.tls_certs_only(certificates);
    }
    build(builder)
}

/// A bare TLS handshake over an open connection, with the same checking as
/// every request to fleet.
pub fn handshake(
    mut stream: std::net::TcpStream,
    host: &str,
    trust: &Trust,
    timeout: Duration,
) -> std::io::Result<()> {
    use rustls::pki_types::pem::PemObject;
    use rustls::pki_types::{CertificateDer, ServerName};
    use rustls_platform_verifier::BuilderVerifierExt;

    let other = |error: &dyn std::fmt::Display| std::io::Error::other(error.to_string());
    let builder = rustls::ClientConfig::builder_with_provider(std::sync::Arc::new(
        rustls::crypto::aws_lc_rs::default_provider(),
    ))
    .with_safe_default_protocol_versions()
    .map_err(|error| other(&error))?;
    let config = match trust {
        Trust::System => builder
            .with_platform_verifier()
            .map_err(|error| other(&error))?
            .with_no_client_auth(),
        Trust::Only(pem) => {
            let mut roots = rustls::RootCertStore::empty();
            for certificate in CertificateDer::pem_slice_iter(pem) {
                roots
                    .add(certificate.map_err(|error| other(&error))?)
                    .map_err(|error| other(&error))?;
            }
            builder.with_root_certificates(roots).with_no_client_auth()
        }
    };
    let name = ServerName::try_from(host.to_owned()).map_err(|error| other(&error))?;
    let mut connection = rustls::ClientConnection::new(std::sync::Arc::new(config), name)
        .map_err(|error| other(&error))?;
    stream.set_read_timeout(Some(timeout))?;
    stream.set_write_timeout(Some(timeout))?;
    while connection.is_handshaking() {
        connection.complete_io(&mut stream)?;
    }
    connection.send_close_notify();
    // The handshake is what was asked about; the goodbye may get lost.
    let _ = connection.complete_io(&mut stream);
    Ok(())
}

pub enum Body {
    Empty,
    Bytes(Vec<u8>),
    /// Sent as it is read, never held in memory as a whole.
    File(PathBuf),
}

pub struct Request {
    method: Method,
    target: String,
    headers: Vec<(&'static str, String)>,
    body: Body,
    timeout: Option<Duration>,
}

impl Request {
    pub fn new(method: Method, target: &str) -> Self {
        Self {
            method,
            target: target.to_owned(),
            headers: Vec::new(),
            body: Body::Empty,
            timeout: None,
        }
    }

    pub fn get(target: &str) -> Self {
        Self::new(Method::GET, target)
    }

    pub fn post(target: &str) -> Self {
        Self::new(Method::POST, target)
    }

    pub fn delete(target: &str) -> Self {
        Self::new(Method::DELETE, target)
    }

    pub fn header(mut self, name: &'static str, value: &str) -> Self {
        self.headers.push((name, value.to_owned()));
        self
    }

    pub fn json(self, body: String) -> Self {
        self.header("Content-Type", "application/json")
            .body(Body::Bytes(body.into_bytes()))
    }

    pub fn body(mut self, body: Body) -> Self {
        self.body = body;
        self
    }

    pub fn timeout(mut self, timeout: Duration) -> Self {
        self.timeout = Some(timeout);
        self
    }
}

#[derive(Debug)]
pub struct Response {
    pub status: u16,
    pub headers: HeaderMap,
    pub body: Vec<u8>,
}

impl Response {
    pub fn header(&self, name: &str) -> Option<&str> {
        self.headers.get(name)?.to_str().ok()
    }

    pub fn text(&self) -> String {
        String::from_utf8_lossy(&self.body).into_owned()
    }
}

/// A response whose body is read piece by piece (the command channel).
pub struct Stream {
    pub status: u16,
    pub headers: HeaderMap,
    response: reqwest::Response,
    idle: Duration,
}

impl Stream {
    /// `None` at the end; an error if nothing arrives for the idle time.
    pub fn next_chunk(&mut self) -> Result<Option<Vec<u8>>, HttpError> {
        let (response, idle) = (&mut self.response, self.idle);
        runtime()?.block_on(async {
            let chunk = tokio::time::timeout(idle, response.chunk())
                .await
                .map_err(|_| HttpError::Transport("read timed out".into()))?
                .map_err(transport)?;
            Ok(chunk.map(|bytes| bytes.to_vec()))
        })
    }
}

enum Target {
    Fixed(Url),
    Following(Arc<FleetConnection>),
}

pub struct Client {
    inner: reqwest::Client,
    target: Target,
    bearer: Mutex<Option<String>>,
    timeout: Duration,
}

impl Client {
    /// A client for one fleet address.
    pub fn new(address: &str, trust: Trust) -> Result<Self, InvalidFleetAddress> {
        Ok(Self::with(
            fleet_client(&trust)?,
            Target::Fixed(parse_fleet_address(address)?),
        ))
    }

    /// A client that follows the connection's active path.
    pub fn following(connection: Arc<FleetConnection>) -> Result<Self, InvalidFleetAddress> {
        Ok(Self::with(
            fleet_client(connection.trust())?,
            Target::Following(connection),
        ))
    }

    /// A client for a service on this device: thermoctl on a local address, or
    /// the container engine on its socket. Never used for fleet.
    pub fn local(address: &str, socket: Option<&Path>) -> Result<Self, InvalidFleetAddress> {
        let url = Url::parse(address)
            .map_err(|_| InvalidFleetAddress(format!("invalid local address '{address}'")))?;
        let mut builder = builder();
        if let Some(socket) = socket {
            builder = builder.unix_socket(socket);
        }
        Ok(Self::with(build(builder)?, Target::Fixed(url)))
    }

    fn with(inner: reqwest::Client, target: Target) -> Self {
        Self {
            inner,
            target,
            bearer: Mutex::new(None),
            timeout: DEFAULT_TIMEOUT,
        }
    }

    pub fn with_timeout(mut self, timeout: Duration) -> Self {
        self.timeout = timeout;
        self
    }

    /// Sent as `Authorization: Bearer` with every later request.
    pub fn set_bearer(&self, token: Option<&str>) {
        *lock(&self.bearer) = token.map(str::to_owned);
    }

    /// The path a request goes on is chosen once, so that its outcome is
    /// charged to that path.
    fn route(&self) -> (Url, Option<PathRole>) {
        match &self.target {
            Target::Fixed(url) => (url.clone(), None),
            Target::Following(connection) => {
                let (role, url) = connection.route();
                (url, Some(role))
            }
        }
    }

    async fn prepare(
        &self,
        base: Url,
        request: Request,
    ) -> Result<reqwest::RequestBuilder, HttpError> {
        let url = format!("{}{}", base.as_str().trim_end_matches('/'), request.target);
        let mut builder = self.inner.request(request.method, url);
        let authorization = request
            .headers
            .iter()
            .any(|(name, _)| name.eq_ignore_ascii_case("authorization"));
        if !authorization && let Some(token) = lock(&self.bearer).clone() {
            let mut value = HeaderValue::from_str(&format!("Bearer {token}"))
                .map_err(|_| HttpError::Transport("unusable authorization header".into()))?;
            value.set_sensitive(true);
            builder = builder.header("Authorization", value);
        }
        for (name, value) in request.headers {
            builder = builder.header(name, value);
        }
        Ok(match request.body {
            Body::Empty => builder,
            Body::Bytes(bytes) => builder.body(bytes),
            Body::File(path) => {
                let unreadable =
                    |error: std::io::Error| HttpError::Transport(format!("request body: {error}"));
                let file = tokio::fs::File::open(path).await.map_err(unreadable)?;
                let length = file.metadata().await.map_err(unreadable)?.len();
                builder.header("Content-Length", length).body(file)
            }
        })
    }

    async fn headers_of(
        &self,
        base: Url,
        request: Request,
    ) -> Result<reqwest::Response, HttpError> {
        let mut timeout = request.timeout.unwrap_or(self.timeout);
        if let Body::File(path) = &request.body {
            let length = std::fs::metadata(path).map_or(0, |found| found.len());
            timeout += Duration::from_secs(length / UPLOAD_CHUNK);
        }
        let builder = self.prepare(base, request).await?;
        tokio::time::timeout(timeout, builder.send())
            .await
            .map_err(|_| HttpError::Transport("request timed out".into()))?
            .map_err(transport)
    }

    /// Sends and returns the response without reading its body. `idle` limits
    /// each later wait for data.
    pub fn open_stream(&self, request: Request, idle: Duration) -> Result<Stream, HttpError> {
        let (base, role) = self.route();
        let result = runtime()?.block_on(self.headers_of(base, request));
        if let (Target::Following(connection), Some(role)) = (&self.target, role) {
            connection.record(role, result.as_ref().ok().map(|r| r.status().as_u16()));
        }
        let response = result?;
        Ok(Stream {
            status: response.status().as_u16(),
            headers: response.headers().clone(),
            response,
            idle,
        })
    }

    pub fn send(&self, request: Request) -> Result<Response, HttpError> {
        let idle = request.timeout.unwrap_or(self.timeout);
        let mut stream = self.open_stream(request, idle)?;
        let mut body = Vec::new();
        while let Some(chunk) = stream.next_chunk()? {
            body.extend_from_slice(&chunk);
        }
        Ok(Response {
            status: stream.status,
            headers: stream.headers,
            body,
        })
    }
}
