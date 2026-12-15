//! Process identity on Windows: a pid plus its creation time, so a reused pid
//! never passes as the bound target.
//!
//! The pure helpers are tested on any OS; the Win32 calls live in `sys` and
//! answer `None` on other systems.

use freefall_client_core::privacy::ProcessProbe;

/// The two halves of a FILETIME (100 ns intervals since 1601) as one number.
pub fn filetime(high: u32, low: u32) -> u64 {
    (u64::from(high) << 32) | u64::from(low)
}

/// The file name of an image path: `C:\Windows\notepad.exe` -> `notepad.exe`.
pub fn exe_name(path: &str) -> &str {
    path.rsplit(['\\', '/']).next().unwrap_or(path)
}

/// Whether `query` names the executable at `path`: the file name, with or
/// without `.exe`, case-insensitive (`notepad`, `Notepad.EXE`).
pub fn exe_matches(path: &str, query: &str) -> bool {
    let name = exe_name(path).to_ascii_lowercase();
    let q = query.trim().to_ascii_lowercase();
    !q.is_empty() && (name == q || name.strip_suffix(".exe") == Some(q.as_str()))
}

/// Answers the creation time of a running process. A process that has exited
/// answers `None`, even while another program still holds a handle to it.
pub struct WinProbe;

impl ProcessProbe for WinProbe {
    fn start_time(&self, pid: u32) -> Option<u64> {
        sys::start_time(pid)
    }
}

/// Full image path of a running process (`QueryFullProcessImageNameW`).
pub fn image_path(pid: u32) -> Option<String> {
    sys::image_path(pid)
}

#[cfg(windows)]
mod sys {
    use windows::Win32::Foundation::{CloseHandle, FILETIME, HANDLE, WAIT_TIMEOUT};
    use windows::Win32::System::Threading::{
        GetProcessTimes, OpenProcess, PROCESS_NAME_WIN32, PROCESS_QUERY_LIMITED_INFORMATION, PROCESS_SYNCHRONIZE,
        QueryFullProcessImageNameW, WaitForSingleObject,
    };
    use windows::core::PWSTR;

    /// A process handle closed on drop.
    struct Process(HANDLE);

    impl Process {
        fn open(pid: u32) -> Option<Self> {
            if pid == 0 {
                return None; // the idle process: OpenProcess refuses it anyway
            }
            // Limited information works for elevated processes too; SYNCHRONIZE
            // lets us tell a live process from an exited one.
            unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SYNCHRONIZE, false, pid) }.ok().map(Process)
        }
    }

    impl Drop for Process {
        fn drop(&mut self) {
            unsafe {
                let _ = CloseHandle(self.0);
            }
        }
    }

    pub fn start_time(pid: u32) -> Option<u64> {
        let p = Process::open(pid)?;
        // A process object outlives its process while anyone holds a handle:
        // signalled means it has exited, so it is not the target any more.
        if unsafe { WaitForSingleObject(p.0, 0) } != WAIT_TIMEOUT {
            return None;
        }
        let (mut created, mut exited, mut kernel, mut user) =
            (FILETIME::default(), FILETIME::default(), FILETIME::default(), FILETIME::default());
        unsafe { GetProcessTimes(p.0, &mut created, &mut exited, &mut kernel, &mut user) }.ok()?;
        let t = super::filetime(created.dwHighDateTime, created.dwLowDateTime);
        (t != 0).then_some(t)
    }

    pub fn image_path(pid: u32) -> Option<String> {
        let p = Process::open(pid)?;
        let mut buf = vec![0u16; 1024];
        let mut len = buf.len() as u32;
        unsafe { QueryFullProcessImageNameW(p.0, PROCESS_NAME_WIN32, PWSTR(buf.as_mut_ptr()), &mut len) }.ok()?;
        Some(String::from_utf16_lossy(&buf[..len as usize]))
    }
}

#[cfg(not(windows))]
mod sys {
    pub fn start_time(_pid: u32) -> Option<u64> {
        None
    }
    pub fn image_path(_pid: u32) -> Option<String> {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn filetime_joins_both_halves() {
        assert_eq!(filetime(0, 5), 5);
        assert_eq!(filetime(1, 0), 1 << 32);
        assert_eq!(filetime(0x01DB_0000, 0xFFFF_FFFF), 0x01DB_0000_FFFF_FFFF);
    }

    #[test]
    fn names_an_executable_with_or_without_exe() {
        assert_eq!(exe_name(r"C:\Windows\System32\notepad.exe"), "notepad.exe");
        assert_eq!(exe_name("notepad.exe"), "notepad.exe");
        assert!(exe_matches(r"C:\Windows\notepad.exe", "notepad"));
        assert!(exe_matches(r"C:\Windows\notepad.exe", "Notepad.EXE"));
        assert!(!exe_matches(r"C:\Windows\notepad.exe", "note"));
        assert!(!exe_matches(r"C:\Windows\notepad.exe", ""));
    }

    #[cfg(windows)]
    #[test]
    fn this_process_has_a_stable_start_time_and_a_dead_pid_has_none() {
        let me = std::process::id();
        let t = WinProbe.start_time(me).expect("own start time");
        assert_eq!(WinProbe.start_time(me), Some(t), "the same instance answers the same time");
        assert!(image_path(me).unwrap().to_ascii_lowercase().ends_with(".exe"));

        let mut child = std::process::Command::new("cmd").args(["/C", "exit 0"]).spawn().unwrap();
        let pid = child.id();
        child.wait().unwrap();
        // `child` still holds its handle, so the pid cannot be reused yet: the
        // exited process must answer None anyway.
        assert_eq!(WinProbe.start_time(pid), None);
        assert_eq!(WinProbe.start_time(0), None);
    }
}
