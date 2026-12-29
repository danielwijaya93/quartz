// Package ops implements operational diagnostics (doctor), systemd unit
// generation, and CLI handlers for Quartz channels and sudo services.
package ops

import (
	"fmt"
	"io"
)

// CheckStatus represents the outcome of a single diagnostic check.
type CheckStatus string

const (
	StatusPass CheckStatus = "pass"
	StatusWarn CheckStatus = "warn"
	StatusFail CheckStatus = "fail"
	StatusSkip CheckStatus = "skip"
)

func (s CheckStatus) badge() string {
	switch s {
	case StatusPass:
		return "[PASS]"
	case StatusWarn:
		return "[WARN]"
	case StatusFail:
		return "[FAIL]"
	case StatusSkip:
		return "[SKIP]"
	default:
		return "[INFO]"
	}
}

// Check is a single diagnostic check result.
type Check struct {
	Name        string      `json:"name"`
	Status      CheckStatus `json:"status"`
	Summary     string      `json:"summary"`
	Remediation string      `json:"remediation,omitempty"`
}

// Report aggregates diagnostic checks for printing and exit-code computation.
type Report struct {
	Title  string  `json:"title"`
	Checks []Check `json:"checks"`
}

// OK returns true iff no check has status fail.
func (r Report) OK() bool {
	for _, c := range r.Checks {
		if c.Status == StatusFail {
			return false
		}
	}
	return true
}

// Add appends a check to the report.
func (r *Report) Add(name string, status CheckStatus, summary, remediation string) {
	r.Checks = append(r.Checks, Check{
		Name:        name,
		Status:      status,
		Summary:     summary,
		Remediation: remediation,
	})
}

// FormatTo formats and writes the report as crisp [PASS]/[WARN]/[FAIL]/[SKIP] text.
func (r Report) FormatTo(out io.Writer) {
	if out == nil {
		return
	}
	fmt.Fprintf(out, "%s\n\n", r.Title)
	var passed, warned, failed, skipped int
	for _, c := range r.Checks {
		switch c.Status {
		case StatusPass:
			passed++
		case StatusWarn:
			warned++
		case StatusFail:
			failed++
		case StatusSkip:
			skipped++
		}
		fmt.Fprintf(out, "%s %s: %s\n", c.Status.badge(), c.Name, c.Summary)
		if c.Remediation != "" {
			fmt.Fprintf(out, "       Fix: %s\n", c.Remediation)
		}
	}
	verdict := "OK"
	if failed > 0 {
		verdict = "FAILED"
	}
	fmt.Fprintf(out, "\nSummary: %s — %d passed, %d warnings, %d failed, %d skipped\n",
		verdict, passed, warned, failed, skipped)
}
