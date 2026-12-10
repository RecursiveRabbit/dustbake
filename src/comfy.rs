//! Minimal ComfyUI client: upload an image, submit a graph, poll, download.
use anyhow::{anyhow, Result};
use std::path::Path;

pub struct Client {
    pub host: String,
}

impl Client {
    pub fn new(host: &str) -> Self { Self { host: host.trim_end_matches('/').to_string() } }

    pub fn upload(&self, path: &Path) -> Result<String> {
        let boundary = "----dustbake";
        let bytes = std::fs::read(path)?;
        let name = path.file_name().unwrap().to_string_lossy().to_string();
        let mut body = Vec::new();
        body.extend_from_slice(format!("--{b}\r\nContent-Disposition: form-data; name=\"overwrite\"\r\n\r\ntrue\r\n", b = boundary).as_bytes());
        body.extend_from_slice(format!("--{b}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"{n}\"\r\nContent-Type: image/png\r\n\r\n", b = boundary, n = name).as_bytes());
        body.extend_from_slice(&bytes);
        body.extend_from_slice(format!("\r\n--{b}--\r\n", b = boundary).as_bytes());
        let (st, raw) = crate::http::post(&format!("{}/upload/image", self.host), &format!("multipart/form-data; boundary={boundary}"), body)?;
        if st != 200 { return Err(anyhow!("upload failed {st}")); }
        let resp: serde_json::Value = serde_json::from_slice(&raw)?;
        Ok(resp["name"].as_str().unwrap_or(&name).to_string())
    }

    pub fn submit(&self, graph: &serde_json::Value) -> Result<String> {
        let (st, raw) = crate::http::post(&format!("{}/prompt", self.host), "application/json", serde_json::to_vec(&serde_json::json!({ "prompt": graph, "client_id": "dustbake" }))?)?;
        if st != 200 { return Err(anyhow!("prompt failed {st}: {}", String::from_utf8_lossy(&raw))); }
        let resp: serde_json::Value = serde_json::from_slice(&raw)?;
        resp["prompt_id"].as_str().map(|s| s.to_string()).ok_or_else(|| anyhow!("no prompt_id: {resp}"))
    }

    pub fn wait(&self, pid: &str, timeout_s: u64) -> Result<(String, String, String)> {
        let t0 = std::time::Instant::now();
        while t0.elapsed().as_secs() < timeout_s {
            let (_, raw) = crate::http::get(&format!("{}/history/{}", self.host, pid))?;
            let hist: serde_json::Value = serde_json::from_slice(&raw)?;
            if let Some(e) = hist.get(pid) {
                if e["status"]["status_str"] == "error" { return Err(anyhow!("comfy error: {}", e["status"])); }
                if let Some(out) = e["outputs"].as_object() {
                    for node in out.values() {
                        if let Some(img) = node["images"].as_array().and_then(|a| a.first()) {
                            return Ok((
                                img["filename"].as_str().unwrap_or_default().to_string(),
                                img["subfolder"].as_str().unwrap_or_default().to_string(),
                                img["type"].as_str().unwrap_or("output").to_string(),
                            ));
                        }
                    }
                }
            }
            std::thread::sleep(std::time::Duration::from_secs(2));
        }
        Err(anyhow!("timeout waiting for {pid}"))
    }

    pub fn download(&self, f: &str, sub: &str, kind: &str, out: &Path) -> Result<()> {
        let url = format!("{}/view?filename={}&subfolder={}&type={}", self.host, f, sub, kind);
        let (st, buf) = crate::http::get(&url)?;
        if st != 200 { return Err(anyhow!("download {st}")); }
        std::fs::write(out, buf)?;
        Ok(())
    }
}
