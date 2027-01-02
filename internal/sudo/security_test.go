package sudo

import (
	"context"
	"errors"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"
)

func TestReqSockRejectsUnauthorizedUIDWithoutReadingPayload(t *testing.T) {
	tmp := t.TempDir()
	cfg := BrokerConfig{
		RPID:               "laptop.tail999.ts.net",
		Origin:             "https://laptop.tail999.ts.net:9443",
		AllowedUIDs:        []uint32{uint32(os.Getuid()) + 1},
		ReqSock:            filepath.Join(tmp, "req.sock"),
		CtrlSock:           filepath.Join(tmp, "ctrl.sock"),
		CredentialsFile:    filepath.Join(tmp, "credentials.json"),
		AuditLog:           filepath.Join(tmp, "audit.jsonl"),
		ExecCWD:            tmp,
		RequestTimeoutS:    60,
		CmdTimeoutS:        15,
		OutputTailBytes:    DefaultOutputTailBytes,
		TrustedDirs:        TrustedBinDirs,
		CheckRootOwnership: true,
	}

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- ServeBroker(ctx, cfg, 0) }()

	for i := 0; i < 50; i++ {
		if _, err := os.Stat(cfg.ReqSock); err == nil {
			break
		}
		time.Sleep(15 * time.Millisecond)
	}

	// Connect and do NOT write any payload bytes.
	conn, err := net.DialTimeout("unix", cfg.ReqSock, time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	_ = conn.SetReadDeadline(time.Now().Add(time.Second))

	resp, err := RecvJSONLine(conn, MaxIPCMessageBytes)
	if err != nil {
		t.Fatalf("expected immediate rejection JSON without sending payload, got error: %v", err)
	}
	if ok, _ := resp["ok"].(bool); ok {
		t.Fatalf("expected ok=false for unauthorized UID, got %v", resp)
	}
	if !strings.Contains(fmt.Sprint(resp["error"]), "not allowed") {
		t.Fatalf("expected unauthorized error message, got %v", resp)
	}

	cancel()
	if err := <-done; err != nil {
		t.Fatalf("ServeBroker returned error: %v", err)
	}
}

func TestCtrlSubmitAssertionReleasesBrokerLockAndPreventsDoubleApprove(t *testing.T) {
	tmp := t.TempDir()
	counterFile := filepath.Join(tmp, "runs.log")
	bin := filepath.Join(tmp, "record.sh")
	script := "#!/bin/sh\necho run >> " + counterFile + "\n"
	if err := os.WriteFile(bin, []byte(script), 0o755); err != nil {
		t.Fatal(err)
	}

	b := makeTestBroker(t, tmp, func(c *BrokerConfig) {
		c.TrustedDirs = []string{tmp}
		c.CheckRootOwnership = false
	})
	priv, credID := enrollKey(t, b)

	sub := b.SubmitRequest(uint32(os.Getuid()), os.Getpid(), []string{bin}, "concurrent test", false)
	if ok, _ := sub["ok"].(bool); !ok {
		t.Fatalf("SubmitRequest failed: %v", sub)
	}
	reqID := sub["request_id"].(string)
	opts := b.CtrlGetAuthOptions(reqID)
	chal := opts["options"].(map[string]any)["challenge"].(string)
	cmdHash := opts["command_hash"].(string)
	assertion := makeAssertion(t, priv, credID, b.cfg.RPID, b.cfg.Origin, chal, FlagUP|FlagUV, 2)

	// Hold credMu so the first CtrlSubmitAssertion pauses inside the credential
	// critical section; verify b.mu is NOT held and a second concurrent call is
	// rejected immediately without double-approving.
	b.credMu.Lock()
	firstDone := make(chan map[string]any, 1)
	go func() {
		firstDone <- b.CtrlSubmitAssertion(reqID, assertion, cmdHash, true)
	}()

	deadline := time.Now().Add(2 * time.Second)
	sawVerifying := false
	for time.Now().Before(deadline) {
		b.mu.Lock()
		req := b.pending[reqID]
		verifying := req != nil && req.verifying
		b.mu.Unlock()
		if verifying {
			sawVerifying = true
			break
		}
		time.Sleep(5 * time.Millisecond)
	}
	if !sawVerifying {
		b.credMu.Unlock()
		t.Fatal("first CtrlSubmitAssertion never entered verifying state while credMu was held")
	}

	// b.mu is free (proven above), and a second call must fail immediately.
	dupResp := b.CtrlSubmitAssertion(reqID, assertion, cmdHash, true)
	if ok, _ := dupResp["ok"].(bool); ok {
		b.credMu.Unlock()
		t.Fatalf("concurrent duplicate CtrlSubmitAssertion unexpectedly succeeded: %v", dupResp)
	}
	if st, _ := asInt(dupResp["status"]); st != 409 {
		b.credMu.Unlock()
		t.Fatalf("expected 409 status for concurrent verification, got %v", dupResp)
	}

	// Release credMu and verify the first call approves and executes exactly once.
	b.credMu.Unlock()
	res := <-firstDone
	if ok, _ := res["ok"].(bool); !ok || res["status"] != "running" {
		t.Fatalf("expected first CtrlSubmitAssertion to succeed, got %v", res)
	}
	final := waitBrokerDone(t, b, reqID)
	if final["status"] != "completed" {
		t.Fatalf("expected completed status, got %v", final)
	}

	// Additional concurrent burst after completion must all fail.
	var okCount atomic.Int32
	var wg sync.WaitGroup
	for i := 0; i < 6; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			r := b.CtrlSubmitAssertion(reqID, assertion, cmdHash, true)
			if ok, _ := r["ok"].(bool); ok {
				okCount.Add(1)
			}
		}()
	}
	wg.Wait()
	if okCount.Load() != 0 {
		t.Fatalf("expected 0 post-approval successes, got %d", okCount.Load())
	}

	data, err := os.ReadFile(counterFile)
	if err != nil {
		t.Fatal(err)
	}
	if lines := strings.Split(strings.TrimSpace(string(data)), "\n"); len(lines) != 1 {
		t.Fatalf("expected command to run exactly once, got %d runs (%q)", len(lines), string(data))
	}
}

func TestOpenNoFollowAndSnapshotSymlinkRejection(t *testing.T) {
	dir := t.TempDir()
	target := filepath.Join(dir, "real.txt")
	if err := os.WriteFile(target, []byte("hello"), 0o600); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(dir, "link.txt")
	if err := os.Symlink(target, link); err != nil {
		t.Fatal(err)
	}

	// Direct O_NOFOLLOW open on a symlink must fail with ELOOP.
	f, _, err := openNoFollowAndStat(link)
	if err == nil {
		_ = f.Close()
		t.Fatal("expected openNoFollowAndStat to reject symlink with ELOOP")
	}
	if !errors.Is(err, syscall.ELOOP) {
		t.Fatalf("expected ELOOP for symlink open, got %v", err)
	}

	// Snapshot a regular file, then replace it with a symlink; VerifyFileSnapshots must reject.
	snaps, err := SnapshotFileArguments([]string{"/usr/bin/cat", target}, 0, 0)
	if err != nil {
		t.Fatalf("SnapshotFileArguments failed: %v", err)
	}
	other := filepath.Join(dir, "other.txt")
	if err := os.WriteFile(other, []byte("hello"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(target); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(other, target); err != nil {
		t.Fatal(err)
	}
	if err := VerifyFileSnapshots(snaps); err == nil || !strings.Contains(err.Error(), "TOCTOU") {
		t.Fatalf("expected TOCTOU error after symlink replacement, got %v", err)
	}
}

func TestSaveCredentialsTempFileModeAndCleanup(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "credentials.json")
	creds := []StoredCredential{{CredentialID: "id1", Alg: CoseAlgES256, PublicKeyPEM: "PEM", SignCount: 1, Label: "L", Transports: []string{"internal"}}}
	if err := SaveCredentials(path, creds); err != nil {
		t.Fatalf("SaveCredentials failed: %v", err)
	}
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	if perm := info.Mode().Perm(); perm != 0o600 {
		t.Fatalf("expected mode 0600, got %o", perm)
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 1 || entries[0].Name() != "credentials.json" {
		t.Fatalf("expected no leftover temp files, got %v", entries)
	}
}
