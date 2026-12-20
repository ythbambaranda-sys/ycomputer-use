use super::*;
use args::{steps, validate};
fn server() -> (Server<Vec<u8>>, mpsc::Receiver<Job>) {
    let (tx, rx) = mpsc::channel();
    let (reply, _) = mpsc::channel();
    (Server::new(vec![], tx, reply), rx)
}
#[test]
fn discovery() {
    let (mut s, _) = server();
    for v in VERSIONS {
        s.handle(json!({"id":1,"method":"initialize","params":{"protocolVersion":v}}))
            .unwrap();
        let reply: Value = serde_json::from_slice(&s.output).unwrap();
        assert_eq!(reply["result"]["protocolVersion"], v);
        s.output.clear()
    }
    s.handle(json!({"id":"a","method":"tools/list"})).unwrap();
    let response: Value = serde_json::from_slice(&s.output).unwrap();
    let tools = response["result"]["tools"].as_array().unwrap();
    assert_eq!(tools.len(), 21);
    for t in tools {
        assert!(t["inputSchema"]["properties"].is_object());
        assert!(t["annotations"]["readOnlyHint"].is_boolean())
    }
}
#[test]
fn cancellation_cannot_affect_reused_id() {
    let (mut s, rx) = server();
    let call = json!({"id":1,"method":"tools/call","params":{"name":"status"}});
    s.handle(call.clone()).unwrap();
    let old = rx.recv().unwrap();
    s.handle(json!({"method":"notifications/cancelled","params":{"requestId":1}}))
        .unwrap();
    s.handle(call).unwrap();
    let new = rx.recv().unwrap();
    assert!(old.cancel.load(Ordering::Acquire));
    assert!(!new.cancel.load(Ordering::Acquire));
    s.complete(old.seq, json!({})).unwrap();
    assert!(s.output.is_empty());
    s.complete(new.seq, json!("new")).unwrap();
    assert!(!s.output.is_empty())
}
#[test]
fn protocol_errors() {
    let (mut s, _) = server();
    s.input(b"{").unwrap();
    s.input(br#"[{"method":"notifications/initialized"},{"id":0,"method":"server/discover"},{"id":1,"method":"resources/read","params":{"uri":"unknown"}}]"#).unwrap();
    let codes = serde_json::Deserializer::from_slice(&s.output)
        .into_iter::<Value>()
        .map(|v| v.unwrap()["error"]["code"].as_i64().unwrap())
        .collect::<Vec<_>>();
    assert_eq!(codes, [-32700, -32601, -32002])
}
#[test]
fn validation() {
    let a = validate("click", &json!({"x":"20.0","y":2.6,"screenshot":"yes"})).unwrap();
    assert_eq!(a["x"], 20);
    assert_eq!(a["y"], 3);
    assert_eq!(a["button"], "left");
    assert_eq!(a["screenshot"], true);
    for args in [
        json!({"unknown":1}),
        json!({"x":true}),
        json!({"button":"typo"}),
        json!({"x":"NaN"}),
    ] {
        assert!(validate("click", &args).is_err())
    }
    assert!(validate("type_text", &json!({})).is_err())
}
#[test]
fn preflight() {
    assert!(steps(&json!({"steps":[{"tool":"click","x":1,"y":2},{"tool":"type_text"}]})).is_err());
    assert!(steps(&json!({"steps":[{"tool":"batch"}]})).is_err());
    assert_eq!(
        steps(&json!({"steps":[{"tool":"wait","seconds":1}]})).unwrap()[0].0,
        "wait_for"
    )
}
#[test]
fn desktop_shortcuts() {
    for s in [
        "win+tab",
        "win+ctrl+left",
        "ctrl+win+right",
        "rwin+rctrl+d",
        "win+ctrl+f4",
        "a+b",
        "ctrl+notakey",
    ] {
        assert!(input::combo(s).is_err(), "{s}")
    }
    assert_eq!(input::combo("shift+ctrl+tab").unwrap(), [17, 16, 9]);
    assert_eq!(input::combo("win+r").unwrap(), [91, 82])
}
#[test]
fn scaled_negative_monitor() {
    let v = capture::View {
        left: -1920,
        top: 0,
        w: 1920,
        h: 1080,
        width: 960,
        height: 540,
        hwnd: 0,
    };
    assert_eq!(v.point(480, 270).unwrap(), (-960, 540));
    assert!(v.point(960, 0).is_err());
    assert!(v.region(1, 2, i32::MAX, 3).is_err())
}
#[test]
fn encoded_images() {
    let mut image = image::DynamicImage::new_rgba8(100, 80);
    capture::mark(&mut image, 0, 0, 12345);
    for jpeg in [true, false] {
        let data = capture::encode(&image, jpeg).unwrap();
        assert_eq!(image::load_from_memory(&data).unwrap().width(), 100)
    }
}
