use super::RpcFault;
use crate::{
  access::{AccessController, Renewal},
  history::PlaybackJournal,
};
use qobuz_api::QobuzClient;
use std::{
  path::PathBuf,
  sync::{atomic::AtomicBool, Arc, Mutex},
  time::Duration,
};
use tokio::sync::OnceCell;

pub(crate) struct SessionContext {
  pub directory: PathBuf,
  pub cache: PathBuf,
  pub network: AtomicBool,
  pub api: QobuzClient,
  pub access: Arc<AccessController>,
  pub journal: PlaybackJournal,
  loaded: OnceCell<()>,
  locale: Mutex<String>,
}

impl SessionContext {
  pub fn new(directory: PathBuf, cache: PathBuf) -> Self {
    let api = QobuzClient::new().expect("catalog transport");
    let access = Arc::new(AccessController::new(&directory));
    api.renew_with(Arc::new(Renewal(access.clone())));
    Self {
      api,
      access,
      journal: PlaybackJournal::new(&directory),
      directory,
      cache,
      network: AtomicBool::new(true),
      loaded: OnceCell::new(),
      locale: Mutex::new("en".into()),
    }
  }

  pub async fn load(&self) -> Result<(), RpcFault> {
    if !self.network.load(std::sync::atomic::Ordering::Relaxed) {
      return Ok(());
    }
    self
      .loaded
      .get_or_try_init(|| async {
        let spanish = self.language().as_deref() == Some("es");
        self.access.load(&self.api).await.map_err(|error| error.into_fault(-32000, spanish))?;
        self.journal.recover().await.map_err(|error| RpcFault::new(-32000, error))?;
        if let Some(language) = self.language() {
          self.api.set_locale(language).await;
        }
        Ok::<(), RpcFault>(())
      })
      .await
      .copied()
  }

  /// Waits for the account before a call takes the account lock, up to
  /// `budget`. The call itself signs in, or says why it cannot.
  pub async fn await_account(&self, budget: Duration) -> Result<(), RpcFault> {
    if !self.network.load(std::sync::atomic::Ordering::Relaxed) || self.api.is_logged_in().await {
      return Ok(());
    }
    let spanish = self.language().as_deref() == Some("es");
    self
      .access
      .await_account(&self.api, budget)
      .await
      .map_err(|error| error.into_fault(-32001, spanish))
  }

  pub async fn require_identity(&self) -> Result<(), RpcFault> {
    if !self.network.load(std::sync::atomic::Ordering::Relaxed) {
      return Err(RpcFault::new(-32000, "Qobuz needs network permission"));
    }
    self.load().await?;
    if !self.api.is_logged_in().await {
      let spanish = self.language().as_deref() == Some("es");
      self.access.refresh(&self.api).await.map_err(|error| error.into_fault(-32001, spanish))?;
    }
    if self.api.is_logged_in().await {
      Ok(())
    } else {
      Err(RpcFault::new(-32001, "Sign in with Firefox in the Qobuz plugin settings."))
    }
  }

  pub fn set_locale(&self, locale: &str) {
    *self.locale.lock().unwrap_or_else(|poison| poison.into_inner()) = locale.to_owned();
  }

  pub fn language(&self) -> Option<String> {
    self
      .locale
      .lock()
      .unwrap_or_else(|poison| poison.into_inner())
      .split(['-', '_'])
      .next()
      .filter(|language| language.len() == 2)
      .map(str::to_lowercase)
  }
}
