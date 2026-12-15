import Testing
@testable import FreefallCore

@Suite struct CapturePlanTests {
    @Test func withoutTargetAppTheDisplayIsCaptured() {
        #expect(CaptureSource.choose(targetApp: nil, appCapturable: false) == .display)
    }

    @Test func capturableTargetAppIsCapturedAlone() {
        #expect(CaptureSource.choose(targetApp: "FixtureApp", appCapturable: true) == .targetApp)
    }

    /// The privacy rule: a target app that cannot be captured never turns
    /// into a whole-display capture.
    @Test func uncapturableTargetAppCapturesNothing() {
        #expect(CaptureSource.choose(targetApp: "FixtureApp", appCapturable: false) == .refuse)
    }

    @Test func maskKeepsOnlyTheTargetWindowsOnThisDisplay() {
        // 1512x982 pt display at 2x, frames 1280x831 px.
        let d = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1512, heightPt: 982, scale: 2)
        let m = Mapping(shotW: 1280, shotH: 831, display: d)
        let rects = CaptureSource.maskRects(windows: [
            (x: 1052, y: 570, w: 420, h: 372),  // FixtureApp, bottom right
            (x: 1400, y: 900, w: 300, h: 300),  // partly off this display: clipped
            (x: -1600, y: 0, w: 800, h: 600),  // on a display to the left: dropped
        ], mapping: m)
        #expect(rects.count == 2)
        #expect(rects[0][0] == 890 && rects[0][1] == 482)
        #expect(rects[0][0] + rects[0][2] <= 1280 && rects[0][1] + rects[0][3] <= 831)
        #expect(rects[1][0] + rects[1][2] == 1280 && rects[1][1] + rects[1][3] == 831)
        #expect(CaptureSource.maskRects(windows: [], mapping: m).isEmpty)
    }

    @Test func capturableMatchesThePidNotTheName() {
        let target: Int32 = 501
        // A second instance of the same app has the window on screen: not ours.
        let stray = [CaptureSource.Window(pid: 777, onScreen: true, layer: 0)]
        #expect(!CaptureSource.capturable(pid: target, windows: stray))
        // Our process only has an off-screen window (another Space): not capturable.
        let offSpace = stray + [CaptureSource.Window(pid: target, onScreen: false, layer: 0)]
        #expect(!CaptureSource.capturable(pid: target, windows: offSpace))
        // Menu-bar or overlay layers do not count as the app's window.
        let overlay = [CaptureSource.Window(pid: target, onScreen: true, layer: 25)]
        #expect(!CaptureSource.capturable(pid: target, windows: overlay))
        // Searching all windows: an on-screen normal window anywhere in the list counts.
        let ok = offSpace + overlay + [CaptureSource.Window(pid: target, onScreen: true, layer: 0)]
        #expect(CaptureSource.capturable(pid: target, windows: ok))
    }

    @Test func captureStopsWhenTheBoundProcessExitsOrItsPidIsReused() {
        let bound = ProcessIdentity(pid: 4242, startSec: 1_700_000_000, startUsec: 5)
        #expect(ProcessIdentity.stillBound(bound, current: bound))
        // The app exited: no process under that pid.
        #expect(!ProcessIdentity.stillBound(bound, current: nil))
        // Another app now owns the same pid (different start time).
        let reused = ProcessIdentity(pid: 4242, startSec: 1_700_000_900, startUsec: 1)
        #expect(!ProcessIdentity.stillBound(bound, current: reused))
    }
}
