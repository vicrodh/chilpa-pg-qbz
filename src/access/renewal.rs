//! The account in Firefox: waiting for it through a cold start, and reading it
//! again after Qobuz rejected its token.
use super::*;
use qobuz_api::ApiError;
use std::{future::Future, pin::Pin, sync::Arc};

/// The longest one call to the helper waits (companion.CALL_SECONDS): the
/// host's relay, on Windows, ends a call at 20 s.
pub(crate) const CALL_WAIT: Duration = Duration::from_secs(17);
/// What a reply needs on top of the wait.
const REPLY: Duration = Duration::from_secs(2);
const PAUSE: Duration = Duration::from_millis(500);

impl AccessController {
  /// One call that waits at the helper, and ends in time to be answered.
  pub(super) async fn request_waiting(
    &self,
    connection: &BrowserConnection,
    path: &str,
    mut body: Value,
    wait: Duration,
  ) -> Result<Value, AccessError> {
    let wait = wait.min(CALL_WAIT);
    body["wait"] = json!(wait.as_secs_f64());
    let seconds = (wait + REPLY).as_secs_f64().ceil() as u64;
    self.request_within(connection, path, body, seconds).await
  }

  pub(super) async fn browser_account(
    &self,
    connection: &BrowserConnection,
    wait: Duration,
    refresh: bool,
  ) -> Result<(String, UserSession), AccessError> {
    let body = if refresh { json!({"refresh":true}) } else { json!({}) };
    let value = self.request_waiting(connection, "session", body, wait).await?;
    let session =
      serde_json::from_value(value["session"].clone()).map_err(|_| "Invalid Firefox account")?;
    let app = value["app_id"].as_str().ok_or("Missing browser app ID")?;
    Ok((app.into(), session))
  }

  /// Waits, up to `budget`, until the helper has the account at hand, so that
  /// signing in afterwards takes no time. It signs in nobody itself, so it
  /// needs no account lock: a cold start does not hold up the settings.
  /// Callers that wait together share one call and its answer; Chilpa makes
  /// at most sixteen at a time for the plugin.
  pub async fn await_account(
    &self,
    api: &QobuzClient,
    budget: Duration,
  ) -> Result<(), AccessError> {
    let deadline = Instant::now() + budget;
    loop {
      let asked = Instant::now();
      let left = deadline.saturating_duration_since(asked);
      let Ok(mut waited) = tokio::time::timeout(left, self.waited.lock()).await else {
        return Err(AccessError::Starting);
      };
      if api.is_logged_in().await {
        return Ok(());
      }
      let outcome = match waited.as_ref() {
        Some((at, outcome)) if asked < *at => outcome.clone(),
        _ => {
          // The setup may take its time to answer too, on a cold system.
          let asking = tokio::time::timeout_at(deadline.into(), self.ask_account(deadline));
          let outcome = asking.await.unwrap_or(Err(AccessError::Starting));
          *waited = Some((Instant::now(), outcome.clone()));
          outcome
        }
      };
      drop(waited);
      if outcome != Err(AccessError::Starting) || Instant::now() + PAUSE + REPLY >= deadline {
        return outcome;
      }
      tokio::time::sleep(PAUSE).await;
    }
  }

  async fn ask_account(&self, deadline: Instant) -> Result<(), AccessError> {
    // Without a helper, or without an account to expect, signing in says why.
    let Some(connection) = self.connection().await? else { return Ok(()) };
    if !answers(&self.request(&connection, "setup", json!({})).await?) {
      return Ok(());
    }
    let left = deadline.saturating_duration_since(Instant::now()).saturating_sub(REPLY);
    self.browser_account(&connection, left, false).await.map(drop)
  }

  /// Whether this account may sign in now. Another one than the caches hold
  /// has to wait until they are empty.
  pub(super) fn admit(&self, user: u64) -> Result<(), AccessError> {
    let held = *self.account.lock().unwrap_or_else(|poison| poison.into_inner());
    if held.is_some_and(|held| held != user) {
      self.changed.store(true, Ordering::Release);
    }
    if self.changed.load(Ordering::Acquire) {
      return Err("Firefox is signed in with another Qobuz account. Try again to use it.".into());
    }
    Ok(())
  }

  pub(crate) fn account_changed(&self) -> bool {
    self.changed.load(Ordering::Acquire)
  }

  /// Nothing read for an earlier account is left.
  pub(crate) fn account_cleared(&self) {
    *self.account.lock().unwrap_or_else(|poison| poison.into_inner()) = None;
    self.changed.store(false, Ordering::Release);
  }

  /// Puts what Firefox answered in the place of the session with `held`. A
  /// session closed meanwhile stays closed, and another account's never takes
  /// the place of this one: reads under way would mix the two.
  pub(super) async fn take_over(
    &self,
    api: &QobuzClient,
    held: &str,
    session: UserSession,
  ) -> Result<(), AccessError> {
    if let Err(error) = self.admit(session.user_id) {
      api.drop_session(held).await;
      return Err(error);
    }
    if api.replace_session(held, session).await {
      Ok(())
    } else {
      Err("Sign in with Firefox in the Qobuz plugin settings.".into())
    }
  }

  /// Qobuz rejected this token: reads the account again, past the helper's
  /// cache. Not while the user signs in, nor after signing out.
  pub async fn renew_session(&self, api: &QobuzClient, rejected: &str) -> Result<(), ApiError> {
    let sign_in = |error: AccessError| ApiError::AuthenticationError(error.to_notice(false));
    // Only what the helper says of the session is about it. No answer, or one
    // that says nothing of it, may be another in a moment.
    let failed = |error| match error {
      AccessError::Starting => ApiError::SessionPending,
      AccessError::QobuzOutage(status) => ApiError::ServerError(status),
      AccessError::Expired => sign_in(AccessError::Expired),
      AccessError::Unconfirmed | AccessError::Message(_) => ApiError::SessionUnconfirmed,
    };
    let signed_out = || sign_in("Sign in with Firefox in the Qobuz plugin settings.".into());
    let connection = self.connection().await.map_err(sign_in)?.ok_or_else(signed_out)?;
    if !answers(&self.request(&connection, "setup", json!({})).await.map_err(failed)?) {
      return Err(signed_out());
    }
    let (_, session) = self.browser_account(&connection, CALL_WAIT, true).await.map_err(failed)?;
    self.take_over(api, rejected, session).await.map_err(sign_in)
  }
}

/// What the catalogue calls when Qobuz answers 401.
pub(crate) struct Renewal(pub(crate) Arc<AccessController>);

impl qobuz_api::SessionRenewal for Renewal {
  fn renew(
    &self,
    api: QobuzClient,
    rejected: String,
  ) -> Pin<Box<dyn Future<Output = Result<(), ApiError>> + Send + '_>> {
    Box::pin(async move { self.0.renew_session(&api, &rejected).await })
  }
}
