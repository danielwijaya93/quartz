package jmap

import (
	"fmt"
	"html"
	"net/url"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"
)

var (
	replyPrefixRe  = regexp.MustCompile(`(?i)^\s*re\s*:`)
	authFailRe     = regexp.MustCompile(`(?i)\b(?:spf|dkim|dmarc)\s*=\s*(?:fail|softfail)\b`)
	authPassRe     = regexp.MustCompile(`(?i)\b(?:spf|dkim|dmarc)\s*=\s*pass\b`)
	rfc6570QueryR  = regexp.MustCompile(`\{([?&])([^}]+)\}`)
	autoPrecedence = map[string]bool{
		"bulk":       true,
		"junk":       true,
		"auto_reply": true,
		"list":       true,
	}
)

var emailGetProperties = []string{
	"id", "blobId", "threadId", "mailboxIds", "keywords", "size",
	"receivedAt", "sentAt", "messageId", "inReplyTo", "references",
	"from", "replyTo", "to", "cc", "subject", "preview", "headers",
	"textBody", "htmlBody", "bodyValues", "attachments",
}

var parentGetProperties = []string{
	"id", "messageId", "references", "subject", "from", "replyTo",
}

var lightweightHeaderProperties = []string{
	"id", "mailboxIds", "keywords", "threadId", "from",
}

func resolveSessionURL(serverURL string) (string, error) {
	cleaned := strings.TrimSpace(serverURL)
	if cleaned == "" {
		return "", fmt.Errorf("JMAP server_url must not be empty")
	}
	parsed, err := url.Parse(cleaned)
	if err != nil || parsed.Scheme == "" || parsed.Host == "" {
		return "", fmt.Errorf("invalid JMAP server_url: %q", serverURL)
	}
	if parsed.Path == "" || parsed.Path == "/" {
		u := url.URL{
			Scheme: parsed.Scheme,
			Host:   parsed.Host,
			Path:   "/.well-known/jmap",
		}
		return u.String(), nil
	}
	return strings.TrimRight(cleaned, "/"), nil
}

func defaultPortForScheme(scheme string) string {
	switch strings.ToLower(scheme) {
	case "https":
		return "443"
	case "http":
		return "80"
	default:
		return ""
	}
}

func isSameOrigin(urlA, urlB string) bool {
	a, errA := url.Parse(urlA)
	b, errB := url.Parse(urlB)
	if errA != nil || errB != nil {
		return false
	}
	sa, sb := strings.ToLower(a.Scheme), strings.ToLower(b.Scheme)
	pa, pb := a.Port(), b.Port()
	if pa == "" {
		pa = defaultPortForScheme(sa)
	}
	if pb == "" {
		pb = defaultPortForScheme(sb)
	}
	return sa == sb && strings.ToLower(a.Hostname()) == strings.ToLower(b.Hostname()) && pa == pb
}

func resolveRedirectURL(currentURL, location string) (string, error) {
	base, err := url.Parse(currentURL)
	if err != nil {
		return "", err
	}
	ref, err := url.Parse(location)
	if err != nil {
		return "", err
	}
	next := base.ResolveReference(ref)
	scheme := strings.ToLower(next.Scheme)
	if scheme != "http" && scheme != "https" {
		return "", fmt.Errorf("unsupported redirect scheme in JMAP redirect URL: %q", next.String())
	}
	return next.String(), nil
}

func resolveSessionFieldURL(baseURL string, rawValue any) string {
	value := strings.TrimSpace(asString(rawValue))
	if value == "" {
		return ""
	}
	base, err := url.Parse(baseURL)
	if err != nil {
		return value
	}
	ref, err := url.Parse(value)
	if err != nil {
		return value
	}
	resolved := base.ResolveReference(ref).String()
	// Restore RFC 6570 template braces percent-encoded by url.URL.String().
	r := strings.NewReplacer("%7B", "{", "%7b", "{", "%7D", "}", "%7d", "}")
	return r.Replace(resolved)
}

func expandURLTemplate(tmpl string, vars map[string]string) string {
	result := rfc6570QueryR.ReplaceAllStringFunc(tmpl, func(match string) string {
		sub := rfc6570QueryR.FindStringSubmatch(match)
		if len(sub) != 3 {
			return match
		}
		op := sub[1]
		rawNames := strings.Split(sub[2], ",")
		q := url.Values{}
		var parts []string
		for _, n := range rawNames {
			name := strings.TrimSpace(n)
			if name == "" {
				continue
			}
			if val, ok := vars[name]; ok {
				parts = append(parts, url.QueryEscape(name)+"="+url.QueryEscape(val))
				_ = q
			}
		}
		if len(parts) == 0 {
			return ""
		}
		return op + strings.Join(parts, "&")
	})
	for k, v := range vars {
		result = strings.ReplaceAll(result, "{"+k+"}", v)
	}
	return result
}

func buildEventSourceURL(tmpl string, pingS int) string {
	expanded := expandURLTemplate(tmpl, map[string]string{
		"types":      "Email",
		"closeafter": "no",
		"ping":       strconv.Itoa(pingS),
	})
	parsed, err := url.Parse(expanded)
	if err != nil {
		return expanded
	}
	q := parsed.Query()
	changed := false
	defaults := [][2]string{
		{"types", "Email"},
		{"closeafter", "no"},
		{"ping", strconv.Itoa(pingS)},
	}
	for _, kv := range defaults {
		if !q.Has(kv[0]) {
			q.Set(kv[0], kv[1])
			changed = true
		}
	}
	if !changed {
		return expanded
	}
	parsed.RawQuery = q.Encode()
	return parsed.String()
}

func stripAngleBrackets(msgID string) string {
	cleaned := strings.TrimSpace(msgID)
	if strings.HasPrefix(cleaned, "<") && strings.HasSuffix(cleaned, ">") && len(cleaned) >= 2 {
		return strings.TrimSpace(cleaned[1 : len(cleaned)-1])
	}
	return cleaned
}

func formatHeaderMsgID(msgID string) string {
	bare := stripAngleBrackets(msgID)
	if bare == "" {
		return ""
	}
	return "<" + bare + ">"
}

func extractIDList(value any) []string {
	switch v := value.(type) {
	case string:
		bare := stripAngleBrackets(v)
		if bare != "" {
			return []string{bare}
		}
	case []any:
		var items []string
		for _, entry := range v {
			if s, ok := entry.(string); ok {
				if bare := stripAngleBrackets(s); bare != "" {
					items = append(items, bare)
				}
			}
		}
		return items
	}
	return nil
}

func extractFirstAddress(rawList any) (string, *string) {
	list, ok := rawList.([]any)
	if !ok || len(list) == 0 {
		return "", nil
	}
	first, ok := list[0].(map[string]any)
	if !ok {
		return "", nil
	}
	email := strings.ToLower(strings.TrimSpace(asString(first["email"])))
	rawName := strings.TrimSpace(asString(first["name"]))
	if rawName == "" {
		return email, nil
	}
	return email, &rawName
}

func collectBodyPartText(parts any, bodyValues map[string]any) string {
	list, ok := parts.([]any)
	if !ok {
		return ""
	}
	var chunks []string
	for _, entry := range list {
		part, ok := entry.(map[string]any)
		if !ok {
			continue
		}
		partID := asString(part["partId"])
		if partID == "" {
			continue
		}
		bv, ok := bodyValues[partID].(map[string]any)
		if !ok {
			continue
		}
		if val, ok := bv["value"].(string); ok && val != "" {
			chunks = append(chunks, val)
		}
	}
	return strings.Join(chunks, "\n")
}

func mergeJmapHeader(headers map[string]string, name, value string) {
	existing, exists := headers[name]
	if !exists {
		headers[name] = value
		return
	}
	switch name {
	case "authentication-results":
		if value != "" {
			if existing != "" {
				headers[name] = existing + "\n" + value
			} else {
				headers[name] = value
			}
		}
	case "auto-submitted":
		el, vl := strings.ToLower(existing), strings.ToLower(value)
		if (el == "" || el == "no") && (vl != "" && vl != "no") {
			headers[name] = value
		}
	case "x-autoreply":
		el, vl := strings.ToLower(existing), strings.ToLower(value)
		isFalse := func(s string) bool { return s == "" || s == "no" || s == "false" || s == "0" }
		if isFalse(el) && !isFalse(vl) {
			headers[name] = value
		}
	case "x-auto-response-suppress":
		el, vl := strings.ToLower(existing), strings.ToLower(value)
		if (el == "" || el == "none") && (vl != "" && vl != "none") {
			headers[name] = value
		}
	case "precedence":
		if !autoPrecedence[strings.ToLower(existing)] && autoPrecedence[strings.ToLower(value)] {
			headers[name] = value
		}
	case "list-id":
		if existing == "" && value != "" {
			headers[name] = value
		}
	case "reply-to":
		if value != "" && !strings.Contains(strings.ToLower(existing), strings.ToLower(value)) {
			if existing != "" {
				headers[name] = existing + ", " + value
			} else {
				headers[name] = value
			}
		}
	default:
		headers[name] = value
	}
}

func extractJmapHeaders(raw map[string]any) map[string]string {
	headers := make(map[string]string)
	switch rh := raw["headers"].(type) {
	case []any:
		for _, item := range rh {
			entry, ok := item.(map[string]any)
			if !ok {
				continue
			}
			name := strings.ToLower(strings.TrimSpace(asString(entry["name"])))
			if name == "" {
				continue
			}
			value := strings.TrimSpace(asString(entry["value"]))
			mergeJmapHeader(headers, name, value)
		}
	case map[string]any:
		for k, v := range rh {
			headers[strings.ToLower(k)] = strings.TrimSpace(asString(v))
		}
	}

	if _, ok := headers["message-id"]; !ok {
		if msgIDs := extractIDList(raw["messageId"]); len(msgIDs) > 0 {
			headers["message-id"] = formatHeaderMsgID(msgIDs[0])
		}
	}
	if _, ok := headers["in-reply-to"]; !ok {
		if ids := extractIDList(raw["inReplyTo"]); len(ids) > 0 {
			formatted := make([]string, len(ids))
			for i, id := range ids {
				formatted[i] = formatHeaderMsgID(id)
			}
			headers["in-reply-to"] = strings.Join(formatted, " ")
		}
	}
	if _, ok := headers["references"]; !ok {
		if ids := extractIDList(raw["references"]); len(ids) > 0 {
			formatted := make([]string, len(ids))
			for i, id := range ids {
				formatted[i] = formatHeaderMsgID(id)
			}
			headers["references"] = strings.Join(formatted, " ")
		}
	}
	if _, ok := headers["reply-to"]; !ok {
		if list, ok := raw["replyTo"].([]any); ok {
			var addrs []string
			for _, item := range list {
				if m, ok := item.(map[string]any); ok {
					if e := strings.ToLower(strings.TrimSpace(asString(m["email"]))); e != "" {
						addrs = append(addrs, e)
					}
				}
			}
			if deduped := dedupeStrings(addrs); len(deduped) > 0 {
				headers["reply-to"] = strings.Join(deduped, ", ")
			}
		}
	}
	return headers
}

func checkIsAuthenticated(headers map[string]string) bool {
	authResults := headers["authentication-results"]
	if authResults == "" {
		return false
	}
	if authFailRe.MatchString(authResults) {
		return false
	}
	firstInstance := authResults
	if idx := strings.IndexByte(authResults, '\n'); idx >= 0 {
		firstInstance = authResults[:idx]
	}
	return authPassRe.MatchString(firstInstance)
}

func extractJmapAttachments(raw map[string]any) []InboundAttachment {
	rawAtts, ok := raw["attachments"].([]any)
	if !ok {
		return nil
	}
	items := make([]InboundAttachment, 0, len(rawAtts))
	for _, entry := range rawAtts {
		att, ok := entry.(map[string]any)
		if !ok {
			continue
		}
		blobID := strings.TrimSpace(asString(att["blobId"]))
		if blobID == "" {
			continue
		}
		filename := asString(att["name"])
		if filename == "" {
			filename = "attachment"
		}
		contentType := asString(att["type"])
		if contentType == "" {
			contentType = "application/octet-stream"
		}
		var size *int64
		if f, ok := att["size"].(float64); ok {
			v := int64(f)
			size = &v
		}
		items = append(items, InboundAttachment{
			AttachmentID: blobID,
			Filename:     filename,
			ContentType:  contentType,
			Size:         size,
		})
	}
	return items
}

func extractKeywords(raw map[string]any) []string {
	kw, ok := raw["keywords"].(map[string]any)
	if !ok {
		return nil
	}
	var out []string
	for k, v := range kw {
		if truthy(v) {
			out = append(out, k)
		}
	}
	sort.Strings(out)
	return out
}

func isSpamEmail(raw map[string]any, keywords []string, junkMailboxIDs map[string]bool) bool {
	for _, k := range keywords {
		if strings.ToLower(k) == "$junk" {
			return true
		}
	}
	if len(junkMailboxIDs) > 0 {
		if mbIDs, ok := raw["mailboxIds"].(map[string]any); ok {
			for id, present := range mbIDs {
				if truthy(present) && junkMailboxIDs[id] {
					return true
				}
			}
		}
	}
	return false
}

func extractThreadMeta(raw map[string]any) threadMeta {
	replyEmail, _ := extractFirstAddress(raw["replyTo"])
	if replyEmail == "" {
		replyEmail, _ = extractFirstAddress(raw["from"])
	}
	return threadMeta{
		messageIDs:   extractIDList(raw["messageId"]),
		references:   extractIDList(raw["references"]),
		subject:      asString(raw["subject"]),
		replyAddress: replyEmail,
	}
}

// ParseEmail normalizes a JMAP Email object (RFC 8621) into an InboundMessage.
func ParseEmail(raw map[string]any, channel string, junkMailboxIDs map[string]bool) InboundMessage {
	if channel == "" {
		channel = "email"
	}
	messageID := asString(raw["id"])
	threadID := asString(raw["threadId"])
	if threadID == "" {
		threadID = messageID
	}
	sender, senderName := extractFirstAddress(raw["from"])
	subject := asString(raw["subject"])
	timestamp := asString(raw["receivedAt"])
	if timestamp == "" {
		timestamp = asString(raw["sentAt"])
	}

	bodyValues, _ := raw["bodyValues"].(map[string]any)
	plain := collectBodyPartText(raw["textBody"], bodyValues)
	htmlText := collectBodyPartText(raw["htmlBody"], bodyValues)

	var rawText, text string
	switch {
	case strings.TrimSpace(plain) != "":
		rawText = plain
		text = StripQuotedReply(plain)
	case strings.TrimSpace(htmlText) != "":
		rawText = StripHTML(htmlText)
		text = StripQuotedReply(rawText)
	default:
		preview := asString(raw["preview"])
		rawText = preview
		text = preview
	}

	keywords := extractKeywords(raw)
	headers := extractJmapHeaders(raw)
	atts := extractJmapAttachments(raw)
	if atts == nil {
		atts = []InboundAttachment{}
	}
	if keywords == nil {
		keywords = []string{}
	}
	return InboundMessage{
		Channel:         channel,
		ThreadID:        threadID,
		MessageID:       messageID,
		Sender:          sender,
		SenderName:      senderName,
		Subject:         subject,
		Text:            text,
		RawText:         rawText,
		Timestamp:       timestamp,
		Labels:          keywords,
		Headers:         headers,
		Attachments:     atts,
		IsAuthenticated: checkIsAuthenticated(headers),
		IsSpam:          isSpamEmail(raw, keywords, junkMailboxIDs),
	}
}

func findMethodResponse(payload map[string]any, callID string) (string, map[string]any, error) {
	responses, ok := payload["methodResponses"].([]any)
	if !ok {
		return "", nil, fmt.Errorf("invalid JMAP response: missing methodResponses")
	}
	for _, entry := range responses {
		arr, ok := entry.([]any)
		if !ok || len(arr) < 3 {
			continue
		}
		respID, ok := arr[2].(string)
		if !ok || respID != callID {
			continue
		}
		name := asString(arr[0])
		body, ok := arr[1].(map[string]any)
		if !ok {
			return "", nil, fmt.Errorf("invalid JMAP response body for call %s", callID)
		}
		return name, body, nil
	}
	return "", nil, fmt.Errorf("JMAP response missing call id %q", callID)
}

func findOptionalMethodResponse(payload map[string]any, callID string) (string, map[string]any, bool) {
	responses, ok := payload["methodResponses"].([]any)
	if !ok {
		return "", nil, false
	}
	for _, entry := range responses {
		arr, ok := entry.([]any)
		if !ok || len(arr) < 3 {
			continue
		}
		if asString(arr[2]) == callID {
			if body, ok := arr[1].(map[string]any); ok {
				return asString(arr[0]), body, true
			}
		}
	}
	return "", nil, false
}

func extractMailboxes(rawList any) (map[string]string, []string) {
	byRole := make(map[string]string)
	junkSet := make(map[string]bool)
	list, ok := rawList.([]any)
	if !ok {
		return byRole, nil
	}
	for _, entry := range list {
		mb, ok := entry.(map[string]any)
		if !ok {
			continue
		}
		mbID := strings.TrimSpace(asString(mb["id"]))
		if mbID == "" {
			continue
		}
		role := strings.ToLower(strings.TrimSpace(asString(mb["role"])))
		name := strings.ToLower(strings.TrimSpace(asString(mb["name"])))
		if role != "" {
			if _, exists := byRole[role]; !exists {
				byRole[role] = mbID
			}
		}
		if role == "junk" || name == "junk" || name == "spam" {
			junkSet[mbID] = true
		}
	}
	junk := make([]string, 0, len(junkSet))
	for id := range junkSet {
		junk = append(junk, id)
	}
	sort.Strings(junk)
	return byRole, junk
}

func chooseIdentity(rawList any, preferredEmail string) (*string, *string) {
	list, ok := rawList.([]any)
	if !ok {
		return nil, nil
	}
	preferred := ""
	if strings.TrimSpace(preferredEmail) != "" {
		preferred = ExtractEmailAddress(preferredEmail)
	}
	var fallbackID, fallbackEmail *string
	for _, entry := range list {
		ident, ok := entry.(map[string]any)
		if !ok {
			continue
		}
		identID := strings.TrimSpace(asString(ident["id"]))
		if identID == "" {
			continue
		}
		rawEmail := strings.TrimSpace(asString(ident["email"]))
		var emailPtr *string
		normEmail := ""
		if rawEmail != "" {
			normEmail = ExtractEmailAddress(rawEmail)
			if normEmail != "" {
				e := normEmail
				emailPtr = &e
			}
		}
		idCopy := identID
		if fallbackID == nil {
			fallbackID = &idCopy
			fallbackEmail = emailPtr
		}
		if preferred != "" && normEmail == preferred {
			return &idCopy, emailPtr
		}
	}
	return fallbackID, fallbackEmail
}

func buildThreadingHeaders(inReplyTo *string, parent *threadMeta) ([]string, []string) {
	if inReplyTo == nil || *inReplyTo == "" {
		return nil, nil
	}
	if parent != nil && len(parent.messageIDs) > 0 {
		inReplyIDs := slices.Clone(parent.messageIDs)
		var refs []string
		for _, mid := range parent.references {
			if mid != "" && !slices.Contains(refs, mid) {
				refs = append(refs, mid)
			}
		}
		for _, mid := range parent.messageIDs {
			if mid != "" && !slices.Contains(refs, mid) {
				refs = append(refs, mid)
			}
		}
		if len(refs) > maxReferencesLen {
			trimmed := make([]string, 0, maxReferencesLen)
			trimmed = append(trimmed, refs[0])
			trimmed = append(trimmed, refs[len(refs)-(maxReferencesLen-1):]...)
			refs = trimmed
		}
		return inReplyIDs, refs
	}
	if strings.Contains(*inReplyTo, "@") {
		bare := stripAngleBrackets(*inReplyTo)
		if bare != "" {
			return []string{bare}, []string{bare}
		}
	}
	return nil, nil
}

func formatReplySubject(replySubject *string, parent *threadMeta, isReply bool) string {
	subject := ""
	if replySubject != nil {
		subject = strings.TrimSpace(*replySubject)
	}
	if subject == "" && parent != nil {
		subject = strings.TrimSpace(parent.subject)
	}
	if subject == "" {
		return "Quartz update"
	}
	if isReply && !replyPrefixRe.MatchString(subject) {
		return "Re: " + subject
	}
	return subject
}

func applySkippedNotes(text string, htmlBody *string, skippedNotes []string, hasAttachments bool) (string, *string) {
	if len(skippedNotes) > 0 {
		noteBlock := strings.Join(skippedNotes, "\n")
		if text != "" {
			text = text + "\n\n" + noteBlock
		} else {
			text = noteBlock
		}
		if htmlBody != nil {
			escaped := make([]string, len(skippedNotes))
			for i, n := range skippedNotes {
				escaped[i] = html.EscapeString(n)
			}
			updated := *htmlBody + "<p>" + strings.Join(escaped, "<br>") + "</p>"
			htmlBody = &updated
		}
	}
	if strings.TrimSpace(text) == "" && hasAttachments {
		text = "(See attached file(s).)"
	}
	return text, htmlBody
}

func emailSortKey(raw map[string]any) string {
	if s := asString(raw["receivedAt"]); s != "" {
		return s
	}
	return asString(raw["sentAt"])
}

func dedupeStrings(items []string) []string {
	seen := make(map[string]bool, len(items))
	out := make([]string, 0, len(items))
	for _, item := range items {
		if item != "" && !seen[item] {
			seen[item] = true
			out = append(out, item)
		}
	}
	return out
}

func asString(v any) string {
	if s, ok := v.(string); ok {
		return s
	}
	return ""
}

func truthy(v any) bool {
	switch x := v.(type) {
	case bool:
		return x
	case string:
		return x != ""
	case float64:
		return x != 0
	case map[string]any:
		return len(x) > 0
	case []any:
		return len(x) > 0
	case nil:
		return false
	default:
		return true
	}
}
