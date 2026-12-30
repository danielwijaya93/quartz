package sudo

import (
	"os"
	"path/filepath"
	"testing"
)

func TestBrokerListPendingForUID(t *testing.T) {
	tmp := t.TempDir()
	bin := filepath.Join(tmp, "fakebin")
	if err := os.WriteFile(bin, []byte("#!/bin/sh\necho ok\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	credsPath := filepath.Join(tmp, "credentials.json")
	if err := os.WriteFile(credsPath, []byte(`{"credentials":[{"credential_id":"dGVzdA","public_key_cose":"oQ","sign_count":0,"label":"test"}]}`), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg := BrokerConfig{
		RPID:               "laptop.tail999.ts.net",
		Origin:             "https://laptop.tail999.ts.net:9443",
		AllowedUIDs:        []uint32{1000, 1001},
		CredentialsFile:    credsPath,
		AuditLog:           filepath.Join(tmp, "audit.jsonl"),
		ExecCWD:            tmp,
		RequestTimeoutS:    60,
		CmdTimeoutS:        15,
		MaxPending:         5,
		MaxAttempts:        5,
		MaxRequestsPerHour: 30,
		OutputTailBytes:    DefaultOutputTailBytes,
		TrustedDirs:        []string{tmp},
		CheckRootOwnership: false,
	}
	b := NewSudoBroker(cfg)
	r1 := b.SubmitRequest(1000, 111, []string{bin}, "restart service", false)
	if r1["ok"] != true {
		t.Fatalf("submit r1 failed: %v", r1)
	}
	r2 := b.SubmitRequest(1001, 222, []string{bin}, "other uid", false)
	if r2["ok"] != true {
		t.Fatalf("submit r2 failed: %v", r2)
	}

	listed := b.ListPendingForUID(1000)
	if listed["ok"] != true {
		t.Fatalf("ListPendingForUID failed: %v", listed)
	}
	reqs, _ := listed["requests"].([]map[string]any)
	if len(reqs) != 1 {
		t.Fatalf("expected 1 pending request for uid 1000, got %d (%v)", len(reqs), reqs)
	}
	if reqs[0]["request_id"] != r1["request_id"] {
		t.Fatalf("unexpected request_id: %v vs %v", reqs[0]["request_id"], r1["request_id"])
	}
	if reqs[0]["url"] != r1["url"] {
		t.Fatalf("expected url %v, got %v", r1["url"], reqs[0]["url"])
	}
}
