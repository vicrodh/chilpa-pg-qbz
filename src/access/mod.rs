//! Host-managed browser setup; provider credentials are held only in memory.
use crate::runtime::{is_qobuz_outage_status, qobuz_outage_message, RpcFault};
use qobuz_api::QobuzClient;
use qobuz_models::UserSession;
use serde_json::{json, Value};
use std::{
  path::Path,
  sync::{
    atomic::{AtomicBool, Ordering},
    OnceLock,
  },
  time::{Duration, Instant},
};
mod host;
mod renewal;
mod transport;
mod view;
pub use host::Host;
pub(crate) use renewal::{Renewal, CALL_WAIT};
use tokio::sync::Mutex;
use transport::BrowserConnection;

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum AccessError {
  /// Firefox or its page has not finished loading: nothing is known about the
  /// session, and the same question may be answered moments later.
  Starting,
  /// The account could not be checked, for a reason that is not the session.
  Unconfirmed,
  /// The player is there and has no account: the user has to sign in.
  Expired,
  QobuzOutage(u16),
  Message(String),
}

impl AccessError {
  pub fn into_fault(self, default_code: i64, spanish: bool) -> RpcFault {
    match self {
      Self::Starting => RpcFault::busy(self.to_notice(spanish), Some(3)),
      Self::QobuzOutage(status) => RpcFault::service_outage(status, spanish),
      Self::Unconfirmed => RpcFault::busy(self.to_notice(spanish), Some(15)),
      Self::Expired => RpcFault::new(default_code, self.to_notice(spanish)),
      Self::Message(message) => RpcFault::new(default_code, message),
    }
  }

  pub fn to_notice(&self, spanish: bool) -> String {
    match self {
      Self::Starting if spanish => {
        "Firefox todav\u{ed}a se est\u{e1} iniciando. Vuelve a intentarlo en un momento.".into()
      }
      Self::Starting => "Firefox is still starting. Try again in a moment.".into(),
      Self::Unconfirmed if spanish => {
        "No se pudo comprobar la cuenta de Qobuz en este momento. Vuelve a intentarlo en un momento.".into()
      }
      Self::Unconfirmed => {
        "The Qobuz account could not be checked just now. Try again in a moment.".into()
      }
      Self::Expired => "The Firefox session expired. Sign in again in the Qobuz settings.".into(),
      Self::QobuzOutage(status) => qobuz_outage_message(*status, spanish),
      Self::Message(message) => message.clone(),
    }
  }
}

impl From<&str> for AccessError {
  fn from(message: &str) -> Self {
    Self::Message(message.into())
  }
}

impl From<String> for AccessError {
  fn from(message: String) -> Self {
    Self::Message(message)
  }
}

#[derive(Default)]
struct State {
  connection: Option<BrowserConnection>,
  revision: u64,
  last_form: Value,
  notice: Option<AccessError>,
  last_warm: Option<Instant>,
}
pub struct AccessController {
  pub host: Host,
  state: Mutex<State>,
  network: reqwest::Client,
  managed: OnceLock<Value>,
  activation: Mutex<()>,
  /// What the last wait for the account found, for those who waited with it.
  waited: Mutex<Option<(Instant, Result<(), AccessError>)>>,
  /// The account whose data the caches may hold.
  account: std::sync::Mutex<Option<u64>>,
  /// Firefox answered with another account: nothing signs in until the caches
  /// of the previous one are gone ([`Self::account_cleared`]).
  changed: AtomicBool,
}

/// The settings form and the startup load wait this long for the account: the
/// host gives the form 15 s, and what they ask runs under the account's lock.
const FORM_WAIT: Duration = Duration::from_secs(8);
/// "Retry connection" asks, and then the form it answers with asks again.
const VERIFY_WAIT: Duration = Duration::from_secs(5);

/// Whether the helper has, or may have again, an account to give.
fn answers(setup: &Value) -> bool {
  matches!(setup["phase"].as_str(), Some("verify" | "ready")) || lapsed(setup)
}
/// At sign-in only because the session looked expired; the user chose nothing.
fn lapsed(setup: &Value) -> bool {
  setup["phase"] == "login" && setup["recoverable"] == true
}
impl AccessController {
  pub fn new(_directory: &Path) -> Self {
    Self {
      host: Host::default(),
      managed: OnceLock::new(),
      activation: Mutex::new(()),
      waited: Mutex::new(None),
      account: Default::default(),
      changed: AtomicBool::new(false),
      state: Mutex::new(State::default()),
      network: qobuz_api::tls::client(|| {
        reqwest::Client::builder()
          .no_proxy()
          .redirect(reqwest::redirect::Policy::none())
          .connect_timeout(Duration::from_secs(2))
          .timeout(Duration::from_secs(19))
      })
      .expect("loopback transport"),
    }
  }
  pub fn configure(&self, value: Value) {
    let _ = self.managed.set(value);
  }
  /// Signs in with the account Firefox has.
  async fn accept(
    &self,
    api: &QobuzClient,
    connection: &BrowserConnection,
    wait: Duration,
  ) -> Result<(), AccessError> {
    let (app, session) = self.browser_account(connection, wait, false).await?;
    if let Some(current) = api.session().await {
      return self.take_over(api, &current.user_auth_token, session).await;
    }
    self.admit(session.user_id)?;
    let user = session.user_id;
    api
      .configure_browser(app, session)
      .await
      .map_err(|_| AccessError::from("Firefox account validation failed"))?;
    *self.account.lock().unwrap_or_else(|poison| poison.into_inner()) = Some(user);
    Ok(())
  }
  async fn complete_session(
    &self,
    api: &QobuzClient,
    connection: &BrowserConnection,
    setup: &Value,
  ) -> Result<(), AccessError> {
    let _activation = self.activation.lock().await;
    if !api.is_logged_in().await || lapsed(setup) {
      self.accept(api, connection, FORM_WAIT).await?;
    }
    if setup["phase"] == "verify" {
      if let Err(error) = self.request(connection, "setup", json!({"action":"verified"})).await {
        api.logout().await;
        return Err(error);
      }
    }
    self.state.lock().await.notice = None;
    Ok(())
  }
  /// The helper the host started, taken on first use: the settings form can
  /// open before the startup load has run.
  async fn connection(&self) -> Result<Option<BrowserConnection>, AccessError> {
    let mut state = self.state.lock().await;
    if state.connection.is_none() {
      let value = self.managed.get().cloned().unwrap_or(Value::Null);
      if value["protocol"] == 1 {
        let connection: BrowserConnection =
          serde_json::from_value(value).map_err(|_| "Invalid desktop connection")?;
        connection.validate()?;
        state.connection = Some(connection);
      }
    }
    Ok(state.connection.clone())
  }
  pub async fn load(&self, api: &QobuzClient) -> Result<(), AccessError> {
    if let Some(connection) = self.connection().await? {
      let setup = self.request(&connection, "setup", json!({})).await?;
      if answers(&setup) {
        match self.complete_session(api, &connection, &setup).await {
          Ok(()) | Err(AccessError::Starting) => {}
          Err(error) => self.state.lock().await.notice = Some(error),
        }
      }
    }
    Ok(())
  }
  pub async fn refresh(&self, api: &QobuzClient) -> Result<(), AccessError> {
    let connection = self
      .state
      .lock()
      .await
      .connection
      .clone()
      .ok_or("Open the Qobuz plugin settings and sign in with Firefox")?;
    let setup = self.request(&connection, "setup", json!({})).await?;
    if !answers(&setup) {
      return Err("Sign in with Firefox in the Qobuz plugin settings.".into());
    }
    self.complete_session(api, &connection, &setup).await
  }
  pub async fn warm(&self) {
    let connection = {
      let mut state = self.state.lock().await;
      if state.last_warm.is_some_and(|at| at.elapsed() < Duration::from_secs(10)) {
        return;
      }
      let Some(connection) = state.connection.clone() else { return };
      state.last_warm = Some(Instant::now());
      connection
    };
    let _ =
      tokio::time::timeout(Duration::from_secs(2), self.request(&connection, "warm", json!({})))
        .await;
  }
  pub async fn resolve(
    &self,
    track: u64,
    quality: u32,
    metadata: Option<Value>,
    purpose: Option<&str>,
    wait: Duration,
  ) -> Result<Value, AccessError> {
    let connection = self
      .state
      .lock()
      .await
      .connection
      .clone()
      .ok_or("Open the Qobuz plugin settings and sign in with Firefox")?;
    self
      .request_waiting(
        &connection,
        "resolve",
        json!({"track":track.to_string(),"quality":quality,"metadata":metadata,"purpose":purpose}),
        wait,
      )
      .await
  }
  pub async fn stop(&self, resource: &str) {
    let connection = self.state.lock().await.connection.clone();
    if let Some(connection) = connection {
      let _ = tokio::time::timeout(
        Duration::from_secs(1),
        self.request(&connection, "stop", json!({"ticket":resource})),
      )
      .await;
    }
  }
  pub async fn inspect(&self, api: &QobuzClient) -> Value {
    json!({"signed_in":api.is_logged_in().await,"pending":false})
  }
  pub async fn sign_out(&self, api: &QobuzClient) -> Result<(), AccessError> {
    api.logout().await;
    self.account_cleared();
    let connection = self.state.lock().await.connection.clone();
    if let Some(connection) = connection {
      self.request(&connection, "setup", json!({"action":"disconnect"})).await?;
    }
    Ok(())
  }
  pub async fn apply(&self, api: &QobuzClient, language: &str, payload: Value) -> Value {
    let outcome = self.apply_action(api, &payload).await;
    self.state.lock().await.notice = outcome.err();
    self.form(api, language).await
  }
  async fn apply_action(&self, api: &QobuzClient, payload: &Value) -> Result<(), AccessError> {
    if payload["revision"].as_u64() != Some(self.state.lock().await.revision) {
      return Err("Reopen settings and try again.".into());
    }
    let connection = self
      .state
      .lock()
      .await
      .connection
      .clone()
      .ok_or("Restart Qobuz to connect its desktop helper")?;
    let action = payload["action"].as_str().unwrap_or("");
    match action {
      "verify" => {
        self.accept(api, &connection, VERIFY_WAIT).await?;
        self.request(&connection, "setup", json!({"action":"verified"})).await?;
      }
      "sign_out" => {
        self.request(&connection, "setup", json!({"action":"disconnect"})).await?;
        api.logout().await;
        self.account_cleared();
      }
      "select" | "login" | "cancel" | "detect" | "change" => {
        if action != "cancel" {
          api.logout().await;
          self.account_cleared();
        }
        self
          .request(
            &connection,
            "setup",
            json!({"action":action,
          "mode":payload["values"]["mode"].as_str().unwrap_or("native"),
          "path":payload["values"]["firefox"].as_str().unwrap_or(""),
          "ffmpeg":payload["values"]["ffmpeg"].as_str().unwrap_or("")}),
          )
          .await?;
      }
      _ => return Err("Unknown browser setup action".into()),
    }
    Ok(())
  }
}
#[cfg(test)]
pub(crate) mod recovery_tests;
#[cfg(test)]
mod tests;
