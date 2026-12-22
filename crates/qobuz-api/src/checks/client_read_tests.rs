//! A read that was answered 401 renews the session and is repeated once; what
//! an answer that is not a success says names its status and never its body.
//! Everything here goes to a fixture on the loopback (`QobuzClient::redirect`).
use crate::client::*;
use crate::client_read::SessionRenewal;
use serde_json::json;
use std::{
  future::Future,
  pin::Pin,
  sync::{
    atomic::{AtomicUsize, Ordering},
    Arc, Mutex,
  },
  time::Duration,
};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

const SECRET: &str = "body-secret";

/// Answers by path and token; each request is noted as both.
struct Service {
  origin: String,
  heard: Arc<Mutex<Vec<(String, String)>>>,
  task: tokio::task::JoinHandle<()>,
}
impl Service {
  async fn answering(reply: impl Fn(&str, &str) -> (u16, Value) + Send + Sync + 'static) -> Self {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let origin = format!("http://{}", listener.local_addr().unwrap());
    let heard = Arc::new(Mutex::new(Vec::new()));
    let (noted, reply) = (heard.clone(), Arc::new(reply));
    let task = tokio::spawn(async move {
      loop {
        let (mut socket, _) = listener.accept().await.unwrap();
        let (noted, reply) = (noted.clone(), reply.clone());
        tokio::spawn(async move {
          let mut bytes = Vec::new();
          let mut chunk = [0; 4096];
          let head = loop {
            let count = socket.read(&mut chunk).await.unwrap_or(0);
            if count == 0 {
              return;
            }
            bytes.extend_from_slice(&chunk[..count]);
            if let Some(end) = bytes.windows(4).position(|part| part == b"\r\n\r\n") {
              break String::from_utf8_lossy(&bytes[..end]).to_string();
            }
          };
          let path = head.split(' ').nth(1).unwrap().split('?').next().unwrap();
          let path = path.trim_start_matches("/api.json/0.2").to_string();
          let token = head
            .lines()
            .find_map(|line| line.strip_prefix("x-user-auth-token: "))
            .unwrap_or_default()
            .to_string();
          noted.lock().unwrap().push((path.clone(), token.clone()));
          let (status, body) = reply(&path, &token);
          let body = body.to_string();
          let length = body.len();
          let answer = format!(
            "HTTP/1.1 {status} X\r\nContent-Length: {length}\r\nConnection: close\r\n\r\n{body}"
          );
          let _ = socket.write_all(answer.as_bytes()).await;
        });
      }
    });
    Self { origin, heard, task }
  }
  fn count(&self) -> usize {
    self.heard.lock().unwrap().len()
  }
}
impl Drop for Service {
  fn drop(&mut self) {
    self.task.abort();
  }
}

fn session(token: &str) -> UserSession {
  serde_json::from_value(json!({"user_auth_token":token,"user_id":42,"email":"",
    "display_name":"Fixture","subscription_label":"","entitlements":{},
    "country_code":null,"language_code":null}))
  .unwrap()
}

/// Gives the account the `next` token, or fails, after a pause.
struct Renewal {
  next: Option<&'static str>,
  failure: fn() -> ApiError,
  asked: AtomicUsize,
}
impl SessionRenewal for Renewal {
  fn renew(
    &self,
    api: QobuzClient,
    rejected: String,
  ) -> Pin<Box<dyn Future<Output = Result<()>> + Send + '_>> {
    Box::pin(async move {
      self.asked.fetch_add(1, Ordering::SeqCst);
      tokio::time::sleep(Duration::from_millis(50)).await;
      match self.next {
        Some(next) if api.replace_session(&rejected, session(next)).await => Ok(()),
        _ => Err((self.failure)()),
      }
    })
  }
}

async fn client(service: &Service, next: Option<&'static str>) -> (QobuzClient, Arc<Renewal>) {
  failing(service, next, || ApiError::AuthenticationError("renewal failed".into())).await
}

async fn failing(
  service: &Service,
  next: Option<&'static str>,
  failure: fn() -> ApiError,
) -> (QobuzClient, Arc<Renewal>) {
  let _ = rustls::crypto::aws_lc_rs::default_provider().install_default();
  let mut api = QobuzClient::new().unwrap();
  api.origin = Some(service.origin.clone());
  api.configure_browser("123".into(), session("old")).await.unwrap();
  let renewal = Arc::new(Renewal { next, failure, asked: AtomicUsize::new(0) });
  api.renew_with(renewal.clone());
  (api, renewal)
}

fn tracks() -> Value {
  json!({"tracks":{"items":[],"total":0,"offset":0,"limit":5}})
}

/// Only the renewed token is good.
async fn expired() -> Service {
  Service::answering(|_, token| match token {
    "new" => (200, tracks()),
    _ => (401, json!({"message":SECRET})),
  })
  .await
}

#[tokio::test]
async fn a_rejected_read_renews_the_session_and_is_repeated_once() {
  let service = expired().await;
  let (api, renewal) = client(&service, Some("new")).await;
  assert!(api.search_tracks("x", 5, 0, None).await.unwrap().items.is_empty());
  assert_eq!(
    *service.heard.lock().unwrap(),
    [("/track/search", "old"), ("/track/search", "new")]
      .map(|(path, token)| (path.to_string(), token.to_string()))
  );
  assert_eq!(renewal.asked.load(Ordering::SeqCst), 1);
  // A POST that only reads is repeated too.
  let (api, _) = client(&service, Some("new")).await;
  assert!(api.get_tracks_batch(&[7]).await.unwrap().is_empty());
}

#[tokio::test]
async fn a_good_session_sends_one_request_and_renews_nothing() {
  let service = Service::answering(|_, _| (200, tracks())).await;
  let (api, renewal) = client(&service, Some("new")).await;
  api.search_tracks("x", 5, 0, None).await.unwrap();
  assert_eq!((service.count(), renewal.asked.load(Ordering::SeqCst)), (1, 0));
}

#[tokio::test]
async fn a_token_that_stays_rejected_does_not_loop() {
  // The account was confirmed with the same token, or with a new one that is
  // rejected as well.
  for next in ["old", "newer"] {
    let service = Service::answering(|_, _| (401, json!({"message":SECRET}))).await;
    let (api, renewal) = client(&service, Some(next)).await;
    let error = api.search_tracks("x", 5, 0, None).await.unwrap_err();
    assert!(matches!(error, ApiError::AuthenticationError(_)), "{error}");
    assert!(error.to_string().contains("401") && !error.to_string().contains(SECRET));
    assert_eq!((service.count(), renewal.asked.load(Ordering::SeqCst)), (2, 1), "{next}");
    // Within the minute each read costs its one request, as before.
    for _ in 0..5 {
      assert!(api.search_tracks("x", 5, 0, None).await.is_err());
    }
    assert_eq!((service.count(), renewal.asked.load(Ordering::SeqCst)), (7, 1), "{next}");
    api.verdict.lock().await.as_mut().unwrap().at -= Duration::from_secs(61);
    assert!(api.search_tracks("x", 5, 0, None).await.is_err());
    assert_eq!(renewal.asked.load(Ordering::SeqCst), 2, "{next}");
  }
}

#[tokio::test]
async fn a_failed_renewal_stands_as_long_as_what_it_found() {
  let cases: [(fn() -> ApiError, u64, &str); 5] = [
    (|| ApiError::AuthenticationError("expired".into()), 60, "expired"),
    (|| ApiError::ServerError(503), 15, "503"),
    (|| ApiError::SessionPending, 5, "still starting"),
    // The helper did not answer, or could not tell: no reason to sign in.
    (|| ApiError::SessionUnconfirmed, 15, "could not be checked"),
    (|| ApiError::ApiResponse("odd".into()), 15, "could not be checked"),
  ];
  for (failure, seconds, says) in cases {
    let service = expired().await;
    let (api, renewal) = failing(&service, None, failure).await;
    for (aged, asked) in [(0, 1), (0, 1), (seconds - 1, 1), (2, 2)] {
      if let Some(verdict) = api.verdict.lock().await.as_mut() {
        verdict.at -= Duration::from_secs(aged);
      }
      let text = api.search_tracks("x", 5, 0, None).await.unwrap_err().to_string();
      assert!(text.contains(says), "{text}");
      assert_eq!(text.to_lowercase().contains("sign in"), false, "{text}");
      assert_eq!(renewal.asked.load(Ordering::SeqCst), asked, "{says} after {aged} s");
    }
  }
}

#[tokio::test]
async fn reads_rejected_together_share_one_renewal() {
  for (next, works, requests) in
    [(Some("new"), true, 24), (Some("old"), false, 24), (None, false, 12)]
  {
    let service = expired().await;
    let (api, renewal) = client(&service, next).await;
    let reads = (0..12).map(|_| api.search_tracks("x", 5, 0, None));
    let results = futures_util::future::join_all(reads).await;
    assert!(results.iter().all(|result| result.is_ok() == works), "{next:?}");
    assert_eq!(renewal.asked.load(Ordering::SeqCst), 1, "{next:?}");
    assert_eq!(service.count(), requests, "{next:?}");
  }
}

#[tokio::test]
async fn a_caller_that_gives_up_leaves_the_renewal_to_the_others() {
  let service = expired().await;
  let (api, renewal) = client(&service, Some("new")).await;
  let hasty = tokio::time::timeout(Duration::from_millis(25), api.search_tracks("x", 5, 0, None));
  let (hasty, patient) = tokio::join!(hasty, api.search_tracks("x", 5, 0, None));
  assert!(hasty.is_err() && patient.is_ok());
  assert_eq!(renewal.asked.load(Ordering::SeqCst), 1);
}

#[tokio::test]
async fn a_rejected_write_is_reported_and_never_repeated() {
  let service = expired().await;
  let (api, renewal) = client(&service, Some("new")).await;
  let ids = [1, 2];
  let failures = [
    api.create_playlist("x", None, false).await.map(drop),
    api.update_playlist(7, Some("x"), None, None).await.map(drop),
    api.delete_playlist(7).await,
    api.add_tracks_to_playlist(7, &ids).await,
    api.remove_tracks_from_playlist(7, &ids).await,
    api.update_playlist_tracks_position(7, &ids, 0).await,
    api.subscribe_playlist(7).await,
    api.unsubscribe_playlist(7).await,
    api.add_favorite("album", "7").await,
    api.remove_favorite("album", "7").await,
  ];
  for (position, failure) in failures.into_iter().enumerate() {
    assert!(failure.is_err(), "write {position} looked accepted");
    let text = failure.unwrap_err().to_string();
    assert!(text.contains("401") && !text.contains(SECRET), "{text}");
  }
  assert_eq!(renewal.asked.load(Ordering::SeqCst), 0);
  let heard = service.heard.lock().unwrap();
  assert_eq!(heard.len(), 10);
  assert!(heard.iter().all(|(_, token)| token == "old"));
}

#[tokio::test]
async fn a_403_is_not_an_expired_session() {
  let service = Service::answering(|_, _| (403, json!({"message":SECRET}))).await;
  let (api, renewal) = client(&service, Some("new")).await;
  let error = api.search_tracks("x", 5, 0, None).await.unwrap_err();
  assert!(matches!(error, ApiError::Forbidden(_)), "{error}");
  assert!(!error.to_string().contains(SECRET));
  assert_eq!((service.count(), renewal.asked.load(Ordering::SeqCst)), (1, 0));
}

#[tokio::test]
async fn a_failed_read_says_its_status_and_never_its_body() {
  let service = Service::answering(|_, _| (418, json!({"message":SECRET}))).await;
  let (api, _) = client(&service, None).await;
  let outcomes = [
    api.search_tracks("q-private", 5, 0, None).await.map(drop),
    api.search_albums("q-private", 5, 0, None).await.map(drop),
    api.search_artists("q-private", 5, 0, None).await.map(drop),
    api.search_playlists("q-private", 5, 0).await.map(drop),
    api.catalog_search("q-private", 5, 0).await.map(drop),
    api.get_similar_artists(1, 5, 0).await.map(drop),
    api.get_artist_tracks(1, 5, 0).await.map(drop),
    api.get_featured_albums("x", 5, 0, None).await.map(drop),
    api.get_genres(None).await.map(drop),
    api.get_discover_index(None).await.map(drop),
    api.get_discover_albums("/discover/newReleases", None, 0, 5).await.map(drop),
    api.get_discover_playlists(None, None, None, None).await.map(drop),
    api.get_playlist_tags().await.map(drop),
    api.get_artist_basic(1).await.map(drop),
    api.get_artist_detail(1, None, None).await.map(drop),
    api.get_artist(1, true).await.map(drop),
    api.get_playlist_track_ids(1).await.map(drop),
    api.get_tracks_batch(&[1]).await.map(drop),
    api.get_playlist(1).await.map(drop),
    api.get_label_page(1).await.map(drop),
    api.get_award_page("1").await.map(drop),
    api.get_label_explore(5, 0).await.map(drop),
    api.get_label_albums(1, 5, 0, None, None, None, None, None).await.map(drop),
    api.get_label_next_releases(1, 5, 0, None).await.map(drop),
    api.get_label_awarded_releases(1, 5, 0, None, None, None).await.map(drop),
    api.get_label_playlists(1, 5, 0).await.map(drop),
    api.get_label_top_artists(1, 5, 0).await.map(drop),
    api.get_label_story(1, 5, 0).await.map(drop),
    api.get_artist_page(1, None).await.map(drop),
    api.get_releases_grid(1, "album", 5, 0, None).await.map(drop),
    api.get_artist_story(1, 0, 2).await.map(drop),
  ];
  for (position, outcome) in outcomes.into_iter().enumerate() {
    let text = outcome.unwrap_err().to_string();
    assert!(text.contains("HTTP 418"), "read {position}: {text}");
    assert!(!text.contains(SECRET) && !text.contains("q-private"), "read {position}: {text}");
    assert!(!text.contains("http://"), "read {position}: {text}");
  }
}

#[tokio::test]
async fn an_answer_without_its_tracks_does_not_quote_itself() {
  let service = Service::answering(|_, _| (200, json!({"message":SECRET}))).await;
  let (api, _) = client(&service, None).await;
  let text = api.get_tracks_batch(&[1]).await.unwrap_err().to_string();
  assert!(!text.contains(SECRET), "{text}");
}

#[tokio::test]
async fn a_missing_album_keeps_the_answer_its_callers_know() {
  let service = Service::answering(|_, _| (404, json!({}))).await;
  let (api, _) = client(&service, None).await;
  assert!(api.get_album("x1").await.unwrap_err().is_album_unavailable("x1"));
  assert!(matches!(api.get_track(7).await.unwrap_err(), ApiError::TrackUnavailable(7)));
}

#[tokio::test]
async fn a_renewal_never_brings_back_a_closed_session_or_another_account() {
  let service = expired().await;
  let (api, _) = client(&service, Some("new")).await;
  let mut other = session("new");
  other.user_id = 43;
  assert!(!api.replace_session("old", other).await);
  assert_eq!(api.auth_token().await.unwrap(), "old");
  assert!(!api.drop_session("another").await);
  api.logout().await;
  assert!(!api.replace_session("old", session("new")).await);
  assert!(!api.is_logged_in().await);
}
