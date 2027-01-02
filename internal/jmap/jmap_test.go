package jmap

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func strPtr(s string) *string { return &s }

func TestParseEmailAuthAndSpam(t *testing.T) {
	// Positive pass in first Authentication-Results header.
	raw := map[string]any{
		"id":         "m1",
		"threadId":   "t1",
		"from":       []any{map[string]any{"email": "Alice@Example.COM", "name": "Alice"}},
		"subject":    "Hello",
		"receivedAt": "2026-12-29T00:00:00Z",
		"textBody":   []any{map[string]any{"partId": "1"}},
		"bodyValues": map[string]any{"1": map[string]any{"value": "Hi there\n\nOn Mon, Alice wrote:\n> old quote\n"}},
		"headers": []any{
			map[string]any{"name": "Authentication-Results", "value": "mail.local; spf=pass dkim=pass"},
		},
		"keywords": map[string]any{"$seen": true, "$flagged": true},
		"attachments": []any{
			map[string]any{"blobId": "b1", "name": "doc.pdf", "type": "application/pdf", "size": float64(42)},
		},
	}
	msg := ParseEmail(raw, "email", map[string]bool{"mb-junk": true})
	if !msg.IsAuthenticated {
		t.Fatal("expected IsAuthenticated=true")
	}
	if msg.IsSpam {
		t.Fatal("expected IsSpam=false")
	}
	if msg.Sender != "alice@example.com" {
		t.Fatalf("unexpected sender: %q", msg.Sender)
	}
	if msg.SenderName == nil || *msg.SenderName != "Alice" {
		t.Fatalf("unexpected sender name: %v", msg.SenderName)
	}
	if msg.Text != "Hi there" {
		t.Fatalf("expected quote stripped to 'Hi there', got %q", msg.Text)
	}
	if len(msg.Attachments) != 1 || msg.Attachments[0].AttachmentID != "b1" || *msg.Attachments[0].Size != 42 {
		t.Fatalf("unexpected attachments: %+v", msg.Attachments)
	}
	if !slices.Equal(msg.Labels, []string{"$flagged", "$seen"}) {
		t.Fatalf("unexpected labels: %v", msg.Labels)
	}

	// Spoofed pass + receiving server fail must fail closed.
	spoof := map[string]any{
		"id": "m2",
		"headers": []any{
			map[string]any{"name": "Authentication-Results", "value": "mail.local; spf=pass"},
			map[string]any{"name": "Authentication-Results", "value": "mail.local; dmarc=fail"},
		},
	}
	if ParseEmail(spoof, "email", nil).IsAuthenticated {
		t.Fatal("expected spoofed header with fail to be unauthenticated")
	}

	// Missing Authentication-Results fails closed.
	if ParseEmail(map[string]any{"id": "m3"}, "email", nil).IsAuthenticated {
		t.Fatal("expected missing auth header to be unauthenticated")
	}

	// Spam via $junk keyword or junk mailbox id.
	if !ParseEmail(map[string]any{"id": "m4", "keywords": map[string]any{"$junk": true}}, "email", nil).IsSpam {
		t.Fatal("expected $junk to be spam")
	}
	if !ParseEmail(map[string]any{"id": "m5", "mailboxIds": map[string]any{"mb-junk": true}}, "email", map[string]bool{"mb-junk": true}).IsSpam {
		t.Fatal("expected junk mailbox to be spam")
	}
}

func TestParseEmailHTMLFallback(t *testing.T) {
	raw := map[string]any{
		"id":       "m-html",
		"htmlBody": []any{map[string]any{"partId": "h1"}},
		"bodyValues": map[string]any{
			"h1": map[string]any{"value": "<html><style>body{color:red}</style><script>alert(1)</script><p>Hello &amp; <b>world</b></p></html>"},
		},
	}
	msg := ParseEmail(raw, "email", nil)
	if msg.Text != "Hello & world" {
		t.Fatalf("unexpected stripped HTML text: %q", msg.Text)
	}
}

func TestSanitizeFilename(t *testing.T) {
	cases := map[string]string{
		"../../etc/passwd": "passwd",
		`C:\dir\file.txt`:  "file.txt",
		"bad\x00name.bin":  "badname.bin",
		"..":               "attachment",
		"":                 "attachment",
		"report.pdf":       "report.pdf",
	}
	for in, want := range cases {
		if got := SanitizeFilename(in); got != want {
			t.Errorf("SanitizeFilename(%q) = %q, want %q", in, got, want)
		}
	}
}

func TestLoadPassword(t *testing.T) {
	dir := t.TempDir()
	pwFile := filepath.Join(dir, "pw")
	if err := os.WriteFile(pwFile, []byte("secret-pw\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	got, err := LoadPassword("", pwFile)
	if err != nil || got != "secret-pw" {
		t.Fatalf("LoadPassword() = %q, %v", got, err)
	}
	t.Setenv("QUARTZ_JMAP_PASSWORD", "env-pw")
	got, err = LoadPassword("", filepath.Join(dir, "missing"))
	if err != nil || got != "env-pw" {
		t.Fatalf("LoadPassword env = %q, %v", got, err)
	}
	got, err = LoadPassword("explicit", pwFile)
	if err != nil || got != "explicit" {
		t.Fatalf("LoadPassword explicit = %q, %v", got, err)
	}
}

type mockJMAP struct {
	server *httptest.Server

	mu            sync.Mutex
	lastAPIAuth   string
	lastSubmitReq map[string]any
	uploadedBlob  []byte
	keywordsPatch map[string]any
	// submissionSendStatus, when set, is returned as the created
	// submission's sendStatus. submissionOmitCreated drops the created
	// submission from EmailSubmission/set responses entirely.
	submissionSendStatus  string
	submissionOmitCreated bool
	destroyedIDs          []string
	emails                map[string]map[string]any
	sseCh                 chan string
	sseReady              chan struct{}
	sseOnce               sync.Once
	redirectHits          atomic.Int32
}

func newMockJMAP(t *testing.T) *mockJMAP {
	t.Helper()
	m := &mockJMAP{
		emails: map[string]map[string]any{
			"m1": {
				"id":         "m1",
				"threadId":   "t1",
				"mailboxIds": map[string]any{"mb-inbox": true},
				"keywords":   map[string]any{},
				"receivedAt": "2026-12-29T01:00:00Z",
				"messageId":  []any{"msg-1@example.com"},
				"from":       []any{map[string]any{"email": "user@example.com", "name": "User"}},
				"subject":    "First",
				"textBody":   []any{map[string]any{"partId": "t"}},
				"bodyValues": map[string]any{"t": map[string]any{"value": "hello one"}},
				"headers": []any{
					map[string]any{"name": "Authentication-Results", "value": "mail.local; spf=pass"},
				},
			},
			"m2": {
				"id":         "m2",
				"threadId":   "t2",
				"mailboxIds": map[string]any{"mb-inbox": true},
				"keywords":   map[string]any{},
				"receivedAt": "2026-12-29T02:00:00Z",
				"messageId":  []any{"msg-2@example.com"},
				"from":       []any{map[string]any{"email": "user@example.com"}},
				"subject":    "Second",
				"textBody":   []any{map[string]any{"partId": "t"}},
				"bodyValues": map[string]any{"t": map[string]any{"value": "hello two"}},
				"headers": []any{
					map[string]any{"name": "Authentication-Results", "value": "mail.local; dkim=pass"},
				},
			},
		},
		sseCh:    make(chan string, 10),
		sseReady: make(chan struct{}),
	}

	mux := http.NewServeMux()
	mux.HandleFunc("/.well-known/jmap", func(w http.ResponseWriter, r *http.Request) {
		m.redirectHits.Add(1)
		http.Redirect(w, r, "/jmap/session", http.StatusFound)
	})
	mux.HandleFunc("/jmap/session", func(w http.ResponseWriter, r *http.Request) {
		u, p, ok := r.BasicAuth()
		if !ok || u != "agent@example.com" || p != "test-pass" {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		base := "http://" + r.Host
		_ = json.NewEncoder(w).Encode(map[string]any{
			"capabilities": map[string]any{
				CoreCapability:       map[string]any{},
				MailCapability:       map[string]any{},
				SubmissionCapability: map[string]any{},
			},
			"primaryAccounts": map[string]any{
				MailCapability: "acc-1",
			},
			"apiUrl":         base + "/jmap/api",
			"uploadUrl":      base + "/jmap/upload/{accountId}/",
			"downloadUrl":    base + "/jmap/download/{accountId}/{blobId}/{name}?accept={type}",
			"eventSourceUrl": base + "/jmap/events/?types={types}&closeafter={closeafter}&ping={ping}",
		})
	})
	mux.HandleFunc("/jmap/api", func(w http.ResponseWriter, r *http.Request) {
		m.mu.Lock()
		m.lastAPIAuth = r.Header.Get("Authorization")
		m.mu.Unlock()
		var req map[string]any
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			http.Error(w, err.Error(), http.StatusBadRequest)
			return
		}
		calls, _ := req["methodCalls"].([]any)
		responses := make([]any, 0, len(calls))
		for _, c := range calls {
			arr := c.([]any)
			name := arr[0].(string)
			args := arr[1].(map[string]any)
			cid := arr[2].(string)
			switch name {
			case "Mailbox/get":
				responses = append(responses, []any{name, map[string]any{
					"list": []any{
						map[string]any{"id": "mb-inbox", "name": "Inbox", "role": "inbox"},
						map[string]any{"id": "mb-drafts", "name": "Drafts", "role": "drafts"},
						map[string]any{"id": "mb-sent", "name": "Sent", "role": "sent"},
						map[string]any{"id": "mb-junk", "name": "Junk", "role": "junk"},
					},
				}, cid})
			case "Identity/get":
				responses = append(responses, []any{name, map[string]any{
					"list": []any{
						map[string]any{"id": "id-1", "email": "agent@example.com", "name": "Agent"},
					},
				}, cid})
			case "Email/query":
				m.mu.Lock()
				ids := make([]string, 0, len(m.emails))
				for id := range m.emails {
					ids = append(ids, id)
				}
				slices.Sort(ids)
				slices.Reverse(ids) // newest-first
				m.mu.Unlock()
				responses = append(responses, []any{name, map[string]any{
					"ids":   ids,
					"total": len(ids),
				}, cid})
			case "Email/get":
				rawIDs, _ := args["ids"].([]any)
				list := make([]any, 0)
				m.mu.Lock()
				for _, rid := range rawIDs {
					if em, ok := m.emails[rid.(string)]; ok {
						list = append(list, em)
					}
				}
				m.mu.Unlock()
				responses = append(responses, []any{name, map[string]any{
					"state": "s1",
					"list":  list,
				}, cid})
			case "Email/changes":
				responses = append(responses, []any{name, map[string]any{
					"newState":       "s2",
					"created":        []any{"m3"},
					"updated":        []any{},
					"hasMoreChanges": false,
				}, cid})
			case "Email/set":
				if destroyed, ok := args["destroy"].([]any); ok {
					m.mu.Lock()
					for _, id := range destroyed {
						if s, ok := id.(string); ok {
							m.destroyedIDs = append(m.destroyedIDs, s)
						}
					}
					m.mu.Unlock()
					responses = append(responses, []any{name, map[string]any{"destroyed": destroyed}, cid})
				} else if upd, ok := args["update"].(map[string]any); ok {
					m.mu.Lock()
					m.keywordsPatch = upd
					m.mu.Unlock()
					responses = append(responses, []any{name, map[string]any{"updated": upd}, cid})
				} else if create, ok := args["create"].(map[string]any); ok {
					m.mu.Lock()
					m.lastSubmitReq = create
					m.mu.Unlock()
					responses = append(responses, []any{name, map[string]any{
						"created": map[string]any{
							"draft": map[string]any{"id": "sent-1", "threadId": "t-new"},
						},
					}, cid})
				} else {
					responses = append(responses, []any{name, map[string]any{}, cid})
				}
			case "EmailSubmission/set":
				m.mu.Lock()
				sendStatus := m.submissionSendStatus
				omitCreated := m.submissionOmitCreated
				m.mu.Unlock()
				if omitCreated {
					responses = append(responses, []any{name, map[string]any{}, cid})
				} else {
					sub := map[string]any{"id": "sub-1"}
					if sendStatus != "" {
						sub["sendStatus"] = sendStatus
					}
					responses = append(responses, []any{name, map[string]any{
						"created": map[string]any{"sub": sub},
					}, cid})
				}
			default:
				responses = append(responses, []any{"error", map[string]any{"type": "unknownMethod"}, cid})
			}
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"methodResponses": responses})
	})
	mux.HandleFunc("/jmap/upload/", func(w http.ResponseWriter, r *http.Request) {
		data, _ := io.ReadAll(r.Body)
		m.mu.Lock()
		m.uploadedBlob = data
		m.mu.Unlock()
		_ = json.NewEncoder(w).Encode(map[string]any{
			"blobId": "blob-up-1",
			"type":   r.Header.Get("Content-Type"),
			"size":   len(data),
		})
	})
	mux.HandleFunc("/jmap/download/", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/plain")
		_, _ = w.Write([]byte("downloaded-content"))
	})
	mux.HandleFunc("/jmap/events/", func(w http.ResponseWriter, r *http.Request) {
		flusher, ok := w.(http.Flusher)
		if !ok {
			http.Error(w, "no flusher", http.StatusInternalServerError)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		flusher.Flush()
		m.sseOnce.Do(func() { close(m.sseReady) })
		for {
			select {
			case <-r.Context().Done():
				return
			case ev := <-m.sseCh:
				_, _ = fmt.Fprint(w, ev)
				flusher.Flush()
			}
		}
	})

	m.server = httptest.NewServer(mux)
	t.Cleanup(m.server.Close)
	return m
}

func TestClientDiscoverCatchUpSendDownloadAndSSE(t *testing.T) {
	mock := newMockJMAP(t)
	c := New(Config{
		ServerURL:     mock.server.URL,
		Username:      "agent@example.com",
		Password:      "test-pass",
		SelfAddress:   "agent@example.com",
		ReconnectBase: 50 * time.Millisecond,
	})
	defer c.Close()

	ctx := context.Background()
	sess, err := c.DiscoverSession(ctx)
	if err != nil {
		t.Fatalf("DiscoverSession: %v", err)
	}
	if mock.redirectHits.Load() != 1 {
		t.Fatalf("expected 1 redirect from /.well-known/jmap, got %d", mock.redirectHits.Load())
	}
	if sess.AccountID != "acc-1" || sess.IdentityID == nil || *sess.IdentityID != "id-1" {
		t.Fatalf("unexpected session: %+v", sess)
	}
	if sess.MailboxesByRole["inbox"] != "mb-inbox" {
		t.Fatalf("unexpected mailboxes: %+v", sess.MailboxesByRole)
	}

	// CatchUp with known check skipping m1.
	c.SetKnownCheck(func(id string) bool { return id == "m1" })
	var got []InboundMessage
	count, err := c.CatchUp(ctx, func(_ context.Context, msg InboundMessage) error {
		got = append(got, msg)
		return nil
	})
	if err != nil {
		t.Fatalf("CatchUp: %v", err)
	}
	if count != 1 || len(got) != 1 || got[0].MessageID != "m2" {
		t.Fatalf("unexpected catch_up result: count=%d got=%+v", count, got)
	}

	// SendReply with attachment and HTML body.
	tmp := t.TempDir()
	attPath := filepath.Join(tmp, "note.txt")
	if err := os.WriteFile(attPath, []byte("att-payload"), 0o600); err != nil {
		t.Fatal(err)
	}
	inReplyTo := "m2"
	htmlBody := "<p>Reply</p>"
	sentID, err := c.SendReply(ctx, OutboundReply{
		ThreadID:    "t2",
		InReplyTo:   &inReplyTo,
		Text:        "Reply text",
		HTML:        &htmlBody,
		Attachments: []OutboundAttachment{{Path: attPath, Filename: "note.txt", ContentType: "text/plain"}},
	})
	if err != nil || sentID == nil || *sentID != "sent-1" {
		t.Fatalf("SendReply = %v, %v", sentID, err)
	}
	mock.mu.Lock()
	uploaded := string(mock.uploadedBlob)
	draft := mock.lastSubmitReq["draft"].(map[string]any)
	mock.mu.Unlock()
	if uploaded != "att-payload" {
		t.Fatalf("unexpected uploaded blob: %q", uploaded)
	}
	if draft["subject"] != "Re: Second" {
		t.Fatalf("unexpected reply subject: %v", draft["subject"])
	}
	if _, ok := draft["inReplyTo"]; !ok {
		t.Fatalf("expected inReplyTo header in draft: %+v", draft)
	}

	// MarkProcessed sets $seen.
	if err := c.MarkProcessed(ctx, got[0]); err != nil {
		t.Fatalf("MarkProcessed: %v", err)
	}
	mock.mu.Lock()
	patch := mock.keywordsPatch
	mock.mu.Unlock()
	if patch == nil || patch["m2"] == nil {
		t.Fatalf("expected keywords patch on m2, got %+v", patch)
	}

	// DownloadAttachment writes unique file.
	dlDir := filepath.Join(tmp, "dl")
	p, err := c.DownloadAttachment(ctx, got[0], InboundAttachment{
		AttachmentID: "blob-dl-1",
		Filename:     "hello.txt",
		ContentType:  "text/plain",
	}, dlDir)
	if err != nil {
		t.Fatalf("DownloadAttachment: %v", err)
	}
	data, err := os.ReadFile(p)
	if err != nil || string(data) != "downloaded-content" {
		t.Fatalf("downloaded file = %q, %v", string(data), err)
	}

	// SSE push triggers Email/changes and delivers m3.
	mock.mu.Lock()
	mock.emails["m3"] = map[string]any{
		"id":         "m3",
		"threadId":   "t3",
		"mailboxIds": map[string]any{"mb-inbox": true},
		"keywords":   map[string]any{},
		"receivedAt": "2026-12-29T03:00:00Z",
		"from":       []any{map[string]any{"email": "user@example.com"}},
		"subject":    "Pushed",
		"textBody":   []any{map[string]any{"partId": "t"}},
		"bodyValues": map[string]any{"t": map[string]any{"value": "live sse"}},
	}
	mock.mu.Unlock()

	sseCtx, sseCancel := context.WithCancel(ctx)
	defer sseCancel()
	pushed := make(chan InboundMessage, 1)
	go func() {
		_ = c.Start(sseCtx, func(_ context.Context, msg InboundMessage) error {
			pushed <- msg
			return nil
		})
	}()

	select {
	case <-mock.sseReady:
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for SSE connection")
	}
	mock.sseCh <- "event: state\ndata: {\"changed\":{\"acc-1\":{\"Email\":\"s2\"}}}\n\n"

	select {
	case msg := <-pushed:
		if msg.MessageID != "m3" || msg.Text != "live sse" {
			t.Fatalf("unexpected SSE message: %+v", msg)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for SSE pushed message")
	}
	sseCancel()
}

func TestSendReplyVerifiesSubmissionStatus(t *testing.T) {
	// Regression: submitEmail must not report success when the
	// EmailSubmission/set response creates no submission or explicitly
	// reports the message was not sent. The gateway records outbox
	// success from a nil error, marks the inbound handled, and never
	// retries, so the recipient silently never receives the reply.
	cases := []struct {
		name       string
		sendStatus string
		omit       bool
		wantErr    bool
	}{
		{name: "rejected", sendStatus: "rejected", wantErr: true},
		{name: "notSent", sendStatus: "notSent", wantErr: true},
		{name: "partiallySent", sendStatus: "partiallySent", wantErr: true},
		{name: "no created submission", omit: true, wantErr: true},
		{name: "sent", sendStatus: "sent"},
		{name: "sending", sendStatus: "sending"},
		{name: "sendStatus omitted"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			mock := newMockJMAP(t)
			mock.submissionSendStatus = tc.sendStatus
			mock.submissionOmitCreated = tc.omit
			c := New(Config{
				ServerURL:     mock.server.URL,
				Username:      "agent@example.com",
				Password:      "test-pass",
				SelfAddress:   "agent@example.com",
				ReconnectBase: 50 * time.Millisecond,
			})
			defer c.Close()

			inReplyTo := "m2"
			recipient := "user@example.com"
			sentID, err := c.SendReply(context.Background(), OutboundReply{
				ThreadID:  "t2",
				InReplyTo: &inReplyTo,
				Recipient: &recipient,
				Text:      "Reply text",
			})
			if tc.wantErr {
				if err == nil {
					t.Fatalf("SendReply succeeded with sentID=%v, want error", sentID)
				}
				if sentID != nil {
					t.Fatalf("SendReply returned sentID=%v on error, want nil", sentID)
				}
				mock.mu.Lock()
				destroyed := slices.Clone(mock.destroyedIDs)
				mock.mu.Unlock()
				if !slices.Contains(destroyed, "sent-1") {
					t.Fatalf("expected orphan draft sent-1 destroyed, destroyed=%v", destroyed)
				}
				return
			}
			if err != nil {
				t.Fatalf("SendReply: %v", err)
			}
			if sentID == nil || *sentID != "sent-1" {
				t.Fatalf("SendReply = %v, want sent-1", sentID)
			}
		})
	}
}

func TestNewClientDefaultVerifyTLS(t *testing.T) {
	c := New(Config{ServerURL: "https://example.com"})
	tr, ok := c.httpClient.Transport.(*http.Transport)
	if !ok {
		t.Fatalf("expected *http.Transport")
	}
	if tr.TLSClientConfig == nil || tr.TLSClientConfig.InsecureSkipVerify {
		t.Fatalf("expected fail-safe TLS verification enabled by default")
	}
	if !tr.ForceAttemptHTTP2 {
		t.Fatalf("expected ForceAttemptHTTP2 preserved from cloned http.DefaultTransport")
	}
	if tr.MaxIdleConnsPerHost != 32 {
		t.Fatalf("MaxIdleConnsPerHost = %d, want 32", tr.MaxIdleConnsPerHost)
	}

	cInsecure := New(Config{ServerURL: "https://example.com", InsecureSkipVerify: true})
	tr2 := cInsecure.httpClient.Transport.(*http.Transport)
	if tr2.TLSClientConfig == nil || !tr2.TLSClientConfig.InsecureSkipVerify {
		t.Fatalf("expected InsecureSkipVerify=true when explicitly requested")
	}
}

func TestDownloadAttachmentRedirectLimitError(t *testing.T) {
	var srv *httptest.Server
	srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, srv.URL+"/loop", http.StatusFound)
	}))
	defer srv.Close()

	c := New(Config{
		ServerURL: srv.URL,
		Username:  "u",
		Password:  "p",
	})
	c.mu.Lock()
	c.session = &Session{
		AccountID:   "acc-1",
		APIURL:      srv.URL + "/api",
		DownloadURL: srv.URL + "/dl/{accountId}/{blobId}/{name}{?type}",
	}
	c.mu.Unlock()

	_, err := c.DownloadAttachment(context.Background(), InboundMessage{MessageID: "m1"}, InboundAttachment{
		AttachmentID: "b1",
		Filename:     "loop.txt",
		ContentType:  "text/plain",
	}, t.TempDir())
	if err == nil || !strings.Contains(err.Error(), "maximum redirects") {
		t.Fatalf("expected maximum redirects error, got %v", err)
	}
}

func TestSetKeywordsReturnsErrors(t *testing.T) {
	tr := true
	kw := map[string]*bool{"$seen": &tr}

	t.Run("notUpdated", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_ = json.NewEncoder(w).Encode(map[string]any{
				"methodResponses": []any{
					[]any{"Email/set", map[string]any{
						"notUpdated": map[string]any{
							"m1": map[string]any{"type": "notFound"},
						},
					}, "kw"},
				},
			})
		}))
		defer srv.Close()

		c := New(Config{ServerURL: srv.URL, Username: "u", Password: "p"})
		c.mu.Lock()
		c.session = &Session{AccountID: "acc-1", APIURL: srv.URL + "/api"}
		c.mu.Unlock()

		err := c.SetKeywords(context.Background(), "m1", kw)
		if err == nil || !strings.Contains(err.Error(), "notUpdated") {
			t.Fatalf("expected notUpdated error, got %v", err)
		}
	})

	t.Run("method_error", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_ = json.NewEncoder(w).Encode(map[string]any{
				"methodResponses": []any{
					[]any{"error", map[string]any{"type": "forbidden"}, "kw"},
				},
			})
		}))
		defer srv.Close()

		c := New(Config{ServerURL: srv.URL, Username: "u", Password: "p"})
		c.mu.Lock()
		c.session = &Session{AccountID: "acc-1", APIURL: srv.URL + "/api"}
		c.mu.Unlock()

		err := c.SetKeywords(context.Background(), "m1", kw)
		if err == nil || !strings.Contains(err.Error(), "keywords failed") {
			t.Fatalf("expected keywords failed error, got %v", err)
		}
	})

	t.Run("session_error", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
		}))
		defer srv.Close()

		c := New(Config{ServerURL: srv.URL, Username: "u", Password: "wrong"})
		if err := c.SetKeywords(context.Background(), "m1", kw); err == nil {
			t.Fatal("expected error when ensureSession fails")
		}
	})
}

func TestSSESlowOnMessageNoReconnectAndUsesChangesOnReconnect(t *testing.T) {
	var (
		mu              sync.Mutex
		sseConns        int
		queryCalls      int
		changesCalls    int
		changesSince    []string
		secondConnReady = make(chan struct{})
		dropFirst       = make(chan struct{})
	)

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/sse":
			flusher, ok := w.(http.Flusher)
			if !ok {
				http.Error(w, "no flush", http.StatusInternalServerError)
				return
			}
			mu.Lock()
			sseConns++
			connNum := sseConns
			mu.Unlock()

			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			flusher.Flush()

			if connNum == 1 {
				_, _ = fmt.Fprintf(w, "event: state\ndata: {\"changed\":{\"acc-1\":{\"Email\":\"s2\"}}}\n\n")
				flusher.Flush()
				select {
				case <-dropFirst:
				case <-r.Context().Done():
				}
				return
			}
			close(secondConnReady)
			<-r.Context().Done()

		case "/api":
			var req struct {
				MethodCalls [][]any `json:"methodCalls"`
			}
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
				http.Error(w, err.Error(), http.StatusBadRequest)
				return
			}
			var responses []any
			for _, mc := range req.MethodCalls {
				method, _ := mc[0].(string)
				args, _ := mc[1].(map[string]any)
				cid, _ := mc[2].(string)
				switch method {
				case "Email/query":
					mu.Lock()
					queryCalls++
					mu.Unlock()
					responses = append(responses, []any{"Email/query", map[string]any{"ids": []string{}, "total": 0}, cid})
				case "Email/changes":
					since, _ := args["sinceState"].(string)
					mu.Lock()
					changesCalls++
					changesSince = append(changesSince, since)
					mu.Unlock()
					responses = append(responses, []any{"Email/changes", map[string]any{
						"oldState":       since,
						"newState":       "s2",
						"hasMoreChanges": false,
						"created":        []string{"m1"},
						"updated":        []string{},
					}, cid})
				case "Email/get":
					props, _ := args["properties"].([]any)
					if len(props) > 2 {
						// Full fetch for m1.
						responses = append(responses, []any{"Email/get", map[string]any{
							"state": "s2",
							"list": []any{
								map[string]any{
									"id":         "m1",
									"threadId":   "t1",
									"mailboxIds": map[string]any{"inbox": true},
									"keywords":   map[string]any{},
									"from":       []any{map[string]any{"email": "alice@example.com"}},
									"subject":    "Slow msg",
									"receivedAt": "2026-01-01T00:00:00Z",
								},
							},
						}, cid})
					} else {
						responses = append(responses, []any{"Email/get", map[string]any{"state": "s2", "list": []any{}}, cid})
					}
				}
			}
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"methodResponses": responses})
		}
	}))
	defer srv.Close()

	c := New(Config{
		ServerURL:      srv.URL,
		Username:       "u",
		Password:       "p",
		SSEPingSeconds: 1, // idleTimeout = 2s
		ReconnectBase:  20 * time.Millisecond,
		ReconnectMax:   50 * time.Millisecond,
	})
	initState := "s1"
	c.mu.Lock()
	c.session = &Session{
		AccountID:       "acc-1",
		APIURL:          srv.URL + "/api",
		EventSourceURL:  srv.URL + "/sse?ping={ping}",
		MailboxesByRole: map[string]string{"inbox": "inbox"},
	}
	c.lastEmailState = &initState
	c.mu.Unlock()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	gotMsg := make(chan struct{}, 1)
	done := make(chan error, 1)
	go func() {
		done <- c.Start(ctx, func(_ context.Context, msg InboundMessage) error {
			// Sleep longer than idleTimeout (2s) to prove idleTimer is paused during processing.
			time.Sleep(2200 * time.Millisecond)
			select {
			case gotMsg <- struct{}{}:
			default:
			}
			return nil
		})
	}()

	select {
	case <-gotMsg:
	case <-time.After(6 * time.Second):
		t.Fatal("timed out waiting for slow onMessage")
	}

	// Verify the slow handler did NOT trigger an idle reconnect.
	mu.Lock()
	connsAfterSlow := sseConns
	mu.Unlock()
	if connsAfterSlow != 1 {
		t.Fatalf("expected 1 SSE connection during slow onMessage, got %d", connsAfterSlow)
	}

	// Now drop the first SSE connection and verify reconnect uses Email/changes instead of Email/query.
	close(dropFirst)
	select {
	case <-secondConnReady:
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for SSE reconnect")
	}

	cancel()
	<-done

	mu.Lock()
	defer mu.Unlock()
	if queryCalls != 0 {
		t.Fatalf("expected 0 Email/query (CatchUp) calls on reconnect with lastEmailState, got %d", queryCalls)
	}
	if changesCalls < 2 {
		t.Fatalf("expected Email/changes called on both initial event and reconnect, got %d (since=%v)", changesCalls, changesSince)
	}
	if changesSince[len(changesSince)-1] != "s2" {
		t.Fatalf("expected reconnect Email/changes sinceState=s2, got %v", changesSince)
	}
}

func TestUploadAttachmentStreamsAndRetries(t *testing.T) {
	var attempts atomic.Int32
	var received [][]byte
	var contentLengths []int64
	var mu sync.Mutex

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := attempts.Add(1)
		body, err := io.ReadAll(r.Body)
		if err != nil {
			http.Error(w, err.Error(), http.StatusInternalServerError)
			return
		}
		mu.Lock()
		received = append(received, body)
		contentLengths = append(contentLengths, r.ContentLength)
		mu.Unlock()
		if n == 1 {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"blobId": fmt.Sprintf("blob-%d", n),
			"type":   r.Header.Get("Content-Type"),
		})
	}))
	defer srv.Close()

	cli := New(Config{
		ServerURL:         srv.URL,
		Username:          "u",
		Password:          "p",
		SelfAddress:       "u@example.com",
		SendRetryAttempts: 3,
		SendRetryBase:     time.Millisecond,
	})
	defer cli.Close()

	tmp := t.TempDir()
	payload := strings.Repeat("streamed-upload-payload-", 4096)
	p := filepath.Join(tmp, "doc.txt")
	if err := os.WriteFile(p, []byte(payload), 0o600); err != nil {
		t.Fatal(err)
	}
	sess := &Session{AccountID: "acc-1", UploadURL: srv.URL + "/upload/{accountId}/"}
	ref, note, err := cli.uploadAttachment(context.Background(), sess, OutboundAttachment{
		Path:        p,
		Filename:    "doc.txt",
		ContentType: "text/plain",
	})
	if err != nil || note != "" || ref["blobId"] != "blob-2" {
		t.Fatalf("uploadAttachment retry = ref=%v note=%q err=%v", ref, note, err)
	}
	mu.Lock()
	if len(received) != 2 || string(received[0]) != payload || string(received[1]) != payload {
		t.Fatalf("expected both retry attempts to stream full payload (len=%d)", len(received))
	}
	if contentLengths[0] != int64(len(payload)) || contentLengths[1] != int64(len(payload)) {
		t.Fatalf("expected explicit Content-Length=%d on both attempts, got %v", len(payload), contentLengths)
	}
	mu.Unlock()

	// 0-byte attachment uploads cleanly with Content-Length: 0.
	emptyPath := filepath.Join(tmp, "empty.bin")
	if err := os.WriteFile(emptyPath, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	ref, note, err = cli.uploadAttachment(context.Background(), sess, OutboundAttachment{
		Path:        emptyPath,
		Filename:    "empty.bin",
		ContentType: "application/octet-stream",
	})
	if err != nil || note != "" || ref["blobId"] != "blob-3" {
		t.Fatalf("uploadAttachment empty = ref=%v note=%q err=%v", ref, note, err)
	}
	mu.Lock()
	if len(received[2]) != 0 || contentLengths[2] != 0 {
		t.Fatalf("expected 0-byte upload with Content-Length=0, got len=%d cl=%d", len(received[2]), contentLengths[2])
	}
	mu.Unlock()
}
