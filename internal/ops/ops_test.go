package ops

import (
	"bufio"
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/danielwijaya93/quartz/internal/channels"
	"github.com/danielwijaya93/quartz/internal/jmap"
)

func seedStateDB(t *testing.T, dbPath string) {
	t.Helper()
	store, err := channels.NewStore(dbPath)
	if err != nil {
		t.Fatalf("NewStore: %v", err)
	}
	defer store.Close()
	if _, err := store.UpsertThread("email", "t1", "s1", "Test subject", "m1", "alice@example.com", "idle"); err != nil {
		t.Fatalf("UpsertThread: %v", err)
	}
}

func TestChannelDoctorJMAPPass(t *testing.T) {
	dir := t.TempDir()
	dbPath := filepath.Join(dir, "state.db")
	seedStateDB(t, dbPath)

	pwFile := filepath.Join(dir, "jmap.password")
	if err := os.WriteFile(pwFile, []byte("secret-pass\n"), 0o600); err != nil {
		t.Fatalf("write password: %v", err)
	}

	var srv *httptest.Server
	srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.URL.Path == "/.well-known/jmap":
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"capabilities": map[string]any{
					jmap.CoreCapability:       map[string]any{},
					jmap.MailCapability:       map[string]any{},
					jmap.SubmissionCapability: map[string]any{},
				},
				"accounts": map[string]any{
					"acc-1": map[string]any{
						"name": "bot@example.com",
						"accountCapabilities": map[string]any{
							jmap.MailCapability:       map[string]any{},
							jmap.SubmissionCapability: map[string]any{},
						},
					},
				},
				"primaryAccounts": map[string]any{
					jmap.MailCapability:       "acc-1",
					jmap.SubmissionCapability: "acc-1",
				},
				"apiUrl":         srv.URL + "/jmap",
				"uploadUrl":      srv.URL + "/upload/{accountId}/",
				"downloadUrl":    srv.URL + "/download/{accountId}/{blobId}/{name}",
				"eventSourceUrl": srv.URL + "/events",
			})
		case r.URL.Path == "/jmap":
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"methodResponses": []any{
					[]any{"Mailbox/get", map[string]any{
						"list": []any{
							map[string]any{"id": "mb-inbox", "role": "inbox"},
						},
					}, "mb"},
					[]any{"Identity/get", map[string]any{
						"list": []any{
							map[string]any{"id": "id-1", "email": "bot@example.com"},
						},
					}, "id"},
				},
			})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	var buf bytes.Buffer
	code := ChannelDoctor(context.Background(), ChannelDoctorOptions{
		Transport:    "jmap",
		Inbox:        "bot@example.com",
		JMAPURL:      srv.URL,
		JMAPUsername: "bot@example.com",
		PasswordFile: pwFile,
		StateDB:      dbPath,
		Timeout:      5 * time.Second,
	}, &buf)
	out := buf.String()
	if code != 0 {
		t.Fatalf("expected exit 0, got %d:\n%s", code, out)
	}
	for _, want := range []string{"[PASS] state_db:", "1 thread(s)", "[PASS] stalwart_reachability:", "[PASS] jmap_session:", "acc-1"} {
		if !strings.Contains(out, want) {
			t.Errorf("expected output to contain %q, got:\n%s", want, out)
		}
	}
}

func TestChannelDoctorMailboxProxyPass(t *testing.T) {
	dir := t.TempDir()
	dbPath := filepath.Join(dir, "state.db")
	seedStateDB(t, dbPath)

	sockPath := filepath.Join(dir, "proxy.sock")
	ln, err := net.Listen("unix", sockPath)
	if err != nil {
		t.Fatalf("listen unix: %v", err)
	}
	defer ln.Close()

	go func() {
		conn, err := ln.Accept()
		if err != nil {
			return
		}
		defer conn.Close()
		for {
			var hdr [8]byte
			if _, err := io.ReadFull(conn, hdr[:]); err != nil {
				return
			}
			size := binary.BigEndian.Uint64(hdr[:])
			payload := make([]byte, size)
			if _, err := io.ReadFull(conn, payload); err != nil {
				return
			}
			var req map[string]any
			if err := json.Unmarshal(payload, &req); err != nil {
				return
			}
			id := req["id"]
			method, _ := req["method"].(string)
			var result any
			switch method {
			case "info":
				result = map[string]any{"name": "email", "self_address": "bot@example.com"}
			case "discover_session":
				result = map[string]any{"account_id": "proxy-acc-1"}
			default:
				result = map[string]any{}
			}
			resp, _ := json.Marshal(map[string]any{"type": "response", "id": id, "result": result})
			var outHdr [8]byte
			binary.BigEndian.PutUint64(outHdr[:], uint64(len(resp)))
			_, _ = conn.Write(append(outHdr[:], resp...))
		}
	}()

	var buf bytes.Buffer
	code := ChannelDoctor(context.Background(), ChannelDoctorOptions{
		ProxySocket: sockPath,
		Inbox:       "bot@example.com",
		StateDB:     dbPath,
		Timeout:     5 * time.Second,
	}, &buf)
	out := buf.String()
	if code != 0 {
		t.Fatalf("expected exit 0, got %d:\n%s", code, out)
	}
	for _, want := range []string{"[PASS] state_db:", "[PASS] mailbox_proxy:", "proxy-acc-1"} {
		if !strings.Contains(out, want) {
			t.Errorf("expected output to contain %q, got:\n%s", want, out)
		}
	}
}

func TestChannelDoctorFailures(t *testing.T) {
	dir := t.TempDir()
	var buf bytes.Buffer
	code := ChannelDoctor(context.Background(), ChannelDoctorOptions{
		Transport: "jmap",
		StateDB:   filepath.Join(dir, "missing.db"),
		JMAPURL:   "",
	}, &buf)
	out := buf.String()
	if code != 1 {
		t.Fatalf("expected exit 1, got %d:\n%s", code, out)
	}
	if !strings.Contains(out, "[WARN] state_db:") {
		t.Errorf("expected missing state_db warning, got:\n%s", out)
	}
	if !strings.Contains(out, "[FAIL] jmap_url:") {
		t.Errorf("expected missing jmap_url fail, got:\n%s", out)
	}
}

func TestSudoDoctorPassAndWarn(t *testing.T) {
	dir := t.TempDir()
	cfgPath := filepath.Join(dir, "config.json")
	if err := os.WriteFile(cfgPath, []byte(`{"origin":"https://host.ts.net:9443"}`), 0o640); err != nil {
		t.Fatalf("write config: %v", err)
	}
	credsPath := filepath.Join(dir, "credentials.json")
	credsJSON := `{"version":1,"credentials":[{"credential_id":"cred-1","alg":-7,"public_key_pem":"","sign_count":0,"label":"Phone"}]}`
	if err := os.WriteFile(credsPath, []byte(credsJSON), 0o600); err != nil {
		t.Fatalf("write creds: %v", err)
	}

	reqSock := filepath.Join(dir, "req.sock")
	reqLn, err := net.Listen("unix", reqSock)
	if err != nil {
		t.Fatalf("listen req.sock: %v", err)
	}
	defer reqLn.Close()
	go func() {
		for {
			conn, err := reqLn.Accept()
			if err != nil {
				return
			}
			line, err := bufio.NewReader(conn).ReadBytes('\n')
			if err == nil && strings.Contains(string(line), "ping") {
				_, _ = conn.Write([]byte(`{"ok":true}` + "\n"))
			}
			_ = conn.Close()
		}
	}()

	ctrlSock := filepath.Join(dir, "ctrl.sock")
	ctrlLn, err := net.Listen("unix", ctrlSock)
	if err != nil {
		t.Fatalf("listen ctrl.sock: %v", err)
	}
	defer ctrlLn.Close()

	var buf bytes.Buffer
	code := SudoDoctor(SudoDoctorOptions{
		ConfigFile:      cfgPath,
		CredentialsFile: credsPath,
		ReqSock:         reqSock,
		CtrlSock:        ctrlSock,
		Timeout:         3 * time.Second,
	}, &buf)
	out := buf.String()
	if code != 0 {
		t.Fatalf("expected exit 0, got %d:\n%s", code, out)
	}
	for _, want := range []string{"[PASS] config:", "[PASS] credentials_perms:", "0600", "[PASS] credentials:", "1 passkey(s)", "[PASS] req.sock:", "[PASS] ctrl.sock:"} {
		if !strings.Contains(out, want) {
			t.Errorf("expected output to contain %q, got:\n%s", want, out)
		}
	}

	// Overly permissive credentials.json -> [WARN], still exit 0.
	if err := os.Chmod(credsPath, 0o644); err != nil {
		t.Fatalf("chmod: %v", err)
	}
	buf.Reset()
	code = SudoDoctor(SudoDoctorOptions{
		ConfigFile:      cfgPath,
		CredentialsFile: credsPath,
		ReqSock:         reqSock,
		CtrlSock:        ctrlSock,
		Timeout:         3 * time.Second,
	}, &buf)
	out = buf.String()
	if code != 0 {
		t.Fatalf("expected exit 0 on warn, got %d:\n%s", code, out)
	}
	if !strings.Contains(out, "[WARN] credentials_perms:") {
		t.Errorf("expected [WARN] credentials_perms, got:\n%s", out)
	}
}

func TestSudoDoctorFailures(t *testing.T) {
	dir := t.TempDir()
	var buf bytes.Buffer
	code := SudoDoctor(SudoDoctorOptions{
		ConfigFile:      filepath.Join(dir, "missing-config.json"),
		CredentialsFile: filepath.Join(dir, "missing-creds.json"),
		ReqSock:         filepath.Join(dir, "missing-req.sock"),
		CtrlSock:        filepath.Join(dir, "missing-ctrl.sock"),
	}, &buf)
	out := buf.String()
	if code != 1 {
		t.Fatalf("expected exit 1, got %d:\n%s", code, out)
	}
	for _, want := range []string{"[FAIL] config:", "[FAIL] req.sock:", "[FAIL] ctrl.sock:"} {
		if !strings.Contains(out, want) {
			t.Errorf("expected output to contain %q, got:\n%s", want, out)
		}
	}
}

func TestGenerateSystemdUnits(t *testing.T) {
	t.Run("channel-email acp-direct", func(t *testing.T) {
		units, err := GenerateSystemdUnits("channel-email", UnitOpts{
			Inbox:        "bot@example.com",
			JMAPURL:      "https://mail.example.com",
			AllowSenders: []string{"me@example.com"},
			ACPDirect:    true,
		})
		if err != nil {
			t.Fatalf("unexpected err: %v", err)
		}
		svc := units["quartz-channel-email.service"]
		if !strings.Contains(svc, "/usr/local/bin/quartz-go channel email --acp-direct") {
			t.Fatalf("missing default quartz-go --acp-direct exec in:\n%s", svc)
		}
		if !strings.Contains(svc, "--allow me@example.com") {
			t.Fatalf("missing --allow flag in:\n%s", svc)
		}
	})

	t.Run("channel-email rejects non-acp quartz-go", func(t *testing.T) {
		_, err := GenerateSystemdUnits("channel-email", UnitOpts{
			Inbox:   "bot@example.com",
			JMAPURL: "https://mail.example.com",
		})
		if err == nil {
			t.Fatal("expected error for non-ACP quartz-go channel-email unit")
		}
		if !strings.Contains(err.Error(), "--acp-direct") {
			t.Fatalf("expected error mentioning --acp-direct, got: %v", err)
		}
	})

	t.Run("channel-email allows non-acp python quartz binary", func(t *testing.T) {
		units, err := GenerateSystemdUnits("channel-email", UnitOpts{
			BinaryPath: "/usr/local/bin/quartz",
			Inbox:      "bot@example.com",
		})
		if err != nil {
			t.Fatalf("unexpected err: %v", err)
		}
		svc := units["quartz-channel-email.service"]
		if !strings.Contains(svc, "/usr/local/bin/quartz channel email") {
			t.Fatalf("expected python quartz binary in:\n%s", svc)
		}
		if strings.Contains(svc, "--acp-direct") {
			t.Fatalf("did not expect --acp-direct in:\n%s", svc)
		}
	})

	t.Run("channel-email with proxy socket", func(t *testing.T) {
		units, err := GenerateSystemdUnits("channel-email", UnitOpts{
			Inbox:       "bot@example.com",
			ProxySocket: "/run/quartz-proxy/work.sock",
			ACPDirect:   true,
		})
		if err != nil {
			t.Fatalf("unexpected err: %v", err)
		}
		svc := units["quartz-channel-email.service"]
		if !strings.Contains(svc, "/usr/local/bin/quartz-go channel email --acp-direct --transport mailbox-proxy --proxy-socket /run/quartz-proxy/work.sock") {
			t.Fatalf("expected quartz-go --acp-direct --transport mailbox-proxy --proxy-socket in:\n%s", svc)
		}
	})

	t.Run("channel-proxy with socket", func(t *testing.T) {
		units, err := GenerateSystemdUnits("channel-proxy", UnitOpts{
			Name:        "work",
			WithSocket:  true,
			User:        "quartz",
			Group:       "quartz",
			AllowedUIDs: []uint32{1000},
		})
		if err != nil {
			t.Fatalf("unexpected err: %v", err)
		}
		if _, ok := units["quartz-proxy-work.socket"]; !ok {
			t.Fatalf("expected .socket unit, got keys: %v", units)
		}
		svc := units["quartz-proxy-work.service"]
		if !strings.Contains(svc, "/usr/local/bin/quartz-go channel mailbox-proxy") {
			t.Fatalf("expected channel mailbox-proxy in:\n%s", svc)
		}
		if !strings.Contains(svc, "--allowed-uid 1000") {
			t.Fatalf("expected --allowed-uid 1000 in:\n%s", svc)
		}
		if strings.Contains(svc, " --name ") {
			t.Fatalf("unexpected --name flag in:\n%s", svc)
		}
	})

	t.Run("sudo-broker with socket", func(t *testing.T) {
		units, err := GenerateSystemdUnits("sudo-broker", UnitOpts{
			Group:      "alice",
			WithSocket: true,
		})
		if err != nil {
			t.Fatalf("unexpected err: %v", err)
		}
		for _, k := range []string{"quartz-sudo-broker.service", "quartz-sudo-broker-req.socket", "quartz-sudo-broker-ctrl.socket"} {
			if _, ok := units[k]; !ok {
				t.Fatalf("missing unit %s", k)
			}
		}
		if !strings.Contains(units["quartz-sudo-broker.service"], "/usr/local/bin/quartz-go sudo broker") {
			t.Fatalf("missing /usr/local/bin/quartz-go in broker service")
		}
	})

	t.Run("sudo-web with socket", func(t *testing.T) {
		units, err := GenerateSystemdUnits("sudo-web", UnitOpts{WithSocket: true})
		if err != nil {
			t.Fatalf("unexpected err: %v", err)
		}
		for _, k := range []string{"quartz-sudo-web.service", "quartz-sudo-web.socket"} {
			if _, ok := units[k]; !ok {
				t.Fatalf("missing unit %s", k)
			}
		}
		if !strings.Contains(units["quartz-sudo-web.service"], "/usr/local/bin/quartz-go sudo web") {
			t.Fatalf("missing /usr/local/bin/quartz-go in web service")
		}
	})

	t.Run("unknown kind", func(t *testing.T) {
		if _, err := GenerateSystemdUnits("invalid", UnitOpts{}); err == nil {
			t.Fatal("expected error for unknown kind")
		}
	})
}

func TestRunOpsCLI(t *testing.T) {
	var stdout, stderr bytes.Buffer
	if code := RunChannelOps("systemd", []string{"--kind", "channel-email", "--inbox", "a@b.com"}, &stdout, &stderr); code != 1 {
		t.Fatalf("expected exit 1 without --acp-direct, got %d (stderr: %s)", code, stderr.String())
	}

	stdout.Reset()
	stderr.Reset()
	if code := RunChannelOps("systemd", []string{"--kind", "channel-email", "--acp-direct", "--inbox", "a@b.com"}, &stdout, &stderr); code != 0 {
		t.Fatalf("RunChannelOps systemd failed (%d): %s", code, stderr.String())
	}
	if !strings.Contains(stdout.String(), "quartz-channel-email.service") || !strings.Contains(stdout.String(), "/usr/local/bin/quartz-go channel email --acp-direct") {
		t.Fatalf("unexpected stdout:\n%s", stdout.String())
	}

	stdout.Reset()
	stderr.Reset()
	if code := RunSudoOps("systemd", []string{"--kind", "sudo-broker", "--socket"}, &stdout, &stderr); code != 0 {
		t.Fatalf("RunSudoOps systemd failed (%d): %s", code, stderr.String())
	}
	if !strings.Contains(stdout.String(), "quartz-sudo-broker-req.socket") {
		t.Fatalf("unexpected stdout:\n%s", stdout.String())
	}

	stderr.Reset()
	if code := RunChannelOps("bogus", nil, &stdout, &stderr); code != 2 {
		t.Fatalf("expected exit 2 for bogus channel subcmd, got %d", code)
	}
	stderr.Reset()
	if code := RunSudoOps("bogus", nil, &stdout, &stderr); code != 2 {
		t.Fatalf("expected exit 2 for bogus sudo subcmd, got %d", code)
	}
}
