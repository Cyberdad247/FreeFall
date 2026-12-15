import Foundation
import Testing
@testable import FreefallCore

@Suite struct DisclosureTests {
    @Test func firstRunTextNamesTheProvider() {
        #expect(Disclosure.firstRun(recipients: ["OpenAI"])
            == "Freefall sends your screen, your voice and the text of the app you are using to OpenAI, while it is running.")
        #expect(Disclosure.firstRun(recipients: ["OpenRouter", "Google", "OpenAI"])
            == "Freefall sends your screen, your voice and the text of the app you are using to OpenRouter, Google and OpenAI, while it is running.")
        #expect(Disclosure.firstRun(recipients: []).contains("on this Mac only"))
    }

    @Test func recipientsAreEveryCompanyThatGetsData() {
        // Planner, Live model and OpenAI (speech-to-text, safety check), once each.
        #expect(Disclosure.recipients(provider: "OpenAI", liveProvider: "openai-realtime:gpt-realtime", openAIKey: true) == ["OpenAI"])
        #expect(Disclosure.recipients(provider: "OpenRouter", liveProvider: "gemini-live:gemini-4-live", openAIKey: true)
            == ["OpenRouter", "Google", "OpenAI"])
        #expect(Disclosure.recipients(provider: "Anthropic", liveProvider: nil, openAIKey: false) == ["Anthropic"])
        // Local and Demo models keep frames on the Mac.
        #expect(Disclosure.recipients(provider: "Local", liveProvider: nil, openAIKey: false).isEmpty)
        #expect(Disclosure.recipients(provider: "Demo", liveProvider: nil, openAIKey: true) == ["OpenAI"])
        #expect(Disclosure.list(["A", "B"]) == "A and B")
    }

    /// A router passes the request to another company: name both.
    @Test func routedModelsNameTheModelsCompany() {
        #expect(Disclosure.recipients(provider: "OpenRouter", model: "google/gemini-3.1-flash-lite", liveProvider: nil, openAIKey: false)
            == ["OpenRouter (Google model)"])
        #expect(Disclosure.recipients(provider: "OpenRouter", model: "anthropic/claude-haiku-5.5",
                                      liveProvider: "gemini-live:gemini-4-live", openAIKey: true)
            == ["OpenRouter (Anthropic model)", "Google", "OpenAI"])
        #expect(Disclosure.plannerName(provider: "OpenRouter", model: "someone-new/model") == "OpenRouter")
        #expect(Disclosure.plannerName(provider: "OpenAI", model: "gpt-6-luna") == "OpenAI")
        #expect(Disclosure.plannerName(provider: "Local", model: "qwen/qwen2.5vl") == nil)  // stays on the Mac
        #expect(Disclosure.firstRun(recipients: ["OpenRouter (Google model)", "OpenAI"])
            == "Freefall sends your screen, your voice and the text of the app you are using to OpenRouter (Google model) and OpenAI, while it is running.")
    }

    /// Idle: frames stay with the brain on this Mac until you ask.
    @Test func idleIndicatorSaysSharedWhenYouAsk() {
        #expect(Disclosure.menuBarTitle(capture: .screen, targetApp: nil, recipients: ["OpenAI"], active: false)
            == "Shared with OpenAI when you ask")
        #expect(Disclosure.menuBarTitle(capture: .app, targetApp: "Safari", recipients: ["OpenAI", "Google"], active: false)
            == "Shared with OpenAI and Google when you ask")
        #expect(Disclosure.indicator(capture: .screen, targetApp: nil, recipients: ["OpenAI"], active: false)
            .hasPrefix("Shared with OpenAI when you ask"))
        #expect(!Disclosure.indicator(capture: .screen, targetApp: nil, recipients: ["OpenAI"], active: false).contains("Sending"))
        #expect(Disclosure.menuBarTitle(capture: .app, targetApp: nil, recipients: ["OpenAI"]) == "Private: no app picked")
        #expect(Disclosure.menuBarTitle(capture: .screen, targetApp: nil, recipients: []) == "Stays on this Mac")
    }

    @Test func indicatorSaysWhatAndToWhom() {
        #expect(Disclosure.indicator(capture: .screen, targetApp: nil, recipients: ["OpenAI"])
            == "Sending your screen, voice and app text to OpenAI")
        #expect(Disclosure.indicator(capture: .app, targetApp: "Safari", recipients: ["OpenAI", "Google"])
            == "Private: sending only Safari to OpenAI and Google")
        #expect(Disclosure.indicator(capture: .app, targetApp: nil, recipients: ["OpenAI"]).contains("pick an app"))
        #expect(Disclosure.indicator(capture: .screen, targetApp: nil, recipients: []) == "Your screen, voice and app text stay on this Mac")
        #expect(Disclosure.menuBarTitle(capture: .screen, targetApp: nil, recipients: ["OpenAI", "Google"]) == "Screen → OpenAI, Google")
        #expect(Disclosure.menuBarTitle(capture: .app, targetApp: "Safari", recipients: ["OpenAI"]) == "Safari → OpenAI")
    }

    @Test func sessionCreateCarriesCaptureAndConfirmations() throws {
        let d = DisplayInfo(id: 1, widthPt: 100, heightPt: 100, scale: 2, originX: 0, originY: 0)
        let screen = try JSONSerialization.jsonObject(with: JSONEncoder().encode(
            SessionCreate(displays: [d], mode: .background, inputBackend: "ax+pid"))) as? [String: Any]
        #expect(screen?["capture"] as? String == "screen")
        #expect(screen?["confirmations"] == nil)  // default on: not sent
        let priv = try JSONSerialization.jsonObject(with: JSONEncoder().encode(
            SessionCreate(displays: [d], mode: .background, inputBackend: "ax+pid", targetApp: "FixtureApp",
                          capture: .app, confirmations: false))) as? [String: Any]
        #expect(priv?["capture"] as? String == "app")
        #expect(priv?["confirmations"] as? Bool == false)
    }
}
