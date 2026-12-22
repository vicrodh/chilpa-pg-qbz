//! What a call may wait for the account, against what Chilpa gives it, and how
//! a change of account waits for the calls under way. Every answer comes from
//! a helper on the loopback; the catalogue is never asked.
use super::*;
use crate::access::recovery_tests::{account, setup, starting, Helper};
use std::{sync::Mutex, time::Instant};

struct Bench {
  runtime: Arc<Runtime>,
  _directory: tempfile::TempDir,
}

fn bench(helper: &Helper) -> Bench {
  let directory = tempfile::tempdir().unwrap();
  let runtime = Runtime::at(directory.path().into());
  runtime.session.access.configure(helper.endpoint.clone());
  Bench { runtime, _directory: directory }
}

#[tokio::test]
async fn another_account_waits_for_the_reads_under_way() {
  let helper = Helper::new(|path, body| match path {
    "session" if body["refresh"] == true => account("other", 43),
    "session" => account("old", 42),
    _ => setup("ready", false),
  })
  .await;
  let bench = bench(&helper);
  let runtime = &bench.runtime;
  runtime.session.require_identity().await.unwrap();
  runtime.catalog.memo.put("home", Duration::from_secs(300), &json!({"of":42}));
  assert!(runtime.session.access.renew_session(&runtime.session.api, "old").await.is_err());
  let reading = runtime.account_epoch.read().await;
  let caller = runtime.clone();
  let next = tokio::spawn(async move { caller.call("link.resolve", json!({"url":"x"})).await });
  tokio::time::sleep(Duration::from_millis(100)).await;
  // The read still holds what belongs to the first account.
  assert!(!next.is_finished());
  assert!(runtime.catalog.memo.get("home").is_some());
  assert!(runtime.session.access.account_changed());
  drop(reading);
  next.await.unwrap().unwrap();
  assert!(runtime.catalog.memo.get("home").is_none());
  assert!(!runtime.session.access.account_changed());
}

#[tokio::test]
async fn each_call_waits_within_what_chilpa_gives_it() {
  // Method, seconds Chilpa gives it, seconds it may wait for the account.
  let table = [
    ("page.get", 60, 40),
    ("track.resolve", 20, 17),
    ("track.lyrics", 4, 3),
    ("home", 30, 18),
    ("library.list", 30, 18),
    ("album.get", 30, 18),
    ("artist.get", 30, 18),
    ("playlist.get", 30, 18),
    ("search", 30, 18),
    ("track.get", 30, 18),
    ("favorites.set", 30, 18),
    ("page.action", 30, 18),
  ];
  for (method, given, waits) in table {
    assert!(waits < given);
    assert_eq!(Runtime::patience(method), Some(Duration::from_secs(waits)), "{method}");
  }
  for method in ["initialize", "settings.open", "settings.submit", "playback.event", "link.resolve"]
  {
    assert_eq!(Runtime::patience(method), None, "{method}");
  }
  // What the helper is told, 2 s short of the budget and never past 17.
  for (method, told) in
    [("page.get", 17.0), ("track.resolve", 15.0), ("search", 16.0), ("track.lyrics", 1.0)]
  {
    let helper =
      Helper::new(|path, _| if path == "session" { starting() } else { setup("ready", false) })
        .await;
    let bench = bench(&helper);
    let caller = bench.runtime.clone();
    let call = tokio::spawn(async move { caller.call(method, json!({"ref":"track:42"})).await });
    let started = Instant::now();
    while helper.asked("session").is_empty() && started.elapsed() < Duration::from_secs(5) {
      tokio::time::sleep(Duration::from_millis(10)).await;
    }
    call.abort();
    let wait = helper.asked("session")[0]["wait"].as_f64().unwrap();
    assert!(wait <= told && wait > told - 0.9, "{method}: {wait}");
  }
}

#[tokio::test]
async fn lyrics_answer_before_chilpa_stops_waiting() {
  // A cold start may hold the setup answer as well as the account's.
  for slow in ["setup", "session"] {
    let helper = Helper::new(move |path, _| {
      let (status, mut reply) = if path == "session" { starting() } else { setup("ready", false) };
      reply["hold"] = json!(if path == slow { 6000 } else { 0 });
      (status, reply)
    })
    .await;
    let bench = bench(&helper);
    let started = Instant::now();
    let fault = bench.runtime.call("track.lyrics", json!({"ref":"track:42"})).await.unwrap_err();
    assert!(started.elapsed() < Duration::from_millis(3700), "{slow}: {:?}", started.elapsed());
    assert!(fault.message.contains("still starting"), "{slow}: {}", fault.message);
  }
}

#[tokio::test]
async fn a_track_gets_the_time_its_cold_start_left() {
  let ready = Arc::new(Mutex::new(None));
  let since = ready.clone();
  let helper = Helper::new(move |path, _| match path {
    "session"
      if since.lock().unwrap().get_or_insert_with(Instant::now).elapsed().as_millis() < 1200 =>
    {
      starting()
    }
    "session" => account("t", 42),
    "resolve" => (429, json!({"error":"x"})),
    _ => setup("ready", false),
  })
  .await;
  let bench = bench(&helper);
  // Known already: the catalogue is not asked for it.
  let card = json!({"normalization":{"gain":1}});
  bench.runtime.catalog.memo.put("track 42", Duration::from_secs(300), &card);
  bench.runtime.call("track.resolve", json!({"ref":"track:42"})).await.unwrap_err();
  let wait = helper.asked("resolve")[0]["wait"].as_f64().unwrap();
  assert!(wait <= 15.8 && wait > 13.0, "{wait}");
}

#[tokio::test]
async fn a_slow_track_lookup_does_not_hold_the_track() {
  let helper = Helper::new(|path, _| match path {
    "session" => account("t", 42),
    "resolve" => (200, json!({"url":"http://127.0.0.1/audio/x","format":{"codec":"wav"}})),
    _ => setup("ready", false),
  })
  .await;
  let bench = bench(&helper);
  // Another call is reading the same track, for as long as this test runs.
  let _reading = bench.runtime.catalog.memo.reserve("track 42").await;
  let started = Instant::now();
  let resolving =
    bench.runtime.catalog.resolve_track(json!({"ref":"track:42"}), false, Duration::from_secs(16));
  let answer = tokio::time::timeout(Duration::from_secs(4), resolving).await;
  let answer = answer.expect("held by the lookup").unwrap();
  assert!(started.elapsed() >= Duration::from_millis(900));
  assert_eq!(answer["normalization"], Value::Null);
}
