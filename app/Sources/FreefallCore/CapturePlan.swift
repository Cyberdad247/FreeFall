import Foundation

/// What the screen capturer may show the brain. Pure, so the privacy rule is
/// testable: with a target app, the rest of the display is never captured.
public enum CaptureSource: String, Equatable, Sendable {
    /// Whole display (minus Freefall's own windows). Only without a target app.
    case display
    /// Only the target app's windows, at their screen positions.
    case targetApp = "target-app"
    /// Capture nothing.
    case refuse

    public static func choose(targetApp: String?, appCapturable: Bool) -> CaptureSource {
        guard targetApp != nil else { return .display }
        return appCapturable ? .targetApp : .refuse
    }

    /// One window as ScreenCaptureKit lists it.
    public struct Window: Equatable, Sendable {
        public var pid: Int32
        public var onScreen: Bool
        public var layer: Int
        public init(pid: Int32, onScreen: Bool, layer: Int) {
            self.pid = pid
            self.onScreen = onScreen
            self.layer = layer
        }
    }

    /// The target is capturable only when the exact process (by pid, so a
    /// second instance of the same app does not count) has a normal window on
    /// screen. Off-screen windows would capture as black at best.
    public static func capturable(pid: Int32, windows: [Window]) -> Bool {
        windows.contains { $0.pid == pid && $0.onScreen && $0.layer == 0 }
    }

    /// Frame-pixel rectangles [x, y, w, h] of the target's windows (Quartz
    /// global points), clipped to the frame. Everything outside them is
    /// blacked out before a frame leaves the client, whatever the capture
    /// filter returned. Windows on other displays are dropped.
    public static func maskRects(windows: [(x: Double, y: Double, w: Double, h: Double)], mapping m: Mapping) -> [[Int]] {
        let d = m.display
        var out: [[Int]] = []
        for r in windows {
            let x0 = max(r.x, d.x), y0 = max(r.y, d.y)
            let x1 = min(r.x + r.w, d.x + d.widthPt), y1 = min(r.y + r.h, d.y + d.heightPt)
            guard x1 > x0, y1 > y0 else { continue }
            let sx = Double(m.shotW) / d.widthPt, sy = Double(m.shotH) / d.heightPt
            let px = Int(((x0 - d.x) * sx).rounded(.down)), py = Int(((y0 - d.y) * sy).rounded(.down))
            let pw = min(m.shotW - px, Int(((x1 - x0) * sx).rounded(.up)))
            let ph = min(m.shotH - py, Int(((y1 - y0) * sy).rounded(.up)))
            if pw > 0, ph > 0 { out.append([px, py, pw, ph]) }
        }
        return out
    }
}

/// A process instance: pid plus kernel start time. A pid alone can be reused
/// by an unrelated app after the target exits; the start time cannot.
public struct ProcessIdentity: Equatable, Sendable {
    public var pid: Int32
    public var startSec: Int
    public var startUsec: Int
    public init(pid: Int32, startSec: Int, startUsec: Int) {
        self.pid = pid
        self.startSec = startSec
        self.startUsec = startUsec
    }

    /// Frames may be emitted only while the bound process is the one running
    /// under that pid. `current` is nil once the pid has exited.
    public static func stillBound(_ bound: ProcessIdentity, current: ProcessIdentity?) -> Bool {
        current == bound
    }
}
