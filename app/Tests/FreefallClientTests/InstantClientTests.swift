import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Instant commands and pointer tolerance on the client. Offline: nothing is
/// opened, posted or captured (`performOpen` is replaced).
@Suite struct InstantClientTests {
    final class Opens { var calls: [(OpenTarget, Bool)] = [] }

    func executor(_ mode: InputMode, target: String? = nil, opens: Opens) -> Executor {
        let e = Executor(mode: mode, targetApp: target)
        e.resolveOpen = { name in
            switch name.lowercased() {
            case "safari": return .app(path: "/Applications/Safari.app")
            case "fixtureapp": return .app(path: "/tmp/FixtureApp.app")
            case "downloads": return .folder(path: "/Homes/me/Downloads")
            default: return nil
            }
        }
        e.performOpen = { t, activate in
            opens.calls.append((t, activate))
            return nil
        }
        return e
    }

    @Test func openFollowsTheMode() {
        let opens = Opens()
        // Dry-run resolves and reports, opens nothing.
        var out = executor(.dryRun, opens: opens).execute(.open(target: "Safari"), mapping: nil)
        #expect(out.ok && out.via == "dry-run" && out.observed["open"] == "app" && out.planned.isEmpty)
        #expect(opens.calls.isEmpty)
        // Background opens without bringing it forward; drive brings it forward.
        out = executor(.background, opens: opens).execute(.open(target: "Safari"), mapping: nil)
        #expect(out.ok && out.via == "workspace")
        out = executor(.drive, opens: opens).execute(.open(target: "downloads"), mapping: nil)
        #expect(out.ok && out.observed["open"] == "folder")
        #expect(opens.calls.map(\.1) == [false, true])
        // Not found, in every mode, and no event is ever posted (Guide refuses
        // before it even looks the name up).
        for mode in InputMode.allCases {
            let e = executor(mode, opens: opens)
            let miss = e.execute(.open(target: "Nonexistent"), mapping: nil)
            #expect(!miss.ok && miss.error == (mode == .guide ? Executor.guideRefusal : "open_not_found") && e.postedCount == 0)
        }
        #expect(opens.calls.count == 2)
    }

    @Test func aTargetAppSessionOpensOnlyItsTarget() {
        let opens = Opens()
        let e = executor(.drive, target: "FixtureApp", opens: opens)
        #expect(e.execute(.open(target: "Safari"), mapping: nil).error == "off_target_app")
        #expect(e.execute(.open(target: "downloads"), mapping: nil).error == "off_target_app")
        #expect(e.execute(.open(target: "FixtureApp"), mapping: nil).ok)
        #expect(opens.calls.count == 1)
    }

    @Test func instantLinesParseOnTheClient() {
        // The lines src/freefall/instant.py sends.
        for line in ["scroll 64 48 0 360", "press control+tab", "press control+shift+tab", "press cmd+=", "press cmd+-",
                     "press cmd+t", "click 20 20", "click 20 20 right", "double 20 20", "type \"hi\"", "open \"Safari\""] {
            #expect(CommandParser.parse(line, width: 128, height: 96)?.command != nil, "\(line)")
        }
        // Dry-run plans the scroll as OS events without posting any.
        let e = Executor(mode: .dryRun)
        let m = Mapping(shotW: 128, shotH: 96, display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 64, heightPt: 48, scale: 2))
        let t0 = Date()
        let out = e.execute(CommandParser.parse("scroll 64 48 0 360")!.command!, mapping: m)
        #expect(out.ok && out.planned.contains { $0.kind == .scroll && $0.dy == -9 })
        #expect(Date().timeIntervalSince(t0) < 0.05)
    }

    @Test func takeoverUsesTheToleranceInDriveAndDryRunOnly() {
        var c = SessionConfig()
        #expect(c.pointerTolerance == .standard && c.takeoverTolerance == .standard)
        c.pointerTolerance = .assistive
        for (mode, want) in [(InputMode.drive, PointerTolerance.assistive), (.dryRun, .assistive), (.background, .standard)] {
            c.mode = mode
            #expect(c.takeoverTolerance == want)
        }
        let tap = UserInputTap(clock: SessionClock())
        tap.agentBusy = { true }
        tap.tolerance = .assistive
        #expect(tap.arbiter.minTravel == 48 && tap.arbiter.moveWindow == 0.5)
        tap.tolerance = .standard
        #expect(tap.arbiter.minTravel == 0 && tap.arbiter.moveWindow == 0.25 && tap.arbiter.moveThreshold == 3)
    }

    @Test func tapReadsThePointerLocation() {
        // A synthetic CGEvent, never posted.
        let ev = CGEvent(mouseEventSource: nil, mouseType: .mouseMoved, mouseCursorPosition: CGPoint(x: 120, y: 80), mouseButton: .left)!
        let o = UserInputTap.observe(.mouseMoved, ev, time: 1)
        #expect(o?.kind == .mouseMove && o?.x == 120 && o?.y == 80)
        let key = CGEvent(keyboardEventSource: nil, virtualKey: 0, keyDown: true)!
        #expect(UserInputTap.observe(.keyDown, key, time: 1)?.x == nil)
    }
}
