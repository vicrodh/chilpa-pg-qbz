//! A cold start, an expiry that was not one, and a session Qobuz rejected, as
//! the plugin sees them through a scripted helper on the loopback.
use super::*;
use crate::runtime::Runtime;
use qobuz_api::ApiError;
use std::sync::{Arc, Mutex as Held};
use tokio::{
  io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
  net::TcpListener,
};

type Script = dyn Fn(&str, &Value) -> (u16, Value) + Send + Sync;

/// Answers each call with what the script says; "hold" is a pause in ms.
pub(crate) struct Helper {
  pub(crate) endpoint: Value,
  heard: Arc<Held<Vec<(String, Value)>>>,
  worker: tokio::task::JoinHandle<()>,
}
impl Helper {
  pub(crate) async fn new(
    script: impl Fn(&str, &Value) -> (u16, Value) + Send + Sync + 'static,
  ) -> Self {
    let _ = rustls::crypto::aws_lc_rs::default_provider().install_default();
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let endpoint =
      json!({"protocol":1,"port":listener.local_addr().unwrap().port(),"key":"x".repeat(43)});
    let heard = Arc::new(Held::new(Vec::new()));
    let (noted, script): (_, Arc<Script>) = (heard.clone(), Arc::new(script));
    let worker = tokio::spawn(async move {
      loop {
        let (socket, _) = listener.accept().await.unwrap();
        let (noted, script) = (noted.clone(), script.clone());
        tokio::spawn(async move {
          let mut reader = BufReader::new(socket);
          let mut line = String::new();
          reader.read_line(&mut line).await.unwrap();
          let path = line.split(' ').nth(1).unwrap().trim_start_matches('/').to_string();
          let mut length = 0;
          loop {
            line.clear();
            reader.read_line(&mut line).await.unwrap();
            if line == "\r\n" {
              break;
            }
            if let Some(value) = line.to_ascii_lowercase().strip_prefix("content-length:") {
              length = value.trim().parse().unwrap();
            }
          }
          let mut bytes = vec![0; length];
          reader.read_exact(&mut bytes).await.unwrap();
          let body: Value = serde_json::from_slice(&bytes).unwrap();
          noted.lock().unwrap().push((path.clone(), body.clone()));
          let (status, reply) = script(&path, &body);
          tokio::time::sleep(Duration::from_millis(reply["hold"].as_u64().unwrap_or(0))).await;
          let text = reply.to_string();
          let size = text.len();
          let answer = format!(
            "HTTP/1.1 {status} X\r\nContent-Length: {size}\r\nConnection: close\r\n\r\n{text}"
          );
          let _ = reader.get_mut().write_all(answer.as_bytes()).await;
        });
      }
    });
    Self { endpoint, heard, worker }
  }
  pub(crate) fn asked(&self, path: &str) -> Vec<Value> {
    let heard = self.heard.lock().unwrap();
    heard.iter().filter(|(called, _)| called == path).map(|(_, body)| body.clone()).collect()
  }
  fn access(&self) -> AccessController {
    let access = AccessController::new(Path::new("unused"));
    access.configure(self.endpoint.clone());
    access
  }
}
impl Drop for Helper {
  fn drop(&mut self) {
    self.worker.abort();
  }
}

pub(crate) fn account(token: &str, user: u64) -> (u16, Value) {
  (
    200,
    json!({"app_id":"123456789","session":{"user_auth_token":token,"user_id":user,"email":"",
    "display_name":"Fixture","subscription_label":"","entitlements":{},"country_code":null,"language_code":null}}),
  )
}
pub(crate) fn setup(phase: &str, recoverable: bool) -> (u16, Value) {
  (200, json!({"phase":phase,"recoverable":recoverable,"found":[],"mode":"native","snap":false}))
}
pub(crate) fn starting() -> (u16, Value) {
  (503, json!({"code":"starting","error":"x","hold":20}))
}
fn lapsed() -> (u16, Value) {
  (401, json!({"code":"session_expired","error":"x"}))
}
/// Callers that ask for the account at the same moment.
async fn together(
  callers: usize,
  access: &Arc<AccessController>,
  api: &QobuzClient,
) -> Vec<Result<(), AccessError>> {
  let mut waits = tokio::task::JoinSet::new();
  for _ in 0..callers {
    let (access, api) = (access.clone(), api.clone());
    waits.spawn(async move { access.await_account(&api, Duration::from_secs(10)).await });
  }
  waits.join_all().await
}
async fn token(api: &QobuzClient) -> String {
  api.auth_token().await.unwrap_or_default()
}

#[tokio::test]
async fn a_browser_still_starting_is_waited_for_and_shared() {
  let calls = Arc::new(Held::new(0));
  let seen = calls.clone();
  let helper = Helper::new(move |path, _| match path {
    "session" => {
      *seen.lock().unwrap() += 1;
      if *seen.lock().unwrap() < 3 {
        starting()
      } else {
        account("t", 42)
      }
    }
    _ => setup("ready", false),
  })
  .await;
  let access = Arc::new(helper.access());
  let api = QobuzClient::new().unwrap();
  let outcomes = together(12, &access, &api).await;
  assert!(outcomes.iter().all(Result::is_ok), "{outcomes:?}");
  assert_eq!(*calls.lock().unwrap(), 3, "twelve callers asked once per answer");
  access.load(&api).await.unwrap();
  assert!(api.is_logged_in().await);
}

#[tokio::test]
async fn a_start_past_the_time_of_a_call_is_retryable_and_not_a_sign_in() {
  let helper = Helper::new(|path, _| match path {
    "session" => starting(),
    _ => setup("ready", false),
  })
  .await;
  let access = helper.access();
  let api = QobuzClient::new().unwrap();
  let error = access.await_account(&api, Duration::from_millis(700)).await.unwrap_err();
  assert_eq!(error, AccessError::Starting);
  let fault = error.into_fault(-32001, false);
  assert_eq!(fault.code, -32000);
  assert!(fault.data.as_ref().unwrap()["retry_after_ms"].as_u64().is_some());
  assert!(fault.message.contains("still starting"), "{}", fault.message);
  // What each call asks of the helper fits the 20 s of the host's relay.
  assert!(helper.asked("session").iter().all(|body| body["wait"].as_f64().unwrap() <= 17.0));
  // The settings say it too, and offer no sign-in for it.
  let form = access.form(&api, "en").await;
  assert!(form["wizard"]["description"].as_str().unwrap().contains("still starting"), "{form}");
}

#[tokio::test]
async fn an_expired_session_is_said_at_once_to_everyone_waiting() {
  let helper = Helper::new(|path, _| match path {
    "session" => (401, json!({"code":"session_expired","error":"x","hold":50})),
    _ => setup("ready", false),
  })
  .await;
  let access = Arc::new(helper.access());
  let api = QobuzClient::new().unwrap();
  for outcome in together(8, &access, &api).await {
    let fault = outcome.unwrap_err().into_fault(-32001, false);
    assert_eq!(fault.code, -32001);
  }
  assert_eq!(helper.asked("session").len(), 1);
}

#[tokio::test]
async fn a_false_expiry_heals_without_the_user_and_a_sign_out_does_not() {
  let recoverable = Arc::new(Held::new(true));
  let state = recoverable.clone();
  let helper = Helper::new(move |path, _| match path {
    "session" => account("t", 42),
    _ => setup("login", *state.lock().unwrap()),
  })
  .await;
  for (healing, signed_in) in [(false, false), (true, true)] {
    *recoverable.lock().unwrap() = healing;
    let access = helper.access();
    let api = QobuzClient::new().unwrap();
    access.load(&api).await.unwrap();
    assert_eq!(api.is_logged_in().await, signed_in);
    assert_eq!(access.refresh(&api).await.is_ok(), signed_in);
    let form = access.form(&api, "en").await;
    assert_eq!(form["status"]["phase"] == "ready", signed_in, "{form}");
  }
}

#[tokio::test]
async fn settings_ask_again_for_a_session_that_lapsed_while_connected() {
  let live = Arc::new(Held::new(true));
  let state = live.clone();
  let helper = Helper::new(move |path, _| match (path, *state.lock().unwrap()) {
    ("session", true) => account("t", 42),
    ("session", false) => lapsed(),
    (_, true) => setup("ready", false),
    (_, false) => setup("login", true),
  })
  .await;
  let access = helper.access();
  let api = QobuzClient::new().unwrap();
  access.load(&api).await.unwrap();
  *live.lock().unwrap() = false;
  let form = access.form(&api, "en").await;
  assert_eq!(form["status"]["phase"], "pending", "{form}");
  assert_eq!(form["form"]["actions"][0]["key"], "login");
}

#[tokio::test]
async fn a_rejected_token_is_renewed_past_the_cache() {
  let helper = Helper::new(|path, body| match path {
    "session" if body["refresh"] == true => account("new", 42),
    "session" => account("old", 42),
    _ => setup("ready", false),
  })
  .await;
  let access = helper.access();
  let api = QobuzClient::new().unwrap();
  access.load(&api).await.unwrap();
  assert_eq!(token(&api).await, "old");
  access.renew_session(&api, "old").await.unwrap();
  assert_eq!(token(&api).await, "new");
}

#[tokio::test]
async fn a_renewal_does_not_undo_a_sign_out() {
  let helper = Helper::new(|path, body| match path {
    "session" if body["refresh"] == true => {
      let (status, mut reply) = account("new", 42);
      reply["hold"] = json!(100);
      (status, reply)
    }
    "session" => account("old", 42),
    _ => setup("ready", false),
  })
  .await;
  let access = helper.access();
  let api = QobuzClient::new().unwrap();
  access.load(&api).await.unwrap();
  let (renewed, _) = tokio::join!(access.renew_session(&api, "old"), async {
    tokio::time::sleep(Duration::from_millis(30)).await;
    access.sign_out(&api).await.unwrap();
  });
  assert!(renewed.is_err());
  assert!(!api.is_logged_in().await);
  // Signed out, or signing in, the helper is not even asked.
  let waiting = Helper::new(|_, _| setup("waiting", false)).await;
  let access = waiting.access();
  api
    .configure_browser(
      "1".into(),
      serde_json::from_value(account("old", 42).1["session"].clone()).unwrap(),
    )
    .await
    .unwrap();
  assert!(access.renew_session(&api, "old").await.is_err());
  assert!(waiting.asked("session").is_empty());
}

#[tokio::test]
async fn a_renewal_that_finds_the_browser_starting_or_qobuz_down_says_so() {
  for (reply, expected) in [
    (starting(), "still starting"),
    ((502, json!({"code":"qobuz_outage","status":503})), "503"),
    (lapsed(), "expired"),
  ] {
    let helper = Helper::new(move |path, body| match path {
      "session" if body["refresh"] == true => reply.clone(),
      "session" => account("old", 42),
      _ => setup("ready", false),
    })
    .await;
    let access = helper.access();
    let api = QobuzClient::new().unwrap();
    access.load(&api).await.unwrap();
    let error = access.renew_session(&api, "old").await.unwrap_err().to_string();
    assert!(error.contains(expected), "{error}");
  }
}

#[tokio::test]
async fn a_renewal_that_fails_in_passing_does_not_ask_for_a_sign_in() {
  let unconfirmed = (503, json!({"code":"unconfirmed","error":"x"}));
  for reply in [unconfirmed, (409, json!({"error":"x"})), (500, json!({})), (200, json!({}))] {
    let helper = Helper::new(move |path, body| match path {
      "session" if body["refresh"] == true => reply.clone(),
      "session" => account("old", 42),
      _ => setup("ready", false),
    })
    .await;
    let access = helper.access();
    let api = QobuzClient::new().unwrap();
    access.load(&api).await.unwrap();
    let error = access.renew_session(&api, "old").await.unwrap_err();
    assert!(matches!(error, ApiError::SessionUnconfirmed), "{error}");
    // The session stays: the next renewal may find it good.
    assert!(api.is_logged_in().await);
    helper.worker.abort();
    tokio::time::sleep(Duration::from_millis(20)).await;
    let error = access.renew_session(&api, "old").await.unwrap_err();
    assert!(matches!(error, ApiError::SessionUnconfirmed), "gone: {error}");
  }
  let fault = crate::runtime::RpcFault::from(ApiError::SessionUnconfirmed);
  assert_eq!((fault.code, fault.data), (-32000, Some(json!({"retry_after_ms":15000}))));
}

#[tokio::test]
async fn a_check_that_cannot_tell_is_retryable_and_not_a_sign_in() {
  let helper = Helper::new(|path, _| match path {
    "session" => (503, json!({"code":"unconfirmed","error":"x"})),
    _ => setup("ready", false),
  })
  .await;
  let access = helper.access();
  let api = QobuzClient::new().unwrap();
  let error = access.await_account(&api, Duration::from_secs(5)).await.unwrap_err();
  assert_eq!(error, AccessError::Unconfirmed);
  for spanish in [false, true] {
    let fault = error.clone().into_fault(-32001, spanish);
    assert_eq!((fault.code, fault.data.is_some()), (-32000, true));
  }
  // Asked once: only a browser still starting is waited for.
  assert_eq!(helper.asked("session").len(), 1);
}

/// Changing the account on purpose is let in at once; only one that Firefox
/// changed by itself has to wait.
#[tokio::test]
async fn an_account_changed_through_the_settings_is_let_in() {
  for action in ["select", "login", "detect", "change", "sign_out", "logout"] {
    let user = Arc::new(Held::new(42));
    let current = user.clone();
    let helper = Helper::new(move |path, _| match path {
      "session" => account("t", *current.lock().unwrap()),
      _ => setup("ready", false),
    })
    .await;
    let access = helper.access();
    let api = QobuzClient::new().unwrap();
    access.load(&api).await.unwrap();
    let form = access.form(&api, "en").await;
    *user.lock().unwrap() = 43;
    if action == "logout" {
      access.sign_out(&api).await.unwrap();
    } else {
      access.apply(&api, "en", json!({"action":action,"revision":form["revision"]})).await;
    }
    assert!(!access.account_changed(), "{action}");
    access.refresh(&api).await.unwrap_or_else(|error| panic!("{action}: {error:?}"));
    assert_eq!(api.session().await.unwrap().user_id, 43, "{action}");
  }
}

#[tokio::test]
async fn another_account_found_by_a_renewal_waits_for_a_clean_slate() {
  let helper = Helper::new(|path, body| match path {
    "session" if body["refresh"] == true => account("other", 43),
    "session" => account("old", 42),
    _ => setup("ready", false),
  })
  .await;
  let directory = tempfile::tempdir().unwrap();
  let runtime = Runtime::at(directory.path().into());
  let session = runtime.session();
  session.access.configure(helper.endpoint.clone());
  session.require_identity().await.unwrap();
  runtime.catalog().memo.put("home", Duration::from_secs(300), &json!({"of":42}));
  assert!(session.access.renew_session(&session.api, "old").await.is_err());
  // Reads under way find no session, neither the first account's nor the other's.
  assert!(!session.api.is_logged_in().await);
  assert!(session.require_identity().await.is_err());
  assert!(runtime.catalog().memo.get("home").is_some());
  // The next call waits for them, forgets what was read and only then signs in.
  runtime.call("link.resolve", json!({"url":"x"})).await.unwrap();
  assert!(runtime.catalog().memo.get("home").is_none());
  session.require_identity().await.unwrap();
  assert_eq!(session.api.session().await.unwrap().user_id, 42);
}

#[tokio::test]
async fn a_catalog_call_waits_for_a_cold_start_without_holding_the_settings() {
  let helper = Helper::new(|path, _| match path {
    "session" => starting(),
    _ => setup("login", true),
  })
  .await;
  let directory = tempfile::tempdir().unwrap();
  let runtime = Runtime::at(directory.path().into());
  runtime.session().access.configure(helper.endpoint.clone());
  let reader = runtime.clone();
  let read = tokio::spawn(async move { reader.call("search", json!({"text":"x"})).await });
  tokio::time::sleep(Duration::from_millis(200)).await;
  assert!(!read.is_finished());
  let status = tokio::time::timeout(Duration::from_secs(3), runtime.call("auth.status", json!({})));
  assert_eq!(status.await.expect("held by the read").unwrap()["signed_in"], false);
  read.abort();
}

/// Whether each of Chilpa's two timers runs on a form, as v0.1.5 decides it:
/// PluginManager's accountSetupPoll, which empties the form on every read, and
/// PluginSettingsForm's own, which keeps it.
fn timers(form: &Value) -> (bool, bool) {
  let wizard = &form["wizard"];
  let emptying = matches!(form["status"]["phase"].as_str(), Some("pending" | "running"))
    && wizard["waiting"] != false;
  let keeping = wizard["waiting"] == true && wizard["refresh_ms"].as_u64().unwrap_or(0) > 0;
  (emptying, keeping)
}

#[tokio::test]
async fn waiting_for_firefox_is_said_and_read_again_without_emptying_the_form() {
  let phase = Arc::new(Held::new("waiting"));
  let now = phase.clone();
  let helper = Helper::new(move |_, _| setup(*now.lock().unwrap(), false)).await;
  let api = QobuzClient::new().unwrap();
  for (language, step, every, label, described) in [
    (
      "en",
      "waiting",
      5000,
      "Waiting for Firefox\u{2026}",
      ["in the Firefox window", "ten minutes"],
    ),
    (
      "es",
      "waiting",
      5000,
      "Esperando a Firefox\u{2026}",
      ["en la ventana de Firefox", "diez minutos"],
    ),
    (
      "en",
      "checking",
      3000,
      "Checking your Qobuz session\u{2026}",
      ["that Firefox kept", "by itself"],
    ),
    (
      "es",
      "checking",
      3000,
      "Comprobando tu sesi\u{f3}n de Qobuz\u{2026}",
      ["que Firefox conserva", "se actualiza sola"],
    ),
  ] {
    *phase.lock().unwrap() = step;
    let access = helper.access();
    let form = access.form(&api, language).await;
    assert_eq!(timers(&form), (false, true), "{form}");
    assert_eq!(form["status"]["phase"], "waiting");
    assert_eq!(form["status"]["label"], label);
    assert_eq!(form["wizard"]["refresh_ms"], every);
    let description = form["wizard"]["description"].as_str().unwrap();
    let alone =
      if language == "en" { "no need to press anything" } else { "no hace falta presionar nada" };
    for part in described.into_iter().chain([alone]) {
      assert!(description.contains(part), "{description}");
    }
    assert_eq!(form["form"]["actions"].as_array().unwrap().len(), 1);
    assert_eq!(form["form"]["actions"][0]["key"], "cancel");
    // Read again, not a byte of it moves: nothing is drawn anew.
    if language == "en" {
      tokio::time::sleep(Duration::from_millis(1100)).await;
    }
    assert_eq!(access.form(&api, language).await.to_string(), form.to_string());
  }
}

#[tokio::test]
async fn the_end_of_the_wait_stops_the_reads_and_is_announced_once() {
  let state = Arc::new(Held::new(json!({"phase":"waiting"})));
  let now = state.clone();
  let helper = Helper::new(move |path, body| {
    let mut state = now.lock().unwrap();
    match (path, body["action"].as_str()) {
      ("session", _) => return account("t", 42),
      (_, Some("cancel")) => *state = json!({"phase":"login"}),
      (_, Some("verified")) => *state = json!({"phase":"ready"}),
      _ => {}
    }
    (200, state.clone())
  })
  .await;
  let api = QobuzClient::new().unwrap();
  let access = helper.access();
  // What Chilpa reads as a sign-in that just finished.
  let finished = |before: &Value, after: &Value| {
    before["status"]["phase"] != "ready" && after["status"]["phase"] == "ready"
  };
  let mut forms = vec![access.form(&api, "en").await];
  for next in ["checking", "verify", "verify"] {
    *state.lock().unwrap() = json!({"phase":next});
    forms.push(access.form(&api, "en").await);
  }
  assert_eq!(forms.windows(2).filter(|pair| finished(&pair[0], &pair[1])).count(), 1);
  let waits: Vec<bool> = forms.iter().map(|form| form["wizard"]["waiting"] == true).collect();
  assert_eq!(waits, [true, true, false, false]);
  assert_eq!(forms[2]["status"]["phase"], "ready");
  assert_eq!(forms[2]["status"]["label"], "Qobuz account");
  assert_eq!(timers(&forms[2]), (false, false));

  // An error and Cancel both go back to the sign-in, and nothing reads on.
  let access = helper.access();
  let api = QobuzClient::new().unwrap();
  let failed = json!({"phase":"login","problem":"Sign-in did not complete."});
  for (end, notices) in [(failed, 1), (Value::Null, 0)] {
    *state.lock().unwrap() = json!({"phase":"waiting"});
    let waiting = access.form(&api, "en").await;
    if end.is_null() {
      let press = json!({"revision":waiting["revision"],"action":"cancel","values":{}});
      access.apply(&api, "en", press).await;
    } else {
      *state.lock().unwrap() = end;
    }
    let form = access.form(&api, "en").await;
    assert_ne!(form["revision"], waiting["revision"]);
    assert_eq!(form["status"]["phase"], "pending");
    assert_eq!(form["form"]["actions"][0]["key"], "login");
    assert_eq!(form["notices"].as_array().unwrap().len(), notices);
    assert_eq!(timers(&form), (false, false));
  }
}
