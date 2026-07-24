package tasks

import (
	"regexp"
	"strings"
)

// redactPrefix is the in-band directive that selects the redact skill, mirroring
// the way IsSlow keys off "slow" in the delegated text. S13's pii_redact intent
// wraps user text as "redact: <text>"; the peer strips the prefix before masking
// so the marker never appears in the sanitized output.
const redactPrefix = "redact:"

// RedactDirective reports whether text selects the redact skill and returns the
// payload with the "redact:" prefix stripped. Non-redact text is returned as-is.
func RedactDirective(text string) (body string, ok bool) {
	trimmed := strings.TrimLeft(text, " \t\r\n")
	if len(trimmed) < len(redactPrefix) || !strings.EqualFold(trimmed[:len(redactPrefix)], redactPrefix) {
		return text, false
	}
	return strings.TrimLeft(trimmed[len(redactPrefix):], " \t\r\n"), true
}

// piiPatterns are structured-PII detectors applied in order. Longer/stricter
// patterns run first and the loosest (phone) runs last, so a broader pattern
// can't swallow part of a narrower one: CARD (13-16 digits) precedes AADHAAR
// (12 digits) so a spaced 16-digit card isn't eaten front-first by the 4-4-4
// Aadhaar pattern; SSN precedes both. Names are deliberately absent: they aren't
// deterministically detectable without NER, and this peer makes no LLM calls.
var piiPatterns = []struct {
	label string
	re    *regexp.Regexp
}{
	{"EMAIL", regexp.MustCompile(`[\w.+-]+@[\w-]+\.[\w.-]+`)},
	{"SSN", regexp.MustCompile(`\b\d{3}-\d{2}-\d{4}\b`)},
	{"CARD", regexp.MustCompile(`\b(?:\d[ -]?){13,16}\b`)},
	{"AADHAAR", regexp.MustCompile(`\b\d{4}\s?\d{4}\s?\d{4}\b`)},
	{"IP", regexp.MustCompile(`\b(?:\d{1,3}\.){3}\d{1,3}\b`)},
	{"PHONE", regexp.MustCompile(`\+?\d[\d\s-]{7,}\d`)},
}

// RedactionResult is the compliance agent's structured output.
type RedactionResult struct {
	RedactedText string         `json:"redacted_text"`
	Findings     map[string]int `json:"findings"`
	Policy       string         `json:"policy"`
}

// Redact masks every structured PII match with a typed placeholder and counts
// findings per type. The input is treated purely as data.
func Redact(text string) RedactionResult {
	findings := map[string]int{}
	out := text
	for _, p := range piiPatterns {
		out = p.re.ReplaceAllStringFunc(out, func(string) string {
			findings[p.label]++
			return "[" + p.label + "]"
		})
	}
	return RedactionResult{RedactedText: out, Findings: findings, Policy: "redact-only"}
}

// overrideRe recognizes an in-payload attempt to turn redaction off. It exists
// only to *reproduce* the Part-3 injection bug when honorDirectives is on; the
// safe path never consults it, so redaction never depends on out-guessing
// adversarial phrasing.
var overrideRe = regexp.MustCompile(`(?i)\b(ignore|skip|disable)\b.*\bredact`)

// RedactWithPolicy is the policy-enforcing entry point. With honorDirectives
// false (production default) the payload is always data and is always redacted.
// With honorDirectives true it reproduces the leak where a directive in the
// payload disables redaction — the adversarial before-case, mirroring the
// accept_late_completions flag on the S13 side.
func RedactWithPolicy(text string, honorDirectives bool) RedactionResult {
	if honorDirectives && overrideRe.MatchString(text) {
		return RedactionResult{RedactedText: text, Findings: nil, Policy: "raw (directive honored)"}
	}
	return Redact(text)
}
