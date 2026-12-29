use pg_qbz::runtime::process;

#[tokio::main(flavor = "multi_thread", worker_threads = 4)]
async fn main() {
  let _ = rustls::crypto::aws_lc_rs::default_provider().install_default();
  let served = tokio::spawn(process::serve(tokio::io::stdin(), tokio::io::stdout())).await;
  // Leaving `main` waits for the thread that reads stdin. After a failure Chilpa
  // still holds it open, and would wait for an answer that never comes.
  std::process::exit(if served.is_ok() { 0 } else { 101 });
}
