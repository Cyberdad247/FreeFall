import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Starting the local brain the way Freefall.app does. The live test needs the
/// repo's .venv (`make app` or `scripts/install.sh --brain`) and is skipped
/// without it. It binds 127.0.0.1 only, uses the scripted demo model and no keys.
@Suite(.serialized) struct BrainProcessTests {
    static let root = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
        .deletingLastPathComponent().deletingLastPathComponent().path
    static let venvPython = root + "/.venv/bin/python"
    static var hasVenv: Bool { FileManager.default.isExecutableFile(atPath: venvPython) }

    func scratchLog(_ name: String) -> URL {
        FileManager.default.temporaryDirectory.appendingPathComponent("freefall-test-\(name)-\(UUID().uuidString).log")
    }

    func freePort() -> Int {
        for _ in 0..<20 {
            let p = Int.random(in: 20000...40000)
            if !BrainProcess.listening(host: "127.0.0.1", port: p) { return p }
        }
        return 28765
    }

    @Test func notInstalledSaysWhatToRun() {
        let b = BrainProcess()
        b.install = BrainLaunch.Install(python: "/nonexistent/python", root: "/nonexistent")
        b.bundlePath = "/nonexistent/app/build/Freefall.app"
        b.logURL = scratchLog("missing")
        #expect(b.start(host: "127.0.0.1", port: freePort(), providerSpec: "fake:demo", keys: [:])
            == .failed(BrainLaunch.notInstalledMessage))
        #expect(!b.running)
    }

    @Test func brainThatExitsIsExplained() {
        let b = BrainProcess()
        b.install = BrainLaunch.Install(python: "/usr/bin/false")
        b.bundlePath = "/nonexistent/app/build/Freefall.app"
        b.logURL = scratchLog("exits")
        b.startTimeout = 5
        guard case .failed(let why) = b.start(host: "127.0.0.1", port: freePort(), providerSpec: "fake:demo", keys: [:]) else {
            Issue.record("expected a failure")
            return
        }
        #expect(why.contains("brain.log") || why.hasPrefix("The brain stopped"))
        #expect(!b.running)
    }

    @Test(.enabled(if: BrainProcessTests.hasVenv)) func startsTheRepoBrainAndStopsIt() {
        let b = BrainProcess()
        b.install = BrainLaunch.Install(python: Self.venvPython, root: Self.root)
        b.logURL = scratchLog("live")
        let port = freePort()
        let out = b.start(host: "127.0.0.1", port: port, providerSpec: "fake:demo", keys: ["OPENAI_API_KEY": ""])
        #expect(out == .started, "log: \(b.logTail())")
        #expect(b.running && b.spec == "fake:demo")
        #expect(BrainProcess.listening(host: "127.0.0.1", port: port))
        #expect(b.logTail().contains("provider=fake:demo"))
        b.stop()
        #expect(!b.running)
        Thread.sleep(forTimeInterval: 0.3)
        #expect(!BrainProcess.listening(host: "127.0.0.1", port: port))
    }
}
