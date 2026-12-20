mod args;
mod capture;
mod config;
mod desktop;
mod engine;
mod events;
mod guard;
mod hotkey;
mod input;
mod overlay;
#[cfg(test)]
mod tests;
mod ui;
mod watch;
mod web;
use clap::Parser;
use config::Config;
use std::sync::{
    Arc,
    atomic::{AtomicBool, Ordering},
    mpsc::Sender,
};
type Flag = Arc<AtomicBool>;
struct Job {
    seq: u64,
    name: String,
    args: Value,
    cancel: Flag,
    reply: Sender<Event>,
}
use serde_json::{Value, json};
use std::{
    collections::HashMap,
    io::{self, BufRead, Write},
    sync::mpsc,
    thread,
};

const VERSIONS: [&str; 4] = ["2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"];

struct Pending {
    cancel: Flag,
    id: Value,
    resource: bool,
}

struct Server<W> {
    catalog: &'static Value,
    output: W,
    engine: Sender<Job>,
    tx: Sender<Event>,
    pending: HashMap<u64, Pending>,
    seq: u64,
}

fn send(out: &mut impl Write, msg: &Value) -> io::Result<()> {
    serde_json::to_writer(&mut *out, msg)?;
    out.write_all(b"\n")?;
    out.flush()
}

impl<W: Write> Server<W> {
    fn new(output: W, engine: Sender<Job>, tx: Sender<Event>) -> Self {
        Self {
            catalog: &args::CATALOG,
            output,
            engine,
            tx,
            pending: HashMap::new(),
            seq: 0,
        }
    }

    fn reply(&mut self, id: &Value, result: Value) -> io::Result<()> {
        send(
            &mut self.output,
            &json!({"jsonrpc":"2.0","id":id,"result":result}),
        )
    }

    fn error(&mut self, id: &Value, code: i32, message: &str) -> io::Result<()> {
        send(
            &mut self.output,
            &json!({"jsonrpc":"2.0","id":id,"error":{"code":code,"message":message}}),
        )
    }

    fn input(&mut self, line: &[u8]) -> io::Result<()> {
        if line.iter().all(u8::is_ascii_whitespace) {
            return Ok(());
        }
        match serde_json::from_slice(line) {
            Ok(Value::Array(batch)) => {
                for msg in batch {
                    self.handle(msg)?;
                }
                Ok(())
            }
            Ok(msg) => self.handle(msg),
            Err(_) => self.error(&Value::Null, -32700, "Parse error"),
        }
    }

    fn handle(&mut self, msg: Value) -> io::Result<()> {
        let Some(method) = msg["method"].as_str() else {
            return Ok(());
        };
        let params = &msg["params"];
        let Some(id) = msg.get("id") else {
            if method == "notifications/cancelled" {
                let rid = &params["requestId"];
                if let Some((&seq, _)) = self.pending.iter().find(|(_, p)| p.id == *rid) {
                    self.pending
                        .remove(&seq)
                        .unwrap()
                        .cancel
                        .store(true, Ordering::Release);
                }
            }
            return Ok(());
        };
        let result = match method {
            "initialize" => {
                let version = params["protocolVersion"]
                    .as_str()
                    .filter(|v| VERSIONS.contains(v))
                    .unwrap_or(VERSIONS[3]);
                json!({"protocolVersion":version,"capabilities":{"tools":{"listChanged":false},"resources":{}},
                    "serverInfo":{"name":"ycomputer-use","title":"Ycomputer use","version":env!("CARGO_PKG_VERSION")},
                    "instructions":self.catalog["instructions"]})
            }
            "ping" | "logging/setLevel" => json!({}),
            "tools/list" => json!({"tools":self.catalog["tools"]}),
            "resources/list" => json!({"resources":[self.catalog["resource"]]}),
            "resources/templates/list" => json!({"resourceTemplates":[]}),
            "prompts/list" => json!({"prompts":[]}),
            "tools/call" | "resources/read" => {
                let resource = method == "resources/read";
                let (name, arguments) = if resource {
                    let uri = params["uri"].as_str().unwrap_or_default();
                    if self.catalog["resource"]["uri"] != uri {
                        return self.error(id, -32002, &format!("Resource not found: {uri}"));
                    }
                    ("list_windows", json!({}))
                } else {
                    let name = params["name"].as_str().unwrap_or_default();
                    let args = &params["arguments"];
                    if !args.is_null() && !args.is_object() {
                        return self.error(id, -32602, "Expected an arguments object");
                    }
                    (name, args.clone())
                };
                let cancel = Flag::default();
                self.seq += 1;
                self.pending.insert(
                    self.seq,
                    Pending {
                        cancel: cancel.clone(),
                        id: id.clone(),
                        resource,
                    },
                );
                return self
                    .engine
                    .send(Job {
                        seq: self.seq,
                        name: name.into(),
                        args: arguments,
                        cancel,
                        reply: self.tx.clone(),
                    })
                    .map_err(|_| io::Error::other("desktop worker stopped"));
            }
            _ => return self.error(id, -32601, &format!("Method not found: {method}")),
        };
        self.reply(id, result)
    }

    fn complete(&mut self, seq: u64, result: Value) -> io::Result<()> {
        // A cancelled request may finish after the client has reused its ID.
        let Some(p) = self.pending.remove(&seq) else {
            return Ok(());
        };
        if !p.resource {
            return self.reply(&p.id, result);
        }
        let resource = &self.catalog["resource"];
        let text = self.catalog["intro"].as_str().unwrap().to_owned()
            + result["content"][0]["text"].as_str().unwrap_or_default();
        self.reply(&p.id,json!({"contents":[{"uri":resource["uri"],"mimeType":resource["mimeType"],"text":text}]}))
    }
}

enum Event {
    Client(Vec<u8>),
    Engine(u64, Value),
    Closed,
}

fn main() -> anyhow::Result<()> {
    let mut cfg = Config::parse();
    cfg.viewer &= !cfg.no_viewer;
    cfg.sound &= !cfg.no_sound;
    cfg.background_actions &= !cfg.no_background_actions;
    cfg.read_only &= !cfg.no_read_only;
    anyhow::ensure!(
        cfg.max_width > 0
            && cfg.max_height > 0
            && cfg.takeover_seconds.is_finite()
            && cfg.takeover_seconds >= 0.,
        "Invalid size or takeover delay"
    );
    unsafe {
        windows_sys::Win32::UI::HiDpi::SetProcessDpiAwarenessContext(
            windows_sys::Win32::UI::HiDpi::DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
        );
    }
    let cfg = Arc::new(cfg);
    let (jobs, queue) = mpsc::channel();
    let settings = cfg.clone();
    thread::spawn(move || engine::run(settings, queue));
    if cfg.transport == "http" {
        return web::http(&cfg, jobs);
    }
    let (tx, rx) = mpsc::channel();
    let mut server = Server::new(io::BufWriter::new(io::stdout()), jobs, tx.clone());
    thread::spawn(move || {
        for line in io::stdin().lock().split(b'\n') {
            let Ok(line) = line else { break };
            if tx.send(Event::Client(line)).is_err() {
                return;
            }
        }
        let _ = tx.send(Event::Closed);
    });
    for event in rx {
        match event {
            Event::Client(line) => server.input(&line)?,
            Event::Engine(seq, result) => server.complete(seq, result)?,
            Event::Closed => break,
        }
    }
    Ok(())
}
