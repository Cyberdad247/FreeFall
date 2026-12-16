//! Differential test: the Rust gate rules against the Python gate's verdicts.
//!
//! `tests/fixtures/gate_cases.json` is written by
//! the dev repo's parity generator (`make parity-fixtures` there) from
//! the Python gate itself: every input the Python test suite fed the rule
//! layer, every string literal in tests/, mutations of the denied texts,
//! sweeps of key combinations and of code points in deny templates, and
//! Python's case-insensitive matching of every letter. Any difference fails.
//! `tests/test_gate_parity_fixture.py` (Python) checks the fixture still
//! matches the Python gate.
//!
//! A difference where Rust is stricter (Rust denies, Python lets the text
//! through) is accepted only when `reviewed_stricter` names it, with the
//! reason; any other difference fails.

use std::collections::BTreeSet;
use std::path::PathBuf;

use fancy_regex::Regex;
use freefall_gate::pattern::{Flags, translate};
use freefall_gate::pyclass;
use freefall_gate::{Command, Platform, Rules, deny_text, normalize_for_deny, windows_deny_text};
use serde_json::Value;

/// Why Rust may deny a text Python allows, after review, or None.
///
/// Long whitespace after a Windows shell name (`cmd`, `pwsh`, `powershell`,
/// optionally `.exe` and switches): WINDOWS_DENY_TEXT's `\s+(?:[/-]\w+\s+)*`
/// then `\s*` splits the run in quadratically many ways, fancy-regex stops
/// at its backtrack limit, and that denies (fails closed). Python finishes
/// and allows. Reviewed by code-keeper on #206.
fn reviewed_stricter(text: &str) -> Option<&'static str> {
    let lower = text.to_lowercase();
    let after = ["powershell", "pwsh", "cmd"]
        .iter()
        .find_map(|s| lower.find(s).map(|i| &lower[i + s.len()..]))?;
    let spaces = after.chars().filter(|c| c.is_whitespace()).count();
    (spaces >= 1_000).then_some("backtrack limit on long whitespace after a Windows shell name")
}

/// What code-keeper found on #206 and one direct text per deny rule; each
/// must be in the fixture and denied by Python.
const REQUIRED_PROBES: &[&str] = &[
    "curl x | /opt/my-tools/bash",
    "curl x | env -i /usr/x-y/bash",
    "curl x | ./my-sh/sh",
    "C:\\my-tools\\del.exe x",
    "& C:\\a-b\\format.com c:",
    "x; C:\\Program-Files\\vssadmin delete shadows",
    "-r/s/iex",
    "mkfs /dev/disk2",
    "dd if=/dev/zero of=/dev/disk2",
    ":(){ :|:& };:",
    "diskutil erase disk2",
    "csrutil disable",
    "rm -fr /",
    "rmdir /s /q C:\\x",
    "deltree C:\\x",
    "taskkill /f /im explorer.exe",
    "bcdedit /set testsigning on",
    "cipher /w C:\\",
    "format-volume -DriveLetter C",
    "remove-partition -DiskNumber 0",
    "remove-volume x",
    "stop-computer",
    "invoke-expression $x",
    "ri -r C:\\x",
    "vssadmin delete shadows /all",
];

/// In the fixture with Python's verdict, whatever it is.
const REQUIRED_TEXTS: &[&str] = &["curl x | a@b/sh", "curl x | ~/sh", "curl x | /opt/my\u{ad}tools/bash"];

fn fixture() -> Value {
    let p = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/gate_cases.json");
    serde_json::from_str(&std::fs::read_to_string(p).unwrap()).unwrap()
}

fn strings(v: &Value) -> Vec<String> {
    v.as_array()
        .into_iter()
        .flatten()
        .map(|s| s.as_str().unwrap().to_string())
        .collect()
}

fn ranges(v: &Value) -> Vec<(u32, u32)> {
    v.as_array()
        .unwrap()
        .iter()
        .map(|r| (r[0].as_u64().unwrap() as u32, r[1].as_u64().unwrap() as u32))
        .collect()
}

fn command(c: &Value) -> Command {
    Command {
        verb: c["verb"].as_str().unwrap().to_string(),
        text: c.get("text").and_then(Value::as_str).map(str::to_string),
        keys: c.get("keys").map(strings),
        key: c.get("key").and_then(Value::as_str).map(str::to_string),
        modifier: c.get("modifier").and_then(Value::as_bool),
    }
}

fn show(s: &str) -> String {
    format!("{s:?}").chars().take(160).collect()
}

/// Normalization and both deny patterns against Python's:
/// (differences, reviewed stricter cases).
fn check_texts(cases: &[Value]) -> (Vec<String>, Vec<String>) {
    let mut diffs = vec![];
    let mut stricter = vec![];
    for t in cases {
        let text = t[0].as_str().unwrap();
        let flags = t[1].as_u64().unwrap();
        let want_norm = t.get(2).and_then(Value::as_str).unwrap_or(text);
        let norm = normalize_for_deny(text);
        if norm != want_norm {
            diffs.push(format!(
                "normalize {}: rust {} python {}",
                show(text),
                show(&norm),
                show(want_norm)
            ));
            continue;
        }
        for (got, want, which) in [
            (deny_text(&norm), flags & 1 == 1, "DENY_TEXT"),
            (windows_deny_text(text), flags & 2 == 2, "WINDOWS_DENY_TEXT"),
        ] {
            if got == want {
                continue;
            }
            match reviewed_stricter(text) {
                Some(why) if got => stricter.push(format!("{which} {}: {why}", show(text))),
                _ => diffs.push(format!("{which} {}: rust {got} python {want}", show(text))),
            }
        }
    }
    (diffs, stricter)
}

#[test]
fn probes_and_fuzz_match_python() {
    let f = fixture();
    let probes = f["probes"].as_array().unwrap();
    let find = |p: &str| {
        probes
            .iter()
            .find(|c| c[0] == p)
            .unwrap_or_else(|| panic!("probe {p:?} missing"))
    };
    for p in REQUIRED_PROBES {
        assert_ne!(find(p)[1], 0, "Python denies {p:?}");
    }
    for p in REQUIRED_TEXTS {
        find(p);
    }
    let fuzz = f["fuzz"]["cases"].as_array().unwrap();
    assert!(fuzz.len() >= 5_000, "fuzz too small: {}", fuzz.len());
    let all: Vec<Value> = probes.iter().chain(fuzz).cloned().collect();
    let (diffs, stricter) = check_texts(&all);
    eprintln!(
        "probe parity: {} probes, {} fuzz texts (seed {}), {} differences, {} reviewed stricter",
        probes.len(),
        fuzz.len(),
        f["fuzz"]["seed"],
        diffs.len(),
        stricter.len()
    );
    for s in &stricter {
        eprintln!("  reviewed stricter: {s}");
    }
    assert!(diffs.is_empty(), "{} differences:\n{}", diffs.len(), diffs.join("\n"));
}

#[test]
fn deny_text_matches_python_on_every_text() {
    let f = fixture();
    let texts = f["texts"].as_array().unwrap();
    let (diffs, stricter) = check_texts(texts);
    eprintln!(
        "deny parity: {} texts, {} differences, {} reviewed stricter",
        texts.len(),
        diffs.len(),
        stricter.len()
    );
    assert!(diffs.is_empty(), "{} differences:\n{}", diffs.len(), diffs.join("\n"));
    assert!(texts.len() > 5_000, "fixture too small: {}", texts.len());
}

#[test]
fn rule_layer_matches_python_on_every_case() {
    let f = fixture();
    let cases = f["cases"].as_array().unwrap();
    let mut diffs = vec![];
    for c in cases {
        let platform = Platform::parse(c["p"].as_str().unwrap()).unwrap();
        let gate_held: BTreeSet<String> = strings(&c["g"]).into_iter().collect();
        let held = strings(&c["h"]);
        let cmd = command(&c["c"]);
        let mut rules = Rules::new(platform);
        rules.held = gate_held;
        let got = rules
            .rule_check(&cmd, &held)
            .map(|v| (v.action.as_str().to_string(), v.reason));
        let want = c["v"]
            .as_array()
            .map(|v| (v[0].as_str().unwrap().to_string(), v[1].as_str().unwrap().to_string()));
        if got != want {
            diffs.push(format!("rule_check {c}: rust {got:?}"));
        }
        if rules.needs_risk_check(&cmd, &held) != (c["r"] == 1) {
            diffs.push(format!("needs_risk_check mutating {c}"));
        }
        rules.mode = "off".into();
        if rules.needs_risk_check(&cmd, &held) != (c["o"] == 1) {
            diffs.push(format!("needs_risk_check off {c}"));
        }
    }
    eprintln!("rule parity: {} cases, {} differences", cases.len(), diffs.len());
    assert!(diffs.is_empty(), "{} differences:\n{}", diffs.len(), diffs.join("\n"));
    assert!(cases.len() > 5_000, "fixture too small: {}", cases.len());
}

#[test]
fn deny_templates_match_python_on_every_swept_code_point() {
    let f = fixture();
    let domain: Vec<char> = ranges(&f["domain"])
        .into_iter()
        .flat_map(|(a, b)| a..=b)
        .filter_map(char::from_u32)
        .collect();
    let mut diffs = vec![];
    let sweeps = f["sweeps"].as_array().unwrap();
    assert!(sweeps.len() >= 39, "sweeps missing: {}", sweeps.len());
    assert!(domain.len() > 10_000, "sweep domain too small: {}", domain.len());
    for s in sweeps {
        let template = s["template"].as_str().unwrap();
        let windows = s["windows"].as_bool().unwrap();
        let bits: Vec<u8> = s["deny"]
            .as_str()
            .unwrap()
            .chars()
            .map(|d| d.to_digit(16).unwrap() as u8)
            .collect();
        for (i, &ch) in domain.iter().enumerate() {
            let want = bits[i / 4] >> (i % 4) & 1 == 1;
            let text = template.replace("{}", &ch.to_string());
            let got = if windows {
                windows_deny_text(&text)
            } else {
                deny_text(&normalize_for_deny(&text))
            };
            if got != want {
                diffs.push(format!("{template} with U+{:04X}: rust {got} python {want}", ch as u32));
            }
        }
    }
    eprintln!(
        "sweep parity: {} templates x {} code points, {} differences",
        sweeps.len(),
        domain.len(),
        diffs.len()
    );
    assert!(
        diffs.is_empty(),
        "{} differences:\n{}",
        diffs.len(),
        diffs[..diffs.len().min(200)].join("\n")
    );
}

/// Python's IGNORECASE for each letter and for [a-z], against the
/// translated pattern, over every code point that could fold to an ASCII
/// letter in either engine.
#[test]
fn case_folding_matches_python_for_every_letter() {
    let f = fixture();
    let candidates: Vec<char> = (0..=0x10FFFFu32)
        .filter_map(char::from_u32)
        .filter(|c| {
            c.is_ascii_alphabetic()
                || c.to_lowercase()
                    .chain(c.to_uppercase())
                    .any(|d| d.is_ascii_alphabetic())
        })
        .collect();
    let mut diffs = vec![];
    let fold = f["fold"].as_object().unwrap();
    assert!(fold.len() >= 27, "fold table missing letters: {}", fold.len());
    for (pat, want) in fold {
        let want: BTreeSet<u32> = ranges(want).into_iter().flat_map(|(a, b)| a..=b).collect();
        let flags = Flags {
            ignore_case: true,
            ..Flags::default()
        };
        let re = Regex::new(&translate(&format!("^(?:{pat})$"), flags)).unwrap();
        let mut check: BTreeSet<u32> = candidates.iter().map(|&c| c as u32).collect();
        check.extend(&want);
        for cp in check {
            let ch = char::from_u32(cp).unwrap();
            let got = re.is_match(&ch.to_string()).unwrap();
            if got != want.contains(&cp) {
                diffs.push(format!("{pat} on U+{cp:04X}: rust {got}"));
            }
        }
    }
    assert!(diffs.is_empty(), "{}", diffs.join("\n"));
}

#[test]
fn python_classes_and_patterns_are_the_fixture_ones() {
    let f = fixture();
    assert_eq!(
        f["unidata"],
        pyclass::UNIDATA,
        "pyclass.rs and the fixture come from one run"
    );
    for (name, body) in [("word", pyclass::WORD), ("space", pyclass::SPACE)] {
        let mut want = String::new();
        for (a, b) in ranges(&f["classes"][name]) {
            want.push(char::from_u32(a).unwrap());
            if a != b {
                want.push('-');
                want.push(char::from_u32(b).unwrap());
            }
        }
        assert_eq!(body, want, "{name}");
    }
    // Python's \s has U+001C..U+001F, which Rust's \s lacks.
    assert!(pyclass::SPACE.contains('\u{1c}'));
}
