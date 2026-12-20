use crate::desktop::wide;
use anyhow::{Result, ensure};
use std::ptr::null;
use windows_sys::Win32::{Foundation::*, System::Threading::*};
// Named kernel objects coordinate separate MCP client processes in this login session.
pub struct Pause(usize);
impl Pause {
    pub fn new() -> Result<Self> {
        Self::named(r"Local\YcomputerUse.Paused")
    }
    pub(crate) fn named(name: &str) -> Result<Self> {
        let handle = unsafe { CreateEventW(null(), 1, 0, wide(name).as_ptr()) };
        ensure!(!handle.is_null(), "Cannot create shared pause event");
        Ok(Self(handle as usize))
    }
    pub fn get(&self) -> bool {
        unsafe { WaitForSingleObject(self.0 as _, 0) != WAIT_TIMEOUT }
    }
    pub fn set(&self, on: bool) {
        unsafe {
            if on {
                SetEvent(self.0 as _);
            } else {
                ResetEvent(self.0 as _);
            }
        }
    }
}
impl Drop for Pause {
    fn drop(&mut self) {
        unsafe {
            CloseHandle(self.0 as _);
        }
    }
}
pub struct ActionLock(HANDLE);
impl ActionLock {
    pub fn acquire() -> Result<Self> {
        unsafe {
            let h = CreateMutexW(null(), 0, wide(r"Local\YcomputerUse.Input").as_ptr());
            ensure!(!h.is_null(), "Cannot create input mutex");
            if !matches!(WaitForSingleObject(h, 1500), WAIT_OBJECT_0 | WAIT_ABANDONED) {
                CloseHandle(h);
                anyhow::bail!("Another client is using the desktop")
            }
            Ok(Self(h))
        }
    }
}
impl Drop for ActionLock {
    fn drop(&mut self) {
        unsafe {
            ReleaseMutex(self.0);
            CloseHandle(self.0);
        }
    }
}
