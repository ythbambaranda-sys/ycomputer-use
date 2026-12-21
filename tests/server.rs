use serde_json::{Value, json};
use std::{
    io::{BufRead, BufReader, Read, Write},
    net::{TcpListener, TcpStream},
    process::{Child, Command, Stdio},
    thread,
    time::Duration,
};

struct ChildGuard(Child);
impl Drop for ChildGuard {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}
fn command() -> Command {
    command_with_hotkey("")
}
fn command_with_hotkey(shortcut: &str) -> Command {
    let mut c = Command::new(env!("CARGO_BIN_EXE_ycomputer-use"));
    c.arg(format!("--pause-hotkey={shortcut}"))
        .args([
            "--no-viewer",
            "--read-only",
            "--no-sound",
            "--overlay=off",
            "--desktop=current",
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped());
    c
}

#[test]
fn pause_hotkey_recovers_and_transfers_between_clients() {
    use std::ptr::null_mut;
    use windows_sys::Win32::UI::Input::KeyboardAndMouse::*;

    fn client(shortcut: &str) -> ChildGuard {
        ChildGuard(
            command_with_hotkey(shortcut)
                .arg("--transport=stdio")
                .stderr(Stdio::piped())
                .spawn()
                .unwrap(),
        )
    }
    fn expect(client: &mut ChildGuard, state: &str) {
        let mut lines = BufReader::new(client.0.stdout.as_mut().unwrap());
        let mut reply = String::new();
        for _ in 0..40 {
            writeln!(
                client.0.stdin.as_mut().unwrap(),
                "{}",
                json!({
                    "jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"status"}
                })
            )
            .unwrap();
            reply.clear();
            assert_ne!(lines.read_line(&mut reply).unwrap(), 0);
            let result: Value = serde_json::from_str(&reply).unwrap();
            let text = result["result"]["content"][0]["text"].as_str().unwrap();
            if text.ends_with(&format!("({state})")) {
                return;
            }
            thread::sleep(Duration::from_millis(50));
        }
        panic!("Expected {state}, got {reply}");
    }

    // Reserve a test-only shortcut without a Ycomputer Use marker. Do not
    // touch the real pause shortcut or inject keyboard input.
    let mods = MOD_CONTROL | MOD_ALT | MOD_SHIFT | MOD_NOREPEAT;
    let key = (13..=24)
        .rev()
        .find(|n| unsafe { RegisterHotKey(null_mut(), 99, mods, u32::from(VK_F1) + n - 1) != 0 })
        .expect("No spare test hotkey");
    let mut first = client(&format!("ctrl+alt+shift+f{key}"));
    expect(&mut first, "unavailable");
    assert_ne!(unsafe { UnregisterHotKey(null_mut(), 99) }, 0);
    expect(&mut first, "registered");

    let mut second = client(&format!("Shift+Control+Alt+F{key}"));
    expect(&mut second, "shared");
    drop(first);
    expect(&mut second, "registered");
    drop(second.0.stdin.take());
    assert!(second.0.wait().unwrap().success());
    let mut errors = String::new();
    second
        .0
        .stderr
        .take()
        .unwrap()
        .read_to_string(&mut errors)
        .unwrap();
    assert!(!errors.contains("unavailable"), "{errors}");
}
#[test]
fn pipe() {
    let mut child = ChildGuard(command().arg("--transport=stdio").spawn().unwrap());
    let mut input = child.0.stdin.take().unwrap();
    let mut lines = BufReader::new(child.0.stdout.take().unwrap()).lines();
    input.write_all(br#"{"id":1,"meth"#).unwrap();
    thread::sleep(Duration::from_millis(50));
    writeln!(
        input,
        "od\":\"ping\"}}\n\n{{\"id\":2,\"method\":\"tools/list\"}}"
    )
    .unwrap();
    let mut reply = || serde_json::from_str::<Value>(&lines.next().unwrap().unwrap()).unwrap();
    assert_eq!(reply()["result"], json!({}));
    assert_eq!(reply()["result"]["tools"].as_array().unwrap().len(), 21);
    write!(input, "{{\"id\":3,\"method\":\"ping\"}}").unwrap();
    drop(input);
    assert_eq!(reply()["id"], 3);
    assert!(child.0.wait().unwrap().success())
}
#[test]
fn http() {
    let addr = TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap();
    let token = format!("{:032x}", rand::random::<u128>());
    let _child = ChildGuard(
        command()
            .args([
                "--transport=http",
                "--host=127.0.0.1",
                "--port",
                &addr.port().to_string(),
                "--token",
                &token,
            ])
            .spawn()
            .unwrap(),
    );
    let request = |path: &str, key: &str| {
        let mut s = (0..100)
            .find_map(|_| {
                TcpStream::connect(addr).ok().or_else(|| {
                    thread::sleep(Duration::from_millis(30));
                    None
                })
            })
            .unwrap();
        s.set_read_timeout(Some(Duration::from_secs(8))).unwrap();
        let body = r#"{"jsonrpc":"2.0","id":8,"method":"ping"}"#;
        write!(s,"POST {path} HTTP/1.1\r\nHost: {addr}\r\nConnection: close\r\nAuthorization: Bearer {key}\r\nContent-Length: {}\r\n\r\n{body}",body.len()).unwrap();
        let mut r = String::new();
        s.read_to_string(&mut r).unwrap();
        r
    };
    assert!(request("/mcp", "wrong").starts_with("HTTP/1.1 401"));
    assert!(request("/mcp", &token).contains("\"result\":{}"));
    assert!(request(&format!("/mcp/{token}"), "").contains("\"id\":8"))
}

#[test]
#[ignore = "Needs an unlocked, interactive Windows desktop. Captures remain in memory."]
fn interactive_read_only() {
    let mut child = ChildGuard(command().arg("--transport=stdio").spawn().unwrap());
    let mut input = child.0.stdin.take().unwrap();
    let mut lines = BufReader::new(child.0.stdout.take().unwrap()).lines();
    for (tool, args) in [
        ("status", json!({})),
        ("list_windows", json!({})),
        ("get_ui", json!({"max_items":5,"mode":"all"})),
        ("click", json!({})),
        ("screenshot", json!({})),
        ("zoom", json!({"x":0,"y":0,"width":20,"height":20})),
        ("read_text", json!({})),
        ("watch", json!({"seconds":1})),
        ("watch", json!({"stop":true})),
    ] {
        writeln!(
            input,
            "{}",
            json!({"id":1,"method":"tools/call","params":{"name":tool,"arguments":args}})
        )
        .unwrap();
        let reply: Value = serde_json::from_str(&lines.next().unwrap().unwrap()).unwrap();
        assert_eq!(reply["result"]["isError"], tool == "click", "{tool}");
        if tool == "click" {
            assert!(
                reply["result"]["content"][0]["text"]
                    .as_str()
                    .unwrap()
                    .contains("read-only")
            )
        }
        if tool == "screenshot" {
            assert_eq!(reply["result"]["content"][1]["type"], "image")
        }
    }
    drop(input);
    assert!(child.0.wait().unwrap().success())
}
#[test]
fn viewer() {
    let addr = TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap();
    let _child = ChildGuard(
        Command::new(env!("CARGO_BIN_EXE_ycomputer-use"))
            .args([
                "--read-only",
                "--desktop=current",
                "--transport=stdio",
                "--viewer",
                "--viewer-port",
                &addr.port().to_string(),
                "--overlay=off",
                "--pause-hotkey=",
            ])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap(),
    );
    let get = |host: &str| {
        let mut s = (0..100)
            .find_map(|_| {
                TcpStream::connect(addr).ok().or_else(|| {
                    thread::sleep(Duration::from_millis(30));
                    None
                })
            })
            .unwrap();
        s.set_read_timeout(Some(Duration::from_secs(8))).unwrap();
        write!(
            s,
            "GET /feed HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n"
        )
        .unwrap();
        let mut r = String::new();
        s.read_to_string(&mut r).unwrap();
        r
    };
    assert!(get("example.invalid").starts_with("HTTP/1.1 403"));
    let feed = get(&addr.to_string());
    assert!(feed.contains("\"paused\""));
    assert!(feed.contains("\"hotkey\":\"disabled\""));
}

#[test]
#[ignore = "Moves the pointer and types in a disposable test form on the current desktop"]
fn live_input_current_desktop() {
    use std::os::windows::process::CommandExt;
    use windows_sys::Win32::{
        Foundation::{POINT, RECT},
        Graphics::Gdi::ClientToScreen,
        UI::{HiDpi::*, WindowsAndMessaging::*},
    };
    use winreg::{RegKey, enums::HKEY_CURRENT_USER};

    let desktops = RegKey::predef(HKEY_CURRENT_USER)
        .open_subkey(r"Software\Microsoft\Windows\CurrentVersion\Explorer\VirtualDesktops")
        .unwrap();
    let snapshot = || {
        ["CurrentVirtualDesktop", "VirtualDesktopIDs"]
            .map(|key| desktops.get_raw_value(key).unwrap().bytes)
    };
    let original = snapshot();
    assert_eq!(original[0].len(), 16);
    unsafe {
        SetThreadDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    }
    let title = format!("YCU Rust test {:016x}", rand::random::<u64>());
    let path = std::env::temp_dir().join(format!("{title}.json"));
    struct Cleanup(std::path::PathBuf);
    impl Drop for Cleanup {
        fn drop(&mut self) {
            let _ = std::fs::remove_file(&self.0);
        }
    }
    let _cleanup = Cleanup(path.clone());
    let app = ChildGuard(
        Command::new("powershell.exe")
            .creation_flags(0x08000000)
            .args([
                "-NoProfile",
                "-Sta",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                "scripts/testapp.ps1",
                "-Title",
                &title,
                "-Minutes",
                "1",
                "-StateFile",
            ])
            .arg(&path)
            .spawn()
            .unwrap(),
    );
    let state = || {
        (0..100)
            .find_map(|_| {
                thread::sleep(Duration::from_millis(80));
                serde_json::from_slice::<Value>(&std::fs::read(&path).ok()?).ok()
            })
            .expect("Test form did not publish its state")
    };
    assert_eq!(state()["clicks"], 0);
    let form = unsafe {
        let name: Vec<u16> = title.encode_utf16().chain([0]).collect();
        let h = FindWindowW(std::ptr::null(), name.as_ptr());
        let mut pid = 0;
        GetWindowThreadProcessId(h, &mut pid);
        assert_eq!(pid, app.0.id());
        assert_eq!(snapshot(), original);
        assert_ne!(
            SetWindowPos(
                h,
                HWND_TOPMOST,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
            ),
            0
        );
        h
    };
    let foreground = || unsafe {
        assert_eq!(snapshot(), original, "Desktop changed");
        let h = GetForegroundWindow();
        let mut pid = 0;
        GetWindowThreadProcessId(h, &mut pid);
        assert_eq!(pid, app.0.id(), "Test window is not in front, aborting");
        h
    };
    let mut server = ChildGuard(
        Command::new(env!("CARGO_BIN_EXE_ycomputer-use"))
            .args([
                "--transport=stdio",
                "--desktop=current",
                "--no-viewer",
                "--no-sound",
                "--overlay=off",
                "--max-width=16000",
                "--max-height=16000",
                "--image-format=jpeg",
            ])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap(),
    );
    let mut input = server.0.stdin.take().unwrap();
    let mut lines = BufReader::new(server.0.stdout.take().unwrap()).lines();
    let mut call = |tool: &str, args: Value| {
        if tool == "click" && args["name"] == "Count me" {
            assert_eq!(snapshot(), original);
            unsafe {
                let mut r = RECT::default();
                assert_ne!(GetClientRect(form, &mut r), 0);
                let mut pt = POINT {
                    x: r.right * 537 / 760,
                    y: r.bottom * 34 / 470,
                };
                assert_ne!(ClientToScreen(form, &mut pt), 0);
                assert_eq!(GetAncestor(WindowFromPoint(pt), GA_ROOT), form);
            }
        } else {
            foreground();
        }
        writeln!(input,"{}",json!({"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":tool,"arguments":args}})).unwrap();
        let reply: Value = serde_json::from_str(&lines.next().unwrap().unwrap()).unwrap();
        let result = &reply["result"];
        assert_eq!(
            result["isError"],
            false,
            "{tool}: {}",
            result["content"][0]["text"]
                .as_str()
                .unwrap_or("")
                .lines()
                .next()
                .unwrap_or("")
        );
        foreground();
    };
    thread::sleep(Duration::from_secs(2));
    call("click", json!({"window":title,"name":"Count me"}));
    assert_eq!(state()["clicks"], 1);
    call("click", json!({"window":title,"name":"Notes"}));
    call("type_text", json!({"text":"Rust input 42"}));
    assert_eq!(state()["shown"], "Rust input 42");
    call("press_keys", json!({"keys":"backspace"}));
    assert_eq!(state()["text"], "Rust input 4");
    // Exercise consecutive actions without giving the fixture a polling
    // interval to catch up between the focus change and text entry.
    call(
        "batch",
        json!({"steps":[
            {"tool":"click","window":title,"name":"Count me"},
            {"tool":"click","window":title,"name":"Notes"},
            {"tool":"type_text","text":"Quick batch","clear":true}
        ]}),
    );
    let batch = state();
    assert_eq!(batch["clicks"], 2);
    assert_eq!(batch["shown"], "Quick batch");
    let h = foreground();
    let mut rect = RECT::default();
    let mut origin = POINT::default();
    unsafe {
        assert_ne!(GetClientRect(h, &mut rect), 0);
        assert_ne!(ClientToScreen(h, &mut origin), 0);
    }
    // Stay well inside the fixture's canvas, even on scaled displays.
    let x1 = origin.x + rect.right / 2;
    let y1 = origin.y + rect.bottom * 3 / 5;
    let x2 = origin.x + rect.right * 3 / 4;
    let y2 = origin.y + rect.bottom * 4 / 5;
    for (x, y) in [(x1, y1), (x2, y2)] {
        unsafe {
            assert!(
                (0..GetSystemMetrics(SM_CXSCREEN)).contains(&x)
                    && (0..GetSystemMetrics(SM_CYSCREEN)).contains(&y)
            );
            assert_eq!(GetAncestor(WindowFromPoint(POINT { x, y }), GA_ROOT), h);
        }
    }
    call("screenshot", json!({}));
    call(
        "drag",
        json!({"x1":x1,"y1":y1,"x2":x2,"y2":y2,"duration":0.35}),
    );
    let observed = state();
    eprintln!("expected ({x1},{y1}) to ({x2},{y2}), actual {observed}");
    assert!(observed["dragMoves"].as_i64().unwrap() > 1);
    for (key, expected) in [
        ("dragX1", x1),
        ("dragY1", y1),
        ("dragX2", x2),
        ("dragY2", y2),
    ] {
        assert!(
            (observed[key].as_i64().unwrap() - i64::from(expected)).abs() <= 2,
            "{key}"
        );
    }
    eprintln!(
        "Form confirmed {} click, text {}, {} drag moves. Desktop ID and desktop list unchanged.",
        observed["clicks"], observed["text"], observed["dragMoves"]
    );
    drop(input);
    assert!(server.0.wait().unwrap().success());
    drop(app);
    assert_eq!(snapshot(), original);
}
