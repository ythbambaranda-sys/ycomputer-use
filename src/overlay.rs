use crate::desktop::*;
use std::{
    ptr::null_mut,
    sync::mpsc::{self, Sender},
    thread,
    time::{Duration, Instant},
};
use windows_sys::Win32::{Graphics::Gdi::*, UI::WindowsAndMessaging::*};

// The overlay owns its HWNDs and message pump on a dedicated thread.
pub fn start(d: &Desktop) -> Sender<String> {
    let (tx, rx) = mpsc::channel::<String>();
    if d.cfg.overlay == "off" {
        return tx;
    }
    let cfg = d.binding();
    let pause = d.pause.clone();
    thread::spawn(move || unsafe {
        let Ok(d) = Desktop::new(cfg, pause) else {
            return;
        };
        let mut edges = vec![];
        let mut caption = null_mut();
        let mut last = None;
        let mut speech = None;
        let mut msg = MSG::default();
        let name = wide("YCU.Edge");
        let class = WNDCLASSW {
            lpfnWndProc: Some(DefWindowProcW),
            lpszClassName: name.as_ptr(),
            hbrBackground: CreateSolidBrush(0x002c80ff),
            ..Default::default()
        };
        if RegisterClassW(&class) == 0 {
            return;
        }
        loop {
            while PeekMessageW(&mut msg, null_mut(), 0, 0, PM_REMOVE) != 0 {
                DispatchMessageW(&msg);
            }
            while let Ok(line) = rx.try_recv() {
                last = Some(Instant::now());
                if !line.is_empty() {
                    speech = Some((Instant::now(), line))
                }
            }
            let visible = (d.cfg.overlay == "always"
                || last.is_some_and(|t| t.elapsed().as_secs_f64() < d.cfg.overlay_seconds))
                && d.active()
                && !d.pause.get();
            if visible && edges.is_empty() {
                let w = GetSystemMetrics(SM_CXSCREEN);
                let h = GetSystemMetrics(SM_CYSCREEN);
                let make = |cls: *const u16, style, x, y, width, height| {
                    let hwnd = CreateWindowExW(
                        WS_EX_TOOLWINDOW
                            | WS_EX_NOACTIVATE
                            | WS_EX_TOPMOST
                            | WS_EX_LAYERED
                            | WS_EX_TRANSPARENT,
                        cls,
                        null_mut(),
                        WS_POPUP | style,
                        x,
                        y,
                        width,
                        height,
                        null_mut(),
                        null_mut(),
                        null_mut(),
                        null_mut(),
                    );
                    SetLayeredWindowAttributes(hwnd, 0, 225, LWA_ALPHA);
                    if SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE) == 0 {
                        DestroyWindow(hwnd);
                        return null_mut();
                    }
                    hwnd
                };
                for (x, y, a, b) in [
                    (0, 0, w, 4),
                    (0, h - 4, w, 4),
                    (0, 4, 4, h - 8),
                    (w - 4, 4, 4, h - 8),
                ] {
                    let edge = make(name.as_ptr(), 0, x, y, a, b);
                    if !edge.is_null() {
                        ShowWindow(edge, SW_SHOWNOACTIVATE);
                        edges.push(edge)
                    }
                }
                caption = make(wide("STATIC").as_ptr(), 1, (w - 640) / 2, h - 110, 640, 48);
            } else if !visible && !edges.is_empty() {
                for edge in edges.drain(..) {
                    DestroyWindow(edge);
                }
                DestroyWindow(caption);
                caption = null_mut();
            }
            if !caption.is_null() {
                if let Some((_, line)) = speech.as_ref().filter(|(t, _)| t.elapsed().as_secs() < 6)
                {
                    SetWindowTextW(caption, wide(line).as_ptr());
                    ShowWindow(caption, SW_SHOWNOACTIVATE);
                } else {
                    ShowWindow(caption, SW_HIDE);
                }
            }
            thread::sleep(Duration::from_millis(125));
        }
    });
    tx
}
