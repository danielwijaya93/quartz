package sudo

import (
	"bytes"
	"crypto/sha256"
	"crypto/tls"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/smtp"
	"os"
	"strings"
	"sync"
	"time"
)

const jmapCacheTTL = 5 * time.Minute

type jmapMeta struct {
	APIURL     string
	AccountID  string
	IdentityID string
	DraftsID   string
	SentID     string
}

type jmapCacheEntry struct {
	expires time.Time
	meta    jmapMeta
}

var (
	jmapCacheMu sync.Mutex
	jmapCache   = make(map[string]jmapCacheEntry)
)

// ClearJMAPCache clears cached JMAP session/identity/mailbox metadata.
func ClearJMAPCache() {
	jmapCacheMu.Lock()
	jmapCache = make(map[string]jmapCacheEntry)
	jmapCacheMu.Unlock()
}

func loadSecret(cfg map[string]any, key, fileKey string) (string, error) {
	if fp, ok := cfg[fileKey].(string); ok && fp != "" {
		b, err := os.ReadFile(fp)
		if err != nil {
			return "", err
		}
		return strings.TrimSpace(string(b)), nil
	}
	v, _ := cfg[key].(string)
	return v, nil
}

func formatWakeupBody(event map[string]any) (string, string) {
	reqID, _ := event["request_id"].(string)
	shortID := reqID
	if len(shortID) > 8 {
		shortID = shortID[:8]
	}
	reason, _ := event["reason"].(string)
	binary, _ := event["binary"].(string)
	u, _ := event["url"].(string)
	expiresIn := 240
	if v, ok := asInt(event["expires_in"]); ok {
		expiresIn = v
	}

	subject := fmt.Sprintf("[quartz-sudo] Approval needed (%s)", shortID)
	body := fmt.Sprintf(
		"A privileged command is waiting for your biometric approval.\n\n"+
			"Approve or Deny:\n%s\n\n"+
			"Summary (verify full command on the link above):\n"+
			"  Request ID: %s\n"+
			"  Binary:     %s\n"+
			"  Reason (agent-supplied, unverified): %s\n"+
			"  Expires in: %ds\n",
		u, reqID, binary, reason, expiresIn,
	)
	return subject, body
}

func asInt(v any) (int, bool) {
	switch x := v.(type) {
	case int:
		return x, true
	case int64:
		return int(x), true
	case float64:
		return int(x), true
	default:
		return 0, false
	}
}

func jmapCacheKey(baseURL, username, password string) string {
	sum := sha256.Sum256([]byte(password))
	return baseURL + "\x00" + username + "\x00" + hex.EncodeToString(sum[:])[:16]
}

var notifierHTTPClient = &http.Client{Timeout: 15 * time.Second}

func discoverJMAPMeta(baseURL, username, authHeader string) (jmapMeta, error) {
	req, err := http.NewRequest(http.MethodGet, baseURL+"/.well-known/jmap", nil)
	if err != nil {
		return jmapMeta{}, err
	}
	req.Header.Set("Authorization", authHeader)
	resp, err := notifierHTTPClient.Do(req)
	if err != nil {
		return jmapMeta{}, err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		return jmapMeta{}, fmt.Errorf("JMAP session lookup HTTP %d", resp.StatusCode)
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 262_144))
	if err != nil {
		return jmapMeta{}, err
	}
	var session struct {
		APIURL          string            `json:"apiUrl"`
		PrimaryAccounts map[string]string `json:"primaryAccounts"`
	}
	if err := json.Unmarshal(raw, &session); err != nil {
		return jmapMeta{}, err
	}
	apiURL := session.APIURL
	if apiURL == "" {
		apiURL = baseURL + "/jmap"
	}
	accountID := session.PrimaryAccounts["urn:ietf:params:jmap:mail"]
	if accountID == "" {
		return jmapMeta{}, fmt.Errorf("JMAP session missing mail primaryAccount")
	}

	lookupBody, _ := json.Marshal(map[string]any{
		"using": []string{
			"urn:ietf:params:jmap:core",
			"urn:ietf:params:jmap:mail",
			"urn:ietf:params:jmap:submission",
		},
		"methodCalls": []any{
			[]any{"Identity/get", map[string]any{"accountId": accountID}, "id0"},
			[]any{"Mailbox/get", map[string]any{"accountId": accountID}, "mb0"},
		},
	})
	lreq, err := http.NewRequest(http.MethodPost, apiURL, bytes.NewReader(lookupBody))
	if err != nil {
		return jmapMeta{}, err
	}
	lreq.Header.Set("Authorization", authHeader)
	lreq.Header.Set("Content-Type", "application/json")
	lresp, err := notifierHTTPClient.Do(lreq)
	if err != nil {
		return jmapMeta{}, err
	}
	defer lresp.Body.Close()
	if lresp.StatusCode >= 400 {
		return jmapMeta{}, fmt.Errorf("JMAP lookup HTTP %d", lresp.StatusCode)
	}
	lraw, err := io.ReadAll(io.LimitReader(lresp.Body, 262_144))
	if err != nil {
		return jmapMeta{}, err
	}
	var lookup struct {
		MethodResponses [][]json.RawMessage `json:"methodResponses"`
	}
	if err := json.Unmarshal(lraw, &lookup); err != nil {
		return jmapMeta{}, err
	}
	if len(lookup.MethodResponses) < 2 {
		return jmapMeta{}, fmt.Errorf("JMAP identity/mailbox lookup failed")
	}
	var name0, name1 string
	_ = json.Unmarshal(lookup.MethodResponses[0][0], &name0)
	_ = json.Unmarshal(lookup.MethodResponses[1][0], &name1)
	if name0 == "error" || name1 == "error" {
		return jmapMeta{}, fmt.Errorf("JMAP identity/mailbox lookup returned error")
	}
	var idRes struct {
		List []struct {
			ID    string `json:"id"`
			Email string `json:"email"`
		} `json:"list"`
	}
	var mbRes struct {
		List []struct {
			ID   string `json:"id"`
			Role string `json:"role"`
		} `json:"list"`
	}
	if err := json.Unmarshal(lookup.MethodResponses[0][1], &idRes); err != nil {
		return jmapMeta{}, err
	}
	if err := json.Unmarshal(lookup.MethodResponses[1][1], &mbRes); err != nil {
		return jmapMeta{}, err
	}
	identityID := ""
	for _, id := range idRes.List {
		if strings.EqualFold(id.Email, username) {
			identityID = id.ID
			break
		}
	}
	if identityID == "" && len(idRes.List) > 0 {
		identityID = idRes.List[0].ID
	}
	sentID, draftsID := "", ""
	for _, mb := range mbRes.List {
		if mb.Role == "sent" {
			sentID = mb.ID
		}
		if mb.Role == "drafts" {
			draftsID = mb.ID
		}
	}
	if draftsID == "" {
		draftsID = sentID
	}
	if identityID == "" || draftsID == "" {
		return jmapMeta{}, fmt.Errorf("could not resolve JMAP identity or drafts/sent mailbox")
	}
	return jmapMeta{
		APIURL:     apiURL,
		AccountID:  accountID,
		IdentityID: identityID,
		DraftsID:   draftsID,
		SentID:     sentID,
	}, nil
}

func getCachedJMAPMeta(baseURL, username, password, authHeader string) (string, jmapMeta, bool, error) {
	key := jmapCacheKey(baseURL, username, password)
	jmapCacheMu.Lock()
	if ent, ok := jmapCache[key]; ok && time.Now().Before(ent.expires) {
		jmapCacheMu.Unlock()
		return key, ent.meta, true, nil
	}
	jmapCacheMu.Unlock()

	meta, err := discoverJMAPMeta(baseURL, username, authHeader)
	if err != nil {
		return key, jmapMeta{}, false, err
	}
	jmapCacheMu.Lock()
	jmapCache[key] = jmapCacheEntry{expires: time.Now().Add(jmapCacheTTL), meta: meta}
	jmapCacheMu.Unlock()
	return key, meta, false, nil
}

func postJMAPSend(meta jmapMeta, username, toAddr, subject, body, authHeader string) error {
	sub := map[string]any{
		"accountId": meta.AccountID,
		"create": map[string]any{
			"sub1": map[string]any{
				"identityId": meta.IdentityID,
				"emailId":    "#draft1",
				"envelope": map[string]any{
					"mailFrom": map[string]any{"email": username},
					"rcptTo":   []map[string]any{{"email": toAddr}},
				},
			},
		},
	}
	if meta.SentID != "" && meta.SentID != meta.DraftsID {
		sub["onSuccessUpdateEmail"] = map[string]any{
			"#sub1": map[string]any{
				"mailboxIds/" + meta.DraftsID: nil,
				"mailboxIds/" + meta.SentID:   true,
			},
		}
	}
	payload, _ := json.Marshal(map[string]any{
		"using": []string{
			"urn:ietf:params:jmap:core",
			"urn:ietf:params:jmap:mail",
			"urn:ietf:params:jmap:submission",
		},
		"methodCalls": []any{
			[]any{
				"Email/set",
				map[string]any{
					"accountId": meta.AccountID,
					"create": map[string]any{
						"draft1": map[string]any{
							"mailboxIds": map[string]any{meta.DraftsID: true},
							"from":       []map[string]any{{"email": username}},
							"to":         []map[string]any{{"email": toAddr}},
							"subject":    subject,
							"bodyValues": map[string]any{"body": map[string]any{"value": body}},
							"textBody":   []map[string]any{{"partId": "body", "type": "text/plain"}},
						},
					},
				},
				"e0",
			},
			[]any{"EmailSubmission/set", sub, "s0"},
		},
	})
	req, err := http.NewRequest(http.MethodPost, meta.APIURL, bytes.NewReader(payload))
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", authHeader)
	req.Header.Set("Content-Type", "application/json")
	resp, err := notifierHTTPClient.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		return fmt.Errorf("JMAP send HTTP %d", resp.StatusCode)
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 262_144))
	if err != nil {
		return err
	}
	var result struct {
		MethodResponses [][]json.RawMessage `json:"methodResponses"`
	}
	if err := json.Unmarshal(raw, &result); err != nil {
		return err
	}
	for _, mr := range result.MethodResponses {
		if len(mr) < 2 {
			continue
		}
		var name string
		_ = json.Unmarshal(mr[0], &name)
		var p map[string]any
		_ = json.Unmarshal(mr[1], &p)
		if name == "error" {
			return fmt.Errorf("JMAP send failed: %s", string(raw))
		}
		if p != nil {
			if nc, ok := p["notCreated"].(map[string]any); ok && len(nc) > 0 {
				return fmt.Errorf("JMAP send failed: %s", string(raw))
			}
		}
	}
	return nil
}

func sendJMAP(cfg map[string]any, subject, body string) error {
	baseURL, _ := cfg["jmap_url"].(string)
	baseURL = strings.TrimRight(baseURL, "/")
	username, _ := cfg["from_addr"].(string)
	toAddr, _ := cfg["to_addr"].(string)
	password, err := loadSecret(cfg, "password", "password_file")
	if err != nil {
		return err
	}
	authHeader := "Basic " + base64.StdEncoding.EncodeToString([]byte(username+":"+password))
	key, meta, fromCache, err := getCachedJMAPMeta(baseURL, username, password, authHeader)
	if err != nil {
		return err
	}
	err = postJMAPSend(meta, username, toAddr, subject, body, authHeader)
	if err == nil {
		return nil
	}
	jmapCacheMu.Lock()
	delete(jmapCache, key)
	jmapCacheMu.Unlock()
	if !fromCache {
		return err
	}
	fresh, derr := discoverJMAPMeta(baseURL, username, authHeader)
	if derr != nil {
		return derr
	}
	jmapCacheMu.Lock()
	jmapCache[key] = jmapCacheEntry{expires: time.Now().Add(jmapCacheTTL), meta: fresh}
	jmapCacheMu.Unlock()
	return postJMAPSend(fresh, username, toAddr, subject, body, authHeader)
}

func sendSMTP(cfg map[string]any, subject, body string) error {
	host, _ := cfg["smtp_host"].(string)
	port := 465
	if v, ok := asInt(cfg["smtp_port"]); ok {
		port = v
	}
	useSSL := port == 465
	if v, ok := cfg["use_ssl"].(bool); ok {
		useSSL = v
	}
	useStartTLS := port == 587
	if v, ok := cfg["use_starttls"].(bool); ok {
		useStartTLS = v
	}
	fromAddr, _ := cfg["from_addr"].(string)
	toAddr, _ := cfg["to_addr"].(string)
	username, _ := cfg["username"].(string)
	if username == "" {
		username = fromAddr
	}
	password, err := loadSecret(cfg, "password", "password_file")
	if err != nil {
		return err
	}

	msg := fmt.Sprintf("From: %s\r\nTo: %s\r\nSubject: %s\r\nMIME-Version: 1.0\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n%s",
		fromAddr, toAddr, subject, body)
	addr := net.JoinHostPort(host, fmt.Sprintf("%d", port))
	dialer := &net.Dialer{Timeout: 15 * time.Second}

	var client *smtp.Client
	if useSSL {
		conn, err := tls.DialWithDialer(dialer, "tcp", addr, &tls.Config{ServerName: host})
		if err != nil {
			return err
		}
		_ = conn.SetDeadline(time.Now().Add(30 * time.Second))
		client, err = smtp.NewClient(conn, host)
		if err != nil {
			_ = conn.Close()
			return err
		}
	} else {
		conn, err := dialer.Dial("tcp", addr)
		if err != nil {
			return err
		}
		_ = conn.SetDeadline(time.Now().Add(30 * time.Second))
		client, err = smtp.NewClient(conn, host)
		if err != nil {
			_ = conn.Close()
			return err
		}
		if useStartTLS {
			if err := client.StartTLS(&tls.Config{ServerName: host}); err != nil {
				_ = client.Close()
				return err
			}
		}
	}
	defer client.Close()

	if password != "" {
		if err := client.Auth(smtp.PlainAuth("", username, password, host)); err != nil {
			return err
		}
	}
	if err := client.Mail(fromAddr); err != nil {
		return err
	}
	if err := client.Rcpt(toAddr); err != nil {
		return err
	}
	w, err := client.Data()
	if err != nil {
		return err
	}
	if _, err := w.Write([]byte(msg)); err != nil {
		_ = w.Close()
		return err
	}
	if err := w.Close(); err != nil {
		return err
	}
	return client.Quit()
}

func sendWebhook(cfg map[string]any, subject, body string, event map[string]any) error {
	u, _ := cfg["webhook_url"].(string)
	payload, _ := json.Marshal(map[string]any{
		"title":   subject,
		"message": body,
		"url":     event["url"],
		"event":   event,
	})
	req, err := http.NewRequest(http.MethodPost, u, bytes.NewReader(payload))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	if hdrs, ok := cfg["headers"].(map[string]any); ok {
		for k, v := range hdrs {
			if s, ok := v.(string); ok {
				req.Header.Set(k, s)
			}
		}
	}
	resp, err := notifierHTTPClient.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		return fmt.Errorf("webhook returned HTTP %d", resp.StatusCode)
	}
	return nil
}

// SendWakeup dispatches an outbound-only wake-up notification according to notifyCfg.
func SendWakeup(notifyCfg, event map[string]any) error {
	kind, _ := notifyCfg["type"].(string)
	kind = strings.ToLower(strings.TrimSpace(kind))
	if kind == "" {
		kind = "none"
	}
	subject, body := formatWakeupBody(event)
	switch kind {
	case "none":
		log.Printf("Wake-up notification (type=none): %s -> %v", subject, event["url"])
		return nil
	case "jmap":
		if err := sendJMAP(notifyCfg, subject, body); err != nil {
			return err
		}
		log.Printf("Sent JMAP wake-up email for %v", event["request_id"])
		return nil
	case "smtp":
		if err := sendSMTP(notifyCfg, subject, body); err != nil {
			return err
		}
		log.Printf("Sent SMTP wake-up email for %v", event["request_id"])
		return nil
	case "webhook":
		if err := sendWebhook(notifyCfg, subject, body, event); err != nil {
			return err
		}
		log.Printf("Sent webhook wake-up for %v", event["request_id"])
		return nil
	default:
		return fmt.Errorf("unsupported notifier type: %q", kind)
	}
}
