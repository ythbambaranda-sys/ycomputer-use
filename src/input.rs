use crate::desktop::*;
use anyhow::{Result, bail, ensure};
use std::{sync::LazyLock, thread, time::Duration};
use windows_sys::Win32::{
    Foundation::*,
    System::{DataExchange::*, Memory::*, SystemInformation::GetTickCount},
    UI::{Input::KeyboardAndMouse::*, WindowsAndMessaging::*},
};
static KEYS: LazyLock<serde_json::Value> =
    LazyLock::new(|| serde_json::from_str(include_str!("keys.json")).unwrap());
fn norm(v: u16) -> u16 {
    match v {
        160 | 161 => 16,
        162 | 163 => 17,
        164 | 165 => 18,
        92 => 91,
        _ => v,
    }
}
fn modifier(v: u16) -> bool {
    matches!(norm(v), 16..=18 | 91)
}
pub fn combo(s: &str) -> Result<Vec<u16>> {
    let mut out = vec![];
    let mut main = None;
    let s = if let Some(prefix) = s.strip_suffix('+') {
        format!("{prefix}plus")
    } else {
        s.into()
    };
    for token in s.split('+') {
        let key = token.trim().to_lowercase().replace(['_', ' '], "");
        let v = if let Some(n) = KEYS[0][&key].as_u64() {
            n as u16
        } else {
            let ch = KEYS[1][&key].as_str().unwrap_or(token);
            ensure!(ch.encode_utf16().count() == 1, "Unknown key {token}");
            let c = ch.chars().next().unwrap();
            if c.is_ascii_alphanumeric() {
                c.to_ascii_uppercase() as u16
            } else {
                let code = unsafe { VkKeyScanW(c as u16) };
                ensure!(code != -1, "Unsupported key");
                for (mask, v) in [(256, 16), (512, 17), (1024, 18)] {
                    if code & mask != 0 {
                        out.push(v)
                    }
                }
                code as u16 & 255
            }
        };
        if modifier(v) {
            out.push(v)
        } else {
            ensure!(main.replace(v).is_none(), "Only one main key per chord")
        }
    }
    out.sort_by_key(|&v| match norm(v) {
        17 => 0,
        18 => 1,
        16 => 2,
        _ => 3,
    });
    out.dedup_by_key(|v| norm(*v));
    let has = |k| out.iter().any(|&v| norm(v) == k);
    ensure!(
        !(has(91) && (main == Some(9) || has(17) && matches!(main, Some(37 | 39 | 68 | 115)))),
        "BLOCKED: desktop shortcut"
    );
    ensure!(
        !(has(18) && main == Some(9) && shared("VirtualDesktopAltTabFilter")),
        "BLOCKED: shared switcher"
    );
    out.extend(main);
    Ok(out)
}
pub fn hotkey_codes(keys: &str) -> Result<(HOT_KEY_MODIFIERS, u32)> {
    let mut chord = combo(keys)?;
    let vk = chord
        .pop()
        .filter(|&v| !modifier(v))
        .ok_or_else(|| anyhow::anyhow!("Pause shortcut needs a non-modifier key"))?;
    let mut mods = MOD_NOREPEAT;
    for key in chord {
        mods |= match norm(key) {
            16 => MOD_SHIFT,
            17 => MOD_CONTROL,
            18 => MOD_ALT,
            _ => MOD_WIN,
        }
    }
    Ok((mods, vk.into()))
}
fn key(v: u16, unicode: bool, up: bool) -> INPUT {
    let mut flags = if unicode {
        KEYEVENTF_UNICODE
    } else if matches!(v,33..=40|44..=46|91..=93|111|144|163|165..=183) {
        KEYEVENTF_EXTENDEDKEY
    } else {
        0
    };
    if up {
        flags |= KEYEVENTF_KEYUP
    }
    INPUT {
        r#type: INPUT_KEYBOARD,
        Anonymous: INPUT_0 {
            ki: KEYBDINPUT {
                wVk: if unicode { 0 } else { v },
                wScan: if unicode { v } else { 0 },
                dwFlags: flags,
                ..Default::default()
            },
        },
    }
}
fn mouse(flags: u32, data: i32) -> INPUT {
    INPUT {
        r#type: INPUT_MOUSE,
        Anonymous: INPUT_0 {
            mi: MOUSEINPUT {
                dwFlags: flags,
                mouseData: data as _,
                ..Default::default()
            },
        },
    }
}
fn send(d: &mut Desktop, events: &[INPUT]) -> Result<()> {
    unsafe {
        let n = SendInput(events.len() as _, events.as_ptr(), size_of::<INPUT>() as _);
        d.injected = GetTickCount();
        let mut info = LASTINPUTINFO {
            cbSize: size_of::<LASTINPUTINFO>() as _,
            dwTime: 0,
        };
        if GetLastInputInfo(&mut info) != 0 {
            d.injected = info.dwTime
        }
        ensure!(n as usize == events.len(), "Input rejected by Windows");
    }
    Ok(())
}
pub fn keyboard(d: &mut Desktop, text: &str, typing: bool, repeat: i32) -> Result<()> {
    if d.target.is_null() {
        d.target = fg();
    }
    ensure!(
        !d.target.is_null() && !d.clients.contains(&pid(d.target)),
        "BLOCKED: client or missing focus"
    );
    ensure!((1..=100).contains(&repeat), "Invalid repeat");
    let normalized = text.replace("\r\n", "\n").replace('\r', "\n");
    ensure!(text.len() <= 1_000_000, "Text too long");
    let groups = if typing {
        normalized
            .chars()
            .map(|c| {
                let mut v = vec![];
                for &u in c.encode_utf16(&mut [0; 2]).iter() {
                    let (vk, uni) = match u {
                        10 => (13, false),
                        9 => (9, false),
                        _ => (u, true),
                    };
                    v.extend([key(vk, uni, false), key(vk, uni, true)])
                }
                v
            })
            .collect::<Vec<_>>()
    } else {
        normalized
            .split([',', ' ', '\n'])
            .filter(|s| !s.is_empty())
            .map(|s| {
                let keys = combo(s)?;
                Ok(keys
                    .iter()
                    .map(|&v| key(v, false, false))
                    .chain(keys.iter().rev().map(|&v| key(v, false, true)))
                    .collect())
            })
            .collect::<Result<Vec<_>>>()?
    };
    for _ in 0..repeat {
        for group in &groups {
            d.check(true)?;
            ensure!(
                ![16, 17, 18, 91, 92]
                    .into_iter()
                    .any(|k| unsafe { GetAsyncKeyState(k) < 0 }),
                "Physical modifier held"
            );
            send(d, group)?;
        }
    }
    Ok(())
}
pub fn move_to(d: &mut Desktop, (x, y): (i32, i32)) -> Result<()> {
    d.check(true)?;
    unsafe {
        let h = GetAncestor(WindowFromPoint(POINT { x, y }), GA_ROOT);
        ensure!(
            !h.is_null()
                && d.owns(h)
                && !d.clients.contains(&pid(h))
                && !matches!(
                    class(h).as_str(),
                    "Shell_TrayWnd"
                        | "Shell_SecondaryTrayWnd"
                        | "MultitaskingViewFrame"
                        | "XamlExplorerHostIslandWindow"
                ),
            "BLOCKED: unsafe pointer target"
        );
        let mut event = mouse(
            MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_MOVE | MOUSEEVENTF_VIRTUALDESK,
            0,
        );
        event.Anonymous.mi.dx = (((x - GetSystemMetrics(SM_XVIRTUALSCREEN)) as i64 * 65536 + 32768)
            / GetSystemMetrics(SM_CXVIRTUALSCREEN) as i64) as _;
        event.Anonymous.mi.dy = (((y - GetSystemMetrics(SM_YVIRTUALSCREEN)) as i64 * 65536 + 32768)
            / GetSystemMetrics(SM_CYVIRTUALSCREEN) as i64) as _;
        send(d, &[event])
    }
}
pub fn scroll(d: &mut Desktop, dir: &str, n: i32) -> Result<()> {
    d.check(true)?;
    let delta = n.clamp(1, 100)
        * 120
        * if matches!(dir, "down" | "left") {
            -1
        } else {
            1
        };
    send(
        d,
        &[mouse(
            if matches!(dir, "left" | "right") {
                MOUSEEVENTF_HWHEEL
            } else {
                MOUSEEVENTF_WHEEL
            },
            delta,
        )],
    )
}
pub fn click(
    d: &mut Desktop,
    p: (i32, i32),
    button: &str,
    mods: &str,
    drag: Option<((i32, i32), f64)>,
) -> Result<()> {
    let (down, up) = match button {
        "right" => (8, 16),
        "middle" => (32, 64),
        _ => (2, 4),
    };
    let keys = if mods.is_empty() {
        vec![]
    } else {
        combo(mods)?
    };
    ensure!(keys.iter().all(|&k| modifier(k)), "Expected modifiers");
    move_to(d, p)?;
    d.check(true)?;
    let mut start: Vec<_> = keys.iter().map(|&v| key(v, false, false)).collect();
    start.push(mouse(down, 0));
    let mut end = vec![mouse(up, 0)];
    end.extend(keys.iter().rev().map(|&v| key(v, false, true)));
    if let Some((to, duration)) = drag {
        send(d, &start)?;
        let count = (duration.clamp(0.02, 30.) * 100.) as i32;
        let result = (1..=count).try_for_each(|i| {
            thread::sleep(Duration::from_millis(10));
            move_to(
                d,
                (
                    p.0 + (to.0 - p.0) * i / count,
                    p.1 + (to.1 - p.1) * i / count,
                ),
            )
        });
        send(d, &end)?;
        result
    } else {
        start.extend(end);
        send(d, &start)
    }
}
pub fn clipboard(d: &Desktop, set: bool, text: &str) -> Result<String> {
    unsafe {
        d.check(set)?;
        ensure!(OpenClipboard(fg()) != 0, "Clipboard busy");
        let result = (|| -> Result<String> {
            if set {
                let data = wide(text);
                let h = GlobalAlloc(GMEM_MOVEABLE, data.len() * 2);
                ensure!(!h.is_null(), "Allocation failed");
                let ptr = GlobalLock(h);
                if ptr.is_null() {
                    GlobalFree(h);
                    bail!("Clipboard lock failed")
                }
                std::ptr::copy_nonoverlapping(data.as_ptr(), ptr.cast(), data.len());
                GlobalUnlock(h);
                if EmptyClipboard() == 0 || SetClipboardData(13, h).is_null() {
                    GlobalFree(h);
                    bail!("Clipboard write failed")
                }
                Ok("Clipboard set".into())
            } else {
                let h = GetClipboardData(13);
                ensure!(!h.is_null(), "No clipboard text");
                let ptr = GlobalLock(h);
                ensure!(!ptr.is_null(), "Clipboard lock failed");
                let data = std::slice::from_raw_parts(ptr.cast::<u16>(), GlobalSize(h) / 2);
                let s =
                    String::from_utf16_lossy(data.split(|&v| v == 0).next().unwrap_or_default());
                GlobalUnlock(h);
                d.check(false)?;
                Ok(s)
            }
        })();
        CloseClipboard();
        result
    }
}
