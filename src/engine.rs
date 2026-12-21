use crate::{args::*, capture::*, desktop::*, ui::Ui, *};
use anyhow::{Context, Result, bail, ensure};
use image::{DynamicImage, imageops::FilterType};
use std::{
    collections::VecDeque,
    ptr::null_mut,
    sync::Mutex,
    time::{Duration, Instant},
};
use windows_sys::Win32::UI::{Shell::ShellExecuteW, WindowsAndMessaging::*};

pub type Feed = Arc<Mutex<VecDeque<String>>>;
struct Engine {
    hotkey: hotkey::Hotkey,
    hooks: mpsc::Receiver<events::Hook>,
    running: Arc<Mutex<Flag>>,
    overlay: Sender<String>,
    d: Desktop,
    ui: Ui,
    monitor: usize,
    view: Option<View>,
    window_view: Option<View>,
    events: events::History,
    last: Vec<String>,
    observed: usize,
    layout: Vec<String>,
    seen: u64,
    feed: Feed,
    watch: Option<crate::watch::Watch>,
}
fn text(s: impl Into<String>) -> Value {
    json!({"type":"text","text":s.into()})
}
pub fn run(cfg: Arc<Config>, queue: mpsc::Receiver<Job>) {
    let mut engine = (|| -> Result<Engine> {
        let pause = Arc::new(guard::Pause::new()?);
        let d = Desktop::new(cfg.clone(), pause.clone())?;
        let hotkey = hotkey::Hotkey::start(&cfg.pause_hotkey, pause.clone())?;
        let feed = Feed::default();
        let running = Arc::new(Mutex::new(Flag::default()));
        if cfg.viewer {
            web::viewer(&d, feed.clone(), running.clone(), hotkey.clone())
        }
        Ok(Engine {
            hotkey,
            hooks: events::start(&d),
            running,
            overlay: overlay::start(&d),
            d,
            ui: Ui::new()?,
            monitor: 1,
            view: None,
            window_view: None,
            events: events::History::default(),
            last: vec![],
            observed: 0,
            layout: vec![],
            seen: 0,
            feed,
            watch: None,
        })
    })();
    if let Err(e) = &engine {
        eprintln!("Desktop initialization failed: {e}")
    }
    loop {
        let job = match queue.recv_timeout(Duration::from_millis(250)) {
            Ok(j) => j,
            Err(mpsc::RecvTimeoutError::Timeout) => {
                if let Ok(e) = &mut engine {
                    if e.d.pause.get() {
                        e.watch = None
                    }
                    e.poll();
                }
                continue;
            }
            Err(_) => break,
        };
        if job.cancel.load(Ordering::Acquire) {
            continue;
        }
        let result = validate(&job.name, &job.args).and_then(|a| {
            let e = engine.as_mut().map_err(|e| anyhow::anyhow!("{e}"))?;
            e.d.cancel = job.cancel;
            *e.running.lock().unwrap() = e.d.cancel.clone();
            if e.d.cfg.log_level == "DEBUG" {
                eprintln!("Tool {}", job.name);
            }
            let _ = e.overlay.send(a.s("say").to_owned());
            e.note(format!("Running {}", job.name));
            let r = e.call(&job.name, &a);
            if job.name == "watch" && r.is_err() {
                e.watch = None
            }
            e.note(format!(
                "{} {}",
                job.name,
                if r.is_ok() { "finished" } else { "failed" }
            ));
            r
        });
        let response = match result {
            Ok(v) => json!({"content":v,"isError":false}),
            Err(err) => json!({"content":[text(format!("Error: {err}"))],"isError":true}),
        };
        let _ = job.reply.send(Event::Engine(job.seq, response));
    }
}
impl Engine {
    fn note(&self, s: String) {
        let mut feed = self.feed.lock().unwrap();
        feed.push_back(s);
        if feed.len() > 100 {
            feed.pop_front();
        }
    }
    fn poll(&mut self) -> Option<Window> {
        let windows = self.d.windows();
        let now = windows.iter().map(Window::label).collect::<Vec<_>>();
        for msg in self.hooks.try_iter().map(|event| event.message()).chain(
            now.iter()
                .filter(|s| !self.last.contains(s))
                .map(|s| format!("Opened or updated {s}"))
                .chain(
                    self.last
                        .iter()
                        .filter(|s| !now.contains(s))
                        .map(|s| format!("Closed or changed {s}")),
                ),
        ) {
            self.events.record(msg);
        }
        self.last = now;
        let front = fg();
        windows
            .into_iter()
            .find(|w| w.h == front && self.d.owns(front))
    }
    fn frame(&self, query: &str) -> Result<(View, DynamicImage)> {
        let win = if query.is_empty() {
            None
        } else {
            Some(self.d.window(query)?)
        };
        capture(&self.d, self.monitor, win.as_ref())
    }
    fn shot(&mut self, a: &Value) -> Result<Vec<Value>> {
        if a.i("monitor") > 0 {
            self.monitor = a.i("monitor") as _;
        }
        let (v, img) = self.frame(a.s("window"))?;
        let mut img = img.resize_exact(v.width, v.height, FilterType::Triangle);
        if v.hwnd == 0 {
            self.observed = fg() as usize;
            self.layout = self.d.windows().iter().map(Window::label).collect();
            self.view = Some(v)
        } else {
            self.window_view = Some(v)
        }
        let mut description = format!("{}x{} pixels, monitor {}", v.width, v.height, self.monitor);
        if a.b("grid") {
            for x in (0..v.width).step_by(100) {
                for y in 0..v.height {
                    image::GenericImage::put_pixel(&mut img, x, y, image::Rgba([90, 185, 255, 255]))
                }
            }
            for y in (0..v.height).step_by(100) {
                for x in 0..v.width {
                    image::GenericImage::put_pixel(&mut img, x, y, image::Rgba([90, 185, 255, 255]))
                }
            }
        }
        if a.b("marks") {
            let w = self.d.window(a.s("window"))?;
            for (id, label) in self.ui.find(&self.d, &w, "", "", "interactive", 150)? {
                if let Ok((x, y)) = self.ui.point(&self.d, id) {
                    let x = (x - v.left) * v.width as i32 / v.w as i32;
                    let y = (y - v.top) * v.height as i32 / v.h as i32;
                    if x >= 0 && y >= 0 && x < v.width as i32 && y < v.height as i32 {
                        crate::capture::mark(&mut img, x as _, y as _, id);
                        description += &format!("\n{label}")
                    }
                }
            }
        }
        Ok(vec![text(description), picture(&img, &self.d.cfg)?])
    }
    fn search(
        &mut self,
        q: &str,
        role: &str,
        window: &str,
        mode: &str,
        max: usize,
        all: bool,
    ) -> Result<Vec<(usize, String)>> {
        let wins = if all && window.is_empty() {
            self.d.windows()
        } else {
            vec![self.d.window(window)?]
        };
        let mut rows = vec![];
        for win in wins {
            if rows.len() >= max {
                break;
            }
            match self.ui.find(&self.d, &win, q, role, mode, max - rows.len()) {
                Ok(items) => rows.extend(items),
                Err(_) if all => {}
                Err(e) => return Err(e),
            }
        }
        Ok(rows)
    }
    fn point(&mut self, a: &Value, suffix: &str, elem: &str) -> Result<(i32, i32)> {
        if a.i(elem) > 0 {
            return self.ui.point(&self.d, a.i(elem) as _);
        }
        let window = a.s("window");
        if !a.s("name").is_empty() {
            let name = a.s("name");
            let rows = self.search(name, "", window, "all", 2, false)?;
            ensure!(rows.len() <= 1, "Multiple matching elements");
            if let Some((id, _)) = rows.first() {
                return self.ui.point(&self.d, *id);
            }
            let (v, img) = self.frame(window)?;
            let hits: Vec<_> = ocr(&img)?
                .into_iter()
                .filter(|(s, _, _)| s.to_lowercase() == name.to_lowercase())
                .collect();
            ensure!(hits.len() == 1, "No unique OCR hit");
            return Ok((v.left + hits[0].1, v.top + hits[0].2));
        }
        let (x, y) = (a.i(&format!("x{suffix}")), a.i(&format!("y{suffix}")));
        let v = if window.is_empty() {
            self.view
        } else {
            self.window_view
        }
        .context("Take a screenshot first")?;
        self.d.check(true)?;
        let win = if window.is_empty() {
            None
        } else {
            Some(self.d.window(window)?)
        };
        let current = view_geometry(&self.d, self.monitor, win.as_ref())?;
        ensure!(current == v, "Stale screenshot, refresh it");
        if v.hwnd == 0 {
            ensure!(
                self.layout
                    == self
                        .d
                        .windows()
                        .iter()
                        .map(Window::label)
                        .collect::<Vec<_>>(),
                "Window layout changed, take a fresh screenshot"
            )
        }
        let point = v.point(x, y)?;
        if v.hwnd != 0 {
            unsafe {
                ensure!(
                    GetAncestor(
                        WindowFromPoint(windows_sys::Win32::Foundation::POINT {
                            x: point.0,
                            y: point.1
                        }),
                        GA_ROOT
                    ) as usize
                        == v.hwnd,
                    "Window covered"
                )
            }
        }
        Ok(point)
    }
    fn wait(&mut self, a: &Value) -> Result<String> {
        let start = Instant::now();
        let mut prev = None;
        let seq = self.events.seq;
        let q = a.s("query").to_lowercase();
        let cond = a.s("condition");
        loop {
            ensure!(!self.d.cancel.load(Ordering::Acquire), "Cancelled");
            let elapsed = start.elapsed().as_secs_f64();
            let done = match cond {
                "seconds" => elapsed >= a.n("timeout"),
                "desktop_active" => self.d.active(),
                "user_idle" => self.d.idle(),
                "resumed" => !self.d.pause.get(),
                "window_open" | "window_closed" | "title" => {
                    self.d.windows().iter().any(|w| {
                        (cond != "title" || w.h == fg()) && w.title.to_lowercase().contains(&q)
                    }) != (cond == "window_closed")
                }
                "event" => {
                    self.poll();
                    self.events.seq != seq
                }
                "element" | "element_gone" => {
                    self.search(&q, "", "", "all", 1, true)?.is_empty() == (cond == "element_gone")
                }
                "text" => ocr(&self.frame("")?.1)?
                    .iter()
                    .any(|x| x.0.to_lowercase().contains(&q)),
                "screen_change" | "screen_stable" => {
                    let img = self.frame("")?.1.thumbnail(160, 100);
                    let ok = prev
                        .as_ref()
                        .is_some_and(|p| (&img == p) == (cond == "screen_stable"));
                    prev = Some(img);
                    ok
                }
                _ => false,
            };
            if done {
                return Ok(format!("{cond} after {elapsed:.2}s"));
            }
            ensure!(
                elapsed < a.n("timeout").clamp(0., 3600.),
                "Timed out waiting for {cond}"
            );
            thread::sleep(Duration::from_millis(100))
        }
    }
    fn call(&mut self, name: &str, a: &Value) -> Result<Vec<Value>> {
        ensure!(!self.d.cancel.load(Ordering::Acquire), "Cancelled");
        self.d.target = null_mut();
        let window = a.s("window");
        let action = a.s("action");
        let id = a.i("element") as usize;
        let mut out = vec![];
        if matches!(name, "list_windows" | "get_ui" | "find") && window.is_empty() {
            self.observed = fg() as usize;
        }
        let msg = match name {
            "status" => format!(
                "{} active={} paused={} idle={} read_only={} pause_hotkey={}",
                self.d.name,
                self.d.active(),
                self.d.pause.get(),
                self.d.idle(),
                self.d.cfg.read_only,
                self.hotkey.description()
            ),
            "list_windows" => self
                .d
                .windows()
                .iter()
                .map(Window::label)
                .collect::<Vec<_>>()
                .join("\n"),
            "screenshot" => return self.shot(a),
            "zoom" | "read_text" => {
                let (v, mut img) = self.frame(window)?;
                let (mut left, mut top) = (0, 0);
                if name == "zoom" || a.i("x") >= 0 {
                    let (x, y, w, h) = v.region(a.i("x"), a.i("y"), a.i("width"), a.i("height"))?;
                    left = x;
                    top = y;
                    img = img.crop_imm(x, y, w, h)
                }
                if name == "zoom" {
                    return Ok(vec![picture(&img, &self.d.cfg)?]);
                }
                ocr(&img)?
                    .iter()
                    .map(|(s, x, y)| {
                        format!(
                            "{},{} {s}",
                            (*x as u64 + left as u64) * v.width as u64 / v.w as u64,
                            (*y as u64 + top as u64) * v.height as u64 / v.h as u64
                        )
                    })
                    .collect::<Vec<_>>()
                    .join("\n")
            }
            "get_ui" | "find" => {
                let find = name == "find";
                let q = if find { a.s("text") } else { a.s("query") };
                let rows = self.search(
                    q,
                    a.s("role"),
                    window,
                    a.s("mode"),
                    a.i(if find { "max_results" } else { "max_items" })
                        .clamp(1, 2000) as _,
                    find,
                )?;
                if rows.is_empty() && find && !q.is_empty() && a.s("role").is_empty() {
                    let (v, img) = self.frame(window)?;
                    ocr(&img)?
                        .iter()
                        .filter(|(s, _, _)| s.to_lowercase().contains(&q.to_lowercase()))
                        .map(|(s, x, y)| {
                            format!(
                                "OCR {s} ({},{})",
                                *x * v.width as i32 / v.w as i32,
                                *y * v.height as i32 / v.h as i32
                            )
                        })
                        .collect::<Vec<_>>()
                        .join("\n")
                } else {
                    rows.into_iter().map(|r| r.1).collect::<Vec<_>>().join("\n")
                }
            }
            "get_events" => {
                let start = Instant::now();
                let since = if a.i("since") > 0 {
                    a.i("since") as u64
                } else {
                    self.seen
                };
                loop {
                    self.poll();
                    if self.events.seq > since
                        || start.elapsed().as_secs_f64() >= a.n("wait").min(600.)
                    {
                        break;
                    }
                    ensure!(!self.d.cancel.load(Ordering::Acquire), "Cancelled");
                    thread::sleep(Duration::from_millis(100))
                }
                let mut rows = vec![];
                for (i, s) in self
                    .events
                    .since(since)
                    .take(a.i("max_events").clamp(1, 500) as _)
                {
                    self.seen = *i;
                    rows.push(format!("{i} {s}"))
                }
                rows.join("\n")
            }
            "wait_for" => self.wait(a)?,
            "watch" => return crate::watch::request(&self.d, &mut self.watch, a, self.monitor),
            "batch" => {
                let steps = steps(a)?;
                for (n, args) in steps {
                    match self.call(&n, &args) {
                        Ok(v) => out.extend(v),
                        Err(err) => {
                            if a.b("stop_on_error")
                                || err.to_string().contains("BLOCKED:")
                                || self.d.cancel.load(Ordering::Acquire)
                            {
                                return Err(err);
                            }
                            out.push(text(format!("{n} failed: {err}")))
                        }
                    }
                }
                if a.b("screenshot") {
                    out.extend(self.shot(&Value::Null)?)
                }
                return Ok(out);
            }
            _ => {
                let read = (name == "clipboard" && action == "get")
                    || (name == "element_action" && matches!(action, "read" | "get_ui"));
                let _lock = if read {
                    None
                } else {
                    Some(guard::ActionLock::acquire()?)
                };
                let background = name == "element_action"
                    && self.d.cfg.background_actions
                    && self.d.away()
                    && matches!(
                        action,
                        "invoke" | "set_value" | "toggle" | "select" | "expand" | "collapse"
                    );
                if background {
                    ensure!(
                        !self.d.cfg.read_only && !self.d.pause.get(),
                        "BLOCKED: read-only or paused"
                    )
                } else {
                    self.d.check(!read)?;
                }
                let before = fg();
                if name == "press_keys" || name == "type_text" && id == 0 {
                    ensure!(
                        self.observed != 0 && self.observed == before as usize,
                        "BLOCKED: check the foreground with list_windows before typing"
                    );
                    self.d.target = before;
                }
                self.poll();
                let prior = self.events.seq;
                let result = match name {
                    "element_action" => self.ui.action(&self.d, id, action, a.s("value"))?,
                    "clipboard" => input::clipboard(&self.d, action == "set", a.s("text"))?,
                    "press_keys" => {
                        input::keyboard(&mut self.d, a.s("keys"), false, a.i("repeat"))?;
                        "Keys sent".into()
                    }
                    "type_text" => {
                        if id > 0 {
                            self.ui.action(&self.d, id, "focus", "")?;
                        }
                        if a.b("clear") {
                            input::keyboard(&mut self.d, "ctrl+a,delete", false, 1)?
                        }
                        input::keyboard(&mut self.d, a.s("text"), true, 1)?;
                        if a.b("enter") {
                            input::keyboard(&mut self.d, "enter", false, 1)?
                        }
                        "Text sent".into()
                    }
                    "click" | "drag" | "move_mouse" | "scroll" => {
                        let p = if name == "scroll" && id == 0 && a.i("x") == -1 {
                            let r = self.d.window("")?.rect;
                            ((r.left + r.right) / 2, (r.top + r.bottom) / 2)
                        } else {
                            self.point(a, if name == "drag" { "1" } else { "" }, "element")?
                        };
                        match name {
                            "drag" => {
                                let end = self.point(a, "2", "to_element")?;
                                input::click(
                                    &mut self.d,
                                    p,
                                    a.s("button"),
                                    "",
                                    Some((end, a.n("duration"))),
                                )?
                            }
                            "click" => {
                                for _ in 0..a.i("clicks").clamp(1, 5) {
                                    input::click(
                                        &mut self.d,
                                        p,
                                        a.s("button"),
                                        a.s("modifiers"),
                                        None,
                                    )?
                                }
                            }
                            _ => {
                                input::move_to(&mut self.d, p)?;
                                if name == "scroll" {
                                    input::scroll(&mut self.d, a.s("direction"), a.i("amount"))?
                                }
                            }
                        }
                        format!("{name} at {p:?}")
                    }
                    "launch" => unsafe {
                        let code = ShellExecuteW(
                            null_mut(),
                            null_mut(),
                            wide(a.s("target")).as_ptr(),
                            wide(a.s("arguments")).as_ptr(),
                            null_mut(),
                            SW_SHOWNORMAL,
                        ) as usize;
                        ensure!(code > 32, "Launch failed ({code})");
                        let start = Instant::now();
                        while before == fg() && start.elapsed().as_secs_f64() < a.n("wait").min(60.)
                        {
                            self.d.check(false)?;
                            thread::sleep(Duration::from_millis(100))
                        }
                        "Launch requested".into()
                    },
                    "window_action" => unsafe {
                        let w = self.d.window(window)?;
                        let h = w.h;
                        ensure!(!self.d.clients.contains(&pid(h)), "Client protected");
                        match action {
                            "focus" => ensure!(SetForegroundWindow(h) != 0, "Focus refused"),
                            "close" => {
                                ensure!(PostMessageW(h, WM_CLOSE, 0, 0) != 0, "Close refused")
                            }
                            "move" | "resize" => {
                                let flags = SWP_NOZORDER
                                    | SWP_NOACTIVATE
                                    | if action == "move" {
                                        SWP_NOSIZE
                                    } else {
                                        ensure!(
                                            a.i("width") > 0 && a.i("height") > 0,
                                            "Invalid size"
                                        );
                                        SWP_NOMOVE
                                    };
                                ensure!(
                                    SetWindowPos(
                                        h,
                                        null_mut(),
                                        a.i("x"),
                                        a.i("y"),
                                        a.i("width"),
                                        a.i("height"),
                                        flags
                                    ) != 0,
                                    "Window action failed"
                                )
                            }
                            _ => {
                                ShowWindowAsync(
                                    h,
                                    match action {
                                        "minimize" => SW_MINIMIZE,
                                        "maximize" => SW_MAXIMIZE,
                                        _ => SW_RESTORE,
                                    },
                                );
                            }
                        }
                        format!("{action} {}", w.title)
                    },
                    _ => bail!("Unknown tool"),
                };
                // Reads and clipboard writes finish synchronously. A screenshot
                // or window transition needs extra time for the next paint.
                if !read && name != "clipboard" && !background {
                    let quiet_ms =
                        if a.b("screenshot") || matches!(name, "launch" | "window_action") {
                            32
                        } else {
                            12
                        };
                    events::settle(
                        &self.d,
                        &self.hooks,
                        before as usize,
                        Duration::from_millis(quiet_ms),
                        &mut self.events,
                    );
                }
                self.observed = 0;
                let front = self
                    .poll()
                    .map(|w| {
                        self.observed = w.h as usize;
                        w.label()
                    })
                    .unwrap_or_default();
                let changes = self
                    .events
                    .since(prior)
                    .take(8)
                    .map(|(_, s)| s.as_str())
                    .collect::<Vec<_>>()
                    .join("\n");
                format!("{result}\nForeground {front}\n{changes}")
            }
        };
        out.push(text(msg));
        if a.b("screenshot") {
            out.extend(self.shot(&Value::Null)?)
        }
        Ok(out)
    }
}
