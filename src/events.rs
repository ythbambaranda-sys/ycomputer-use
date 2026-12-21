use crate::desktop::{Desktop, fg};
use std::{
    cell::RefCell,
    collections::VecDeque,
    ptr::null_mut,
    sync::mpsc::{self, Receiver, SyncSender},
    thread,
    time::{Duration, Instant},
};
use windows_sys::Win32::{
    Foundation::HWND,
    UI::{Accessibility::*, WindowsAndMessaging::*},
};

// Out-of-context callbacks run on the thread that installed the hooks.
// Validate ownership there, before a transient popup's handle can be recycled.
thread_local! {static MONITOR: RefCell<Option<(Desktop,SyncSender<Hook>)>> =const{RefCell::new(None)};}
pub struct Hook {
    root: usize,
    label: &'static str,
}

#[derive(Default)]
pub struct History {
    pub seq: u64,
    entries: VecDeque<(u64, String)>,
}

impl History {
    pub fn record(&mut self, message: String) {
        self.seq += 1;
        self.entries.push_back((self.seq, message));
        if self.entries.len() > 500 {
            self.entries.pop_front();
        }
    }

    pub fn since(&self, seq: u64) -> impl Iterator<Item = &(u64, String)> {
        self.entries.iter().filter(move |(n, _)| *n > seq)
    }
}

impl Hook {
    pub fn message(&self) -> String {
        format!("{} #{}", self.label, self.root)
    }

    fn relevant(&self, before: usize, current: usize) -> bool {
        self.root == before || self.root == current || self.label == "Foreground"
    }
}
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
            let _ = tx.try_send(Hook {
                label,
                root: root as usize,
            });
        }
    });
}
pub fn start(d: &Desktop) -> Receiver<Hook> {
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

// A quiet event queue alone doesn't prove the app has processed input. Give
// the UI thread a turn, then probe it with a bounded, side-effect-free message.
const MAX_WAIT: Duration = Duration::from_millis(150);
const PROBE_MS: u32 = 12;

struct QuietPeriod {
    quiet: Duration,
    until: Instant,
    deadline: Instant,
}

impl QuietPeriod {
    fn new(now: Instant, quiet: Duration) -> Self {
        Self {
            quiet,
            until: now + quiet,
            deadline: now + MAX_WAIT,
        }
    }
    fn restart(&mut self, now: Instant) {
        self.until = (now + self.quiet).min(self.deadline);
    }
}

pub fn settle(
    d: &Desktop,
    hooks: &Receiver<Hook>,
    before: usize,
    quiet: Duration,
    history: &mut History,
) {
    let mut wait = QuietPeriod::new(Instant::now(), quiet);
    while !d.cancel.load(std::sync::atomic::Ordering::Acquire) && !d.pause.get() {
        let now = Instant::now();
        if now >= wait.deadline {
            break;
        }
        if now < wait.until {
            match hooks.recv_timeout(wait.until - now) {
                Ok(event) => {
                    if event.relevant(before, fg() as usize) {
                        wait.restart(Instant::now());
                    }
                    history.record(event.message());
                }
                Err(mpsc::RecvTimeoutError::Timeout) => {}
                Err(mpsc::RecvTimeoutError::Disconnected) => {
                    thread::sleep(wait.until.saturating_duration_since(Instant::now()))
                }
            }
            continue;
        }
        let front = fg();
        if front.is_null() || !d.owns(front) || !d.active() {
            break;
        }
        let remaining = wait
            .deadline
            .saturating_duration_since(Instant::now())
            .as_millis() as u32;
        if remaining == 0 {
            break;
        }
        let responded = unsafe {
            SendMessageTimeoutW(
                front,
                WM_NULL,
                0,
                0,
                SMTO_ABORTIFHUNG | SMTO_BLOCK | SMTO_ERRORONEXIT,
                remaining.min(PROBE_MS),
                null_mut(),
            )
        };
        if responded != 0 && front == fg() {
            break;
        }
        wait.restart(Instant::now());
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn quiet_app_returns_early_but_activity_extends_wait_with_a_cap() {
        let start = Instant::now();
        let quiet = Duration::from_millis(12);
        let mut wait = QuietPeriod::new(start, quiet);
        assert_eq!(wait.until, start + quiet);
        wait.restart(start + Duration::from_millis(10));
        assert_eq!(wait.until, start + Duration::from_millis(22));
        wait.restart(start + MAX_WAIT - Duration::from_millis(1));
        assert_eq!(wait.until, start + MAX_WAIT);
    }

    #[test]
    fn unrelated_events_remain_visible_without_extending_the_wait() {
        let mut history = History::default();
        let other = Hook {
            root: 3,
            label: "Title changed",
        };
        assert!(!other.relevant(1, 2));
        history.record(other.message());
        let prior = history.seq;
        for root in [1, 2] {
            let event = Hook {
                root,
                label: "Focus",
            };
            assert!(event.relevant(1, 2));
            history.record(event.message());
        }
        assert_eq!(history.since(0).count(), 3);
        assert_eq!(
            history
                .since(prior)
                .map(|(_, s)| s.as_str())
                .collect::<Vec<_>>(),
            ["Focus #1", "Focus #2"]
        );
    }
}
