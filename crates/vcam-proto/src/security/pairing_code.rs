//! Pairing code & QR token lifecycle manager:
//! - Default INACTIVE (zero standing code while idle)
//! - Explicit manual generation / refresh with configurable TTL (default 300s = 5 min)
//! - Automatic expiration when unused beyond TTL
//! - Immediate permanent INVALIDATION after `max_failures` (default 5) failed attempts
//! - ZERO IP banning (prevents FRP/ngrok/NAT same-source self-lockout)
//! - NEVER auto-rotates on failure (requires explicit user click on Desktop to re-issue)

use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine as _};
use rand::rngs::OsRng;
use rand::RngCore;
use zeroize::Zeroize;

pub const DEFAULT_CODE_TTL_SEC: f64 = 300.0;
pub const DEFAULT_MAX_FAILURES: u32 = 5;

#[derive(Debug, Clone, PartialEq)]
pub enum PairingCodeState {
    Inactive,
    Active {
        code: String,
        qr_token: String,
        remaining_sec: f64,
        failures: u32,
        max_failures: u32,
    },
    Expired,
    Invalidated {
        failures: u32,
    },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum VerifyOutcome {
    Accepted,
    InvalidAttempt { remaining_attempts: u32 },
    InvalidatedByFailures,
    ExpiredOrInactive,
}

pub struct PairingCodeManager {
    ttl_sec: f64,
    max_failures: u32,
    code: String,
    qr_token: String,
    expires_at_sec: f64,
    failures: u32,
    state_kind: u8, // 0 = Inactive, 1 = Active, 2 = Expired, 3 = Invalidated
}

impl Drop for PairingCodeManager {
    fn drop(&mut self) {
        self.clear_secrets();
    }
}

impl PairingCodeManager {
    pub fn new(ttl_sec: f64, max_failures: u32) -> Self {
        Self {
            ttl_sec: ttl_sec.max(10.0),
            max_failures: max_failures.max(1),
            code: String::new(),
            qr_token: String::new(),
            expires_at_sec: 0.0,
            failures: 0,
            state_kind: 0,
        }
    }

    fn clear_secrets(&mut self) {
        self.code.zeroize();
        self.qr_token.zeroize();
        self.code.clear();
        self.qr_token.clear();
    }

    fn check_expiry(&mut self, now_sec: f64) {
        if self.state_kind == 1 && now_sec >= self.expires_at_sec {
            self.clear_secrets();
            self.state_kind = 2; // Expired
        }
    }

    /// Explicitly generate/refresh a fresh CSPRNG 6-digit code + 128-bit QR token.
    pub fn generate(&mut self, now_sec: f64) -> (String, String) {
        self.clear_secrets();
        // Rejection sampling for uniform 0..1_000_000 without modulo bias
        let code_num = loop {
            let mut b = [0u8; 4];
            OsRng.fill_bytes(&mut b);
            let v = u32::from_be_bytes(b);
            let limit = u32::MAX - (u32::MAX % 1_000_000);
            if v < limit {
                break v % 1_000_000;
            }
        };
        let mut tok_bytes = [0u8; 16];
        OsRng.fill_bytes(&mut tok_bytes);

        self.code = format!("{code_num:06}");
        self.qr_token = URL_SAFE_NO_PAD.encode(tok_bytes);
        tok_bytes.zeroize();
        self.expires_at_sec = now_sec + self.ttl_sec;
        self.failures = 0;
        self.state_kind = 1;
        (self.code.clone(), self.qr_token.clone())
    }

    /// Manually invalidate/revoke any active code/token.
    pub fn revoke(&mut self) {
        self.clear_secrets();
        self.state_kind = 0;
        self.failures = 0;
    }

    /// Current snapshot (auto-transitions to Expired if TTL elapsed).
    pub fn status(&mut self, now_sec: f64) -> PairingCodeState {
        self.check_expiry(now_sec);
        match self.state_kind {
            1 => PairingCodeState::Active {
                code: self.code.clone(),
                qr_token: self.qr_token.clone(),
                remaining_sec: (self.expires_at_sec - now_sec).max(0.0),
                failures: self.failures,
                max_failures: self.max_failures,
            },
            2 => PairingCodeState::Expired,
            3 => PairingCodeState::Invalidated {
                failures: self.failures,
            },
            _ => PairingCodeState::Inactive,
        }
    }

    /// Return current active 6-digit code if active and unexpired (for SPAKE2 verification).
    pub fn active_code(&mut self, now_sec: f64) -> Option<String> {
        self.check_expiry(now_sec);
        if self.state_kind == 1 {
            Some(self.code.clone())
        } else {
            None
        }
    }

    /// Record the outcome of a SPAKE2 connect-code verification attempt.
    /// On reaching `max_failures`, permanently invalidates the code without auto-rotating.
    pub fn record_code_result(&mut self, matched: bool, now_sec: f64, consume_on_success: bool) -> VerifyOutcome {
        self.check_expiry(now_sec);
        if self.state_kind != 1 {
            return VerifyOutcome::ExpiredOrInactive;
        }
        if matched {
            if consume_on_success {
                self.revoke();
            } else {
                self.failures = 0;
            }
            return VerifyOutcome::Accepted;
        }
        self.failures += 1;
        if self.failures >= self.max_failures {
            self.clear_secrets();
            self.state_kind = 3; // Invalidated — requires manual refresh
            return VerifyOutcome::InvalidatedByFailures;
        }
        VerifyOutcome::InvalidAttempt {
            remaining_attempts: self.max_failures - self.failures,
        }
    }

    /// Constant-time verify a QR pairing token against the active token.
    pub fn verify_qr_token(&mut self, candidate: &str, now_sec: f64, consume_on_success: bool) -> VerifyOutcome {
        self.check_expiry(now_sec);
        if self.state_kind != 1 {
            return VerifyOutcome::ExpiredOrInactive;
        }
        let matched = ct_eq(self.qr_token.as_bytes(), candidate.trim().as_bytes());
        self.record_code_result(matched, now_sec, consume_on_success)
    }
}

#[inline]
fn ct_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    let mut diff = 0u8;
    for (&x, &y) in a.iter().zip(b.iter()) {
        diff |= x ^ y;
    }
    diff == 0
}
