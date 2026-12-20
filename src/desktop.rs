use crate::{Config, Flag, Ordering};
use anyhow::{Context, Result, bail, ensure};
use std::{collections::HashMap, ptr::null_mut, sync::Arc};
use windows::{
    Win32::{
        Foundation::HWND as Handle,
        System::Com::*,
        UI::Shell::{IVirtualDesktopManager, VirtualDesktopManager},
    },
    core::GUID,
};
use windows_sys::Win32::{
    Foundation::*,
    System::{Diagnostics::ToolHelp::*, SystemInformation::GetTickCount},
    UI::{Input::KeyboardAndMouse::*, WindowsAndMessaging::*},
};
use winreg::{RegKey, enums::HKEY_CURRENT_USER};
const ROOT: &str = r"Software\Microsoft\Windows\CurrentVersion\Explorer\VirtualDesktops";

pub fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain([0]).collect()
}
pub fn class(h: HWND) -> String {
    unsafe {
        let mut buf = [0; 256];
        let n = GetClassNameW(h, buf.as_mut_ptr(), 256);
        String::from_utf16_lossy(&buf[..n as usize])
    }
}
pub fn pid(h: HWND) -> u32 {
    unsafe {
        let mut p = 0;
        GetWindowThreadProcessId(h, &mut p);
        p
    }
}
pub fn fg() -> HWND {
    unsafe { GetForegroundWindow() }
}
fn ancestors() -> Vec<u32> {
    unsafe {
        let snap = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
        if snap == INVALID_HANDLE_VALUE {
            return vec![];
        }
        let mut map = HashMap::new();
        let mut p = PROCESSENTRY32W {
            dwSize: size_of::<PROCESSENTRY32W>() as _,
            ..Default::default()
        };
        let mut ok = Process32FirstW(snap, &mut p);
        while ok != 0 {
            map.insert(p.th32ProcessID, p.th32ParentProcessID);
            ok = Process32NextW(snap, &mut p);
        }
        CloseHandle(snap);
        let mut out = vec![];
        let mut id = std::process::id();
        while let Some(&parent) = map.get(&id) {
            if parent == 0 || out.contains(&parent) {
                break;
            }
            out.push(parent);
            id = parent;
        }
        out
    }
}
fn ids(key: &str) -> Vec<GUID> {
    RegKey::predef(HKEY_CURRENT_USER)
        .open_subkey(ROOT)
        .and_then(|r| r.get_raw_value(key))
        .map(|v| {
            v.bytes
                .as_chunks::<16>()
                .0
                .iter()
                .map(|b| {
                    GUID::from_values(
                        u32::from_le_bytes(b[..4].try_into().unwrap()),
                        u16::from_le_bytes(b[4..6].try_into().unwrap()),
                        u16::from_le_bytes(b[6..8].try_into().unwrap()),
                        b[8..].try_into().unwrap(),
                    )
                })
                .collect()
        })
        .unwrap_or_default()
}
pub fn shared(setting: &str) -> bool {
    RegKey::predef(HKEY_CURRENT_USER)
        .open_subkey(r"Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced")
        .and_then(|k| k.get_value::<u32, _>(setting))
        .unwrap_or(1)
        == 0
}
pub fn all() -> Vec<HWND> {
    unsafe extern "system" fn collect(h: HWND, data: isize) -> i32 {
        unsafe {
            if IsWindowVisible(h) != 0 {
                (*(data as *mut Vec<HWND>)).push(h)
            }
        }
        1
    }
    let mut out = vec![];
    unsafe {
        EnumWindows(Some(collect), &mut out as *mut _ as isize);
    }
    out
}
fn guid(m: &IVirtualDesktopManager, h: HWND) -> Option<GUID> {
    unsafe {
        m.GetWindowDesktopId(Handle(h))
            .ok()
            .filter(|g| *g != GUID::zeroed())
    }
}
fn current(m: &IVirtualDesktopManager) -> Option<GUID> {
    ids("CurrentVirtualDesktop").first().copied().or_else(|| {
        all().into_iter().find_map(|h| unsafe {
            if m.IsWindowOnCurrentVirtualDesktop(Handle(h)).ok()?.as_bool() {
                guid(m, h)
            } else {
                None
            }
        })
    })
}
#[derive(Clone)]
pub struct Window {
    pub process: String,
    pub h: HWND,
    pub title: String,
    pub rect: RECT,
}
impl Window {
    pub fn label(&self) -> String {
        let r = self.rect;
        format!(
            "{}#{} {} [{} pid {}] ({},{}) {}x{}",
            if self.h == fg() { "*" } else { "" },
            self.h as usize,
            self.title,
            self.process,
            pid(self.h),
            r.left,
            r.top,
            r.right - r.left,
            r.bottom - r.top
        )
    }
}
pub struct Desktop {
    pub cfg: Arc<Config>,
    manager: IVirtualDesktopManager,
    id: GUID,
    pub name: String,
    pub clients: Vec<u32>,
    pub pause: std::sync::Arc<crate::guard::Pause>,
    pub cancel: Flag,
    pub injected: u32,
    pub target: HWND,
}
impl Desktop {
    pub fn new(cfg: Arc<Config>, pause: std::sync::Arc<crate::guard::Pause>) -> Result<Self> {
        unsafe {
            CoInitializeEx(None, COINIT_MULTITHREADED).ok()?;
            let manager: IVirtualDesktopManager =
                CoCreateInstance(&VirtualDesktopManager, None, CLSCTX_ALL)?;
            let clients = ancestors();
            let mut desktops = ids("VirtualDesktopIDs");
            if desktops.is_empty() {
                desktops.extend(current(&manager))
            }
            let label = |i: usize, g: GUID| {
                RegKey::predef(HKEY_CURRENT_USER)
                    .open_subkey(format!(r"{ROOT}\Desktops\{{{g:?}}}"))
                    .and_then(|r| r.get_value::<String, _>("Name"))
                    .unwrap_or_else(|_| format!("Desktop {}", i + 1))
            };
            let spec = cfg.desktop.trim().to_lowercase();
            let id = match spec.as_str() {
                "auto" | "" => {
                    let windows = all();
                    clients
                        .iter()
                        .find_map(|p| {
                            windows
                                .iter()
                                .filter(|&&h| {
                                    pid(h) == *p
                                        && GetWindow(h, GW_OWNER).is_null()
                                        && GetWindowLongW(h, GWL_EXSTYLE) as u32 & WS_EX_TOOLWINDOW
                                            == 0
                                })
                                .find_map(|&h| guid(&manager, h).filter(|g| desktops.contains(g)))
                        })
                        .or_else(|| current(&manager))
                }
                "current" | "here" => current(&manager),
                _ => desktops.iter().enumerate().find_map(|(i, &g)| {
                    ((i + 1).to_string() == spec
                        || label(i, g).to_lowercase() == spec
                        || format!("{g:?}").to_lowercase() == spec.trim_matches(['{', '}']))
                    .then_some(g)
                }),
            }
            .context("Cannot identify agent desktop")?;
            let name = label(desktops.iter().position(|g| *g == id).unwrap_or(0), id);
            Ok(Self {
                cfg,
                manager,
                id,
                name,
                clients,
                pause,
                cancel: Flag::default(),
                injected: 0,
                target: null_mut(),
            })
        }
    }
    pub fn owns(&self, h: HWND) -> bool {
        guid(&self.manager, h) == Some(self.id)
    }
    pub fn away(&self) -> bool {
        current(&self.manager).is_some_and(|id| id != self.id)
    }
    pub fn active(&self) -> bool {
        let h = fg();
        current(&self.manager) == Some(self.id)
            && !matches!(
                class(h).as_str(),
                "XamlExplorerHostIslandWindow" | "MultitaskingViewFrame"
            )
            && guid(&self.manager, h).is_none_or(|g| g == self.id)
    }
    pub fn idle(&self) -> bool {
        unsafe {
            let mut info = LASTINPUTINFO {
                cbSize: size_of::<LASTINPUTINFO>() as _,
                dwTime: 0,
            };
            GetLastInputInfo(&mut info) != 0
                && ((self.injected != 0 && info.dwTime == self.injected)
                    || GetTickCount().wrapping_sub(info.dwTime) as f64
                        >= self.cfg.takeover_seconds * 1000.)
        }
    }
    pub fn check(&self, write: bool) -> Result<()> {
        ensure!(!self.cancel.load(Ordering::Acquire), "Cancelled");
        ensure!(!self.pause.get(), "BLOCKED: paused");
        ensure!(
            self.active(),
            "BLOCKED: agent desktop inactive or Task View open"
        );
        if write {
            ensure!(!self.cfg.read_only, "BLOCKED: read-only mode");
            ensure!(self.idle(), "BLOCKED: physical input detected");
            if !self.target.is_null() {
                ensure!(
                    self.target == fg() && self.owns(self.target),
                    "BLOCKED: focus changed"
                );
            }
        }
        Ok(())
    }
    pub fn windows(&self) -> Vec<Window> {
        all()
            .into_iter()
            .filter(|&h| self.owns(h))
            .filter_map(|h| unsafe {
                let mut buf = [0; 1024];
                let n = GetWindowTextW(h, buf.as_mut_ptr(), 1024);
                let mut rect = RECT::default();
                if pid(h) == std::process::id()
                    || matches!(
                        class(h).as_str(),
                        "XamlExplorerHostIslandWindow"
                            | "MultitaskingViewFrame"
                            | "Shell_TrayWnd"
                            | "Shell_SecondaryTrayWnd"
                    )
                    || n == 0
                    || GetWindowRect(h, &mut rect) == 0
                    || !self.owns(h)
                {
                    return None;
                }
                Some(Window {
                    process: process_name(h),
                    h,
                    title: String::from_utf16_lossy(&buf[..n as usize]),
                    rect,
                })
            })
            .collect()
    }
    pub fn window(&self, query: &str) -> Result<Window> {
        let q = query.to_lowercase();
        let mut list = self.windows().into_iter().filter(|w| {
            if q.is_empty() {
                w.h == fg()
            } else if let Some(id) = q.strip_prefix('#') {
                id == (w.h as usize).to_string()
            } else {
                w.title.to_lowercase().contains(&q)
                    || w.process.to_lowercase().trim_end_matches(".exe")
                        == q.trim_end_matches(".exe")
            }
        });
        let first = list.next().context("Window not found on agent desktop")?;
        if list.next().is_some() {
            bail!("Ambiguous window, use #handle")
        }
        Ok(first)
    }
}
impl Desktop {
    pub fn binding(&self) -> Arc<Config> {
        let mut cfg = (*self.cfg).clone();
        cfg.desktop = format!("{:?}", self.id);
        Arc::new(cfg)
    }
}

fn process_name(h: HWND) -> String {
    unsafe {
        use windows_sys::Win32::System::Threading::*;
        let p = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid(h));
        if p.is_null() {
            return String::new();
        }
        let mut b = [0u16; 1024];
        let mut n = b.len() as u32;
        let ok = QueryFullProcessImageNameW(p, 0, b.as_mut_ptr(), &mut n);
        CloseHandle(p);
        if ok == 0 {
            return String::new();
        }
        String::from_utf16_lossy(&b[..n as usize])
            .rsplit('\\')
            .next()
            .unwrap_or_default()
            .into()
    }
}
