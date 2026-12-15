//! The UI Automation backend: reads the bound target's accessibility tree and
//! acts on its elements without the pointer.
//!
//! - Reads only the target's own top-level windows (pid plus creation time),
//!   one cache request per window, the control view only.
//! - A password field's value is never read, and nothing under it is walked:
//!   it is listed as secure and the core drops it from every table.
//! - Values are read only for fields, combo boxes and sliders, clipped to
//!   [`uia::MAX_VALUE_CHARS`].
//! - `act` works on the element the last `tree` read found (the session
//!   re-reads the tree right before it acts), matched by role, names and
//!   frame; anything else is `stale_target`.

use std::collections::HashMap;
use std::ffi::c_void;

use freefall_client_core::backend::{Accessibility, AxAction};
use freefall_client_core::privacy::{AxNode, ProcessProbe, TargetBinding};
use freefall_client_core::protocol::AxElement;
use windows::Win32::Foundation::HWND;
use windows::Win32::System::Com::{CLSCTX_INPROC_SERVER, COINIT_MULTITHREADED, CoCreateInstance, CoInitializeEx};
use windows::Win32::UI::Accessibility::{
    CUIAutomation, ExpandCollapseState_Collapsed, IUIAutomation, IUIAutomationCacheRequest, IUIAutomationElement,
    IUIAutomationExpandCollapsePattern, IUIAutomationInvokePattern, IUIAutomationLegacyIAccessiblePattern,
    IUIAutomationSelectionItemPattern, IUIAutomationTogglePattern, IUIAutomationValuePattern, TreeScope_Subtree,
    UIA_AutomationIdPropertyId, UIA_BoundingRectanglePropertyId, UIA_ControlTypePropertyId,
    UIA_ExpandCollapsePatternId, UIA_HelpTextPropertyId, UIA_InvokePatternId, UIA_IsEnabledPropertyId,
    UIA_IsPasswordPropertyId, UIA_LegacyIAccessiblePatternId, UIA_NamePropertyId, UIA_ProcessIdPropertyId,
    UIA_SelectionItemPatternId, UIA_TogglePatternId, UIA_ValuePatternId,
};
use windows::core::BSTR;

use crate::proc::WinProbe;
use crate::uia::{self, PressWay, UiaElement};
use crate::wnd;

/// Upper bounds for one read, so a huge document (a browser page) cannot
/// stall the session. The core lists at most 150 elements anyway.
pub const MAX_NODES: usize = 4000;
pub const MAX_DEPTH: usize = 64;

/// A BSTR as a String (it derefs to its UTF-16 units).
fn string(b: &BSTR) -> String {
    String::from_utf16_lossy(b)
}

fn err(context: &str) -> impl Fn(windows::core::Error) -> String + '_ {
    move |e| format!("uia: {context}: {}", e.message())
}

pub struct UiaAccessibility {
    automation: IUIAutomation,
    cache: IUIAutomationCacheRequest,
    /// Every element of the last read, with the node it was listed as.
    last: Vec<(AxNode, IUIAutomationElement)>,
}

impl UiaAccessibility {
    pub fn new() -> Result<Self, String> {
        unsafe {
            // S_FALSE (already initialized) and RPC_E_CHANGED_MODE (another
            // apartment) both leave COM usable on this thread.
            let _ = CoInitializeEx(None, COINIT_MULTITHREADED);
            let automation: IUIAutomation =
                CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER).map_err(err("create"))?;
            let cache = automation.CreateCacheRequest().map_err(err("cache request"))?;
            for p in [
                UIA_ControlTypePropertyId,
                UIA_NamePropertyId,
                UIA_AutomationIdPropertyId,
                UIA_HelpTextPropertyId,
                UIA_IsEnabledPropertyId,
                UIA_IsPasswordPropertyId,
                UIA_ProcessIdPropertyId,
                UIA_BoundingRectanglePropertyId,
            ] {
                cache.AddProperty(p).map_err(err("cache property"))?;
            }
            cache.SetTreeScope(TreeScope_Subtree).map_err(err("cache scope"))?;
            cache.SetTreeFilter(&automation.ControlViewCondition().map_err(err("control view"))?).map_err(err("cache filter"))?;
            Ok(UiaAccessibility { automation, cache, last: Vec::new() })
        }
    }
}

/// One read: the budget and the pid start times seen so far.
struct Walk<'a> {
    region: [f64; 4],
    frame: [u32; 2],
    budget: usize,
    starts: HashMap<u32, Option<u64>>,
    flat: &'a mut Vec<(AxNode, IUIAutomationElement)>,
}

impl Walk<'_> {
    fn owner(&mut self, pid: u32) -> Option<TargetBinding> {
        let start = *self.starts.entry(pid).or_insert_with(|| WinProbe.start_time(pid));
        start.map(|start_time| TargetBinding { pid, start_time })
    }

    /// Read one cached element and its cached subtree. `secure`: under a
    /// password field, so nothing is read beyond what marks it secure.
    fn element(&mut self, el: &IUIAutomationElement, depth: usize, secure: bool) -> Option<UiaElement> {
        if self.budget == 0 {
            return None;
        }
        self.budget -= 1;
        unsafe {
            let control_type = el.CachedControlType().ok()?.0;
            let is_password = secure || el.CachedIsPassword().map(|b| b.as_bool()).unwrap_or(false);
            let r = el.CachedBoundingRectangle().unwrap_or_default();
            let screen = [f64::from(r.left), f64::from(r.top), f64::from(r.right - r.left), f64::from(r.bottom - r.top)];
            let role = uia::role(control_type);
            let value = if !is_password && uia::reads_value(role) {
                el.GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                    .and_then(|p| p.CurrentValue())
                    .ok()
                    .map(|v| uia::clip_value(&string(&v)))
                    .filter(|v| !v.is_empty())
            } else {
                None
            };
            let mut node = UiaElement {
                control_type,
                name: el.CachedName().map(|s| string(&s)).unwrap_or_default(),
                automation_id: el.CachedAutomationId().map(|s| string(&s)).unwrap_or_default(),
                help_text: el.CachedHelpText().map(|s| string(&s)).unwrap_or_default(),
                value,
                is_enabled: el.CachedIsEnabled().map(|b| b.as_bool()).unwrap_or(false),
                is_password,
                process_id: el.CachedProcessId().map(|p| p as u32).unwrap_or(0),
                rect: uia::to_frame(screen, self.region, self.frame),
                children: Vec::new(),
            };
            // The flat list `act` matches against: the node as the table
            // would list it (no children), with its owner.
            let owner = self.owner(node.process_id);
            let flat = uia::to_ax(&UiaElement { children: Vec::new(), ..node.clone() }, &|_| owner.map(|o| o.start_time));
            self.flat.push((flat, el.clone()));
            if !is_password
                && depth < MAX_DEPTH
                && let Ok(children) = el.GetCachedChildren()
            {
                let n = children.Length().unwrap_or(0);
                for i in 0..n {
                    if let Ok(c) = children.GetElement(i)
                        && let Some(child) = self.element(&c, depth + 1, is_password)
                    {
                        node.children.push(child);
                    }
                }
            }
            Some(node)
        }
    }
}

fn try_press(el: &IUIAutomationElement, way: PressWay) -> Option<&'static str> {
    unsafe {
        match way {
            PressWay::Focus => el.SetFocus().ok().map(|_| "ax-focus"),
            PressWay::Invoke => el
                .GetCurrentPatternAs::<IUIAutomationInvokePattern>(UIA_InvokePatternId)
                .and_then(|p| p.Invoke())
                .ok()
                .map(|_| "ax-press"),
            PressWay::Toggle => el
                .GetCurrentPatternAs::<IUIAutomationTogglePattern>(UIA_TogglePatternId)
                .and_then(|p| p.Toggle())
                .ok()
                .map(|_| "ax-press"),
            PressWay::Select => el
                .GetCurrentPatternAs::<IUIAutomationSelectionItemPattern>(UIA_SelectionItemPatternId)
                .and_then(|p| p.Select())
                .ok()
                .map(|_| "ax-press"),
            PressWay::ExpandCollapse => el
                .GetCurrentPatternAs::<IUIAutomationExpandCollapsePattern>(UIA_ExpandCollapsePatternId)
                .and_then(|p| {
                    if p.CurrentExpandCollapseState()? == ExpandCollapseState_Collapsed { p.Expand() } else { p.Collapse() }
                })
                .ok()
                .map(|_| "ax-press"),
            PressWay::DefaultAction => el
                .GetCurrentPatternAs::<IUIAutomationLegacyIAccessiblePattern>(UIA_LegacyIAccessiblePatternId)
                .and_then(|p| p.DoDefaultAction())
                .ok()
                .map(|_| "ax-press"),
        }
    }
}

/// `type #N "text"`: append to the field's value and read it back, like the
/// macOS client's set-value path. Read-only fields refuse.
fn insert(el: &IUIAutomationElement, text: &str) -> Result<&'static str, String> {
    unsafe {
        let p = el
            .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
            .map_err(|_| "no_ax_action: the element takes no text".to_string())?;
        if p.CurrentIsReadOnly().map(|b| b.as_bool()).unwrap_or(true) {
            return Err("no_ax_action: the field is read-only".into());
        }
        let before = p.CurrentValue().map(|v| string(&v)).unwrap_or_default();
        let want = format!("{before}{text}");
        p.SetValue(&BSTR::from(want.as_str())).map_err(err("set value"))?;
        let after = p.CurrentValue().map(|v| string(&v)).unwrap_or_default();
        if after == want { Ok("ax-value") } else { Err("no_ax_action: the field did not take the text".into()) }
    }
}

impl Accessibility for UiaAccessibility {
    fn tree(&mut self, target: TargetBinding, region: [f64; 4], frame: [u32; 2]) -> Result<Vec<AxNode>, String> {
        self.last.clear();
        let mut flat = Vec::new();
        let mut walk = Walk { region, frame, budget: MAX_NODES, starts: HashMap::new(), flat: &mut flat };
        let mut roots = Vec::new();
        // Only the target's own windows: another process's tree is never read.
        for w in wnd::list().into_iter().filter(|w| w.info.owner == target && w.info.on_screen) {
            let hwnd = HWND(w.ax_root as *mut c_void);
            let Ok(root) = (unsafe { self.automation.ElementFromHandleBuildCache(hwnd, &self.cache) }) else {
                continue; // the window closed between the listing and the read
            };
            if let Some(u) = walk.element(&root, 0, false) {
                let starts = walk.starts.clone();
                roots.push(uia::to_ax(&u, &|pid| starts.get(&pid).copied().flatten()));
            }
        }
        self.last = flat;
        Ok(roots)
    }

    fn act(&mut self, target: TargetBinding, element: &AxElement, action: &AxAction) -> Result<&'static str, String> {
        let el = self
            .last
            .iter()
            .find(|(n, _)| n.owner == Some(target) && !n.secure && uia::same_element(element, n))
            .map(|(_, el)| el.clone())
            .ok_or("stale_target")?;
        match action {
            AxAction::Focus => unsafe { el.SetFocus() }.map(|_| "ax-focus").map_err(err("focus")),
            AxAction::Press => uia::press_ways(&element.role)
                .iter()
                .find_map(|&way| try_press(&el, way))
                .ok_or_else(|| "no_ax_action: the element has no pattern to press".to_string()),
            AxAction::Insert(text) => insert(&el, text),
        }
    }
}
