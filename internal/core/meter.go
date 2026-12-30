package core

import (
	"fmt"
	"strconv"
	"strings"
)

// MeterPrefix identifies a harness-generated per-step status footer.
const MeterPrefix = "[harness] "

// FormatMeter formats the one-line model-facing status footer appended after
// each tool-calling step, matching Python Quartz's quartz.core.meter.format_meter.
func FormatMeter(step, contextTokens, maxContextTokens, totalIn, totalCached, totalOut int, totalCostUSD float64) string {
	if step < 1 {
		step = 1
	}
	if contextTokens < 0 {
		contextTokens = 0
	}
	if totalIn < 0 {
		totalIn = 0
	}
	if totalCached < 0 {
		totalCached = 0
	}
	if totalOut < 0 {
		totalOut = 0
	}

	parts := []string{fmt.Sprintf("%sstep %d", MeterPrefix, step)}
	if maxContextTokens > 0 {
		parts = append(parts, fmt.Sprintf("context %s / %s tokens", formatCommaInt(contextTokens), formatCommaInt(maxContextTokens)))
	} else {
		parts = append(parts, fmt.Sprintf("context %s tokens", formatCommaInt(contextTokens)))
	}
	parts = append(parts, fmt.Sprintf(
		"total in %s (cached %s) out %s",
		formatCommaInt(totalIn),
		formatCommaInt(totalCached),
		formatCommaInt(totalOut),
	))
	if totalCostUSD > 0 {
		parts = append(parts, formatMeterCostUSD(totalCostUSD))
	}
	return strings.Join(parts, " | ")
}

func formatCommaInt(n int) string {
	if n < 0 {
		return "-" + formatCommaInt(-n)
	}
	s := strconv.Itoa(n)
	if len(s) <= 3 {
		return s
	}
	var b strings.Builder
	rem := len(s) % 3
	if rem > 0 {
		b.WriteString(s[:rem])
		if len(s) > rem {
			b.WriteByte(',')
		}
	}
	for i := rem; i < len(s); i += 3 {
		if i > rem {
			b.WriteByte(',')
		}
		b.WriteString(s[i : i+3])
	}
	return b.String()
}

func formatMeterCostUSD(cost float64) string {
	if cost < 0.01 {
		return fmt.Sprintf("$%.4f", cost)
	}
	return fmt.Sprintf("$%.2f", cost)
}
