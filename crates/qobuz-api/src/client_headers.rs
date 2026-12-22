use super::client::*;
impl QobuzClient {
  // === Header helpers ===

  /// Build headers that REQUIRE authentication. Fails if not logged in.
  pub(crate) async fn authenticated_headers(&self) -> Result<reqwest::header::HeaderMap> {
    use reqwest::header::{HeaderMap, HeaderValue};
    let mut headers = HeaderMap::new();

    let app_id = self.app_id().await?;
    headers.insert("X-App-Id", HeaderValue::from_str(&app_id).map_err(|_| ApiError::InvalidAppId)?);

    let token = self.auth_token().await?;
    headers.insert(
      "X-User-Auth-Token",
      HeaderValue::from_str(&token)
        .map_err(|_| ApiError::AuthenticationError("Invalid auth token format".into()))?,
    );

    Ok(headers)
  }

  /// Catalogue read, with the account's session if there is one.
  pub(crate) async fn signed_get(
    &self,
    url: &str,
    _method_name: &str,
    params: &[(&str, String)],
  ) -> Result<reqwest::Response> {
    server_checked(self.read(self.http()?.get(url).query(params), false).await?)
  }

  /// Catalogue read that needs the account's session.
  pub(crate) async fn signed_get_auth(
    &self,
    url: &str,
    _method_name: &str,
    params: &[(&str, String)],
  ) -> Result<reqwest::Response> {
    server_checked(self.read(self.http()?.get(url).query(params), true).await?)
  }

  /// A change to the account, which the service takes as a GET too. It is sent
  /// once: a rejected one is reported, never repeated.
  pub(crate) async fn write(
    &self,
    url: &str,
    _method_name: &str,
    params: &[(&str, String)],
  ) -> Result<reqwest::Response> {
    let token = self.auth_token().await?;
    server_checked(self.send(self.http()?.get(url).query(params), Some(&token)).await?)
  }
}

fn server_checked(response: reqwest::Response) -> Result<reqwest::Response> {
  if response.status().is_server_error() {
    return Err(ApiError::ServerError(response.status().as_u16()));
  }
  Ok(response)
}
