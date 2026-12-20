use crate::desktop::*;
use anyhow::{Context, Result, ensure};
use windows::{
    Win32::{Foundation::HWND, System::Com::*, UI::Accessibility::*},
    core::BSTR,
};
pub struct Ui {
    api: IUIAutomation,
    items: Vec<(usize, IUIAutomationElement)>,
}
impl Ui {
    pub fn new() -> Result<Self> {
        Ok(Self {
            api: unsafe { CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER)? },
            items: vec![],
        })
    }
    pub fn find(
        &mut self,
        d: &Desktop,
        w: &Window,
        query: &str,
        role: &str,
        mode: &str,
        max: usize,
    ) -> Result<Vec<(usize, String)>> {
        unsafe {
            ensure!(d.owns(w.h), "Wrong desktop");
            ensure!(
                self.items.len() < 10000,
                "Element cache full, restart server"
            );
            let root = self.api.ElementFromHandle(HWND(w.h))?;
            let elements = root.FindAll(TreeScope_Subtree, &self.api.CreateTrueCondition()?)?;
            let mut rows = vec![];
            for i in 0..elements.Length()?.min(5000) {
                ensure!(
                    !d.cancel.load(std::sync::atomic::Ordering::Acquire),
                    "Cancelled"
                );
                if rows.len() >= max {
                    break;
                }
                let Ok(el) = elements.GetElement(i) else {
                    continue;
                };
                if el.CurrentIsOffscreen().is_ok_and(|b| b.as_bool()) {
                    continue;
                }
                let name = el.CurrentName().unwrap_or_default().to_string();
                let kind = el
                    .CurrentLocalizedControlType()
                    .unwrap_or_default()
                    .to_string();
                let password = el.CurrentIsPassword().map_or(true, |b| b.as_bool());
                let value = if password {
                    String::new()
                } else {
                    el.GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                        .and_then(|v| v.CurrentValue())
                        .unwrap_or_default()
                        .to_string()
                };
                if !format!("{name} {value}")
                    .to_lowercase()
                    .contains(&query.to_lowercase())
                    || !kind.to_lowercase().contains(&role.to_lowercase())
                {
                    continue;
                }
                if mode == "text" && name.is_empty() && value.is_empty() {
                    continue;
                }
                if mode == "interactive"
                    && !el.CurrentIsKeyboardFocusable().is_ok_and(|b| b.as_bool())
                    && matches!(kind.as_str(), "text" | "pane" | "group" | "image")
                {
                    continue;
                }
                let Ok(r) = el.CurrentBoundingRectangle() else {
                    continue;
                };
                let mut state = String::new();
                if el.CurrentHasKeyboardFocus().is_ok_and(|b| b.as_bool()) {
                    state.push_str(" focused")
                }
                if el.CurrentIsEnabled().is_ok_and(|b| !b.as_bool()) {
                    state.push_str(" disabled")
                }
                if let Ok(t) = el
                    .GetCurrentPatternAs::<IUIAutomationTogglePattern>(UIA_TogglePatternId)
                    .and_then(|p| p.CurrentToggleState())
                {
                    state.push_str(if t == ToggleState_On {
                        " checked"
                    } else {
                        " unchecked"
                    })
                }
                let id = self
                    .items
                    .iter()
                    .position(|(h, e)| {
                        *h == w.h as usize
                            && self.api.CompareElements(e, &el).is_ok_and(|b| b.as_bool())
                    })
                    .unwrap_or_else(|| {
                        self.items.push((w.h as usize, el));
                        self.items.len() - 1
                    })
                    + 1;
                rows.push((
                    id,
                    format!("{id} {kind} {name:?} {value} ({},{}){state}", r.left, r.top),
                ));
            }
            ensure!(d.owns(w.h), "Window moved desktops");
            Ok(rows)
        }
    }
    fn get(&self, d: &Desktop, id: usize) -> Result<&IUIAutomationElement> {
        let (h, el) = self
            .items
            .get(id.wrapping_sub(1))
            .context("Unknown element, refresh get_ui")?;
        ensure!(d.owns(*h as _), "Element left desktop");
        Ok(el)
    }
    pub fn point(&self, d: &Desktop, id: usize) -> Result<(i32, i32)> {
        unsafe {
            let r = self.get(d, id)?.CurrentBoundingRectangle()?;
            ensure!(
                r.right > r.left && r.bottom > r.top,
                "Element has no visible bounds"
            );
            let p = ((r.left + r.right) / 2, (r.top + r.bottom) / 2);
            use windows_sys::Win32::{Foundation::POINT, UI::WindowsAndMessaging::*};
            let root = GetAncestor(WindowFromPoint(POINT { x: p.0, y: p.1 }), GA_ROOT);
            ensure!(root as usize == self.items[id - 1].0, "Element is covered");
            Ok(p)
        }
    }
    pub fn action(&mut self, d: &Desktop, id: usize, action: &str, value: &str) -> Result<String> {
        unsafe {
            let el = self.get(d, id)?.clone();
            let hwnd = self.items[id - 1].0;
            if action == "get_ui" {
                let w = d.window(&format!("#{hwnd}"))?;
                return Ok(self
                    .find(d, &w, "", "", "all", 200)?
                    .into_iter()
                    .map(|x| x.1)
                    .collect::<Vec<_>>()
                    .join("\n"));
            }
            ensure!(
                !d.clients.contains(&pid(hwnd as _)),
                "Client window protected"
            );
            match action {
                "invoke" => el
                    .GetCurrentPatternAs::<IUIAutomationInvokePattern>(UIA_InvokePatternId)?
                    .Invoke()?,
                "toggle" => el
                    .GetCurrentPatternAs::<IUIAutomationTogglePattern>(UIA_TogglePatternId)?
                    .Toggle()?,
                "select" => el
                    .GetCurrentPatternAs::<IUIAutomationSelectionItemPattern>(
                        UIA_SelectionItemPatternId,
                    )?
                    .Select()?,
                "expand" | "collapse" => {
                    let p = el.GetCurrentPatternAs::<IUIAutomationExpandCollapsePattern>(
                        UIA_ExpandCollapsePatternId,
                    )?;
                    if action == "expand" {
                        p.Expand()?
                    } else {
                        p.Collapse()?
                    }
                }
                "set_value" => el
                    .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)?
                    .SetValue(&BSTR::from(value))?,
                "focus" => el.SetFocus()?,
                "scroll_into_view" => el
                    .GetCurrentPatternAs::<IUIAutomationScrollItemPattern>(UIA_ScrollItemPatternId)?
                    .ScrollIntoView()?,
                "scroll_up" | "scroll_down" => el
                    .GetCurrentPatternAs::<IUIAutomationScrollPattern>(UIA_ScrollPatternId)?
                    .Scroll(
                        ScrollAmount_NoAmount,
                        if action == "scroll_up" {
                            ScrollAmount_LargeDecrement
                        } else {
                            ScrollAmount_LargeIncrement
                        },
                    )?,
                "read" => {
                    ensure!(!el.CurrentIsPassword()?.as_bool(), "Password field");
                    return Ok(el
                        .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                        .and_then(|v| v.CurrentValue())
                        .or_else(|_| el.CurrentName())?
                        .to_string());
                }
                _ => anyhow::bail!("Unknown action"),
            }
            Ok(format!("{action} element {id}"))
        }
    }
}
