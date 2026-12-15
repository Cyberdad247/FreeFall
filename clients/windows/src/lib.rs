//! Freefall client for Windows.
//!
//! The session, protocol, safety and privacy rules come from
//! `freefall-client-core`. This crate adds the Windows backends:
//!
//! - process identity ([`proc`]): pid plus creation time (GetProcessTimes),
//!   so a reused pid never passes as the bound target. Built.
//! - windows ([`wnd`]): visible, uncloaked top-level windows with their
//!   owning app instance; Store apps are attributed to their own process, not
//!   ApplicationFrameHost. Physical pixels, per-monitor DPI aware. Built.
//! - accessibility ([`uia`], `uia_win`): UI Automation, scoped to the
//!   target's windows; password fields are never read. Background-mode
//!   actions through UIA patterns (Invoke, Toggle, SelectionItem,
//!   ExpandCollapse, Value, Focus), without the pointer. Built.
//! - capture: Windows.Graphics.Capture. Full screen: one monitor item.
//!   Private mode: one item per top-level window of the bound process,
//!   composited and masked; no window, no frame. Not built yet.
//! - input: SendInput ([`keys`]) only in drive mode. Not built yet.
//!
//! Until capture and input exist, [`real_backends`] says so and the binary
//! runs with `--fake`. `freefall-windows windows` and `freefall-windows
//! elements <app>` show what the built parts read on this machine.

pub mod diag;
pub mod keys;
pub mod proc;
pub mod uia;
#[cfg(windows)]
pub mod uia_win;
pub mod wnd;

use freefall_client_core::backend::Backends;

pub const CLIENT_NAME: &str = "freefall-windows/0.1";

/// The Windows backends. Capture and input are not built yet.
pub fn real_backends() -> Result<Backends, String> {
    Err("the Windows capture and input backends are not built yet; run with --fake \
         (or `freefall-windows windows` / `elements <app>` to try process identity and UI Automation)"
        .into())
}
