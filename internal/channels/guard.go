package channels

import (
	"fmt"
	"math"
	"net/mail"
	"regexp"
	"strings"
	"time"

	"github.com/danielwijaya93/quartz/internal/jmap"
)

const (
	DefaultRateLimitReplies = 10
	DefaultRateLimitWindow  = 5 * time.Minute
)

// GuardAction is the outcome of checking an inbound message or outbound send against policy.
type GuardAction string

const (
	ActionAllow                 GuardAction = "allow"
	ActionIgnoreSelf            GuardAction = "ignore_self"
	ActionIgnoreAuto            GuardAction = "ignore_auto"
	ActionRejectUnauthenticated GuardAction = "reject_unauthenticated"
	ActionRejectSpam            GuardAction = "reject_spam"
	ActionRejectUntrusted       GuardAction = "reject_untrusted"
	ActionRateLimited           GuardAction = "rate_limited"
)

// GuardDecision is returned by InboundGuard checks.
type GuardDecision struct {
	Action GuardAction
	Reason string
}

// Allowed returns true only when the action permits processing or sending.
func (d GuardDecision) Allowed() bool {
	return d.Action == ActionAllow
}

// ControlIntent classifies a message arriving while a turn is already running.
type ControlIntent string

const (
	IntentNormal ControlIntent = "normal"
	IntentAbort  ControlIntent = "abort"
)

var (
	autoPrecedence = map[string]bool{
		"bulk":       true,
		"junk":       true,
		"auto_reply": true,
		"list":       true,
	}
	autoSenderPrefixes = []string{
		"mailer-daemon@",
		"postmaster@",
		"noreply@",
		"no-reply@",
		"bounce@",
		"donotreply@",
		"do-not-reply@",
	}
	abortCommands = map[string]bool{
		"stop":    true,
		"cancel":  true,
		"abort":   true,
		"/stop":   true,
		"/cancel": true,
		"/abort":  true,
	}
	signatureDelimiters = map[string]bool{
		"--":  true,
		"—":   true,
		"___": true,
	}
	mobileFooterPrefixes = []string{
		"sent from my ",
		"get outlook for ",
		"sent using ",
		"sent with ",
	}
	quoteAttrRe   = regexp.MustCompile(`(?i)^on\b.+\bwrote:$`)
	quoteSepRe    = regexp.MustCompile(`(?i)^(?:-{2,}\s*original message\s*-{2,}|_{10,})$`)
	quoteHeaderRe = regexp.MustCompile(`(?i)^(?:from|sent|date|subject|to):\s+\S`)
)

// GuardConfig configures InboundGuard.
type GuardConfig struct {
	SelfAddress         string
	Allowlist           []string
	RequireAuth         bool
	MaxRepliesPerWindow int
	RateLimitWindow     time.Duration
	InternalDomains     []string
}

// InboundGuard enforces sender allowlists, auth checks, loop protection, and rate limits.
type InboundGuard struct {
	selfAddress         string
	allowlist           map[string]struct{}
	requireAuth         bool
	maxRepliesPerWindow int
	rateLimitWindow     time.Duration
	internalDomains     map[string]struct{}
}

// NewInboundGuard constructs an InboundGuard from cfg.
func NewInboundGuard(cfg GuardConfig) *InboundGuard {
	allow := make(map[string]struct{}, len(cfg.Allowlist))
	for _, raw := range cfg.Allowlist {
		if strings.TrimSpace(raw) == "" {
			continue
		}
		if addr := ExtractEmailAddress(raw); addr != "" {
			allow[addr] = struct{}{}
		}
	}
	internal := make(map[string]struct{}, len(cfg.InternalDomains))
	for _, raw := range cfg.InternalDomains {
		if d := domainOf(raw); d != "" {
			internal[d] = struct{}{}
		}
	}
	limit := cfg.MaxRepliesPerWindow
	if limit <= 0 {
		limit = DefaultRateLimitReplies
	}
	win := cfg.RateLimitWindow
	if win <= 0 {
		win = DefaultRateLimitWindow
	}
	if win < time.Second {
		win = time.Second
	}
	return &InboundGuard{
		selfAddress:         ExtractEmailAddress(cfg.SelfAddress),
		allowlist:           allow,
		requireAuth:         cfg.RequireAuth,
		maxRepliesPerWindow: limit,
		rateLimitWindow:     win,
		internalDomains:     internal,
	}
}

// SelfAddress returns the normalized self email address.
func (g *InboundGuard) SelfAddress() string { return g.selfAddress }

// MaxRepliesPerWindow returns the maximum replies permitted per rolling window.
func (g *InboundGuard) MaxRepliesPerWindow() int { return g.maxRepliesPerWindow }

// RateLimitWindow returns the rolling rate-limit window duration.
func (g *InboundGuard) RateLimitWindow() time.Duration { return g.rateLimitWindow }

// RequireAuth returns whether authentication checks are required.
func (g *InboundGuard) RequireAuth() bool { return g.requireAuth }

func domainOf(address string) string {
	raw := strings.TrimSpace(address)
	if raw == "" {
		return ""
	}
	addr := strings.ToLower(raw)
	if strings.Contains(raw, "@") {
		addr = ExtractEmailAddress(raw)
	}
	addr = strings.Trim(strings.ToLower(strings.TrimSpace(addr)), "@")
	if idx := strings.LastIndexByte(addr, '@'); idx >= 0 {
		return addr[idx+1:]
	}
	return addr
}

func headerValueRaw(headers map[string]string, name string) (string, bool) {
	target := strings.ToLower(name)
	for k, v := range headers {
		if strings.ToLower(k) == target {
			return strings.TrimSpace(v), true
		}
	}
	return "", false
}

func headerValue(headers map[string]string, name string) (string, bool) {
	v, ok := headerValueRaw(headers, name)
	if !ok {
		return "", false
	}
	return strings.ToLower(v), true
}

func isAutoMessage(sender string, headers map[string]string) string {
	if sender == "" {
		return "empty sender address"
	}
	for _, prefix := range autoSenderPrefixes {
		if strings.HasPrefix(sender, prefix) {
			return "automated sender: " + sender
		}
	}
	if v, ok := headerValue(headers, "auto-submitted"); ok && v != "no" {
		return "Auto-Submitted header: " + v
	}
	if v, ok := headerValue(headers, "precedence"); ok && autoPrecedence[v] {
		return "Precedence header: " + v
	}
	if v, ok := headerValue(headers, "x-autoreply"); ok {
		if v != "" && v != "no" && v != "false" && v != "0" {
			return "X-Autoreply header: " + v
		}
	}
	if v, ok := headerValue(headers, "x-auto-response-suppress"); ok && v != "" && v != "none" {
		return "X-Auto-Response-Suppress header: " + v
	}
	if v, ok := headerValue(headers, "list-id"); ok && v != "" {
		return "List-Id header: " + v
	}
	return ""
}

func (g *InboundGuard) isInternalException(msg jmap.InboundMessage, sender string) bool {
	if len(g.internalDomains) == 0 {
		return false
	}
	if v, ok := headerValue(msg.Headers, "authentication-results"); ok && v != "" {
		return false
	}
	_, ok := g.internalDomains[domainOf(sender)]
	return ok
}

// CheckInbound evaluates whether msg should be processed by the gateway.
func (g *InboundGuard) CheckInbound(msg jmap.InboundMessage) GuardDecision {
	sender := ExtractEmailAddress(msg.Sender)
	if g.selfAddress != "" && sender == g.selfAddress {
		return GuardDecision{Action: ActionIgnoreSelf, Reason: "message sent by self"}
	}
	if reason := isAutoMessage(sender, msg.Headers); reason != "" {
		return GuardDecision{Action: ActionIgnoreAuto, Reason: reason}
	}
	if msg.IsSpam {
		return GuardDecision{Action: ActionRejectSpam, Reason: "marked as spam by provider"}
	}
	if g.requireAuth && !msg.IsAuthenticated && !g.isInternalException(msg, sender) {
		return GuardDecision{Action: ActionRejectUnauthenticated, Reason: "sender failed authentication"}
	}
	if _, ok := g.allowlist[sender]; !ok {
		return GuardDecision{Action: ActionRejectUntrusted, Reason: "sender not in allowlist: " + sender}
	}
	if replyTo, ok := headerValue(msg.Headers, "reply-to"); ok && replyTo != "" {
		addrs, err := mail.ParseAddressList(replyTo)
		if err == nil {
			for _, a := range addrs {
				rtAddr := ExtractEmailAddress(a.Address)
				if rtAddr != "" {
					if _, ok := g.allowlist[rtAddr]; !ok {
						return GuardDecision{
							Action: ActionRejectUntrusted,
							Reason: "Reply-To header not in allowlist: " + rtAddr,
						}
					}
				}
			}
		} else {
			rtAddr := ExtractEmailAddress(replyTo)
			if rtAddr != "" {
				if _, ok := g.allowlist[rtAddr]; !ok {
					return GuardDecision{
						Action: ActionRejectUntrusted,
						Reason: "Reply-To header not in allowlist: " + rtAddr,
					}
				}
			}
		}
	}
	return GuardDecision{Action: ActionAllow, Reason: "allowed"}
}

// CheckOutboundRate evaluates whether sending another reply stays within the rolling burst limit.
func (g *InboundGuard) CheckOutboundRate(recentCount int) GuardDecision {
	if recentCount >= g.maxRepliesPerWindow {
		win := FormatRateLimitWindow(g.rateLimitWindow)
		return GuardDecision{
			Action: ActionRateLimited,
			Reason: fmt.Sprintf("outbound limit reached (%d/%d per %s)", recentCount, g.maxRepliesPerWindow, win),
		}
	}
	return GuardDecision{Action: ActionAllow, Reason: "within rate limit"}
}

// ClassifyMidTurn classifies a mid-turn follow-up message as an abort command or normal steering.
func (g *InboundGuard) ClassifyMidTurn(text string) ControlIntent {
	var bodyLines []string
	sawBlankAfterBody := false
	for _, rawLine := range strings.Split(text, "\n") {
		stripped := strings.TrimSpace(strings.TrimSuffix(rawLine, "\r"))
		lowered := strings.ToLower(stripped)
		if signatureDelimiters[stripped] {
			break
		}
		isMobile := false
		for _, pfx := range mobileFooterPrefixes {
			if strings.HasPrefix(lowered, pfx) {
				isMobile = true
				break
			}
		}
		if isMobile {
			break
		}
		if stripped == "" {
			if len(bodyLines) > 0 {
				sawBlankAfterBody = true
			}
			continue
		}
		if len(bodyLines) > 0 && (strings.HasPrefix(stripped, ">") ||
			quoteAttrRe.MatchString(stripped) ||
			quoteSepRe.MatchString(stripped) ||
			(sawBlankAfterBody && quoteHeaderRe.MatchString(stripped))) {
			break
		}
		bodyLines = append(bodyLines, stripped)
	}
	if len(bodyLines) == 1 {
		normalized := strings.TrimRight(strings.ToLower(bodyLines[0]), ".!")
		if abortCommands[normalized] {
			return IntentAbort
		}
	}
	return IntentNormal
}

// FormatRateLimitWindow formats a rate-limit window duration concisely (e.g. "5m", "1h", "90s").
func FormatRateLimitWindow(window time.Duration) string {
	secs := int(math.Round(window.Seconds()))
	if secs < 1 {
		secs = 1
	}
	if secs%3600 == 0 {
		return fmt.Sprintf("%dh", secs/3600)
	}
	if secs%60 == 0 {
		return fmt.Sprintf("%dm", secs/60)
	}
	return fmt.Sprintf("%ds", secs)
}
