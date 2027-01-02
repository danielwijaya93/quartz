package channels

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/danielwijaya93/quartz/internal/jmap"
	"github.com/danielwijaya93/quartz/internal/mailboxproxy"
)

// Compile-time check that both transports satisfy MailboxTransport.
var (
	_ MailboxTransport = (*jmap.Client)(nil)
	_ MailboxTransport = (*mailboxproxy.Client)(nil)
)

func TestStoreSchemaCompatibility(t *testing.T) {
	dir := t.TempDir()
	dbPath := filepath.Join(dir, "state.db")

	// Seed database using the exact Python ChannelStore schema + sample rows.
	rawDB, err := sql.Open("sqlite", dbPath)
	if err != nil {
		t.Fatalf("open raw sqlite: %v", err)
	}
	if _, err := rawDB.Exec(schemaSQL); err != nil {
		t.Fatalf("exec python schema: %v", err)
	}
	if _, err := rawDB.Exec(`
		INSERT INTO channel_meta (channel, initialized_at)
		VALUES ('email', '2026-12-01T00:00:00+00:00');
		INSERT INTO threads (channel, thread_id, session_id, subject, last_message_id, last_sender, status, created_at, updated_at)
		VALUES ('email', 'T1', 'sess-abc', 'Hello Quartz', 'M1', 'alice@example.com', 'working', '2026-12-01T00:00:00+00:00', '2026-12-01T00:05:00+00:00');
		INSERT INTO inbound_messages (channel, message_id, thread_id, sender, status, received_at, processed_at)
		VALUES ('email', 'M1', 'T1', 'alice@example.com', 'processed', '2026-12-01T00:00:00+00:00', '2026-12-01T00:05:00+00:00');
		INSERT INTO outbox (channel, thread_id, in_reply_to, provider_message_id, sent_at)
		VALUES ('email', 'T1', 'M1', 'OUT1', ?);
	`, unixSeconds(time.Now().Add(-2*time.Minute))); err != nil {
		t.Fatalf("seed rows: %v", err)
	}
	_ = rawDB.Close()

	// Re-open with Go Store and verify zero-migration read/write compatibility.
	s, err := NewStore(dbPath)
	if err != nil {
		t.Fatalf("NewStore: %v", err)
	}
	defer s.Close()

	initd, err := s.IsChannelInitialized("email")
	if err != nil || !initd {
		t.Fatalf("expected email initialized=true, got %v, err=%v", initd, err)
	}
	rec, err := s.GetThread("email", "T1")
	if err != nil || rec == nil {
		t.Fatalf("GetThread(T1) failed: %v %v", rec, err)
	}
	if rec.SessionID != "sess-abc" || rec.LastSender != "alice@example.com" || rec.Subject != "Hello Quartz" {
		t.Fatalf("unexpected thread record: %+v", rec)
	}
	bySess, err := s.GetThreadBySessionID("sess-abc")
	if err != nil || bySess == nil || bySess.ThreadID != "T1" {
		t.Fatalf("GetThreadBySessionID failed: %+v %v", bySess, err)
	}

	known, err := s.IsInboundKnown("email", "M1")
	if err != nil || !known {
		t.Fatalf("expected M1 known, got %v %v", known, err)
	}
	claimed, err := s.ClaimInbound("email", "M1", "T1", "alice@example.com", "queued")
	if err != nil || claimed {
		t.Fatalf("expected duplicate claim M1 to return false, got %v %v", claimed, err)
	}
	unknown, err := s.FilterUnknownInbound("email", []string{"M1", "M2", "M3"})
	if err != nil || len(unknown) != 2 || unknown[0] != "M2" || unknown[1] != "M3" {
		t.Fatalf("unexpected unknown filter result: %v %v", unknown, err)
	}

	cnt, err := s.CountRecentOutbound("email", "T1", 5*time.Minute, time.Time{})
	if err != nil || cnt != 1 {
		t.Fatalf("expected 1 recent outbound, got %d %v", cnt, err)
	}

	reset, err := s.ResetStaleWorkingThreads("email")
	if err != nil || reset != 1 {
		t.Fatalf("expected 1 stale working thread reset, got %d %v", reset, err)
	}
	rec, _ = s.GetThread("email", "T1")
	if rec.Status != "idle" {
		t.Fatalf("expected thread status idle after reset, got %q", rec.Status)
	}
}

func TestStoreLegacyMissingLastSenderAndPrune(t *testing.T) {
	dir := t.TempDir()
	dbPath := filepath.Join(dir, "legacy.db")

	rawDB, err := sql.Open("sqlite", dbPath)
	if err != nil {
		t.Fatalf("open raw sqlite: %v", err)
	}
	if _, err := rawDB.Exec(`
		CREATE TABLE threads (
			channel TEXT NOT NULL,
			thread_id TEXT NOT NULL,
			session_id TEXT NOT NULL,
			subject TEXT NOT NULL,
			last_message_id TEXT,
			status TEXT NOT NULL DEFAULT 'idle',
			created_at TEXT NOT NULL,
			updated_at TEXT NOT NULL,
			PRIMARY KEY (channel, thread_id)
		);
	`); err != nil {
		t.Fatalf("create legacy table: %v", err)
	}
	_ = rawDB.Close()

	s, err := NewStore(dbPath)
	if err != nil {
		t.Fatalf("NewStore on legacy db: %v", err)
	}
	defer s.Close()

	now := time.Now()
	_ = s.RecordOutboundAt("email", "T1", "M0", "OLD", now.Add(-8*24*time.Hour))
	_ = s.RecordOutboundAt("email", "T1", "M1", "NEW", now.Add(-1*time.Minute))

	pruned, err := s.PruneOldOutbox(7*24*time.Hour, now)
	if err != nil || pruned != 1 {
		t.Fatalf("expected 1 pruned outbox row, got %d %v", pruned, err)
	}
	cnt, err := s.CountRecentOutbound("email", "T1", time.Hour, now)
	if err != nil || cnt != 1 {
		t.Fatalf("expected 1 remaining outbox row, got %d %v", cnt, err)
	}

	// BindOutboundThread
	rec, err := s.BindOutboundThread("email", "T-out", "sess-out", "Status Report", "Alice@Example.com", "MID-1")
	if err != nil {
		t.Fatalf("BindOutboundThread: %v", err)
	}
	if rec.LastSender != "alice@example.com" || rec.SessionID != "sess-out" || rec.Status != "idle" {
		t.Fatalf("unexpected bound thread: %+v", rec)
	}
	// ResetQueuedInbound
	_, _ = s.ClaimInbound("email", "Q1", "T1", "a@b.com", "queued")
	_, _ = s.ClaimInbound("email", "P1", "T1", "a@b.com", "processed")
	n, err := s.ResetQueuedInbound("email")
	if err != nil || n != 1 {
		t.Fatalf("expected 1 queued reset, got %d %v", n, err)
	}
	if k, _ := s.IsInboundKnown("email", "Q1"); k {
		t.Fatalf("Q1 should have been removed")
	}
	if k, _ := s.IsInboundKnown("email", "P1"); !k {
		t.Fatalf("P1 should remain")
	}
}

func TestInboundGuard(t *testing.T) {
	g := NewInboundGuard(GuardConfig{
		SelfAddress:         "Quartz@Example.Internal",
		Allowlist:           []string{"Alice@Example.com", "Ops@Example.Internal"},
		RequireAuth:         true,
		MaxRepliesPerWindow: 3,
		RateLimitWindow:     5 * time.Minute,
		InternalDomains:     []string{"example.internal"},
	})

	base := jmap.InboundMessage{
		Channel:         "email",
		ThreadID:        "T1",
		MessageID:       "M1",
		Sender:          "Alice Example <alice@example.com>",
		Subject:         "hi",
		Text:            "hello",
		IsAuthenticated: true,
		Headers:         map[string]string{},
	}

	if d := g.CheckInbound(base); !d.Allowed() {
		t.Fatalf("expected allowed, got %+v", d)
	}

	// Self-loop
	selfMsg := base
	selfMsg.Sender = "quartz@example.internal"
	if d := g.CheckInbound(selfMsg); d.Action != ActionIgnoreSelf {
		t.Fatalf("expected IGNORE_SELF, got %+v", d)
	}

	// Auto messages
	autoMsg := base
	autoMsg.Sender = "noreply@example.com"
	if d := g.CheckInbound(autoMsg); d.Action != ActionIgnoreAuto {
		t.Fatalf("expected IGNORE_AUTO for noreply, got %+v", d)
	}
	autoHdr := base
	autoHdr.Headers = map[string]string{"Auto-Submitted": "auto-replied"}
	if d := g.CheckInbound(autoHdr); d.Action != ActionIgnoreAuto {
		t.Fatalf("expected IGNORE_AUTO for header, got %+v", d)
	}

	// Spam
	spamMsg := base
	spamMsg.IsSpam = true
	if d := g.CheckInbound(spamMsg); d.Action != ActionRejectSpam {
		t.Fatalf("expected REJECT_SPAM, got %+v", d)
	}

	// Unauthenticated external sender
	unauth := base
	unauth.IsAuthenticated = false
	if d := g.CheckInbound(unauth); d.Action != ActionRejectUnauthenticated {
		t.Fatalf("expected REJECT_UNAUTHENTICATED, got %+v", d)
	}

	// Internal domain exception (no Authentication-Results header)
	internalNoHdr := base
	internalNoHdr.Sender = "ops@example.internal"
	internalNoHdr.IsAuthenticated = false
	internalNoHdr.Headers = map[string]string{}
	if d := g.CheckInbound(internalNoHdr); !d.Allowed() {
		t.Fatalf("expected internal domain exception allowed, got %+v", d)
	}

	// Internal domain with explicit failed Authentication-Results is NOT excused
	internalFailHdr := internalNoHdr
	internalFailHdr.Headers = map[string]string{"Authentication-Results": "spf=fail"}
	if d := g.CheckInbound(internalFailHdr); d.Action != ActionRejectUnauthenticated {
		t.Fatalf("expected REJECT_UNAUTHENTICATED when auth header present, got %+v", d)
	}

	// Untrusted sender
	untrusted := base
	untrusted.Sender = "mallory@evil.com"
	if d := g.CheckInbound(untrusted); d.Action != ActionRejectUntrusted {
		t.Fatalf("expected REJECT_UNTRUSTED, got %+v", d)
	}

	// Untrusted Reply-To
	badRT := base
	badRT.Headers = map[string]string{"Reply-To": "mallory@evil.com"}
	if d := g.CheckInbound(badRT); d.Action != ActionRejectUntrusted {
		t.Fatalf("expected REJECT_UNTRUSTED for Reply-To, got %+v", d)
	}

	// Rate limiting
	if d := g.CheckOutboundRate(2); !d.Allowed() {
		t.Fatalf("expected allowed under limit, got %+v", d)
	}
	if d := g.CheckOutboundRate(3); d.Action != ActionRateLimited {
		t.Fatalf("expected RATE_LIMITED at limit, got %+v", d)
	}
	if FormatRateLimitWindow(5*time.Minute) != "5m" || FormatRateLimitWindow(time.Hour) != "1h" {
		t.Fatalf("unexpected rate limit window formatting")
	}

	// Mid-turn abort classification
	if g.ClassifyMidTurn("STOP!\n\n-- \nSent from my iPhone") != IntentAbort {
		t.Fatalf("expected IntentAbort")
	}
	if g.ClassifyMidTurn("please check the logs too") != IntentNormal {
		t.Fatalf("expected IntentNormal")
	}
}

func TestFormatHelpers(t *testing.T) {
	if got := NormalizeSessionTitle("Re: Fwd: Re:  Deploy   status  ", 60); got != "Deploy status" {
		t.Fatalf("unexpected title: %q", got)
	}
	if got := NormalizeSessionTitle("Re: ", 60); got != "Email thread" {
		t.Fatalf("unexpected empty title: %q", got)
	}
	if got := NormalizeSessionTitle("123456789012345", 10); got != "123456789…" {
		t.Fatalf("unexpected truncated title: %q", got)
	}
	if !IsNoReply("") || !IsNoReply("  `NO_REPLY` ") || IsNoReply("hello") {
		t.Fatalf("IsNoReply check failed")
	}

	msg := jmap.InboundMessage{
		Channel: "email",
		Sender:  "Alice <Alice@Example.com>",
		Subject: `Check "build"`,
		Text:    "Please fix it",
	}
	prompt := FormatInboundPrompt(msg, []string{"/tmp/a.png"}, []string{"big.zip (too large)"}, true)
	if !strings.HasPrefix(prompt, `[channel:email from:alice@example.com subject:"Check 'build'"]`+"\n\nPlease fix it") {
		t.Fatalf("unexpected prompt:\n%s", prompt)
	}
	if !strings.Contains(prompt, "[attachments saved]\n- /tmp/a.png") {
		t.Fatalf("missing attachment section:\n%s", prompt)
	}
	if !strings.Contains(prompt, "[Note: Attachment(s) skipped: big.zip (too large)]") {
		t.Fatalf("missing skipped section:\n%s", prompt)
	}

	htmlOut := RenderMarkdownHTML("# Title\n\n**bold** and `code` <script>x</script>\n\n```diff\n+add\n-del\n@@ -1 +1 @@\n```\n\n| A | B |\n|---|---|\n| 1 | 2 |", "session: s1 · 1.2s")
	for _, want := range []string{
		"<h1>Title</h1>",
		"<strong>bold</strong>",
		"&lt;script&gt;x&lt;/script&gt;",
		"diff-add",
		"diff-del",
		"diff-hunk",
		"<th",
		"<td",
		"session: s1 · 1.2s",
		"prefers-color-scheme: dark",
	} {
		if !strings.Contains(htmlOut, want) {
			t.Fatalf("expected HTML to contain %q, got:\n%s", want, htmlOut)
		}
	}
}

type mockTransport struct {
	mu            sync.Mutex
	name          string
	selfAddress   string
	isKnown       func(string) bool
	filterUnknown func([]string) []string
	catchupMsgs   []jmap.InboundMessage
	liveCh        chan jmap.InboundMessage
	sentReplies   []jmap.OutboundReply
	sentNew       []jmap.OutboundMessage
	processed     []string
	discovered    bool
	closed        bool
	dlData        map[string][]byte
	onReply       func(jmap.OutboundReply)
}

func newMockTransport(self string) *mockTransport {
	return &mockTransport{
		name:        "email",
		selfAddress: self,
		liveCh:      make(chan jmap.InboundMessage, 16),
		dlData:      make(map[string][]byte),
	}
}

func (m *mockTransport) Name() string        { return m.name }
func (m *mockTransport) SelfAddress() string { return m.selfAddress }
func (m *mockTransport) SetKnownCheck(fn func(string) bool) {
	m.mu.Lock()
	m.isKnown = fn
	m.mu.Unlock()
}
func (m *mockTransport) SetUnknownFilter(fn func([]string) []string) {
	m.mu.Lock()
	m.filterUnknown = fn
	m.mu.Unlock()
}
func (m *mockTransport) DiscoverSession(_ context.Context) (*jmap.Session, error) {
	m.mu.Lock()
	m.discovered = true
	m.mu.Unlock()
	return &jmap.Session{AccountID: "acct1"}, nil
}
func (m *mockTransport) CatchUp(ctx context.Context, onMessage jmap.MessageHandler) (int, error) {
	m.mu.Lock()
	msgs := append([]jmap.InboundMessage(nil), m.catchupMsgs...)
	isKnown := m.isKnown
	m.mu.Unlock()
	count := 0
	for _, msg := range msgs {
		if isKnown != nil && isKnown(msg.MessageID) {
			continue
		}
		if err := onMessage(ctx, msg); err != nil {
			return count, err
		}
		count++
	}
	return count, nil
}
func (m *mockTransport) Start(ctx context.Context, onMessage jmap.MessageHandler) error {
	for {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case msg := <-m.liveCh:
			if err := onMessage(ctx, msg); err != nil {
				return err
			}
		}
	}
}
func (m *mockTransport) SendReply(_ context.Context, reply jmap.OutboundReply) (*string, error) {
	m.mu.Lock()
	m.sentReplies = append(m.sentReplies, reply)
	id := fmt.Sprintf("reply-%d", len(m.sentReplies))
	cb := m.onReply
	m.mu.Unlock()
	if cb != nil {
		cb(reply)
	}
	return &id, nil
}
func (m *mockTransport) SendNewThread(_ context.Context, msg jmap.OutboundMessage) (jmap.OutboundSent, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.sentNew = append(m.sentNew, msg)
	id := fmt.Sprintf("new-%d", len(m.sentNew))
	return jmap.OutboundSent{ThreadID: "T-new", MessageID: &id}, nil
}
func (m *mockTransport) SetKeywords(_ context.Context, _ string, _ map[string]*bool) error {
	return nil
}
func (m *mockTransport) MarkProcessed(_ context.Context, msg jmap.InboundMessage) error {
	m.mu.Lock()
	m.processed = append(m.processed, msg.MessageID)
	m.mu.Unlock()
	return nil
}
func (m *mockTransport) DownloadAttachment(_ context.Context, _ jmap.InboundMessage, att jmap.InboundAttachment, destDir string) (string, error) {
	m.mu.Lock()
	data, ok := m.dlData[att.AttachmentID]
	m.mu.Unlock()
	if !ok {
		return "", nil
	}
	dest := filepath.Join(destDir, SanitizeFilename(att.Filename))
	if err := os.WriteFile(dest, data, 0o600); err != nil {
		return "", err
	}
	return dest, nil
}
func (m *mockTransport) Close() error {
	m.mu.Lock()
	m.closed = true
	m.mu.Unlock()
	return nil
}

func TestGatewayLifecycleSerializationAndAttachments(t *testing.T) {
	dir := t.TempDir()
	store, err := NewStore(filepath.Join(dir, "state.db"))
	if err != nil {
		t.Fatalf("NewStore: %v", err)
	}
	defer store.Close()

	mt := newMockTransport("quartz@example.internal")
	// Existing baseline message that should be skipped on first startup when ProcessBacklog=false.
	mt.catchupMsgs = []jmap.InboundMessage{
		{
			Channel:         "email",
			ThreadID:        "T-old",
			MessageID:       "M-old",
			Sender:          "alice@example.com",
			Subject:         "Old history",
			Text:            "ignore me",
			IsAuthenticated: true,
		},
	}
	mt.dlData["att-1"] = []byte("hello attachment")

	guard := NewInboundGuard(GuardConfig{
		SelfAddress:         "quartz@example.internal",
		Allowlist:           []string{"alice@example.com"},
		RequireAuth:         true,
		MaxRepliesPerWindow: 10,
		RateLimitWindow:     5 * time.Minute,
	})

	var activeInThread int32
	var maxActive int32
	var mu sync.Mutex
	var seenReqs []TurnRequest

	handler := func(_ context.Context, req TurnRequest) (TurnResponse, error) {
		cur := atomic.AddInt32(&activeInThread, 1)
		for {
			prev := atomic.LoadInt32(&maxActive)
			if cur <= prev || atomic.CompareAndSwapInt32(&maxActive, prev, cur) {
				break
			}
		}
		time.Sleep(30 * time.Millisecond)
		atomic.AddInt32(&activeInThread, -1)

		mu.Lock()
		seenReqs = append(seenReqs, req)
		mu.Unlock()

		if strings.Contains(req.Prompt, "quiet") {
			return TurnResponse{SessionID: "sess-1", Text: "NO_REPLY"}, nil
		}
		return TurnResponse{
			SessionID: "sess-1",
			Text:      "Reply to: " + req.Message.Text,
		}, nil
	}

	gw := NewGateway(mt, store, guard, handler, GatewayConfig{
		Cwd:             dir,
		CatchupInterval: 10 * time.Second,
		ProcessBacklog:  false,
		NoReplyEnabled:  true,
	})

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() {
		done <- gw.Run(ctx)
	}()

	// Wait for discovery + baseline catch-up.
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if initd, _ := store.IsChannelInitialized("email"); initd {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	if initd, _ := store.IsChannelInitialized("email"); !initd {
		t.Fatalf("channel was not initialized")
	}
	if known, _ := store.IsInboundKnown("email", "M-old"); !known {
		t.Fatalf("expected M-old recorded as skipped")
	}

	// Send two concurrent messages on the same thread (M1 with attachment, M2 normal) + M3 NO_REPLY.
	size := int64(len("hello attachment"))
	mt.liveCh <- jmap.InboundMessage{
		Channel:         "email",
		ThreadID:        "T-live",
		MessageID:       "M-1",
		Sender:          "alice@example.com",
		Subject:         "Deploy",
		Text:            "first",
		IsAuthenticated: true,
		Attachments: []jmap.InboundAttachment{
			{AttachmentID: "att-1", Filename: "note.txt", ContentType: "text/plain", Size: &size},
		},
	}
	mt.liveCh <- jmap.InboundMessage{
		Channel:         "email",
		ThreadID:        "T-live",
		MessageID:       "M-2",
		Sender:          "alice@example.com",
		Subject:         "Re: Deploy",
		Text:            "second",
		IsAuthenticated: true,
	}
	mt.liveCh <- jmap.InboundMessage{
		Channel:         "email",
		ThreadID:        "T-live",
		MessageID:       "M-3",
		Sender:          "alice@example.com",
		Subject:         "Re: Deploy",
		Text:            "quiet",
		IsAuthenticated: true,
	}

	// Wait until all 3 messages are marked processed in store.
	deadline = time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		mt.mu.Lock()
		n := len(mt.processed)
		mt.mu.Unlock()
		if n >= 3 {
			break
		}
		time.Sleep(15 * time.Millisecond)
	}

	cancel()
	if err := <-done; err != nil {
		t.Fatalf("gateway Run exited with error: %v", err)
	}

	if got := atomic.LoadInt32(&maxActive); got != 1 {
		t.Fatalf("expected serialized per-thread execution (maxActive=1), got %d", got)
	}

	mu.Lock()
	defer mu.Unlock()
	if len(seenReqs) != 3 {
		t.Fatalf("expected 3 handled requests, got %d", len(seenReqs))
	}
	if !seenReqs[0].IsFirstTurn || len(seenReqs[0].DownloadedFiles) != 1 {
		t.Fatalf("expected first turn with 1 downloaded attachment, got isFirst=%v files=%v", seenReqs[0].IsFirstTurn, seenReqs[0].DownloadedFiles)
	}
	if seenReqs[1].IsFirstTurn || seenReqs[1].SessionID != "sess-1" {
		t.Fatalf("expected second turn to resume sess-1, got isFirst=%v session=%q", seenReqs[1].IsFirstTurn, seenReqs[1].SessionID)
	}

	mt.mu.Lock()
	defer mt.mu.Unlock()
	if len(mt.sentReplies) != 2 {
		t.Fatalf("expected 2 outbound replies (3rd was NO_REPLY), got %d", len(mt.sentReplies))
	}
	if mt.sentReplies[0].InReplyTo == nil || *mt.sentReplies[0].InReplyTo != "M-1" {
		t.Fatalf("expected InReplyTo=M-1, got %v", mt.sentReplies[0].InReplyTo)
	}
	if mt.sentReplies[0].Recipient == nil || *mt.sentReplies[0].Recipient != "alice@example.com" {
		t.Fatalf("expected Recipient=alice@example.com, got %v", mt.sentReplies[0].Recipient)
	}
	if !mt.closed {
		t.Fatalf("expected transport Close() called on shutdown")
	}
}

func TestCLIStatusAndFlags(t *testing.T) {
	dir := t.TempDir()
	dbPath := filepath.Join(dir, "state.db")
	store, err := NewStore(dbPath)
	if err != nil {
		t.Fatalf("NewStore: %v", err)
	}
	_, _ = store.UpsertThread("email", "T-42", "sess-42", "Quarterly Update", "M-42", "alice@example.com", "idle")
	_ = store.Close()

	var stdout, stderr bytes.Buffer
	code := RunCLI([]string{"status", "--state-db", dbPath}, CLIDeps{Stdout: &stdout, Stderr: &stderr})
	if code != 0 {
		t.Fatalf("status exited %d: %s", code, stderr.String())
	}
	if !strings.Contains(stdout.String(), "T-42") || !strings.Contains(stdout.String(), "sess-42") || !strings.Contains(stdout.String(), "Quarterly Update") {
		t.Fatalf("unexpected status output:\n%s", stdout.String())
	}

	// Missing --inbox fails cleanly with code 2.
	stdout.Reset()
	stderr.Reset()
	code = RunCLI([]string{"email", "--transport", "mailbox-proxy", "--proxy-socket", "/tmp/none.sock"}, CLIDeps{Stdout: &stdout, Stderr: &stderr})
	if code != 2 || !strings.Contains(stderr.String(), "--inbox is required") {
		t.Fatalf("expected exit 2 for missing --inbox, got %d: %s", code, stderr.String())
	}

	// Missing --allow fails cleanly with code 2.
	stdout.Reset()
	stderr.Reset()
	code = RunCLI([]string{
		"email",
		"--transport", "mailbox-proxy",
		"--proxy-socket", "/tmp/none.sock",
		"--inbox", "quartz@example.internal",
		"--acp-direct",
		"--acp-agent", "agy",
		"--provider", "anthropic",
		"--model", "claude",
		"--effort", "high",
		"--max-replies-per-hour", "5",
		"--require-auth=true",
	}, CLIDeps{Stdout: &stdout, Stderr: &stderr})
	if code != 2 || !strings.Contains(stderr.String(), "--allow") {
		t.Fatalf("expected exit 2 for missing --allow, got %d: %s", code, stderr.String())
	}

	// send missing --subject fails cleanly with code 2.
	stdout.Reset()
	stderr.Reset()
	code = RunCLI([]string{"send", "--inbox", "quartz@example.internal", "--to", "alice@example.com"}, CLIDeps{Stdout: &stdout, Stderr: &stderr})
	if code != 2 || !strings.Contains(stderr.String(), "--subject is required") {
		t.Fatalf("expected exit 2 for missing --subject, got %d: %s", code, stderr.String())
	}
}

func TestGatewayInterimAckTimerFiresOnce(t *testing.T) {
	dir := t.TempDir()
	store, err := NewStore(filepath.Join(dir, "state.db"))
	if err != nil {
		t.Fatalf("NewStore: %v", err)
	}
	defer store.Close()

	mt := newMockTransport("quartz@example.internal")
	guard := NewInboundGuard(GuardConfig{
		SelfAddress:         "quartz@example.internal",
		Allowlist:           []string{"alice@example.com"},
		RequireAuth:         true,
		MaxRepliesPerWindow: 10,
		RateLimitWindow:     5 * time.Minute,
	})

	ackSent := make(chan struct{}, 1)
	mt.onReply = func(r jmap.OutboundReply) {
		if strings.Contains(r.Text, "Still working") {
			select {
			case ackSent <- struct{}{}:
			default:
			}
		}
	}

	handler := func(_ context.Context, _ TurnRequest) (TurnResponse, error) {
		select {
		case <-ackSent:
		case <-time.After(2 * time.Second):
			return TurnResponse{}, fmt.Errorf("timed out waiting for interim ack")
		}
		return TurnResponse{SessionID: "sess-ack", Text: "Final answer"}, nil
	}

	gw := NewGateway(mt, store, guard, handler, GatewayConfig{
		Cwd:             dir,
		AckAfter:        20 * time.Millisecond,
		CatchupInterval: 10 * time.Second,
	})

	msg := jmap.InboundMessage{
		Channel:         "email",
		ThreadID:        "T-ack-slow",
		MessageID:       "M-ack-1",
		Sender:          "alice@example.com",
		Subject:         "Slow job",
		Text:            "run something slow",
		IsAuthenticated: true,
	}
	if err := gw.HandleInbound(context.Background(), msg); err != nil {
		t.Fatalf("HandleInbound: %v", err)
	}
	gw.Wait()

	mt.mu.Lock()
	defer mt.mu.Unlock()
	if len(mt.sentReplies) != 2 {
		t.Fatalf("expected 2 replies (1 interim ack + 1 final), got %d: %+v", len(mt.sentReplies), mt.sentReplies)
	}
	ack := mt.sentReplies[0]
	if !strings.Contains(ack.Text, "Still working") {
		t.Fatalf("expected interim ack text, got %q", ack.Text)
	}
	if ack.ThreadID != "T-ack-slow" || ack.InReplyTo == nil || *ack.InReplyTo != "M-ack-1" {
		t.Fatalf("unexpected ack threading: thread=%q inReplyTo=%v", ack.ThreadID, ack.InReplyTo)
	}
	if mt.sentReplies[1].Text != "Final answer" {
		t.Fatalf("expected final answer second, got %q", mt.sentReplies[1].Text)
	}
}

func TestGatewayInterimAckCancelledOnFastTurn(t *testing.T) {
	dir := t.TempDir()
	store, err := NewStore(filepath.Join(dir, "state.db"))
	if err != nil {
		t.Fatalf("NewStore: %v", err)
	}
	defer store.Close()

	mt := newMockTransport("quartz@example.internal")
	guard := NewInboundGuard(GuardConfig{
		SelfAddress:         "quartz@example.internal",
		Allowlist:           []string{"alice@example.com"},
		RequireAuth:         true,
		MaxRepliesPerWindow: 10,
		RateLimitWindow:     5 * time.Minute,
	})

	handler := func(_ context.Context, _ TurnRequest) (TurnResponse, error) {
		return TurnResponse{SessionID: "sess-fast", Text: "Quick answer"}, nil
	}

	gw := NewGateway(mt, store, guard, handler, GatewayConfig{
		Cwd:             dir,
		AckAfter:        2 * time.Second,
		CatchupInterval: 10 * time.Second,
	})

	msg := jmap.InboundMessage{
		Channel:         "email",
		ThreadID:        "T-ack-fast",
		MessageID:       "M-ack-2",
		Sender:          "alice@example.com",
		Subject:         "Fast job",
		Text:            "ping",
		IsAuthenticated: true,
	}
	if err := gw.HandleInbound(context.Background(), msg); err != nil {
		t.Fatalf("HandleInbound: %v", err)
	}
	gw.Wait()

	mt.mu.Lock()
	defer mt.mu.Unlock()
	if len(mt.sentReplies) != 1 {
		t.Fatalf("expected exactly 1 reply (0 interim acks), got %d", len(mt.sentReplies))
	}
	if mt.sentReplies[0].Text != "Quick answer" {
		t.Fatalf("unexpected reply text: %q", mt.sentReplies[0].Text)
	}
}

func TestGatewayInboundImageAndOutboundAttachments(t *testing.T) {
	dir := t.TempDir()
	store, err := NewStore(filepath.Join(dir, "state.db"))
	if err != nil {
		t.Fatalf("NewStore: %v", err)
	}
	defer store.Close()

	// Minimal valid 1x1 PNG bytes.
	pngBytes := []byte{
		0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a,
		0x00, 0x00, 0x00, 0x0d, 0x49, 0x48, 0x44, 0x52,
		0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01,
		0x08, 0x06, 0x00, 0x00, 0x00, 0x1f, 0x15, 0xc4,
		0x89, 0x00, 0x00, 0x00, 0x0a, 0x49, 0x44, 0x41,
		0x54, 0x78, 0x9c, 0x63, 0x00, 0x01, 0x00, 0x00,
		0x05, 0x00, 0x01, 0x0d, 0x0a, 0x2d, 0xb4, 0x00,
		0x00, 0x00, 0x00, 0x49, 0x45, 0x4e, 0x44, 0xae,
		0x42, 0x60, 0x82,
	}
	outPath := filepath.Join(dir, "report.png")
	if err := os.WriteFile(outPath, pngBytes, 0o600); err != nil {
		t.Fatalf("write outPath: %v", err)
	}

	mt := newMockTransport("quartz@example.internal")
	mt.dlData["img-1"] = pngBytes
	mt.dlData["txt-1"] = []byte("plain notes")

	guard := NewInboundGuard(GuardConfig{
		SelfAddress:         "quartz@example.internal",
		Allowlist:           []string{"alice@example.com"},
		RequireAuth:         true,
		MaxRepliesPerWindow: 10,
		RateLimitWindow:     5 * time.Minute,
	})

	var gotReq TurnRequest
	handler := func(_ context.Context, req TurnRequest) (TurnResponse, error) {
		gotReq = req
		return TurnResponse{
			SessionID: "sess-att",
			Text:      "Here is the chart",
			Attachments: []jmap.OutboundAttachment{
				{Path: outPath}, // ContentType and Filename intentionally empty
			},
		}, nil
	}

	gw := NewGateway(mt, store, guard, handler, GatewayConfig{
		Cwd:             dir,
		CatchupInterval: 10 * time.Second,
	})

	imgSize := int64(len(pngBytes))
	txtSize := int64(len("plain notes"))
	msg := jmap.InboundMessage{
		Channel:         "email",
		ThreadID:        "T-img",
		MessageID:       "M-img-1",
		Sender:          "alice@example.com",
		Subject:         "Image test",
		Text:            "see attached",
		IsAuthenticated: true,
		Attachments: []jmap.InboundAttachment{
			{AttachmentID: "img-1", Filename: "shot.png", ContentType: "image/png", Size: &imgSize},
			{AttachmentID: "txt-1", Filename: "notes.txt", ContentType: "text/plain", Size: &txtSize},
		},
	}
	if err := gw.HandleInbound(context.Background(), msg); err != nil {
		t.Fatalf("HandleInbound: %v", err)
	}
	gw.Wait()

	if len(gotReq.DownloadedFiles) != 2 {
		t.Fatalf("expected 2 downloaded files saved in scratch dir, got %v", gotReq.DownloadedFiles)
	}
	if len(gotReq.Images) != 1 {
		t.Fatalf("expected 1 InboundImage, got %d", len(gotReq.Images))
	}
	img := gotReq.Images[0]
	if img.Filename != "shot.png" || img.MimeType != "image/png" {
		t.Fatalf("unexpected image metadata: %+v", img)
	}
	decoded, err := base64.StdEncoding.DecodeString(img.DataBase64)
	if err != nil {
		t.Fatalf("invalid base64: %v", err)
	}
	if !bytes.Equal(decoded, pngBytes) {
		t.Fatalf("decoded PNG bytes mismatch")
	}

	mt.mu.Lock()
	defer mt.mu.Unlock()
	if len(mt.sentReplies) != 1 {
		t.Fatalf("expected 1 reply, got %d", len(mt.sentReplies))
	}
	atts := mt.sentReplies[0].Attachments
	if len(atts) != 1 {
		t.Fatalf("expected 1 outbound attachment, got %d", len(atts))
	}
	if atts[0].Path != outPath || atts[0].Filename != "report.png" || atts[0].ContentType != "image/png" {
		t.Fatalf("unexpected normalized outbound attachment: %+v", atts[0])
	}
}

func TestGatewayMidTurnAbortAndThreadEviction(t *testing.T) {
	dir := t.TempDir()
	store, err := NewStore(filepath.Join(dir, "channels.db"))
	if err != nil {
		t.Fatalf("NewStore: %v", err)
	}
	defer store.Close()

	mt := newMockTransport("quartz@example.internal")
	guard := NewInboundGuard(GuardConfig{
		SelfAddress: "quartz@example.internal",
		Allowlist:   []string{"alice@example.com"},
		RequireAuth: true,
	})

	started := make(chan struct{})
	canceled := make(chan struct{})
	handler := func(ctx context.Context, req TurnRequest) (TurnResponse, error) {
		close(started)
		<-ctx.Done()
		close(canceled)
		return TurnResponse{}, ctx.Err()
	}

	gw := NewGateway(mt, store, guard, handler, GatewayConfig{Cwd: dir})
	m1 := jmap.InboundMessage{
		Channel:         "email",
		ThreadID:        "T-abort",
		MessageID:       "M-abort-1",
		Sender:          "alice@example.com",
		Text:            "run a long task",
		IsAuthenticated: true,
	}
	if err := gw.HandleInbound(context.Background(), m1); err != nil {
		t.Fatalf("HandleInbound m1: %v", err)
	}
	select {
	case <-started:
	case <-time.After(3 * time.Second):
		t.Fatal("handler did not start")
	}

	m2 := jmap.InboundMessage{
		Channel:         "email",
		ThreadID:        "T-abort",
		MessageID:       "M-abort-2",
		Sender:          "alice@example.com",
		Text:            "stop",
		IsAuthenticated: true,
	}
	if err := gw.HandleInbound(context.Background(), m2); err != nil {
		t.Fatalf("HandleInbound m2: %v", err)
	}
	select {
	case <-canceled:
	case <-time.After(3 * time.Second):
		t.Fatal("expected mid-turn abort to cancel running handler")
	}
	gw.Wait()

	gw.mu.Lock()
	remaining := len(gw.threads)
	gw.mu.Unlock()
	if remaining != 0 {
		t.Fatalf("expected idle threads map to be empty, got %d", remaining)
	}
}

func TestGatewayShutdownKeepsQueued(t *testing.T) {
	dir := t.TempDir()
	store, err := NewStore(filepath.Join(dir, "channels.db"))
	if err != nil {
		t.Fatalf("NewStore: %v", err)
	}
	defer store.Close()

	mt := newMockTransport("quartz@example.internal")
	guard := NewInboundGuard(GuardConfig{
		SelfAddress: "quartz@example.internal",
		Allowlist:   []string{"alice@example.com"},
		RequireAuth: true,
	})

	ctx, cancel := context.WithCancel(context.Background())
	started := make(chan struct{})
	handler := func(turnCtx context.Context, req TurnRequest) (TurnResponse, error) {
		close(started)
		<-turnCtx.Done()
		return TurnResponse{}, turnCtx.Err()
	}

	gw := NewGateway(mt, store, guard, handler, GatewayConfig{Cwd: dir})
	m1 := jmap.InboundMessage{
		Channel:         "email",
		ThreadID:        "T-shut",
		MessageID:       "M-shut-1",
		Sender:          "alice@example.com",
		Text:            "hello",
		IsAuthenticated: true,
	}
	if err := gw.HandleInbound(ctx, m1); err != nil {
		t.Fatalf("HandleInbound: %v", err)
	}
	select {
	case <-started:
	case <-time.After(3 * time.Second):
		t.Fatal("handler did not start")
	}
	cancel()
	gw.Wait()

	var status string
	if err := store.db.QueryRow("SELECT status FROM inbound_messages WHERE channel='email' AND message_id='M-shut-1'").Scan(&status); err != nil {
		t.Fatalf("query inbound status: %v", err)
	}
	if status != "queued" {
		t.Fatalf("expected status 'queued' after shutdown cancel, got %q", status)
	}
}

func wakeTestGateway(t *testing.T, dir string, handler TurnHandler) (*ChannelGateway, *Store, *mockTransport) {
	t.Helper()
	store, err := NewStore(filepath.Join(dir, "state.db"))
	if err != nil {
		t.Fatalf("NewStore: %v", err)
	}
	mt := newMockTransport("quartz@example.internal")
	guard := NewInboundGuard(GuardConfig{
		SelfAddress: "quartz@example.internal",
		Allowlist:   []string{"alice@example.com"},
	})
	gw := NewGateway(mt, store, guard, handler, GatewayConfig{Cwd: dir, WakeDir: filepath.Join(dir, "wakes"), NoReplyEnabled: true})
	return gw, store, mt
}

func TestGatewayBackgroundWakePush(t *testing.T) {
	dir := t.TempDir()
	var mu sync.Mutex
	var seen []TurnRequest
	handler := func(_ context.Context, req TurnRequest) (TurnResponse, error) {
		mu.Lock()
		seen = append(seen, req)
		mu.Unlock()
		return TurnResponse{SessionID: req.SessionID, Text: "progress update"}, nil
	}
	gw, store, mt := wakeTestGateway(t, dir, handler)
	defer store.Close()
	if _, err := store.UpsertThread("email", "T-wake", "sess-wake", "Deploy", "M-last", "alice@example.com", "idle"); err != nil {
		t.Fatalf("UpsertThread: %v", err)
	}

	gw.HandleBackgroundWake("sess-wake", "[cron id:cron-1 schedule:\"10m\" run:1]\nCheck progress and email the user")
	gw.Wait()

	mu.Lock()
	if len(seen) != 1 {
		mu.Unlock()
		t.Fatalf("expected 1 wake turn, got %d", len(seen))
	}
	req := seen[0]
	mu.Unlock()
	if req.SessionID != "sess-wake" || req.Message.ThreadID != "T-wake" || req.Message.MessageID != "M-last" || !req.Message.BackgroundWake {
		t.Fatalf("wake turn routed wrong: session=%q thread=%q msg=%q wake=%v", req.SessionID, req.Message.ThreadID, req.Message.MessageID, req.Message.BackgroundWake)
	}
	if !strings.Contains(req.Prompt, "[quartz background wake]") || !strings.Contains(req.Prompt, "Check progress and email the user") {
		t.Fatalf("wake prompt missing notice: %q", req.Prompt)
	}
	mt.mu.Lock()
	defer mt.mu.Unlock()
	if len(mt.sentReplies) != 1 || mt.sentReplies[0].Text != "progress update" {
		t.Fatalf("expected 1 wake reply sent, got %+v", mt.sentReplies)
	}
	if mt.sentReplies[0].InReplyTo == nil || *mt.sentReplies[0].InReplyTo != "M-last" {
		t.Fatalf("wake reply should thread onto last user message, got %+v", mt.sentReplies[0].InReplyTo)
	}

	// Unknown sessions are dropped without running a turn.
	gw.HandleBackgroundWake("sess-nope", "notice")
	gw.Wait()
	mu.Lock()
	defer mu.Unlock()
	if len(seen) != 1 {
		t.Fatalf("unknown-session wake ran a turn: %d", len(seen))
	}
}

func TestGatewayWakeScanDueWakesCapsBatch(t *testing.T) {
	dir := t.TempDir()
	var mu sync.Mutex
	var seen []TurnRequest
	handler := func(_ context.Context, req TurnRequest) (TurnResponse, error) {
		mu.Lock()
		seen = append(seen, req)
		mu.Unlock()
		// Simulate Python consuming the wake: after its turn drains the
		// queued events, the watcher rewrites the wake file pending=false.
		_ = os.Remove(filepath.Join(dir, "wakes", req.SessionID+".json"))
		return TurnResponse{SessionID: req.SessionID, Text: "wake reply"}, nil
	}
	gw, store, _ := wakeTestGateway(t, dir, handler)
	defer store.Close()

	wakeDir := filepath.Join(dir, "wakes")
	if err := os.MkdirAll(wakeDir, 0o755); err != nil {
		t.Fatalf("mkdir wakes: %v", err)
	}
	for i := 1; i <= 4; i++ {
		sess := fmt.Sprintf("sess-%d", i)
		if _, err := store.UpsertThread("email", fmt.Sprintf("T-%d", i), sess, "Deploy", fmt.Sprintf("M-%d", i), "alice@example.com", "idle"); err != nil {
			t.Fatalf("UpsertThread %s: %v", sess, err)
		}
		body := []byte(fmt.Sprintf(`{"session_id":%q,"pending":true,"next_due":null}`, sess))
		if err := os.WriteFile(filepath.Join(wakeDir, sess+".json"), body, 0o644); err != nil {
			t.Fatalf("write wake file: %v", err)
		}
	}
	// A not-yet-due file must be ignored by both scans.
	if _, err := store.UpsertThread("email", "T-9", "sess-9", "Deploy", "M-9", "alice@example.com", "idle"); err != nil {
		t.Fatalf("UpsertThread sess-9: %v", err)
	}
	futureBody := []byte(fmt.Sprintf(`{"session_id":"sess-9","pending":false,"next_due":%d}`, time.Now().Add(time.Hour).Unix()))
	if err := os.WriteFile(filepath.Join(wakeDir, "sess-9.json"), futureBody, 0o644); err != nil {
		t.Fatalf("write future wake file: %v", err)
	}

	ctx := context.Background()
	if n := gw.scanDueWakes(ctx); n != maxWakesPerScan {
		t.Fatalf("first scan enqueued %d, want cap %d", n, maxWakesPerScan)
	}
	gw.Wait()
	mu.Lock()
	if len(seen) != maxWakesPerScan {
		mu.Unlock()
		t.Fatalf("expected %d wake turns after first scan, got %d", maxWakesPerScan, len(seen))
	}
	mu.Unlock()

	if n := gw.scanDueWakes(ctx); n != 1 {
		t.Fatalf("second scan enqueued %d, want remaining 1", n)
	}
	gw.Wait()
	mu.Lock()
	defer mu.Unlock()
	if len(seen) != 4 {
		t.Fatalf("expected 4 wake turns total, got %d", len(seen))
	}
	for _, req := range seen {
		if !req.Message.BackgroundWake {
			t.Fatalf("scan turn not marked BackgroundWake: %+v", req.Message)
		}
	}
}

func TestGatewayMixedCaseMessageIDHeader(t *testing.T) {
	dir := t.TempDir()
	sockPath := filepath.Join(dir, "status.sock")
	ln, err := net.Listen("unix", sockPath)
	if err != nil {
		t.Fatalf("listen unix: %v", err)
	}
	defer ln.Close()

	var mu sync.Mutex
	var gotIDs []string
	srv := &http.Server{
		Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			var body map[string]any
			if err := json.NewDecoder(r.Body).Decode(&body); err == nil {
				if id, ok := body["rfc_message_id"].(string); ok && id != "" {
					mu.Lock()
					gotIDs = append(gotIDs, id)
					mu.Unlock()
				}
			}
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"ok":true}`))
		}),
	}
	go func() { _ = srv.Serve(ln) }()
	defer srv.Close()

	store, err := NewStore(filepath.Join(dir, "channels.db"))
	if err != nil {
		t.Fatalf("NewStore: %v", err)
	}
	defer store.Close()

	mt := newMockTransport("quartz@example.internal")
	guard := NewInboundGuard(GuardConfig{
		SelfAddress: "quartz@example.internal",
		Allowlist:   []string{"alice@example.com"},
		RequireAuth: true,
	})
	handler := func(_ context.Context, req TurnRequest) (TurnResponse, error) {
		return TurnResponse{SessionID: "sess-hdr", Text: "ok"}, nil
	}
	gw := NewGateway(mt, store, guard, handler, GatewayConfig{Cwd: dir})
	gw.statusClient = NewStatusClient(sockPath)

	const wantID = "<MixedCase-123@Example.COM>"
	msg := jmap.InboundMessage{
		Channel:         "email",
		ThreadID:        "T-hdr",
		MessageID:       "M-hdr-1",
		Sender:          "alice@example.com",
		Text:            "hello",
		IsAuthenticated: true,
		Headers: map[string]string{
			"Message-ID": wantID,
		},
	}
	if err := gw.HandleInbound(context.Background(), msg); err != nil {
		t.Fatalf("HandleInbound: %v", err)
	}
	gw.Wait()

	mu.Lock()
	defer mu.Unlock()
	if len(gotIDs) == 0 {
		t.Fatalf("expected status client to receive rfc_message_id %q, got none", wantID)
	}
	for _, id := range gotIDs {
		if id != wantID {
			t.Fatalf("got rfc_message_id %q, want %q", id, wantID)
		}
	}
}

type blockingAckTransport struct {
	*mockTransport
	ackStarted  chan struct{}
	ackCanceled chan struct{}
	once        sync.Once
}

func (b *blockingAckTransport) SendReply(ctx context.Context, _ jmap.OutboundReply) (*string, error) {
	b.once.Do(func() { close(b.ackStarted) })
	<-ctx.Done()
	close(b.ackCanceled)
	return nil, ctx.Err()
}

func TestGatewayStopAckCancelsInFlightSendReply(t *testing.T) {
	bt := &blockingAckTransport{
		mockTransport: newMockTransport("quartz@example.internal"),
		ackStarted:    make(chan struct{}),
		ackCanceled:   make(chan struct{}),
	}
	gw := NewGateway(bt, nil, nil, nil, GatewayConfig{AckAfter: 10 * time.Millisecond})

	stopAck := gw.startAckTimer(context.Background(), "T-ack", "M-ack-1", "alice@example.com", "subj", "sess-ack")

	select {
	case <-bt.ackStarted:
	case <-time.After(2 * time.Second):
		t.Fatal("ack SendReply did not start")
	}

	done := make(chan struct{})
	go func() {
		stopAck()
		close(done)
	}()

	select {
	case <-bt.ackCanceled:
	case <-time.After(2 * time.Second):
		t.Fatal("stopAck did not cancel in-flight SendReply context")
	}
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("stopAck did not return promptly after canceling SendReply")
	}
}

func TestGatewayWakeScanCachesUnchangedAndPrunesRemoved(t *testing.T) {
	dir := t.TempDir()
	handler := func(_ context.Context, req TurnRequest) (TurnResponse, error) {
		return TurnResponse{SessionID: req.SessionID, Text: "ok"}, nil
	}
	gw, store, _ := wakeTestGateway(t, dir, handler)
	defer store.Close()

	wakeDir := filepath.Join(dir, "wakes")
	if err := os.MkdirAll(wakeDir, 0o755); err != nil {
		t.Fatalf("mkdir wakes: %v", err)
	}
	futurePath := filepath.Join(wakeDir, "sess-future.json")
	futureBody := []byte(fmt.Sprintf(`{"session_id":"sess-future","pending":false,"next_due":%d}`, time.Now().Add(time.Hour).Unix()))
	if err := os.WriteFile(futurePath, futureBody, 0o644); err != nil {
		t.Fatalf("write wake file: %v", err)
	}

	ctx := context.Background()
	if n := gw.scanDueWakes(ctx); n != 0 {
		t.Fatalf("expected 0 wakes, got %d", n)
	}
	gw.mu.Lock()
	cached, ok := gw.wakeCache["sess-future.json"]
	gw.mu.Unlock()
	if !ok || !cached.ok || cached.wf.SessionID != "sess-future" {
		t.Fatalf("expected wake file cached, got ok=%v cached=%+v", ok, cached)
	}

	// Corrupting the file bytes? Actually verify that removing the file prunes the cache.
	if err := os.Remove(futurePath); err != nil {
		t.Fatalf("remove wake file: %v", err)
	}
	if n := gw.scanDueWakes(ctx); n != 0 {
		t.Fatalf("expected 0 wakes after delete, got %d", n)
	}
	gw.mu.Lock()
	_, stillCached := gw.wakeCache["sess-future.json"]
	gw.mu.Unlock()
	if stillCached {
		t.Fatal("expected deleted wake file pruned from wakeCache")
	}
}

func TestGatewayRateLimitNoticeSentOnceAcrossIdleThreadQueue(t *testing.T) {
	dir := t.TempDir()
	store, err := NewStore(filepath.Join(dir, "state.db"))
	if err != nil {
		t.Fatalf("NewStore: %v", err)
	}
	defer store.Close()

	mt := newMockTransport("quartz@example.internal")
	guard := NewInboundGuard(GuardConfig{
		SelfAddress:         "quartz@example.internal",
		Allowlist:           []string{"peer@example.internal"},
		RequireAuth:         true,
		MaxRepliesPerWindow: 1,
		RateLimitWindow:     5 * time.Minute,
	})
	handler := func(_ context.Context, req TurnRequest) (TurnResponse, error) {
		return TurnResponse{SessionID: "sess-rl", Text: "normal reply"}, nil
	}
	gw := NewGateway(mt, store, guard, handler, GatewayConfig{
		Cwd:                 dir,
		MaxRepliesPerWindow: 1,
		RateLimitWindow:     5 * time.Minute,
		AckAfter:            time.Hour,
	})

	ctx := context.Background()
	makeMsg := func(id string) jmap.InboundMessage {
		return jmap.InboundMessage{
			Channel:         "email",
			ThreadID:        "T-rl",
			MessageID:       id,
			Sender:          "peer@example.internal",
			Subject:         "Loop test",
			Text:            "ping " + id,
			IsAuthenticated: true,
			Headers:         map[string]string{},
		}
	}

	// 1st message: allowed, sends 1 normal reply and hits the 1/5m limit.
	if err := gw.HandleInbound(ctx, makeMsg("M1")); err != nil {
		t.Fatalf("HandleInbound M1: %v", err)
	}
	gw.Wait()

	// 2nd message: rate-limited, sends 1 circuit-breaker notice, then threadQueue is deleted on idle.
	if err := gw.HandleInbound(ctx, makeMsg("M2")); err != nil {
		t.Fatalf("HandleInbound M2: %v", err)
	}
	gw.Wait()

	// 3rd message after idle cleanup: must NOT send a second circuit-breaker notice.
	if err := gw.HandleInbound(ctx, makeMsg("M3")); err != nil {
		t.Fatalf("HandleInbound M3: %v", err)
	}
	gw.Wait()

	mt.mu.Lock()
	replies := append([]jmap.OutboundReply(nil), mt.sentReplies...)
	mt.mu.Unlock()
	if len(replies) != 2 {
		t.Fatalf("expected 2 total replies (1 normal + 1 rate-limit notice), got %d: %+v", len(replies), replies)
	}
	if !strings.Contains(replies[1].Text, "circuit breaker tripped") {
		t.Fatalf("expected second reply to be rate-limit notice, got %q", replies[1].Text)
	}
}
