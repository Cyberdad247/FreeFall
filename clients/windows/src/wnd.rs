//! Top-level windows and the app instance that owns each one.
//!
//! Coordinates are physical pixels of the virtual screen: the process is made
//! per-monitor DPI aware ([`dpi_aware`]) so window rects, UI Automation rects
//! and capture agree on every monitor, whatever its scale.
//!
//! The listing rules are pure and tested on any OS; `sys` reads the windows.

use freefall_client_core::privacy::{TargetBinding, WindowInfo};

/// The frame every Store (UWP) app is drawn in. It belongs to
/// ApplicationFrameHost.exe, which all Store apps share.
pub const FRAME_HOST_CLASS: &str = "ApplicationFrameWindow";
/// The Store app's own window inside that frame, owned by the app's process.
pub const CORE_WINDOW_CLASS: &str = "Windows.UI.Core.CoreWindow";

/// A top-level window as Win32 reports it.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct RawWindow {
    pub hwnd: isize,
    /// GetWindowThreadProcessId.
    pub pid: u32,
    pub class: String,
    /// Visible frame (DWM extended frame bounds, else the window rect):
    /// left, top, right, bottom.
    pub bounds: [i32; 4],
    pub visible: bool,
    pub minimized: bool,
    /// Hidden by DWM: on another virtual desktop, or a suspended Store app.
    pub cloaked: bool,
    /// Child windows of a Store app frame: (class, pid, hwnd).
    pub hosted: Vec<(String, u32, isize)>,
}

/// A window the client may list.
#[derive(Debug, Clone, PartialEq)]
pub struct Window {
    /// The top-level window (what capture shows).
    pub hwnd: isize,
    /// Where UI Automation starts reading: the window itself, or a Store
    /// app's CoreWindow (the frame around it belongs to another process, and
    /// the core drops everything under a node of another process).
    pub ax_root: isize,
    pub info: WindowInfo,
}

/// The process a window belongs to, and the window UI Automation reads. A
/// Store app frame is attributed to the app's own process (its CoreWindow
/// child), so binding to Calculator never binds to every Store app at once.
/// A frame with no such child (the app is suspended) stays with the frame
/// host and never matches a Store app target.
pub fn owner(w: &RawWindow) -> (u32, isize) {
    if w.class == FRAME_HOST_CLASS
        && let Some((_, pid, hwnd)) =
            w.hosted.iter().find(|(class, pid, _)| class == CORE_WINDOW_CLASS && *pid != w.pid)
    {
        return (*pid, *hwnd);
    }
    (w.pid, w.hwnd)
}

/// The windows to list: visible and not cloaked. Minimized windows are
/// listed as not on screen. A window whose process cannot be identified
/// (exited, or protected) is left out: it can never be the bound target.
pub fn listable(raw: &[RawWindow], start_time: &dyn Fn(u32) -> Option<u64>) -> Vec<Window> {
    raw.iter()
        .filter(|w| w.visible && !w.cloaked)
        .filter_map(|w| {
            let (pid, ax_root) = owner(w);
            let owner = TargetBinding { pid, start_time: start_time(pid)? };
            let [l, t, r, b] = w.bounds;
            let (width, height) = (f64::from(r - l), f64::from(b - t));
            let on_screen = !w.minimized && width > 0.0 && height > 0.0;
            Some(Window {
                hwnd: w.hwnd,
                ax_root,
                info: WindowInfo { owner, rect: [f64::from(l), f64::from(t), width.max(0.0), height.max(0.0)], on_screen },
            })
        })
        .collect()
}

/// The app instance a user names: a pid, or an executable name with or
/// without `.exe`. The first on-screen window in z-order decides, so the
/// frontmost of several instances wins. Returns the binding and the exe name.
pub fn resolve(windows: &[Window], query: &str, image_path: &dyn Fn(u32) -> Option<String>) -> Option<(TargetBinding, String)> {
    let by_pid: Option<u32> = query.trim().parse().ok();
    windows.iter().filter(|w| w.info.on_screen).find_map(|w| {
        let owner = w.info.owner;
        let path = image_path(owner.pid);
        let hit = match by_pid {
            Some(pid) => owner.pid == pid,
            None => path.as_deref().is_some_and(|p| crate::proc::exe_matches(p, query)),
        };
        hit.then(|| (owner, path.as_deref().map(crate::proc::exe_name).unwrap_or("").to_string()))
    })
}

/// Every listable top-level window, in z-order (front first).
pub fn list() -> Vec<Window> {
    let probe = crate::proc::WinProbe;
    listable(&sys::enumerate(), &|pid| freefall_client_core::privacy::ProcessProbe::start_time(&probe, pid))
}

/// Make coordinates physical pixels on every monitor. Call once at startup,
/// before any window or UI Automation call. Harmless if already set.
pub fn dpi_aware() {
    sys::dpi_aware();
}

#[cfg(windows)]
mod sys {
    use super::{FRAME_HOST_CLASS, RawWindow};
    use std::ffi::c_void;
    use windows::Win32::Foundation::{HWND, LPARAM, RECT};
    use windows::Win32::Graphics::Dwm::{DWMWA_CLOAKED, DWMWA_EXTENDED_FRAME_BOUNDS, DwmGetWindowAttribute};
    use windows::Win32::UI::HiDpi::{DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2, SetProcessDpiAwarenessContext};
    use windows::Win32::UI::WindowsAndMessaging::{
        EnumChildWindows, EnumWindows, GetClassNameW, GetWindowRect, GetWindowThreadProcessId, IsIconic, IsWindowVisible,
    };
    use windows::core::BOOL;

    pub fn dpi_aware() {
        // Fails when the awareness is already set (by a manifest or an
        // earlier call); either way the process is then DPI aware.
        unsafe {
            let _ = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
        }
    }

    unsafe extern "system" fn collect(hwnd: HWND, lparam: LPARAM) -> BOOL {
        let out = unsafe { &mut *(lparam.0 as *mut Vec<HWND>) };
        out.push(hwnd);
        true.into()
    }

    fn handles(parent: Option<HWND>) -> Vec<HWND> {
        let mut out: Vec<HWND> = Vec::new();
        let lparam = LPARAM(&mut out as *mut Vec<HWND> as isize);
        unsafe {
            match parent {
                None => {
                    let _ = EnumWindows(Some(collect), lparam);
                }
                Some(p) => {
                    let _ = EnumChildWindows(Some(p), Some(collect), lparam);
                }
            }
        }
        out
    }

    fn pid(hwnd: HWND) -> u32 {
        let mut pid = 0u32;
        unsafe { GetWindowThreadProcessId(hwnd, Some(&mut pid)) };
        pid
    }

    fn class(hwnd: HWND) -> String {
        let mut buf = [0u16; 256];
        let n = unsafe { GetClassNameW(hwnd, &mut buf) };
        String::from_utf16_lossy(&buf[..n.max(0) as usize])
    }

    fn cloaked(hwnd: HWND) -> bool {
        let mut v = 0u32;
        let ok = unsafe {
            DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, &mut v as *mut u32 as *mut c_void, size_of::<u32>() as u32)
        };
        ok.is_ok() && v != 0
    }

    fn bounds(hwnd: HWND) -> [i32; 4] {
        let mut r = RECT::default();
        // The extended frame excludes the invisible resize borders that
        // GetWindowRect includes on Windows 10 and later.
        let dwm = unsafe {
            DwmGetWindowAttribute(
                hwnd,
                DWMWA_EXTENDED_FRAME_BOUNDS,
                &mut r as *mut RECT as *mut c_void,
                size_of::<RECT>() as u32,
            )
        };
        if dwm.is_err() {
            r = RECT::default();
            unsafe {
                let _ = GetWindowRect(hwnd, &mut r);
            }
        }
        [r.left, r.top, r.right, r.bottom]
    }

    pub fn enumerate() -> Vec<RawWindow> {
        handles(None)
            .into_iter()
            .filter(|&h| unsafe { IsWindowVisible(h) }.as_bool())
            .map(|h| {
                let class = class(h);
                let hosted = if class == FRAME_HOST_CLASS {
                    handles(Some(h)).into_iter().map(|c| (self::class(c), pid(c), c.0 as isize)).collect()
                } else {
                    Vec::new()
                };
                RawWindow {
                    hwnd: h.0 as isize,
                    pid: pid(h),
                    class,
                    bounds: bounds(h),
                    visible: true,
                    minimized: unsafe { IsIconic(h) }.as_bool(),
                    cloaked: cloaked(h),
                    hosted,
                }
            })
            .collect()
    }
}

#[cfg(not(windows))]
mod sys {
    pub fn dpi_aware() {}
    pub fn enumerate() -> Vec<super::RawWindow> {
        Vec::new()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn raw(hwnd: isize, pid: u32, bounds: [i32; 4]) -> RawWindow {
        RawWindow { hwnd, pid, class: "Notepad".into(), bounds, visible: true, ..Default::default() }
    }

    #[test]
    fn lists_visible_uncloaked_windows_of_live_processes() {
        let mut minimized = raw(3, 10, [-32000, -32000, -31840, -31972]);
        minimized.minimized = true;
        let mut cloaked = raw(4, 10, [0, 0, 100, 100]);
        cloaked.cloaked = true;
        let mut hidden = raw(5, 10, [0, 0, 100, 100]);
        hidden.visible = false;
        let windows = [raw(1, 10, [100, 50, 500, 350]), raw(2, 99, [0, 0, 10, 10]), minimized, cloaked, hidden];
        let start = |pid: u32| (pid == 10).then_some(777);
        let got = listable(&windows, &start);
        let me = TargetBinding { pid: 10, start_time: 777 };
        assert_eq!(
            got,
            vec![
                Window { hwnd: 1, ax_root: 1, info: WindowInfo { owner: me, rect: [100.0, 50.0, 400.0, 300.0], on_screen: true } },
                Window { hwnd: 3, ax_root: 3, info: WindowInfo { owner: me, rect: [-32000.0, -32000.0, 160.0, 28.0], on_screen: false } },
            ],
            "pid 99 has exited; cloaked and invisible windows are not listed"
        );
    }

    #[test]
    fn a_store_app_frame_belongs_to_the_app_not_the_frame_host() {
        let mut frame = raw(1, 500, [0, 0, 300, 400]);
        frame.class = FRAME_HOST_CLASS.into();
        frame.hosted = vec![("ApplicationFrameTitleBarWindow".into(), 500, 11), (CORE_WINDOW_CLASS.into(), 42, 12)];
        assert_eq!(owner(&frame), (42, 12), "the app's process, read from its CoreWindow");
        let listed = listable(&[frame.clone()], &|_| Some(1));
        assert_eq!((listed[0].hwnd, listed[0].ax_root, listed[0].info.owner.pid), (1, 12, 42));
        // Suspended: the CoreWindow is gone, the frame stays with the host.
        frame.hosted.truncate(1);
        assert_eq!(owner(&frame), (500, 1));
        // Only the frame class is re-attributed.
        let mut other = raw(2, 7, [0, 0, 1, 1]);
        other.hosted = vec![(CORE_WINDOW_CLASS.into(), 42, 12)];
        assert_eq!(owner(&other), (7, 2));
    }

    #[test]
    fn resolves_a_target_by_pid_or_executable_name() {
        let w = |pid, on_screen| Window {
            hwnd: 0,
            ax_root: 0,
            info: WindowInfo { owner: TargetBinding { pid, start_time: 5 }, rect: [0.0, 0.0, 1.0, 1.0], on_screen },
        };
        let windows = [w(1, false), w(2, true), w(3, true)];
        let path = |pid: u32| Some(if pid == 3 { r"C:\Windows\notepad.exe" } else { r"C:\Apps\calc.exe" }.to_string());
        assert_eq!(resolve(&windows, "notepad", &path), Some((TargetBinding { pid: 3, start_time: 5 }, "notepad.exe".into())));
        assert_eq!(resolve(&windows, "2", &path).map(|(b, _)| b.pid), Some(2));
        assert_eq!(resolve(&windows, "1", &path), None, "minimized only: nothing to bind to");
        assert_eq!(resolve(&windows, "word", &path), None);
    }

    #[cfg(windows)]
    #[test]
    fn lists_real_windows_with_identified_owners() {
        dpi_aware();
        for w in list() {
            assert!(w.info.owner.pid != 0 && w.info.owner.start_time != 0);
            assert!(w.info.rect[2] >= 0.0 && w.info.rect[3] >= 0.0);
        }
    }
}
