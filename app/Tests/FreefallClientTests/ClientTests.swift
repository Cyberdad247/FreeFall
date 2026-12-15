import AVFoundation
import CoreGraphics
import Foundation
import Security
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Everything here is offline: no screen capture, no microphone, no posted events.
@Suite struct ClientTests {
    // MARK: Executor, dry-run

    @Test func wireModeCannotUpgradeInput() {
        var config = SessionConfig()
        config.mode = .drive
        let s = ClientSession(config: config)
        func backend(_ mode: String?) -> InputMode? {
            s.backend(for: WireCommand(cmdID: "c", line: "press a", frameSeq: nil, mode: mode))?.mode
        }
        #expect(backend("dry-run") == .dryRun)
        #expect(backend("drive") == nil)
        #expect(backend("background") == nil)
        #expect(backend(nil) == nil)
        s.userStop()
        #expect(backend("dry-run") == nil)
    }

    @Test func failedChordReleasesPostedModifier() {
        final class FailingPoster: EventPoster {
            var sent = [OSEvent]()
            func post(_ e: OSEvent, to target: PostTarget) throws {
                if e.key == "a" { throw PostError.noPostAccess }
                sent.append(e)
            }
        }
        let poster = FailingPoster()
        let ex = Executor(mode: .drive, poster: poster)
        #expect(!ex.execute(.press(keys: ["cmd", "a"]), mapping: nil).ok)
        #expect(poster.sent.map(\.kind) == [.keyDown, .keyUp])
        #expect(ex.held.isEmpty)
    }

    @Test func keychainInsertOnlyWhenMissing() {
        var inserts = 0
        func insert() -> OSStatus { inserts += 1; return errSecSuccess }
        #expect(!KeychainWrite.save(update: { errSecAuthFailed }, insert: insert))
        #expect(KeychainWrite.save(update: { errSecSuccess }, insert: insert))
        #expect(inserts == 0)
        #expect(KeychainWrite.save(update: { errSecItemNotFound }, insert: insert))
        #expect(inserts == 1)
    }

    @MainActor @Test func stopCancelsWaitAndQueue() async throws {
        let s = ClientSession(config: SessionConfig())
        var results = [String]()
        s.events.commandDone = { cmd, _ in results.append(cmd.cmd_id) }
        s.queue = [
            WireCommand(cmdID: "before", line: "wait 10", frameSeq: nil, mode: "dry-run"),
            WireCommand(cmdID: "after", line: "press a", frameSeq: nil, mode: "dry-run")
        ]
        s.pump()
        #expect(s.busy)
        s.userStop()
        try await Task.sleep(nanoseconds: 30_000_000)
        #expect(results.isEmpty)
        #expect(!s.busy && s.queue.isEmpty && s.inFlight == nil)
    }

    @Test func dryRunPlansButPostsNothing() {
        let rec = RecordingPoster()
        let ex = Executor(mode: .dryRun, poster: rec)
        let m = Mapping(shotW: 1280, shotH: 831, display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1512, heightPt: 982, scale: 2))
        let out = ex.execute(.click(x: 640, y: 415, button: .left, count: 1), mapping: m)
        #expect(out.ok)
        #expect(out.via == "dry-run")
        #expect(out.planned.map(\.kind) == [.mouseMove, .mouseDown, .mouseUp])
        #expect(ex.postedCount == 0)
        #expect(out.cursor != nil)
        // the recorder saw the plan, nothing went to the OS
        #expect(rec.log.count == 3)
    }

    @Test func dryRunTracksAndReleasesHeldInput() {
        let ex = Executor(mode: .dryRun, poster: RecordingPoster())
        _ = ex.execute(.hold(key: "shift"), mapping: nil)
        _ = ex.execute(.holdMouse(button: .left), mapping: nil)
        #expect(ex.held.names == ["shift", "mouse_left"])
        let released = ex.releaseAll()
        #expect(released == ["shift", "mouse_left"])
        #expect(ex.held.isEmpty)
        #expect(ex.releaseAll().isEmpty)
    }

    @Test func pointerCommandWithoutFrameFails() {
        let ex = Executor(mode: .dryRun, poster: RecordingPoster())
        let out = ex.execute(.click(x: 1, y: 1, button: .left, count: 1), mapping: nil)
        #expect(!out.ok)
        #expect(out.error == "no_frame_mapping")
    }

    @Test func nonInputCommandsAreAcknowledgedAsNoop() {
        let ex = Executor(mode: .dryRun, poster: RecordingPoster())
        #expect(ex.execute(.say(text: "hi"), mapping: nil).via == "noop")
        #expect(ex.execute(.note(text: "x"), mapping: nil).ok)
    }

    // MARK: Input tap with synthetic events

    func event(_ type: CGEventType, key: UInt16? = nil, tag: Int64 = 0) -> CGEvent {
        let ev: CGEvent
        if let key {
            ev = CGEvent(keyboardEventSource: nil, virtualKey: key, keyDown: type == .keyDown)!
        } else {
            ev = CGEvent(mouseEventSource: nil, mouseType: type, mouseCursorPosition: CGPoint(x: 10, y: 10), mouseButton: .left)!
        }
        ev.setIntegerValueField(.eventSourceUserData, value: tag)
        return ev
    }

    @Test func tapReducesSyntheticEvents() {
        let k = UserInputTap.observe(.keyDown, event(.keyDown, key: 53), time: 1)
        #expect(k?.kind == .keyDown)
        #expect(k?.keyCode == 53)
        let m = UserInputTap.observe(.leftMouseDown, event(.leftMouseDown), time: 2)
        #expect(m?.kind == .mouseDown)
        #expect(m?.isOurs == false)
        let ours = UserInputTap.observe(.leftMouseDown, event(.leftMouseDown, tag: Freefall.eventTag), time: 3)
        #expect(ours?.isOurs == true)
        #expect(UserInputTap.observe(.tapDisabledByTimeout, event(.leftMouseDown), time: 4) == nil)
    }

    @Test func tapInterruptsWhileBusyAndEscTwiceKills() {
        let tap = UserInputTap(clock: SessionClock())
        var busy = true
        tap.agentBusy = { busy }
        var seen: [InputArbiter.Decision] = []
        tap.onDecision = { d, _ in seen.append(d) }
        // our own click: ignored
        tap.handle(UserInputTap.observe(.leftMouseDown, event(.leftMouseDown, tag: Freefall.eventTag), time: 1)!)
        // user's click while busy: interrupt
        tap.handle(UserInputTap.observe(.leftMouseDown, event(.leftMouseDown), time: 1.1)!)
        busy = false
        // Esc twice within 1 s while idle: kill
        tap.handle(UserInputTap.observe(.keyDown, event(.keyDown, key: 53), time: 2.0)!)
        tap.handle(UserInputTap.observe(.keyDown, event(.keyDown, key: 53), time: 2.5)!)
        #expect(seen == [.interrupt, .killAll])
    }

    // MARK: Audio with generated buffers

    func sine(_ freq: Double, rate: Double, seconds: Double, amp: Float) -> AVAudioPCMBuffer {
        let fmt = AVAudioFormat(standardFormatWithSampleRate: rate, channels: 2)!
        let n = AVAudioFrameCount(rate * seconds)
        let b = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: n)!
        b.frameLength = n
        for ch in 0..<2 {
            let p = b.floatChannelData![ch]
            for i in 0..<Int(n) { p[i] = amp * Float(sin(2 * .pi * freq * Double(i) / rate)) }
        }
        return b
    }

    @Test func convertsTo24kMonoPCM16() {
        let buf = sine(440, rate: 48_000, seconds: 0.5, amp: 0.5)
        let conv = PCMConverter(from: buf.format)!
        let out = conv.convert(buf)
        // 0.5 s at 24 kHz; the resampler keeps a short tail (< 80 ms) for the next buffer
        #expect(out.count > 12_000 - 1_920 && out.count <= 12_000)
        let next = conv.convert(buf)
        #expect(abs(out.count + next.count - 24_000) < 1_920)
        let peak = out.map { abs(Int($0)) }.max() ?? 0
        #expect(peak > 14_000 && peak < 18_000)  // 0.5 full scale ~ 16384
    }

    @Test func chunksAre40msLittleEndian() {
        var c = PCMChunker(chunkMs: 40)
        #expect(c.samplesPerChunk == 960)
        let chunks = c.push([Int16](repeating: 0x0102, count: 2000))
        #expect(chunks.count == 2)
        #expect(chunks[0].count == 1920)
        #expect(chunks[0][0] == 0x02 && chunks[0][1] == 0x01)
        #expect(c.flush()?.count == 160)
        #expect(c.flush() == nil)
    }

    @Test func levelFollowsLoudness() {
        #expect(AudioLevel.level([Int16](repeating: 0, count: 100)) == 0)
        let loud = (0..<480).map { Int16(16000 * sin(Double($0) / 3)) }
        let quiet = loud.map { $0 / 100 }
        #expect(AudioLevel.level(loud) > 0.8)
        #expect(AudioLevel.level(quiet) < AudioLevel.level(loud))
    }

    @Test func micStreamerHandlesGeneratedBuffersWithoutTheMic() {
        let mic = MicStreamer()
        var chunks = 0
        var level = 0.0
        mic.onChunk = { _ in chunks += 1 }
        mic.onLevel = { level = $0 }
        mic.handle(sine(220, rate: 44_100, seconds: 0.2, amp: 0.3))
        #expect(chunks == 4 || chunks == 5)  // 200 ms / 40 ms
        #expect(level > 0.5)
        #expect(!mic.running)
    }

    // MARK: Frame gate

    @Test func frameGateFindsChangedRegion() {
        var gate = FrameGate()
        let w = 64, h = 40
        var pixels = [UInt8](repeating: 128, count: w * h * 4)
        func grid() -> [UInt8] { pixels.withUnsafeBytes { FrameGate.grid(bytes: $0.baseAddress!, width: w, height: h, bytesPerRow: w * 4) } }
        #expect(gate.feed(grid(), width: 1280, height: 800) == [0, 0, 1280, 800])  // first frame: all
        #expect(gate.feed(grid(), width: 1280, height: 800) == nil)  // unchanged
        // paint the bottom-right quarter white
        for y in 20..<40 { for x in 32..<64 { let o = (y * w + x) * 4; pixels[o] = 255; pixels[o + 1] = 255; pixels[o + 2] = 255 } }
        let r = gate.feed(grid(), width: 1280, height: 800)
        #expect(r != nil)
        #expect(r![0] >= 600 && r![1] >= 380)
    }

    // MARK: Overlay math

    @Test func flightArcsUpAndLandsOnTarget() {
        let s = CGPoint(x: 100, y: 500), t = CGPoint(x: 700, y: 500)
        let f = Flight.plan(from: s, to: t, at: 0)
        #expect(f.control.y < 500)  // over, never under
        #expect(f.duration >= 0.55 && f.duration <= 1.2)
        let end = f.pose(at: f.duration)
        #expect(abs(end.point.x - 700) < 0.01 && abs(end.point.y - 500) < 0.01)
        let mid = f.pose(at: f.duration / 2)
        #expect(mid.point.y < 500)
        #expect(abs(mid.scale - 1.12) < 0.01)
        #expect(abs(mid.tilt) <= Theme.Buddy.maxTilt)
        #expect(!f.trail(at: f.duration / 2).isEmpty)
        #expect(f.trail(at: f.duration + 0.1).isEmpty)
        // also arcs up when flying right-to-left
        #expect(Flight.plan(from: t, to: s, at: 0).control.y < 500)
    }

    @Test func labelsMapToBuddyStates() {
        #expect(BuddyState(label: "Listening") == .listening)
        #expect(BuddyState(label: "Waiting for you") == .waiting)
        #expect(BuddyState(label: "Paused") == .paused)
        #expect(BuddyState(label: "whatever") == .idle)
    }

    @Test func confirmationCountsDownPausesOnHoverAndTimesOutToNo() {
        let m = BuddyModel()
        var answer: Bool?
        m.onConfirm = { _, ok in answer = ok }
        m.requestConfirm(id: "c1", summary: "Press Search", countdown: 3)
        let start = m.confirm!.start
        #expect(abs(m.confirm!.remaining(at: start + 1) - 2) < 0.01)
        var c = m.confirm!
        c.hoverStart = start + 1
        #expect(abs(c.remaining(at: start + 2.5) - 2) < 0.01)  // paused while hovered
        m.advance(pointer: .zero, now: start + 3.5)
        #expect(answer == false)  // time-out means no
        #expect(m.confirm == nil)
    }

    @Test func bubbleTypesOnThenFades() {
        let b = BuddyModel.Bubble(text: "Found Jev. One result.", style: .say, start: 0)
        #expect(b.visible(at: 0.1) < b.text.count)
        #expect(b.visible(at: 1.0) == b.text.count)
        #expect(b.opacity(at: 1.0) == 1)
        #expect(b.expired(at: 10))
    }

    @Test func keyboardLayoutResolvesNamedKeysToFixedCodes() {
        #expect(KeyboardLayout.shared.resolve("return") == 36)
        #expect(KeyboardLayout.shared.resolve("escape") == 53)
        // character keys resolve through the live layout to some code that types them
        if let a = KeyboardLayout.shared.resolve("a") { #expect(a < 128) }
    }
}
