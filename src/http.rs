//! Tiny HTTP/1.1 client over TcpStream. ComfyUI is plain http, so no TLS and no C deps.
use anyhow::{anyhow, Result};
use std::io::{Read, Write};
use std::net::TcpStream;

fn split(url: &str) -> Result<(String, u16, String)> {
    let rest = url.strip_prefix("http://").ok_or_else(|| anyhow!("only http:// supported: {url}"))?;
    let (hostport, path) = match rest.find('/') {
        Some(i) => (&rest[..i], &rest[i..]),
        None => (rest, "/"),
    };
    let (host, port) = match hostport.rfind(':') {
        Some(i) => (hostport[..i].to_string(), hostport[i + 1..].parse::<u16>()?),
        None => (hostport.to_string(), 80),
    };
    Ok((host, port, path.to_string()))
}

fn call(method: &str, url: &str, body: Option<(&str, Vec<u8>)>) -> Result<(u16, Vec<u8>)> {
    let (host, port, path) = split(url)?;
    let mut s = TcpStream::connect((host.as_str(), port))?;
    s.set_read_timeout(Some(std::time::Duration::from_secs(600)))?;
    let mut head = format!("{method} {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n");
    let body = body.unwrap_or(("application/octet-stream", Vec::new()));
    if method != "GET" {
        head.push_str(&format!("Content-Type: {}\r\nContent-Length: {}\r\n", body.0, body.1.len()));
    }
    head.push_str("\r\n");
    s.write_all(head.as_bytes())?;
    s.write_all(&body.1)?;
    let mut raw = Vec::new();
    s.read_to_end(&mut raw)?;
    let split = raw.windows(4).position(|w| w == b"\r\n\r\n").ok_or_else(|| anyhow!("no header end"))?;
    let head = String::from_utf8_lossy(&raw[..split]).to_string();
    let status: u16 = head.split_whitespace().nth(1).and_then(|s| s.parse().ok()).unwrap_or(0);
    let mut body = raw[split + 4..].to_vec();
    if head.to_lowercase().contains("transfer-encoding: chunked") {
        let mut out = Vec::new();
        let mut i = 0;
        while i < body.len() {
            let e = match body[i..].windows(2).position(|w| w == b"\r\n") { Some(e) => i + e, None => break };
            let n = usize::from_str_radix(String::from_utf8_lossy(&body[i..e]).trim(), 16).unwrap_or(0);
            if n == 0 { break; }
            out.extend_from_slice(&body[e + 2..(e + 2 + n).min(body.len())]);
            i = e + 2 + n + 2;
        }
        body = out;
    }
    Ok((status, body))
}

pub fn get(url: &str) -> Result<(u16, Vec<u8>)> { call("GET", url, None) }
pub fn post(url: &str, ctype: &str, body: Vec<u8>) -> Result<(u16, Vec<u8>)> { call("POST", url, Some((ctype, body))) }
