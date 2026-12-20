use crate::desktop::Desktop;
use std::{
    cell::RefCell,
    ptr::null_mut,
    sync::mpsc::{self, Receiver, SyncSender},
    thread,
};
use windows_sys::Win32::{
    Foundation::HWND,
    UI::{Accessibility::*, WindowsAndMessaging::*},
};

// Out-of-context callbacks run on the thread that installed the hooks.
// Validate ownership there, before a transient popup's handle can be recycled.
thread_local! {static MONITOR: RefCell<Option<(Desktop,SyncSender<String>)>> =const{RefCell::new(None)};}
unsafe extern "system" fn event(
    _: HWINEVENTHOOK,
    kind: u32,
    h: HWND,
    obj: i32,
    _: i32,
    _: u32,
    _: u32,
) {
    if h.is_null() {
        return;
    }
    let label = match kind {
        EVENT_SYSTEM_FOREGROUND => "Foreground",
        EVENT_SYSTEM_MENUSTART | EVENT_SYSTEM_MENUPOPUPSTART => "Menu opened",
        EVENT_SYSTEM_MENUEND | EVENT_SYSTEM_MENUPOPUPEND => "Menu closed",
        EVENT_SYSTEM_DIALOGSTART => "Dialog opened",
        EVENT_SYSTEM_DIALOGEND => "Dialog closed",
        EVENT_OBJECT_FOCUS => "Focus",
        EVENT_OBJECT_SHOW if obj == 0 => "Shown",
        EVENT_OBJECT_HIDE if obj == 0 => "Hidden",
        EVENT_OBJECT_NAMECHANGE if obj == 0 => "Title changed",
        _ => return,
    };
    MONITOR.with(|cell| {
        let Ok(state) = cell.try_borrow() else { return };
        let Some((d, tx)) = state.as_ref() else {
            return;
        };
        let root = unsafe { GetAncestor(h, GA_ROOT) };
        if !root.is_null() && d.owns(root) {
            let _ = tx.try_send(format!("{label} #{}", root as usize));
        }
    });
}
pub fn start(d: &Desktop) -> Receiver<String> {
    let cfg = d.binding();
    let pause = d.pause.clone();
    let (tx, rx) = mpsc::sync_channel(500);
    thread::spawn(move || unsafe {
        let Ok(d) = Desktop::new(cfg, pause) else {
            return;
        };
        MONITOR.with(|cell| *cell.borrow_mut() = Some((d, tx)));
        for (lo, hi) in [
            (EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_DIALOGEND),
            (EVENT_OBJECT_SHOW, EVENT_OBJECT_NAMECHANGE),
        ] {
            SetWinEventHook(
                lo,
                hi,
                null_mut(),
                Some(event),
                0,
                0,
                WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS,
            );
        }
        let mut msg = MSG::default();
        while GetMessageW(&mut msg, null_mut(), 0, 0) > 0 {
            DispatchMessageW(&msg);
        }
    });
    rx
}
