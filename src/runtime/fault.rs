use qobuz_api::ApiError;
use serde_json::{json, Value};

pub type RpcResult = Result<Value, RpcFault>;

pub(crate) fn is_qobuz_outage_status(status: u16) -> bool {
  matches!(status, 502 | 503 | 504)
}

pub(crate) fn qobuz_outage_message(status: u16, spanish: bool) -> String {
  let status = if is_qobuz_outage_status(status) { status } else { 502 };
  if spanish {
    format!(
      "Qobuz no responde en este momento (error HTTP {status}). Es un problema de Qobuz, no de Chilpa; espera a que Qobuz lo resuelva."
    )
  } else {
    format!(
      "Qobuz is temporarily unavailable (HTTP {status}). This is a Qobuz issue, not Chilpa; please wait for Qobuz to resolve it."
    )
  }
}

#[derive(Debug)]
pub struct RpcFault {
  pub code: i64,
  pub message: String,
  pub data: Option<Value>,
}

impl RpcFault {
  pub(crate) fn new(code: i64, message: impl Into<String>) -> Self {
    Self { code, message: message.into(), data: None }
  }
  pub(crate) fn invalid(subject: &str) -> Self {
    Self::new(-32602, format!("invalid {subject}"))
  }
  pub(crate) fn busy(message: impl Into<String>, seconds: Option<u64>) -> Self {
    Self {
      code: -32000,
      message: message.into(),
      data: Some(json!({"retry_after_ms": seconds.unwrap_or(1).clamp(1, 3600) * 1000})),
    }
  }
  pub(crate) fn service_outage(status: u16, spanish: bool) -> Self {
    let status = if is_qobuz_outage_status(status) { status } else { 502 };
    Self {
      code: -32000,
      message: qobuz_outage_message(status, spanish),
      data: Some(json!({"terminal": true, "kind": "service_outage", "status": status})),
    }
  }
  pub(crate) fn localize(&mut self, spanish: bool) {
    if let Some(data) = &self.data {
      if data["kind"] == "service_outage" {
        let status = data["status"]
          .as_u64()
          .and_then(|value| u16::try_from(value).ok())
          .filter(|status| is_qobuz_outage_status(*status))
          .unwrap_or(502);
        self.message = qobuz_outage_message(status, spanish);
      }
    }
  }
}

impl From<ApiError> for RpcFault {
  fn from(fault: ApiError) -> Self {
    let message = fault.to_string();
    match fault {
      ApiError::AuthenticationError(_)
      | ApiError::InvalidAppId
      | ApiError::InvalidAppSecret
      | ApiError::IneligibleUser
      | ApiError::Forbidden(_)
      | ApiError::ForbiddenCircuitOpen(_) => Self::new(-32001, message),
      ApiError::RateLimited(seconds) => Self::busy(message, Some(seconds)),
      ApiError::ServerError(status) if is_qobuz_outage_status(status) => {
        Self::service_outage(status, false)
      }
      ApiError::SessionPending => Self::busy(message, Some(3)),
      ApiError::SessionUnconfirmed => Self::busy(message, Some(15)),
      ApiError::OfflineMode => Self { code: -32000, message, data: Some(json!({"terminal":true})) },
      _ => Self::new(-32000, message),
    }
  }
}
