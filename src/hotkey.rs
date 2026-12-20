//! One Windows registration toggles the shared pause event for all MCP clients.
use crate::{desktop::wide, guard::Pause, input::hotkey_codes};
use anyhow::Result;
use std::{
    io,
    os::windows::io::{FromRawHandle, OwnedHandle},
    ptr::{null, null_mut},
    sync::{Arc, Mutex, mpsc},
    thread,
    time::Duration,
};
use windows_sys::Win32::{
    Foundation::{CloseHandle, ERROR_HOTKEY_ALREADY_REGISTERED},
    System::Threading::{CreateEventW, OpenEventW, SYNCHRONIZATION_SYNCHRONIZE},
    UI::{Input::KeyboardAndMouse::*, WindowsAndMessaging::*},
};

const ID: i32 = 0x4c43;
const RETRY: Duration = Duration::from_millis(500);

#[derive(Clone)]
pub struct Hotkey(Arc<Mutex<String>>);

impl Hotkey {
    pub fn description(&self) -> String {
        self.0.lock().unwrap().clone()
    }

    pub fn start(keys: &str, pause: Arc<Pause>) -> Result<Self> {
        let status = Self(Arc::new(Mutex::new("disabled".into())));
        if keys.trim().is_empty() {
            return Ok(status);
        }
        let (mods, vk) = hotkey_codes(keys)?;
        let keys = keys.to_lowercase().replace(' ', "");
        let worker = status.clone();
        let (ready, started) = mpsc::channel();
        thread::Builder::new()
            .name("pause-hotkey".into())
            .spawn(move || {
                let mut ready = Some(ready);
                listen(mods, vk, &keys, &pause, |state| {
                    *worker.0.lock().unwrap() = format!("{keys} ({state})");
                    if let Some(tx) = ready.take() {
                        let _ = tx.send(());
                    }
                });
            })?;
        // The first status request should reflect the registration result.
        started.recv()?;
        Ok(status)
    }
}

fn listen(
    mods: HOT_KEY_MODIFIERS,
    vk: u32,
    keys: &str,
    pause: &Pause,
    mut publish: impl FnMut(&str),
) {
    // Match the Python server's marker and use the key codes to recognize
    // equivalent spellings such as ctrl and control between Rust clients.
    let mut names = vec![
        wide(&format!(r"Local\YcomputerUse.Hotkey.{keys}")),
        wide(&format!(r"Local\YcomputerUse.Hotkey.vk.{mods}.{vk}")),
    ];
    if keys != "ctrl+alt+esc"
        && mods == (MOD_CONTROL | MOD_ALT | MOD_NOREPEAT)
        && vk == u32::from(VK_ESCAPE)
    {
        names.push(wide(r"Local\YcomputerUse.Hotkey.ctrl+alt+esc"));
    }
    let mut previous = "";
    loop {
        if unsafe { RegisterHotKey(null_mut(), ID, mods, vk) } != 0 {
            // Only the owner holds handles. Windows closes them automatically
            // if the process exits, including when an MCP client kills it.
            let _markers: Vec<_> = names
                .iter()
                .filter_map(|name| create_marker(name))
                .collect();
            publish("registered");
            process_messages(pause);
            unsafe {
                UnregisterHotKey(null_mut(), ID);
            }
            return;
        }
        let error = io::Error::last_os_error();
        let mut shared = false;
        if error.raw_os_error() == Some(ERROR_HOTKEY_ALREADY_REGISTERED as i32) {
            let peer_present = || names.iter().any(|name| marker_exists(name));
            shared = peer_present();
            if !shared && previous != "unavailable" {
                // A simultaneous registrant may still be creating its marker.
                thread::sleep(Duration::from_millis(50));
                shared = peer_present();
            }
        }
        let state = if shared { "shared" } else { "unavailable" };
        if state != previous {
            if !shared {
                eprintln!(
                    "Pause shortcut {keys} unavailable ({error}). Retrying automatically. Use --pause-hotkey to choose another shortcut."
                );
            }
            publish(state);
            previous = state;
        }
        thread::sleep(RETRY);
    }
}

fn create_marker(name: &[u16]) -> Option<OwnedHandle> {
    let handle = unsafe { CreateEventW(null(), 1, 0, name.as_ptr()) };
    if handle.is_null() {
        eprintln!(
            "Cannot publish pause shortcut ownership: {}",
            io::Error::last_os_error()
        );
        None
    } else {
        Some(unsafe { OwnedHandle::from_raw_handle(handle) })
    }
}

fn marker_exists(name: &[u16]) -> bool {
    unsafe {
        let handle = OpenEventW(SYNCHRONIZATION_SYNCHRONIZE, 0, name.as_ptr());
        if handle.is_null() {
            return false;
        }
        CloseHandle(handle);
        true
    }
}

fn process_messages(pause: &Pause) {
    let mut msg = MSG::default();
    while unsafe { GetMessageW(&mut msg, null_mut(), 0, 0) } > 0 {
        if msg.message == WM_HOTKEY && msg.wParam == ID as usize {
            pause.set(!pause.get());
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use windows_sys::Win32::System::Threading::GetCurrentThreadId;

    #[test]
    fn messages_toggle_a_shared_pause_once() {
        // Test the Windows message loop without sending keys to the user's
        // foreground window or pausing any of their running MCP clients.
        let name = format!(r"Local\YcomputerUse.Test.{}", rand::random::<u128>());
        let owner = Pause::named(&name).unwrap();
        let peer = Pause::named(&name).unwrap();
        let (tx, rx) = mpsc::channel();
        let worker = thread::spawn(move || {
            // Force creation of the thread's Windows message queue.
            unsafe {
                PeekMessageW(&mut MSG::default(), null_mut(), 0, 0, PM_NOREMOVE);
            }
            tx.send(unsafe { GetCurrentThreadId() }).unwrap();
            process_messages(&owner);
        });
        let tid = rx.recv().unwrap();
        for expected in [true, false] {
            assert_ne!(
                unsafe { PostThreadMessageW(tid, WM_HOTKEY, ID as usize, 0) },
                0
            );
            for _ in 0..100 {
                if peer.get() == expected {
                    break;
                }
                thread::sleep(Duration::from_millis(10));
            }
            assert_eq!(peer.get(), expected);
        }
        assert_ne!(unsafe { PostThreadMessageW(tid, WM_QUIT, 0, 0) }, 0);
        worker.join().unwrap();
    }
}
