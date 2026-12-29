package mailboxproxy

import (
	"context"
	"os"
	"path/filepath"
	"slices"
	"sync"
	"testing"
	"time"

	"github.com/danielwijaya93/quartz/internal/jmap"
)

func testMsg(id string) jmap.InboundMessage {
	name := "Human"
	size := int64(5)
	return jmap.InboundMessage{
		Channel:         "email",
		ThreadID:        "t1",
		MessageID:       id,
		Sender:          "human@q.network",
		SenderName:      &name,
		Subject:         "Hi",
		Text:            "text-" + id,
		RawText:         "text-" + id,
		Timestamp:       "2026-12-28T00:00:00Z",
		Labels:          []string{"$seen"},
		Headers:         map[string]string{"X-Test": "1"},
		Attachments:     []jmap.InboundAttachment{{AttachmentID: "att-1", Filename: "a.txt", ContentType: "text/plain", Size: &size}},
		IsAuthenticated: true,
	}
}

type fakeAdapter struct {
	mu            sync.Mutex
	isKnown       func(string) bool
	filterUnknown func([]string) []string
	messages      []jmap.InboundMessage
	sentReplies   []jmap.OutboundReply
	sentReplyData [][]byte
	sentThreads   []jmap.OutboundMessage
	sentThrData   [][]byte
	marked        []string
	keywordsCalls []map[string]*bool
	closed        bool
}

func newFakeAdapter() *fakeAdapter {
	return &fakeAdapter{
		messages: []jmap.InboundMessage{testMsg("m1"), testMsg("m2")},
	}
}

func (f *fakeAdapter) Name() string        { return "email" }
func (f *fakeAdapter) SelfAddress() string { return "agent@q.network" }

func (f *fakeAdapter) SetKnownCheck(fn func(string) bool) {
	f.mu.Lock()
	f.isKnown = fn
	f.mu.Unlock()
}

func (f *fakeAdapter) SetUnknownFilter(fn func([]string) []string) {
	f.mu.Lock()
	f.filterUnknown = fn
	f.mu.Unlock()
}

func (f *fakeAdapter) DiscoverSession(_ context.Context) (*jmap.Session, error) {
	id := "id-1"
	email := "agent@q.network"
	return &jmap.Session{
		AccountID:       "acc-1",
		APIURL:          "https://example.invalid/jmap/",
		Capabilities:    []string{"urn:ietf:params:jmap:core"},
		MailboxesByRole: map[string]string{"inbox": "mb1", "drafts": "mb2", "sent": "mb3", "trash": "mb4"},
		JunkMailboxIDs:  []string{"mb-junk"},
		IdentityID:      &id,
		IdentityEmail:   &email,
	}, nil
}

func (f *fakeAdapter) CatchUp(ctx context.Context, onMessage jmap.MessageHandler) (int, error) {
	f.mu.Lock()
	isKnown := f.isKnown
	filterUnknown := f.filterUnknown
	msgs := slices.Clone(f.messages)
	f.mu.Unlock()

	ids := make([]string, len(msgs))
	byID := make(map[string]jmap.InboundMessage, len(msgs))
	for i, m := range msgs {
		ids[i] = m.MessageID
		byID[m.MessageID] = m
	}
	if filterUnknown != nil {
		ids = filterUnknown(ids)
	} else if isKnown != nil {
		var out []string
		for _, id := range ids {
			if !isKnown(id) {
				out = append(out, id)
			}
		}
		ids = out
	}
	for _, id := range ids {
		if err := onMessage(ctx, byID[id]); err != nil {
			return 0, err
		}
	}
	return len(ids), nil
}

func (f *fakeAdapter) Start(ctx context.Context, onMessage jmap.MessageHandler) error {
	if err := onMessage(ctx, f.messages[0]); err != nil {
		return err
	}
	<-ctx.Done()
	return ctx.Err()
}

func (f *fakeAdapter) SendReply(_ context.Context, reply jmap.OutboundReply) (*string, error) {
	var blobs [][]byte
	for _, a := range reply.Attachments {
		data, err := os.ReadFile(a.Path)
		if err != nil {
			return nil, err
		}
		blobs = append(blobs, data)
	}
	f.mu.Lock()
	f.sentReplies = append(f.sentReplies, reply)
	f.sentReplyData = append(f.sentReplyData, blobs...)
	f.mu.Unlock()
	id := "sent-reply-1"
	return &id, nil
}

func (f *fakeAdapter) SendNewThread(_ context.Context, msg jmap.OutboundMessage) (jmap.OutboundSent, error) {
	var blobs [][]byte
	for _, a := range msg.Attachments {
		data, err := os.ReadFile(a.Path)
		if err != nil {
			return jmap.OutboundSent{}, err
		}
		blobs = append(blobs, data)
	}
	f.mu.Lock()
	f.sentThreads = append(f.sentThreads, msg)
	f.sentThrData = append(f.sentThrData, blobs...)
	f.mu.Unlock()
	mid := "m-9"
	return jmap.OutboundSent{ThreadID: "t-9", MessageID: &mid}, nil
}

func (f *fakeAdapter) SetKeywords(_ context.Context, _ string, keywords map[string]*bool) error {
	f.mu.Lock()
	f.keywordsCalls = append(f.keywordsCalls, keywords)
	f.mu.Unlock()
	return nil
}

func (f *fakeAdapter) MarkProcessed(_ context.Context, msg jmap.InboundMessage) error {
	f.mu.Lock()
	f.marked = append(f.marked, msg.MessageID)
	f.mu.Unlock()
	return nil
}

func (f *fakeAdapter) DownloadAttachment(_ context.Context, _ jmap.InboundMessage, att jmap.InboundAttachment, destDir string) (string, error) {
	p := filepath.Join(destDir, att.Filename)
	if err := os.WriteFile(p, []byte("download-bytes"), 0o600); err != nil {
		return "", err
	}
	return p, nil
}

func (f *fakeAdapter) Close() error {
	f.mu.Lock()
	f.closed = true
	f.mu.Unlock()
	return nil
}

func newPair(t *testing.T, allowedUIDs []int) (*fakeAdapter, *Server, *Client, string) {
	t.Helper()
	fake := newFakeAdapter()
	sock := filepath.Join(t.TempDir(), "proxy.sock")
	if allowedUIDs == nil {
		allowedUIDs = []int{os.Getuid()}
	}
	srv := NewServer(fake, sock, allowedUIDs)
	if err := srv.Start(); err != nil {
		t.Fatalf("server.Start: %v", err)
	}
	cli := NewClient(sock, "email", "agent@q.network")
	t.Cleanup(func() {
		_ = cli.Close()
		_ = srv.Close()
	})
	return fake, srv, cli, sock
}

func TestProxyDiscoverAndIdentity(t *testing.T) {
	_, _, cli, _ := newPair(t, nil)
	sess, err := cli.DiscoverSession(context.Background())
	if err != nil {
		t.Fatalf("DiscoverSession: %v", err)
	}
	if sess.AccountID != "acc-1" || sess.IdentityID == nil || *sess.IdentityID != "id-1" {
		t.Fatalf("unexpected session: %+v", sess)
	}
	if sess.MailboxesByRole["inbox"] != "mb1" || !slices.Equal(sess.JunkMailboxIDs, []string{"mb-junk"}) {
		t.Fatalf("unexpected mailboxes/junk: %+v", sess)
	}
}

func TestProxyCatchUpWithKnownFilterReverseRPC(t *testing.T) {
	_, _, cli, _ := newPair(t, nil)
	cli.SetKnownCheck(func(id string) bool { return id == "m1" })
	var seen []jmap.InboundMessage
	count, err := cli.CatchUp(context.Background(), func(_ context.Context, msg jmap.InboundMessage) error {
		seen = append(seen, msg)
		return nil
	})
	if err != nil {
		t.Fatalf("CatchUp: %v", err)
	}
	if count != 1 || len(seen) != 1 || seen[0].MessageID != "m2" {
		t.Fatalf("unexpected catch_up: count=%d seen=%+v", count, seen)
	}
	if seen[0].Headers["X-Test"] != "1" || len(seen[0].Attachments) != 1 || seen[0].Attachments[0].Filename != "a.txt" {
		t.Fatalf("unexpected message fields: %+v", seen[0])
	}
}

func TestProxyStartPushAndClientCloseDoesNotPoisonAdapter(t *testing.T) {
	fake, _, cli, sock := newPair(t, nil)
	got := make(chan jmap.InboundMessage, 1)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() {
		done <- cli.Start(ctx, func(_ context.Context, msg jmap.InboundMessage) error {
			got <- msg
			return nil
		})
	}()
	select {
	case msg := <-got:
		if msg.MessageID != "m1" {
			t.Fatalf("unexpected pushed msg: %+v", msg)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for pushed message")
	}
	_ = cli.Close()
	cancel()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("Start did not return after Close")
	}
	fake.mu.Lock()
	closed := fake.closed
	fake.mu.Unlock()
	if closed {
		t.Fatal("client disconnect must not close shared adapter")
	}

	// Second client can still use the proxy.
	cli2 := NewClient(sock, "email", "")
	defer cli2.Close()
	sess, err := cli2.DiscoverSession(context.Background())
	if err != nil || sess.AccountID != "acc-1" {
		t.Fatalf("cli2 DiscoverSession failed: %+v, %v", sess, err)
	}
	if cli2.SelfAddress() != "agent@q.network" {
		t.Fatalf("expected info lookup to populate self_address, got %q", cli2.SelfAddress())
	}
}

func TestProxySendAttachmentsMarkDownload(t *testing.T) {
	fake, _, cli, _ := newPair(t, nil)
	ctx := context.Background()
	tmp := t.TempDir()
	src := filepath.Join(tmp, "hello.txt")
	if err := os.WriteFile(src, []byte("hello-att"), 0o600); err != nil {
		t.Fatal(err)
	}
	att := jmap.OutboundAttachment{Path: src, Filename: "hello.txt", ContentType: "text/plain"}
	inReplyTo := "m2"
	recip := "human@q.network"
	res, err := cli.SendReply(ctx, jmap.OutboundReply{
		ThreadID:    "t1",
		InReplyTo:   &inReplyTo,
		Text:        "hi",
		Recipient:   &recip,
		Attachments: []jmap.OutboundAttachment{att},
	})
	if err != nil || res == nil || *res != "sent-reply-1" {
		t.Fatalf("SendReply = %v, %v", res, err)
	}
	fake.mu.Lock()
	gotBlob := string(fake.sentReplyData[0])
	fake.mu.Unlock()
	if gotBlob != "hello-att" {
		t.Fatalf("unexpected reply attachment bytes: %q", gotBlob)
	}

	sent, err := cli.SendNewThread(ctx, jmap.OutboundMessage{
		Recipient:   "human@q.network",
		Subject:     "S",
		Text:        "body",
		Attachments: []jmap.OutboundAttachment{att},
	})
	if err != nil || sent.ThreadID != "t-9" || sent.MessageID == nil || *sent.MessageID != "m-9" {
		t.Fatalf("SendNewThread = %+v, %v", sent, err)
	}

	msg := testMsg("m1")
	if err := cli.MarkProcessed(ctx, msg); err != nil {
		t.Fatalf("MarkProcessed: %v", err)
	}
	tr := true
	if err := cli.SetKeywords(ctx, "m1", map[string]*bool{"$seen": &tr}); err != nil {
		t.Fatalf("SetKeywords: %v", err)
	}
	fake.mu.Lock()
	marked := slices.Clone(fake.marked)
	kwLen := len(fake.keywordsCalls)
	fake.mu.Unlock()
	if !slices.Equal(marked, []string{"m1"}) || kwLen != 1 {
		t.Fatalf("unexpected marked=%v kwLen=%d", marked, kwLen)
	}

	dlDir := filepath.Join(tmp, "dl")
	outPath, err := cli.DownloadAttachment(ctx, msg, msg.Attachments[0], dlDir)
	if err != nil {
		t.Fatalf("DownloadAttachment: %v", err)
	}
	data, err := os.ReadFile(outPath)
	if err != nil || string(data) != "download-bytes" {
		t.Fatalf("DownloadAttachment content = %q, %v", string(data), err)
	}
}

func TestProxyRejectsWrongUID(t *testing.T) {
	_, _, cli, _ := newPair(t, []int{os.Getuid() + 99991})
	if _, err := cli.DiscoverSession(context.Background()); err == nil {
		t.Fatal("expected wrong UID to be rejected by SO_PEERCRED")
	}
}

func TestProxyEventHandlerCanCallRPCWithoutDeadlock(t *testing.T) {
	fake, _, cli, _ := newPair(t, nil)
	done := make(chan struct{})
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go func() {
		_ = cli.Start(ctx, func(evCtx context.Context, msg jmap.InboundMessage) error {
			if err := cli.MarkProcessed(evCtx, msg); err != nil {
				return err
			}
			close(done)
			return nil
		})
	}()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("deadlock: RPC from event handler timed out")
	}
	fake.mu.Lock()
	marked := slices.Clone(fake.marked)
	fake.mu.Unlock()
	if !slices.Equal(marked, []string{"m1"}) {
		t.Fatalf("expected m1 marked, got %v", marked)
	}
}

func TestParseCLIFlags(t *testing.T) {
	cfg, err := parseCLIFlags([]string{
		"--socket", "/run/quartz-mail-agy/agy.sock",
		"--inbox", "agy@q.systems",
		"--jmap-url", "https://dw-yoga.tail67cef1.ts.net",
		"--password-file", "/etc/quartz-channels/agy.password",
		"--allowed-uid", "1000",
		"--allowed-uid", "1001",
	})
	if err != nil {
		t.Fatalf("parseCLIFlags: %v", err)
	}
	if cfg.SocketPath != "/run/quartz-mail-agy/agy.sock" ||
		cfg.Inbox != "agy@q.systems" ||
		cfg.JmapUsername != "agy@q.systems" ||
		cfg.JmapURL != "https://dw-yoga.tail67cef1.ts.net" ||
		cfg.PasswordFile != "/etc/quartz-channels/agy.password" ||
		!slices.Equal(cfg.AllowedUIDs, []int{1000, 1001}) {
		t.Fatalf("unexpected CLI config: %+v", cfg)
	}

	// Missing required flag fails.
	if _, err := parseCLIFlags([]string{"--socket", "/tmp/a.sock"}); err == nil {
		t.Fatal("expected error for missing --inbox")
	}
}
