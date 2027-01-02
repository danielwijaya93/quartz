package mailboxproxy

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"io"
	"net"
	"os"
	"path/filepath"
	"runtime"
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
	onStart       func(ctx context.Context)
	onStartExit   func()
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
	f.mu.Lock()
	onStart := f.onStart
	onStartExit := f.onStartExit
	f.mu.Unlock()
	if onStart != nil {
		onStart(ctx)
	}
	if onStartExit != nil {
		defer onStartExit()
	}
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
		"--inbox", "agy@example.com",
		"--jmap-url", "https://host.example.ts.net",
		"--password-file", "/etc/quartz-channels/agy.password",
		"--allowed-uid", "1000",
		"--allowed-uid", "1001",
	})
	if err != nil {
		t.Fatalf("parseCLIFlags: %v", err)
	}
	if cfg.SocketPath != "/run/quartz-mail-agy/agy.sock" ||
		cfg.Inbox != "agy@example.com" ||
		cfg.JmapUsername != "agy@example.com" ||
		cfg.JmapURL != "https://host.example.ts.net" ||
		cfg.PasswordFile != "/etc/quartz-channels/agy.password" ||
		!slices.Equal(cfg.AllowedUIDs, []int{1000, 1001}) {
		t.Fatalf("unexpected CLI config: %+v", cfg)
	}

	// Missing required flag fails.
	if _, err := parseCLIFlags([]string{"--socket", "/tmp/a.sock"}); err == nil {
		t.Fatal("expected error for missing --inbox")
	}
}

func TestProxyStartReplacementNoDeadlock(t *testing.T) {
	fake, _, cli1, sock := newPair(t, nil)
	firstEntered := make(chan struct{})
	firstExited := make(chan struct{})
	secondEntered := make(chan struct{})
	var startCount sync.Mutex
	n := 0
	fake.mu.Lock()
	fake.onStart = func(_ context.Context) {
		startCount.Lock()
		n++
		idx := n
		startCount.Unlock()
		if idx == 1 {
			close(firstEntered)
		} else if idx == 2 {
			close(secondEntered)
		}
	}
	fake.onStartExit = func() {
		startCount.Lock()
		idx := n
		startCount.Unlock()
		if idx == 1 {
			close(firstExited)
		}
	}
	fake.mu.Unlock()

	ctx1, cancel1 := context.WithCancel(context.Background())
	defer cancel1()
	cli1Done := make(chan error, 1)
	go func() {
		cli1Done <- cli1.Start(ctx1, func(_ context.Context, _ jmap.InboundMessage) error {
			return nil
		})
	}()
	select {
	case <-firstEntered:
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for first start")
	}

	// Replace active start from a second client while also running catch_up.
	cli2 := NewClient(sock, "email", "agent@q.network")
	defer cli2.Close()
	cli2.SetKnownCheck(func(id string) bool { return id == "m1" })

	catchUpErr := make(chan error, 1)
	go func() {
		cli3 := NewClient(sock, "email", "agent@q.network")
		defer cli3.Close()
		_, err := cli3.CatchUp(context.Background(), func(_ context.Context, _ jmap.InboundMessage) error {
			return nil
		})
		catchUpErr <- err
	}()

	ctx2, cancel2 := context.WithCancel(context.Background())
	defer cancel2()
	cli2Done := make(chan error, 1)
	go func() {
		cli2Done <- cli2.Start(ctx2, func(_ context.Context, _ jmap.InboundMessage) error {
			return nil
		})
	}()

	select {
	case <-firstExited:
	case <-time.After(5 * time.Second):
		t.Fatal("deadlock or leak: first start did not exit on replacement")
	}
	select {
	case <-secondEntered:
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for second start")
	}
	if err := <-catchUpErr; err != nil {
		t.Fatalf("concurrent CatchUp failed: %v", err)
	}

	cancel2()
	select {
	case <-cli2Done:
	case <-time.After(5 * time.Second):
		t.Fatal("second Start did not exit after cancel")
	}
	cancel1()
	<-cli1Done
}

func TestProxyFilterUnknownFailsOpen(t *testing.T) {
	fake := newFakeAdapter()
	srv := NewServer(fake, filepath.Join(t.TempDir(), "unused.sock"), []int{os.Getuid()})

	cases := []struct {
		name string
		resp any
		err  error
	}{
		{name: "rpc_error", err: os.ErrClosed},
		{name: "non_array", resp: "not-a-list"},
		{name: "nil_resp", resp: nil},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			clientEnd, serverEnd := net.Pipe()
			defer clientEnd.Close()
			defer serverEnd.Close()

			peer := newRPCConn(clientEnd, func(_ context.Context, method string, _ map[string]any) (any, error) {
				if method != "filter_unknown" {
					t.Fatalf("unexpected reverse method %q", method)
				}
				return tc.resp, tc.err
			}, nil)
			go peer.run()
			defer peer.close()

			srvConn := newRPCConn(serverEnd, nil, nil)
			go srvConn.run()
			defer srvConn.close()

			fp := srv.installFilterBridges(srvConn, false, true)
			ids := []string{"m1", "m2", "m3"}
			got := fp.unknown(ids)
			if !slices.Equal(got, ids) {
				t.Fatalf("filter_unknown(%s) = %v, want fail-open %v", tc.name, got, ids)
			}
		})
	}
}

func TestProxyDownloadAttachmentDoesNotOverwriteExisting(t *testing.T) {
	_, _, cli, _ := newPair(t, nil)
	ctx := context.Background()
	dlDir := t.TempDir()
	existing := filepath.Join(dlDir, "a.txt")
	if err := os.WriteFile(existing, []byte("existing-bytes"), 0o600); err != nil {
		t.Fatal(err)
	}

	msg := testMsg("m1")
	const downloads = 4
	paths := make([]string, downloads)
	errs := make([]error, downloads)
	var wg sync.WaitGroup
	for i := 0; i < downloads; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			paths[idx], errs[idx] = cli.DownloadAttachment(ctx, msg, msg.Attachments[0], dlDir)
		}(i)
	}
	wg.Wait()

	data, err := os.ReadFile(existing)
	if err != nil {
		t.Fatal(err)
	}
	if string(data) != "existing-bytes" {
		t.Fatalf("existing file was overwritten: got %q", string(data))
	}

	seen := make(map[string]bool, downloads)
	for i := 0; i < downloads; i++ {
		if errs[i] != nil {
			t.Fatalf("download %d failed: %v", i, errs[i])
		}
		if paths[i] == existing {
			t.Fatalf("download %d returned existing path %q", i, paths[i])
		}
		if seen[paths[i]] {
			t.Fatalf("duplicate download path %q", paths[i])
		}
		seen[paths[i]] = true
		got, err := os.ReadFile(paths[i])
		if err != nil || string(got) != "download-bytes" {
			t.Fatalf("download %d content = %q, %v", i, string(got), err)
		}
	}
}

type streamingFakeAdapter struct {
	fakeAdapter
	lastUploadHash string
	lastUploadSize int64
	downloadSource string
	downloadEmpty  bool
	downloadErr    error
}

func fileSHA256(path string) (string, int64, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", 0, err
	}
	defer f.Close()
	h := sha256.New()
	n, err := io.Copy(h, f)
	if err != nil {
		return "", 0, err
	}
	return hex.EncodeToString(h.Sum(nil)), n, nil
}

func writeDeterministicFile(t testing.TB, path string, size int64) string {
	t.Helper()
	f, err := os.OpenFile(path, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, 0o600)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	h := sha256.New()
	chunk := make([]byte, 1024*1024)
	for i := range chunk {
		chunk[i] = byte((i*31 + 17) & 0xff)
	}
	rem := size
	var block byte
	for rem > 0 {
		n := int64(len(chunk))
		if n > rem {
			n = rem
		}
		chunk[0] = block
		block++
		if _, err := f.Write(chunk[:n]); err != nil {
			t.Fatal(err)
		}
		_, _ = h.Write(chunk[:n])
		rem -= n
	}
	return hex.EncodeToString(h.Sum(nil))
}

func (f *streamingFakeAdapter) SendNewThread(_ context.Context, msg jmap.OutboundMessage) (jmap.OutboundSent, error) {
	if len(msg.Attachments) > 0 {
		sum, n, err := fileSHA256(msg.Attachments[0].Path)
		if err != nil {
			return jmap.OutboundSent{}, err
		}
		f.mu.Lock()
		f.lastUploadHash = sum
		f.lastUploadSize = n
		f.mu.Unlock()
	}
	mid := "m-stream"
	return jmap.OutboundSent{ThreadID: "t-stream", MessageID: &mid}, nil
}

func (f *streamingFakeAdapter) DownloadAttachment(_ context.Context, _ jmap.InboundMessage, _ jmap.InboundAttachment, _ string) (string, error) {
	f.mu.Lock()
	err := f.downloadErr
	empty := f.downloadEmpty
	src := f.downloadSource
	f.mu.Unlock()
	if err != nil {
		return "", err
	}
	if empty {
		return "", nil
	}
	return src, nil
}

func newStreamingPair(t testing.TB) (*streamingFakeAdapter, *Server, *Client) {
	t.Helper()
	fake := &streamingFakeAdapter{
		fakeAdapter: *newFakeAdapter(),
	}
	sock := filepath.Join(t.TempDir(), "proxy.sock")
	srv := NewServer(fake, sock, []int{os.Getuid()})
	if err := srv.Start(); err != nil {
		t.Fatalf("server.Start: %v", err)
	}
	cli := NewClient(sock, "email", "agent@q.network")
	t.Cleanup(func() {
		_ = cli.Close()
		_ = srv.Close()
	})
	return fake, srv, cli
}

func TestProxy50MiBAttachmentRoundTrip(t *testing.T) {
	const size = 50 * 1024 * 1024
	fake, _, cli := newStreamingPair(t)
	tmp := t.TempDir()
	src := filepath.Join(tmp, "big.bin")
	wantHash := writeDeterministicFile(t, src, size)

	fake.mu.Lock()
	fake.downloadSource = src
	fake.mu.Unlock()

	ctx := context.Background()
	runtime.GC()
	var m0, m1 runtime.MemStats
	runtime.ReadMemStats(&m0)
	t0 := time.Now()
	_, err := cli.SendNewThread(ctx, jmap.OutboundMessage{
		Recipient:   "human@q.network",
		Subject:     "50 MiB",
		Text:        "binary stream",
		Attachments: []jmap.OutboundAttachment{{Path: src, Filename: "big.bin", ContentType: "application/octet-stream"}},
	})
	upDur := time.Since(t0)
	runtime.ReadMemStats(&m1)
	if err != nil {
		t.Fatalf("SendNewThread 50 MiB failed: %v", err)
	}
	fake.mu.Lock()
	gotUpHash, gotUpSize := fake.lastUploadHash, fake.lastUploadSize
	fake.mu.Unlock()
	if gotUpSize != size || gotUpHash != wantHash {
		t.Fatalf("upload mismatch: size=%d (want %d) hash=%s (want %s)", gotUpSize, size, gotUpHash, wantHash)
	}

	dlDir := filepath.Join(tmp, "dl")
	msg := testMsg("m-big")
	att := jmap.InboundAttachment{AttachmentID: "att-big", Filename: "big.bin", ContentType: "application/octet-stream"}
	runtime.GC()
	var m2, m3 runtime.MemStats
	runtime.ReadMemStats(&m2)
	t1 := time.Now()
	dlPath, err := cli.DownloadAttachment(ctx, msg, att, dlDir)
	dlDur := time.Since(t1)
	runtime.ReadMemStats(&m3)
	if err != nil {
		t.Fatalf("DownloadAttachment 50 MiB failed: %v", err)
	}
	gotDlHash, gotDlSize, err := fileSHA256(dlPath)
	if err != nil {
		t.Fatal(err)
	}
	if gotDlSize != size || gotDlHash != wantHash {
		t.Fatalf("download mismatch: size=%d (want %d) hash=%s (want %s)", gotDlSize, size, gotDlHash, wantHash)
	}
	t.Logf("50 MiB upload: %v (%.1f MiB/s) totalAlloc=%.2f MiB mallocs=%d",
		upDur, 50.0/upDur.Seconds(), float64(m1.TotalAlloc-m0.TotalAlloc)/1024/1024, m1.Mallocs-m0.Mallocs)
	t.Logf("50 MiB download: %v (%.1f MiB/s) totalAlloc=%.2f MiB mallocs=%d",
		dlDur, 50.0/dlDur.Seconds(), float64(m3.TotalAlloc-m2.TotalAlloc)/1024/1024, m3.Mallocs-m2.Mallocs)
}

func TestProxyEmptyAttachmentAndMissingDownloadAndPartialAbort(t *testing.T) {
	fake, _, cli := newStreamingPair(t)
	tmp := t.TempDir()
	emptyFile := filepath.Join(tmp, "empty.bin")
	if err := os.WriteFile(emptyFile, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	fake.mu.Lock()
	fake.downloadSource = emptyFile
	fake.mu.Unlock()

	ctx := context.Background()
	if _, err := cli.SendNewThread(ctx, jmap.OutboundMessage{
		Recipient:   "human@q.network",
		Subject:     "empty",
		Text:        "body",
		Attachments: []jmap.OutboundAttachment{{Path: emptyFile, Filename: "empty.bin", ContentType: "application/octet-stream"}},
	}); err != nil {
		t.Fatalf("SendNewThread 0-byte failed: %v", err)
	}
	fake.mu.Lock()
	gotSize := fake.lastUploadSize
	fake.mu.Unlock()
	if gotSize != 0 {
		t.Fatalf("expected 0-byte upload, got %d", gotSize)
	}

	dlDir := filepath.Join(tmp, "dl")
	msg := testMsg("m-empty")
	att := jmap.InboundAttachment{AttachmentID: "att-empty", Filename: "empty.bin", ContentType: "application/octet-stream"}
	dlPath, err := cli.DownloadAttachment(ctx, msg, att, dlDir)
	if err != nil {
		t.Fatalf("DownloadAttachment 0-byte failed: %v", err)
	}
	info, err := os.Stat(dlPath)
	if err != nil || info.Size() != 0 {
		t.Fatalf("expected 0-byte download file, got info=%v err=%v", info, err)
	}

	// Server returning empty path must not create a file.
	fake.mu.Lock()
	fake.downloadEmpty = true
	fake.mu.Unlock()
	dlNoneDir := filepath.Join(tmp, "dl-none")
	gotNone, err := cli.DownloadAttachment(ctx, msg, att, dlNoneDir)
	if err != nil || gotNone != "" {
		t.Fatalf("expected empty path when server skipped attachment, got %q err=%v", gotNone, err)
	}
	if _, err := os.Stat(dlNoneDir); !os.IsNotExist(err) {
		t.Fatalf("expected dest dir not created when server skipped attachment, err=%v", err)
	}

	// Partial upload failure (valid + missing) must abort cleanly and return error.
	missing := filepath.Join(tmp, "does-not-exist.bin")
	if _, err := cli.SendReply(ctx, jmap.OutboundReply{
		ThreadID: "t1",
		Text:     "hi",
		Attachments: []jmap.OutboundAttachment{
			{Path: emptyFile, Filename: "empty.bin", ContentType: "application/octet-stream"},
			{Path: missing, Filename: "missing.bin", ContentType: "application/octet-stream"},
		},
	}); err == nil {
		t.Fatal("expected SendReply with missing attachment to return error")
	}
}

func benchmarkProxyUpload(b *testing.B, mb int64) {
	fake, _, cli := newStreamingPair(b)
	size := mb * 1024 * 1024
	src := filepath.Join(b.TempDir(), "bench.bin")
	wantHash := writeDeterministicFile(b, src, size)
	ctx := context.Background()
	msg := jmap.OutboundMessage{
		Recipient:   "human@q.network",
		Subject:     "bench",
		Text:        "body",
		Attachments: []jmap.OutboundAttachment{{Path: src, Filename: "bench.bin", ContentType: "application/octet-stream"}},
	}
	b.SetBytes(size)
	b.ReportAllocs()
	b.ResetTimer()
	for i := 0; i < b.N; i++ {
		if _, err := cli.SendNewThread(ctx, msg); err != nil {
			b.Fatalf("SendNewThread: %v", err)
		}
		fake.mu.Lock()
		h := fake.lastUploadHash
		fake.mu.Unlock()
		if h != wantHash {
			b.Fatalf("hash mismatch: got %s want %s", h, wantHash)
		}
	}
}

func BenchmarkProxyAttachment10MiB(b *testing.B) {
	benchmarkProxyUpload(b, 10)
}

func BenchmarkProxyAttachment50MiB(b *testing.B) {
	benchmarkProxyUpload(b, 50)
}
