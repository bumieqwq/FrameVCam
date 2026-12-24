//! Pure-Rust ADB server wire protocol client (TCP 127.0.0.1:5037) — zero external dependencies.

use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::time::Duration;

use thiserror::Error;

pub const DEFAULT_ADB_PORT: u16 = 5037;

#[derive(Debug, Error)]
pub enum AdbError {
    #[error("I/O error: {0}")]
    Io(#[from] std::io::Error),
    #[error("ADB protocol error: {0}")]
    Protocol(String),
}

pub fn encode_adb_command(cmd: &str) -> Vec<u8> {
    let bytes = cmd.as_bytes();
    let header = format!("{:04x}", bytes.len());
    let mut out = Vec::with_capacity(4 + bytes.len());
    out.extend_from_slice(header.as_bytes());
    out.extend_from_slice(bytes);
    out
}

fn read_status(stream: &mut TcpStream) -> Result<(), AdbError> {
    let mut st = [0u8; 4];
    stream.read_exact(&mut st)?;
    match &st {
        b"OKAY" => Ok(()),
        b"FAIL" => {
            let msg = read_length_prefixed(stream)?;
            Err(AdbError::Protocol(msg))
        }
        other => Err(AdbError::Protocol(format!("unexpected status {:?}", other))),
    }
}

fn read_length_prefixed(stream: &mut TcpStream) -> Result<String, AdbError> {
    let mut hex = [0u8; 4];
    stream.read_exact(&mut hex)?;
    let hex_str = std::str::from_utf8(&hex)
        .map_err(|_| AdbError::Protocol("invalid hex length".into()))?;
    let len = usize::from_str_radix(hex_str, 16)
        .map_err(|_| AdbError::Protocol(format!("invalid hex len: {hex_str}")))?;
    if len == 0 {
        return Ok(String::new());
    }
    let mut buf = vec![0u8; len];
    stream.read_exact(&mut buf)?;
    Ok(String::from_utf8_lossy(&buf).into_owned())
}

pub struct AdbClient {
    addr: SocketAddr,
    timeout: Duration,
}

impl AdbClient {
    pub fn new(port: u16, timeout_ms: u64) -> Self {
        Self {
            addr: SocketAddr::from(([127, 0, 0, 1], port)),
            timeout: Duration::from_millis(timeout_ms),
        }
    }

    fn connect(&self) -> Result<TcpStream, AdbError> {
        let s = TcpStream::connect_timeout(&self.addr, self.timeout)?;
        s.set_read_timeout(Some(self.timeout))?;
        s.set_write_timeout(Some(self.timeout))?;
        Ok(s)
    }

    pub fn is_server_running(&self) -> bool {
        self.server_version().is_ok()
    }

    pub fn server_version(&self) -> Result<u32, AdbError> {
        let mut s = self.connect()?;
        s.write_all(&encode_adb_command("host:version"))?;
        read_status(&mut s)?;
        let raw = read_length_prefixed(&mut s)?;
        u32::from_str_radix(raw.trim(), 16)
            .map_err(|_| AdbError::Protocol(format!("invalid version: {raw}")))
    }

    pub fn list_devices_raw(&self) -> Result<String, AdbError> {
        let mut s = self.connect()?;
        s.write_all(&encode_adb_command("host:devices-l"))?;
        read_status(&mut s)?;
        read_length_prefixed(&mut s)
    }

    pub fn reverse_forward(
        &self,
        serial: &str,
        remote_spec: &str,
        local_spec: &str,
    ) -> Result<(), AdbError> {
        let mut s = self.connect()?;
        s.write_all(&encode_adb_command(&format!("host:transport:{serial}")))?;
        read_status(&mut s)?;
        s.write_all(&encode_adb_command(&format!(
            "reverse:forward:{remote_spec};{local_spec}"
        )))?;
        read_status(&mut s)?;
        read_status(&mut s)
    }

    pub fn shell(&self, serial: &str, cmd: &str) -> Result<String, AdbError> {
        let mut s = self.connect()?;
        s.write_all(&encode_adb_command(&format!("host:transport:{serial}")))?;
        read_status(&mut s)?;
        s.write_all(&encode_adb_command(&format!("shell:{cmd}")))?;
        read_status(&mut s)?;
        let mut buf = Vec::new();
        s.read_to_end(&mut buf)?;
        Ok(String::from_utf8_lossy(&buf).into_owned())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;
    use std::thread;

    #[test]
    fn talks_wire_protocol_against_mock_server() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let h = thread::spawn(move || {
            let (mut conn, _) = listener.accept().unwrap();
            let mut hdr = [0u8; 4];
            conn.read_exact(&mut hdr).unwrap();
            let len = usize::from_str_radix(std::str::from_utf8(&hdr).unwrap(), 16).unwrap();
            let mut body = vec![0u8; len];
            conn.read_exact(&mut body).unwrap();
            assert_eq!(body, b"host:version");
            conn.write_all(b"OKAY00040029").unwrap();
        });

        let client = AdbClient::new(port, 1000);
        assert_eq!(client.server_version().unwrap(), 41);
        h.join().unwrap();
    }
}
