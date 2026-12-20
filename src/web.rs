use crate::{capture::*, desktop::Desktop, engine::Feed, *};
use anyhow::Result;
use std::{io::Read, time::Duration};
use tiny_http::{Header, Method, Request, Response, Server as Http};
fn respond(req: Request, status: u16, mime: &str, data: Vec<u8>) {
    let mut res = Response::from_data(data).with_status_code(status);
    for (k, v) in [
        ("Content-Type", mime),
        ("Cache-Control", "no-store"),
        ("X-Frame-Options", "DENY"),
        ("Cross-Origin-Resource-Policy", "same-origin"),
    ] {
        res.add_header(Header::from_bytes(k, v).unwrap());
    }
    let _ = req.respond(res);
}
fn header<'a>(req: &'a Request, name: &'static str) -> &'a str {
    req.headers()
        .iter()
        .find(|h| h.field.equiv(name))
        .map_or("", |h| h.value.as_str())
}
pub fn http(cfg: &Config, jobs: Sender<Job>) -> Result<()> {
    let http = Http::http((cfg.host.as_str(), cfg.port)).map_err(|e| anyhow::anyhow!("{e}"))?;
    let token = if cfg.token.is_empty() {
        let t = format!("{:032x}", rand::random::<u128>());
        eprintln!("MCP bearer token {t}");
        t
    } else {
        cfg.token.clone()
    };
    for mut req in http.incoming_requests() {
        let path = req.url().trim_end_matches('/');
        if !(path == format!("/mcp/{token}")
            || path == "/mcp" && header(&req, "Authorization") == format!("Bearer {token}"))
        {
            respond(
                req,
                401,
                "application/json",
                br#"{"error":"unauthorized"}"#.to_vec(),
            );
            continue;
        }
        if req.method() != &Method::Post {
            respond(req, 405, "text/plain", vec![]);
            continue;
        }
        let mut body = vec![];
        if req
            .as_reader()
            .take(8_388_609)
            .read_to_end(&mut body)
            .is_err()
        {
            respond(req, 400, "text/plain", vec![]);
            continue;
        }
        if body.len() > 8_388_608 {
            respond(req, 413, "text/plain", vec![]);
            continue;
        }
        let (tx, rx) = mpsc::channel();
        let mut server = Server::new(Vec::new(), jobs.clone(), tx);
        server.input(&body)?;
        while !server.pending.is_empty() {
            if let Ok(Event::Engine(seq, result)) = rx.recv_timeout(Duration::from_secs(3605)) {
                server.complete(seq, result)?
            } else {
                for p in server.pending.values() {
                    p.cancel.store(true, Ordering::Release)
                }
                break;
            }
        }
        respond(
            req,
            if server.output.is_empty() { 202 } else { 200 },
            "application/json",
            server.output,
        );
    }
    Ok(())
}

pub fn viewer(
    d: &Desktop,
    feed: Feed,
    running: Arc<std::sync::Mutex<Flag>>,
    hotkey: hotkey::Hotkey,
) {
    let cfg = d.binding();
    let pause = d.pause.clone();
    thread::spawn(move || {
        let Some((port, http)) = (cfg.viewer_port..=cfg.viewer_port.saturating_add(10))
            .find_map(|p| Http::http(("127.0.0.1", p)).ok().map(|h| (p, h)))
        else {
            eprintln!("No free viewer port");
            return;
        };
        let Ok(d) = Desktop::new(cfg, pause.clone()) else {
            return;
        };
        let host = format!("127.0.0.1:{port}");
        eprintln!("Viewer http://{host}/");
        for req in http.incoming_requests() {
            if header(&req, "Host") != host
                || !matches!(header(&req, "Sec-Fetch-Site"), "" | "none" | "same-origin")
            {
                respond(req, 403, "text/plain", vec![]);
                continue;
            }
            match (req.method(), req.url()) {
                (&Method::Get, "/") => respond(
                    req,
                    200,
                    "text/html; charset=utf-8",
                    include_bytes!("viewer.html").to_vec(),
                ),
                (&Method::Get, "/screen") => {
                    let frame = capture(&d, 1, None)
                        .and_then(|(v, img)| encode(&img.thumbnail(v.width, v.height), true));
                    match frame {
                        Ok(bytes) => respond(req, 200, "image/jpeg", bytes),
                        Err(_) => respond(req, 409, "text/plain", vec![]),
                    }
                }
                (&Method::Get, "/feed") => respond(
                    req,
                    200,
                    "application/json",
                    json!({"paused":pause.get(),"hotkey":hotkey.description(),"feed":*feed.lock().unwrap()})
                        .to_string()
                        .into_bytes(),
                ),
                (&Method::Post, "/pause" | "/resume" | "/stop")
                    if header(&req, "Origin") == format!("http://{host}")
                        && header(&req, "X-Viewer") == "1" =>
                {
                    pause.set(req.url() != "/resume");
                    if req.url() == "/stop" {
                        running.lock().unwrap().store(true, Ordering::Release)
                    }
                    respond(req, 204, "text/plain", vec![])
                }
                _ => respond(req, 404, "text/plain", vec![]),
            }
        }
    });
}
