//! HTTP clients that start on a system whose certificates cannot be read.
use reqwest::{Certificate, Client, ClientBuilder};

/// Builds a client that trusts the system's certificates. Where none can be
/// read, it trusts Mozilla's, which this plugin carries: openSUSE keeps its own
/// in a folder that Chilpa 0.1.6 and earlier do not show to a plugin.
pub fn client(options: impl Fn() -> ClientBuilder) -> reqwest::Result<Client> {
  options().build().or_else(|_| {
    let roots = webpki_root_certs::TLS_SERVER_ROOT_CERTS
      .iter()
      .filter_map(|root| Certificate::from_der(root).ok());
    options().tls_certs_only(roots).build()
  })
}
