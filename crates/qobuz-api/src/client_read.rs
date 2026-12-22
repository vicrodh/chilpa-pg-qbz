//! How a read reaches the service: one repeat after a rejected session, and
//! one check of the HTTP status.
use super::client::*;
use crate::error::REJECTED;
use std::{
  future::Future,
  pin::Pin,
  sync::Arc,
  time::{Duration, Instant},
};

/// Reads the account again after the service rejected its token. It ends with
/// [`QobuzClient::replace_session`], or says why there is no session to use.
pub trait SessionRenewal: Send + Sync {
  fn renew(
    &self,
    api: QobuzClient,
    rejected: String,
  ) -> Pin<Box<dyn Future<Output = Result<()>> + Send + '_>>;
}

/// What the last renewal found, shared by the reads that were under way.
pub(crate) struct Verdict {
  pub(crate) at: Instant,
  /// The token in use once it ended.
  token: String,
  refusal: Option<Refusal>,
}

#[derive(Clone)]
enum Refusal {
  SignIn(String),
  Outage(u16),
  Starting,
  Unconfirmed,
}

impl Refusal {
  fn error(self) -> ApiError {
    match self {
      Self::SignIn(message) => ApiError::AuthenticationError(message),
      Self::Outage(status) => ApiError::ServerError(status),
      Self::Starting => ApiError::SessionPending,
      Self::Unconfirmed => ApiError::SessionUnconfirmed,
    }
  }
}

impl Verdict {
  /// How long it stands before a rejected read may ask for another: a verdict
  /// about the session for a minute, a passing failure for less, a browser
  /// still starting for moments.
  fn stands(&self) -> Duration {
    Duration::from_secs(match self.refusal {
      Some(Refusal::Starting) => 5,
      Some(Refusal::Outage(_) | Refusal::Unconfirmed) => 15,
      Some(Refusal::SignIn(_)) | None => 60,
    })
  }
}

/// The status of an answer that is not one of success, as an error that names
/// the endpoint and the status, never the body or the query.
pub(crate) fn status_error(
  what: &str,
  status: StatusCode,
  retry_after: Option<&str>,
) -> Option<ApiError> {
  match status {
    status if status.is_success() => None,
    StatusCode::UNAUTHORIZED => Some(ApiError::AuthenticationError(REJECTED.into())),
    StatusCode::FORBIDDEN => Some(ApiError::Forbidden(String::new())),
    StatusCode::TOO_MANY_REQUESTS => {
      Some(ApiError::RateLimited(retry_after.and_then(|text| text.parse().ok()).unwrap_or(30)))
    }
    status if status.is_server_error() => Some(ApiError::ServerError(status.as_u16())),
    status => Some(ApiError::ApiResponse(format!("{what} returned HTTP {}", status.as_u16()))),
  }
}

pub(crate) fn checked(response: reqwest::Response) -> Result<reqwest::Response> {
  let path = response.url().path();
  let what = path.strip_prefix("/api.json/0.2/").unwrap_or(path);
  let retry_after = response.headers().get("retry-after").and_then(|value| value.to_str().ok());
  match status_error(what, response.status(), retry_after) {
    Some(error) => Err(error),
    None => Ok(response),
  }
}

pub(crate) async fn json_of(response: reqwest::Response) -> Result<Value> {
  Ok(checked(response)?.json().await?)
}

impl QobuzClient {
  /// Installs who renews the session. Without one, a rejected read just fails.
  pub fn renew_with(&self, renewal: Arc<dyn SessionRenewal>) {
    let _ = self.renewal.set(renewal);
  }

  /// Puts a renewed session of the same account in the place of the one whose
  /// token was rejected. False if that one is gone, as after signing out, or
  /// belongs to another account.
  pub async fn replace_session(&self, rejected: &str, renewed: UserSession) -> bool {
    let usable = !renewed.user_auth_token.is_empty()
      && reqwest::header::HeaderValue::from_str(&renewed.user_auth_token).is_ok();
    let mut session = self.session_slot().write().await;
    match session.as_mut() {
      Some(current)
        if usable && current.user_auth_token == rejected && current.user_id == renewed.user_id =>
      {
        *current = renewed;
        true
      }
      _ => false,
    }
  }

  /// Forgets the session with this token, and only that one.
  pub async fn drop_session(&self, rejected: &str) -> bool {
    let mut session = self.session_slot().write().await;
    let found = session.as_ref().is_some_and(|current| current.user_auth_token == rejected);
    if found {
      *session = None;
    }
    found
  }

  pub(crate) async fn send(
    &self,
    request: reqwest::RequestBuilder,
    token: Option<&str>,
  ) -> Result<reqwest::Response> {
    use reqwest::header::HeaderValue;
    let app = HeaderValue::from_str(&self.app_id().await?).map_err(|_| ApiError::InvalidAppId)?;
    let mut request = request.header("X-App-Id", app);
    if let Some(token) = token {
      request = request.header(
        "X-User-Auth-Token",
        HeaderValue::from_str(token)
          .map_err(|_| ApiError::AuthenticationError("Invalid auth token format".into()))?,
      );
    }
    #[allow(unused_mut)]
    let mut request = request.build()?;
    #[cfg(test)]
    self.redirect(&mut request);
    Ok(self.http()?.execute(request).await?)
  }

  /// A read with the account's headers, required or used if there are any. A
  /// 401 renews the session and repeats the read once; every other status is
  /// the caller's to check. Never for a call that changes something.
  pub(crate) async fn read(
    &self,
    request: reqwest::RequestBuilder,
    required: bool,
  ) -> Result<reqwest::Response> {
    let again = request.try_clone();
    let token = match self.auth_token().await {
      Err(error) if required => return Err(error),
      token => token.ok(),
    };
    let sent = Instant::now();
    let response = self.send(request, token.as_deref()).await?;
    if response.status() != StatusCode::UNAUTHORIZED {
      return Ok(response);
    }
    drop(response);
    let (Some(token), Some(again)) = (token, again) else {
      return Err(ApiError::AuthenticationError(REJECTED.into()));
    };
    self.renewed(token, sent).await?;
    let token = self.auth_token().await?;
    let response = self.send(again, Some(&token)).await?;
    if response.status() == StatusCode::UNAUTHORIZED {
      return Err(ApiError::AuthenticationError(REJECTED.into()));
    }
    Ok(response)
  }

  /// Ends once the session is worth another try. It runs on its own: a caller
  /// that gives up must not leave the others to start it again.
  async fn renewed(&self, rejected: String, sent: Instant) -> Result<()> {
    let api = self.clone();
    tokio::spawn(async move { api.renew_once(rejected, sent).await })
      .await
      .unwrap_or_else(|_| Err(ApiError::AuthenticationError(REJECTED.into())))
  }

  async fn renew_once(&self, rejected: String, sent: Instant) -> Result<()> {
    let refused = || ApiError::AuthenticationError(REJECTED.into());
    let renewal = self.renewal.get().ok_or_else(refused)?;
    let mut last = self.verdict.lock().await;
    if self.auth_token().await? != rejected {
      return Ok(());
    }
    if let Some(verdict) = last.as_ref().filter(|verdict| verdict.token == rejected) {
      let shared = sent < verdict.at;
      if shared || verdict.at.elapsed() < verdict.stands() {
        return match verdict.refusal.clone() {
          Some(refusal) => Err(refusal.error()),
          None if shared => Ok(()),
          // The account was confirmed, and the token rejected again since.
          None => Err(refused()),
        };
      }
    }
    let outcome = renewal.renew(self.clone(), rejected.clone()).await;
    let refusal = outcome.err().map(|error| match error {
      ApiError::ServerError(status) => Refusal::Outage(status),
      ApiError::SessionPending => Refusal::Starting,
      ApiError::AuthenticationError(message) => Refusal::SignIn(message),
      _ => Refusal::Unconfirmed,
    });
    let token = self.auth_token().await.unwrap_or(rejected);
    *last = Some(Verdict { at: Instant::now(), token, refusal: refusal.clone() });
    refusal.map_or(Ok(()), |refusal| Err(refusal.error()))
  }
}
