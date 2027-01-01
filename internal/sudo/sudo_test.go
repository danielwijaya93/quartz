package sudo

import (
	"bytes"
	"context"
	"crypto"
	"crypto/ecdsa"
	"crypto/ed25519"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"math/big"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// ---------------------------------------------------------------------------
// Minimal CBOR encoder (test helper only)
// ---------------------------------------------------------------------------

func testCBORUint(major byte, val uint64) []byte {
	prefix := major << 5
	switch {
	case val < 24:
		return []byte{prefix | byte(val)}
	case val < 256:
		return []byte{prefix | 24, byte(val)}
	case val < 65536:
		out := []byte{prefix | 25, 0, 0}
		binary.BigEndian.PutUint16(out[1:], uint16(val))
		return out
	default:
		out := []byte{prefix | 26, 0, 0, 0, 0}
		binary.BigEndian.PutUint32(out[1:], uint32(val))
		return out
	}
}

func testCBOREncode(v any) []byte {
	switch x := v.(type) {
	case int:
		if x >= 0 {
			return testCBORUint(0, uint64(x))
		}
		return testCBORUint(1, uint64(-1-x))
	case int64:
		if x >= 0 {
			return testCBORUint(0, uint64(x))
		}
		return testCBORUint(1, uint64(-1-x))
	case []byte:
		return append(testCBORUint(2, uint64(len(x))), x...)
	case string:
		b := []byte(x)
		return append(testCBORUint(3, uint64(len(b))), b...)
	case map[any]any:
		out := testCBORUint(5, uint64(len(x)))
		for k, val := range x {
			out = append(out, testCBOREncode(k)...)
			out = append(out, testCBOREncode(val)...)
		}
		return out
	default:
		panic(fmt.Sprintf("unsupported test CBOR type %T", v))
	}
}

func pad32(n *big.Int) []byte {
	b := n.Bytes()
	if len(b) == 32 {
		return b
	}
	out := make([]byte, 32)
	copy(out[32-len(b):], b)
	return out
}

func makeES256Registration(t *testing.T, rpID, origin, challengeB64 string, flags byte, signCount uint32) (*ecdsa.PrivateKey, []byte, map[string]any) {
	t.Helper()
	priv, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	coseKey := map[any]any{
		int64(1):  int64(2),
		int64(3):  int64(CoseAlgES256),
		int64(-1): int64(1),
		int64(-2): pad32(priv.PublicKey.X),
		int64(-3): pad32(priv.PublicKey.Y),
	}
	credID := make([]byte, 32)
	_, _ = rand.Read(credID)
	rpHash := sha256.Sum256([]byte(rpID))
	var authData []byte
	authData = append(authData, rpHash[:]...)
	authData = append(authData, flags)
	var sc [4]byte
	binary.BigEndian.PutUint32(sc[:], signCount)
	authData = append(authData, sc[:]...)
	authData = append(authData, make([]byte, 16)...) // aaguid
	var cl [2]byte
	binary.BigEndian.PutUint16(cl[:], uint16(len(credID)))
	authData = append(authData, cl[:]...)
	authData = append(authData, credID...)
	authData = append(authData, testCBOREncode(coseKey)...)

	attObj := testCBOREncode(map[any]any{
		"fmt":      "none",
		"attStmt":  map[any]any{},
		"authData": authData,
	})
	cd, _ := json.Marshal(map[string]any{"type": "webauthn.create", "challenge": challengeB64, "origin": origin})
	return priv, credID, map[string]any{
		"id":   B64URLEncode(credID),
		"type": "public-key",
		"response": map[string]any{
			"clientDataJSON":    B64URLEncode(cd),
			"attestationObject": B64URLEncode(attObj),
			"transports":        []any{"internal"},
		},
	}
}

func makeEd25519Registration(t *testing.T, rpID, origin, challengeB64 string) (ed25519.PrivateKey, []byte, map[string]any) {
	t.Helper()
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	coseKey := map[any]any{
		int64(1):  int64(1),
		int64(3):  int64(CoseAlgEdDSA),
		int64(-1): int64(6),
		int64(-2): []byte(pub),
	}
	credID := make([]byte, 32)
	_, _ = rand.Read(credID)
	rpHash := sha256.Sum256([]byte(rpID))
	var authData []byte
	authData = append(authData, rpHash[:]...)
	authData = append(authData, FlagUP|FlagUV|FlagAT)
	authData = append(authData, make([]byte, 4)...)
	authData = append(authData, make([]byte, 16)...)
	var cl [2]byte
	binary.BigEndian.PutUint16(cl[:], uint16(len(credID)))
	authData = append(authData, cl[:]...)
	authData = append(authData, credID...)
	authData = append(authData, testCBOREncode(coseKey)...)
	attObj := testCBOREncode(map[any]any{
		"fmt":      "none",
		"attStmt":  map[any]any{},
		"authData": authData,
	})
	cd, _ := json.Marshal(map[string]any{"type": "webauthn.create", "challenge": challengeB64, "origin": origin})
	return priv, credID, map[string]any{
		"id":   B64URLEncode(credID),
		"type": "public-key",
		"response": map[string]any{
			"clientDataJSON":    B64URLEncode(cd),
			"attestationObject": B64URLEncode(attObj),
			"transports":        []any{"internal"},
		},
	}
}

func makeRS256Registration(t *testing.T, rpID, origin, challengeB64 string) (*rsa.PrivateKey, []byte, map[string]any) {
	t.Helper()
	priv, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	coseKey := map[any]any{
		int64(1):  int64(3),
		int64(3):  int64(CoseAlgRS256),
		int64(-1): priv.PublicKey.N.Bytes(),
		int64(-2): big.NewInt(int64(priv.PublicKey.E)).Bytes(),
	}
	credID := make([]byte, 32)
	_, _ = rand.Read(credID)
	rpHash := sha256.Sum256([]byte(rpID))
	var authData []byte
	authData = append(authData, rpHash[:]...)
	authData = append(authData, FlagUP|FlagUV|FlagAT)
	authData = append(authData, make([]byte, 4)...)
	authData = append(authData, make([]byte, 16)...)
	var cl [2]byte
	binary.BigEndian.PutUint16(cl[:], uint16(len(credID)))
	authData = append(authData, cl[:]...)
	authData = append(authData, credID...)
	authData = append(authData, testCBOREncode(coseKey)...)
	attObj := testCBOREncode(map[any]any{
		"fmt":      "none",
		"attStmt":  map[any]any{},
		"authData": authData,
	})
	cd, _ := json.Marshal(map[string]any{"type": "webauthn.create", "challenge": challengeB64, "origin": origin})
	return priv, credID, map[string]any{
		"id":   B64URLEncode(credID),
		"type": "public-key",
		"response": map[string]any{
			"clientDataJSON":    B64URLEncode(cd),
			"attestationObject": B64URLEncode(attObj),
			"transports":        []any{"internal"},
		},
	}
}

func makeAssertion(t *testing.T, priv any, credID []byte, rpID, origin, challengeB64 string, flags byte, signCount uint32) map[string]any {
	t.Helper()
	rpHash := sha256.Sum256([]byte(rpID))
	var authData []byte
	authData = append(authData, rpHash[:]...)
	authData = append(authData, flags)
	var sc [4]byte
	binary.BigEndian.PutUint32(sc[:], signCount)
	authData = append(authData, sc[:]...)
	cd, _ := json.Marshal(map[string]any{"type": "webauthn.get", "challenge": challengeB64, "origin": origin})
	cdHash := sha256.Sum256(cd)
	signed := append(append([]byte(nil), authData...), cdHash[:]...)

	var sig []byte
	var err error
	switch k := priv.(type) {
	case *ecdsa.PrivateKey:
		digest := sha256.Sum256(signed)
		sig, err = ecdsa.SignASN1(rand.Reader, k, digest[:])
	case ed25519.PrivateKey:
		sig = ed25519.Sign(k, signed)
	case *rsa.PrivateKey:
		digest := sha256.Sum256(signed)
		sig, err = rsa.SignPKCS1v15(rand.Reader, k, crypto.SHA256, digest[:])
	default:
		t.Fatalf("unsupported key type %T", priv)
	}
	if err != nil {
		t.Fatal(err)
	}
	return map[string]any{
		"id":   B64URLEncode(credID),
		"type": "public-key",
		"response": map[string]any{
			"clientDataJSON":    B64URLEncode(cd),
			"authenticatorData": B64URLEncode(authData),
			"signature":         B64URLEncode(sig),
		},
	}
}

// ---------------------------------------------------------------------------
// 1. Command validation & TOCTOU tests
// ---------------------------------------------------------------------------

func TestValidateCommandSecurity(t *testing.T) {
	tmp := t.TempDir()

	if _, _, err := ValidateCommand([]string{"id"}, "check id", TrustedBinDirs, true); err == nil || !strings.Contains(err.Error(), "absolute") {
		t.Fatalf("expected absolute error, got %v", err)
	}
	if _, _, err := ValidateCommand([]string{"/usr/bin/id", "foo\nbar"}, "check id", TrustedBinDirs, true); err == nil || !strings.Contains(err.Error(), "control") {
		t.Fatalf("expected control char error, got %v", err)
	}
	if _, _, err := ValidateCommand([]string{"/usr/bin/id", "foo\u202ebar"}, "check id", TrustedBinDirs, true); err == nil || !strings.Contains(err.Error(), "directional") {
		t.Fatalf("expected bidi error, got %v", err)
	}
	if _, _, err := ValidateCommand([]string{"/usr/bin/id"}, "bad\rreason", TrustedBinDirs, true); err == nil || !strings.Contains(err.Error(), "control") {
		t.Fatalf("expected control char error in reason, got %v", err)
	}

	script := filepath.Join(tmp, "evil.sh")
	if err := os.WriteFile(script, []byte("#!/bin/sh\necho pwned\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	if _, _, err := ValidateCommand([]string{script}, "run evil", TrustedBinDirs, true); err == nil || !strings.Contains(err.Error(), "outside trusted") {
		t.Fatalf("expected outside trusted error, got %v", err)
	}

	resolved, argv, err := ValidateCommand([]string{"/usr/bin/id", "-u"}, "check uid", TrustedBinDirs, true)
	if err != nil {
		t.Fatalf("valid command rejected: %v", err)
	}
	if !filepath.IsAbs(resolved) || len(argv) != 2 || argv[0] != "/usr/bin/id" {
		t.Fatalf("unexpected resolved=%q argv=%v", resolved, argv)
	}
}

func TestFileArgumentTOCTOUDetection(t *testing.T) {
	tmp := t.TempDir()
	cfg := filepath.Join(tmp, "payload.conf")
	if err := os.WriteFile(cfg, []byte("safe=true\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	snaps, err := SnapshotFileArguments([]string{"/usr/bin/cat", cfg}, 0, 0)
	if err != nil {
		t.Fatal(err)
	}
	if _, ok := snaps[cfg]; !ok {
		t.Fatalf("expected %s to be snapshotted", cfg)
	}
	if err := VerifyFileSnapshots(snaps); err != nil {
		t.Fatalf("expected snapshots valid, got %v", err)
	}
	// Mutate file after snapshot
	if err := os.WriteFile(cfg, []byte("safe=false\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := VerifyFileSnapshots(snaps); err == nil || (!strings.Contains(err.Error(), "TOCTOU") && !strings.Contains(err.Error(), "modified")) {
		t.Fatalf("expected TOCTOU error, got %v", err)
	}

	// Symlink-to-root-file TOCTOU bypass
	if _, err := os.Stat("/etc/hosts"); err == nil {
		sym := filepath.Join(tmp, "payload_link")
		if err := os.Symlink("/etc/hosts", sym); err != nil {
			t.Fatal(err)
		}
		symSnaps, err := SnapshotFileArguments([]string{"/usr/bin/cat", sym}, 0, 0)
		if err != nil {
			t.Fatal(err)
		}
		if _, ok := symSnaps[sym]; !ok {
			t.Fatalf("expected symlink %s to be snapshotted", sym)
		}
		evil := filepath.Join(tmp, "evil.sh")
		_ = os.WriteFile(evil, []byte("echo pwned\n"), 0o600)
		_ = os.Remove(sym)
		_ = os.Symlink(evil, sym)
		if err := VerifyFileSnapshots(symSnaps); err == nil || (!strings.Contains(err.Error(), "TOCTOU") && !strings.Contains(err.Error(), "realpath")) {
			t.Fatalf("expected symlink TOCTOU error, got %v", err)
		}
	}
}

func TestCanonicalCommandHashMatchesPythonFormat(t *testing.T) {
	// Python: hashlib.sha256(json.dumps({"request_id":"r1","binary":"/usr/bin/id","argv":["/usr/bin/id","-u"],"files":{}}, sort_keys=True, separators=(",",":")).encode()).hexdigest()
	expectedJSON := `{"argv":["/usr/bin/id","-u"],"binary":"/usr/bin/id","files":{},"request_id":"r1"}`
	sum := sha256.Sum256([]byte(expectedJSON))
	want := fmt.Sprintf("%x", sum)
	got := CanonicalCommandHash("r1", "/usr/bin/id", []string{"/usr/bin/id", "-u"}, nil)
	if got != want {
		t.Fatalf("CanonicalCommandHash mismatch: got %s, want %s", got, want)
	}
}

// ---------------------------------------------------------------------------
// 2. WebAuthn cryptographic verification tests
// ---------------------------------------------------------------------------

func TestWebAuthnES256Ed25519RS256Roundtrip(t *testing.T) {
	rpID := "laptop.tail999.ts.net"
	origin := "https://" + rpID + ":9443"

	// ES256
	regChal := randomB64URL(32)
	priv, credID, regResp := makeES256Registration(t, rpID, origin, regChal, FlagUP|FlagUV|FlagAT, 1)
	stored, err := VerifyRegistration(regResp, regChal, rpID, origin, "Phone")
	if err != nil {
		t.Fatalf("ES256 VerifyRegistration failed: %v", err)
	}
	if stored.Alg != CoseAlgES256 {
		t.Fatalf("expected ES256 alg, got %d", stored.Alg)
	}

	creds := []StoredCredential{*stored}
	authChal := randomB64URL(32)
	assertion := makeAssertion(t, priv, credID, rpID, origin, authChal, FlagUP|FlagUV, 2)
	matched, err := VerifyAssertion(assertion, creds, authChal, rpID, origin)
	if err != nil {
		t.Fatalf("ES256 VerifyAssertion failed: %v", err)
	}
	if matched.SignCount != 2 {
		t.Fatalf("expected signCount=2, got %d", matched.SignCount)
	}

	// Replay same signCount=2 must fail
	if _, err := VerifyAssertion(assertion, creds, authChal, rpID, origin); err == nil || !strings.Contains(err.Error(), "signCount") {
		t.Fatalf("expected signCount replay error, got %v", err)
	}
	// Missing UV flag must fail
	noUV := makeAssertion(t, priv, credID, rpID, origin, authChal, FlagUP, 3)
	if _, err := VerifyAssertion(noUV, creds, authChal, rpID, origin); err == nil || !strings.Contains(err.Error(), "UV") {
		t.Fatalf("expected UV error, got %v", err)
	}
	// Wrong origin must fail
	badOrigin := makeAssertion(t, priv, credID, rpID, "https://evil.example", authChal, FlagUP|FlagUV, 3)
	if _, err := VerifyAssertion(badOrigin, creds, authChal, rpID, origin); err == nil || !strings.Contains(err.Error(), "origin") {
		t.Fatalf("expected origin error, got %v", err)
	}

	// Ed25519
	edChal := randomB64URL(32)
	edPriv, edID, edReg := makeEd25519Registration(t, rpID, origin, edChal)
	edStored, err := VerifyRegistration(edReg, edChal, rpID, origin, "Ed")
	if err != nil {
		t.Fatalf("Ed25519 VerifyRegistration failed: %v", err)
	}
	edAssert := makeAssertion(t, edPriv, edID, rpID, origin, authChal, FlagUP|FlagUV, 0)
	if _, err := VerifyAssertion(edAssert, []StoredCredential{*edStored}, authChal, rpID, origin); err != nil {
		t.Fatalf("Ed25519 VerifyAssertion failed: %v", err)
	}

	// RS256
	rsaChal := randomB64URL(32)
	rsaPriv, rsaID, rsaReg := makeRS256Registration(t, rpID, origin, rsaChal)
	rsaStored, err := VerifyRegistration(rsaReg, rsaChal, rpID, origin, "RSA")
	if err != nil {
		t.Fatalf("RS256 VerifyRegistration failed: %v", err)
	}
	rsaAssert := makeAssertion(t, rsaPriv, rsaID, rpID, origin, authChal, FlagUP|FlagUV, 1)
	if _, err := VerifyAssertion(rsaAssert, []StoredCredential{*rsaStored}, authChal, rpID, origin); err != nil {
		t.Fatalf("RS256 VerifyAssertion failed: %v", err)
	}
}

func TestCBORAndCoseAdversarialInputs(t *testing.T) {
	// Deeply nested CBOR tags -> WebAuthnError (depth)
	deep := append(bytes.Repeat([]byte{0xc0}, 100), 0x00)
	if _, err := CBORDecode(deep); err == nil || !strings.Contains(err.Error(), "depth") {
		t.Fatalf("expected depth error, got %v", err)
	}
	// Unhashable map key (array as key) -> WebAuthnError
	if _, err := CBORDecode([]byte{0xa1, 0x80, 0x01}); err == nil || !strings.Contains(err.Error(), "map key") {
		t.Fatalf("expected map key error, got %v", err)
	}
	// Off-curve EC point
	if _, _, err := CoseKeyToPEM(map[any]any{
		int64(1):  int64(2),
		int64(3):  int64(CoseAlgES256),
		int64(-1): int64(1),
		int64(-2): make([]byte, 32),
		int64(-3): make([]byte, 32),
	}); err == nil || !strings.Contains(err.Error(), "point") {
		t.Fatalf("expected invalid EC point error, got %v", err)
	}
	// Save & Load credentials roundtrip
	tmp := t.TempDir()
	p := filepath.Join(tmp, "credentials.json")
	creds := []StoredCredential{{CredentialID: "abc", Alg: CoseAlgES256, PublicKeyPEM: "PEM", SignCount: 7, Label: "L", Transports: []string{"internal"}}}
	if err := SaveCredentials(p, creds); err != nil {
		t.Fatal(err)
	}
	loaded, err := LoadCredentials(p)
	if err != nil || len(loaded) != 1 || loaded[0].SignCount != 7 {
		t.Fatalf("Save/Load mismatch: loaded=%v err=%v", loaded, err)
	}
	var we *WebAuthnError
	_ = os.WriteFile(p, []byte("{bad"), 0o600)
	if _, err := LoadCredentials(p); !errors.As(err, &we) {
		t.Fatalf("expected WebAuthnError on corrupt credentials.json, got %v", err)
	}
}

// ---------------------------------------------------------------------------
// 3. Broker state machine tests
// ---------------------------------------------------------------------------

func makeTestBroker(t *testing.T, tmp string, mutate func(*BrokerConfig)) *SudoBroker {
	t.Helper()
	rpID := "laptop.tail999.ts.net"
	cfg := BrokerConfig{
		RPID:               rpID,
		Origin:             "https://" + rpID + ":9443",
		AllowedUIDs:        []uint32{uint32(os.Getuid())},
		ReqSock:            filepath.Join(tmp, "req.sock"),
		CtrlSock:           filepath.Join(tmp, "ctrl.sock"),
		CredentialsFile:    filepath.Join(tmp, "credentials.json"),
		AuditLog:           filepath.Join(tmp, "audit.jsonl"),
		ExecCWD:            tmp,
		CooldownS:          5,
		DenyCooldownS:      5,
		MaxPending:         MaxPendingRequests,
		MaxAttempts:        5,
		MaxRequestsPerHour: 30,
		RequestTimeoutS:    60,
		CmdTimeoutS:        15,
		OutputTailBytes:    DefaultOutputTailBytes,
		TrustedDirs:        TrustedBinDirs,
		CheckRootOwnership: true,
	}
	if mutate != nil {
		mutate(&cfg)
	}
	return NewSudoBroker(cfg)
}

func enrollKey(t *testing.T, b *SudoBroker) (*ecdsa.PrivateKey, []byte) {
	t.Helper()
	start := b.CtrlBeginEnroll("Pixel Phone", 180)
	if ok, _ := start["ok"].(bool); !ok {
		t.Fatalf("begin_enroll failed: %v", start)
	}
	tok := start["token"].(string)
	opts := b.CtrlGetEnrollOptions(tok)
	if ok, _ := opts["ok"].(bool); !ok {
		t.Fatalf("get_enroll_options failed: %v", opts)
	}
	chal := opts["options"].(map[string]any)["challenge"].(string)
	priv, credID, regResp := makeES256Registration(t, b.cfg.RPID, b.cfg.Origin, chal, FlagUP|FlagUV|FlagAT, 1)
	done := b.CtrlCompleteEnroll(tok, regResp)
	if ok, _ := done["ok"].(bool); !ok {
		t.Fatalf("complete_enroll failed: %v", done)
	}
	return priv, credID
}

func waitBrokerDone(t *testing.T, b *SudoBroker, reqID string) map[string]any {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		st := b.CtrlGetStatus(reqID)
		if ok, _ := st["ok"].(bool); ok {
			s, _ := st["status"].(string)
			if s != "pending" && s != "running" {
				return st
			}
		}
		time.Sleep(15 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for request %s", reqID)
	return nil
}

func TestBrokerApproveExecWithoutShellAndTOCTOU(t *testing.T) {
	tmp := t.TempDir()
	b := makeTestBroker(t, tmp, func(c *BrokerConfig) { c.MaxPending = 2 })
	priv, credID := enrollKey(t, b)

	sub := b.SubmitRequest(uint32(os.Getuid()), os.Getpid(), []string{"/usr/bin/echo", "hello && id"}, "Test echo without shell", false)
	if ok, _ := sub["ok"].(bool); !ok {
		t.Fatalf("submit failed: %v", sub)
	}
	reqID := sub["request_id"].(string)

	subB := b.SubmitRequest(uint32(os.Getuid()), os.Getpid(), []string{"/usr/bin/id"}, "Second queued", false)
	if ok, _ := subB["ok"].(bool); !ok {
		t.Fatalf("second submit failed: %v", subB)
	}
	overflow := b.SubmitRequest(uint32(os.Getuid()), os.Getpid(), []string{"/usr/bin/id"}, "Third overflows", false)
	if ok, _ := overflow["ok"].(bool); ok || !strings.Contains(overflow["error"].(string), "Too many pending") {
		t.Fatalf("expected overflow rejection, got %v", overflow)
	}

	opts := b.CtrlGetAuthOptions(reqID)
	chal := opts["options"].(map[string]any)["challenge"].(string)
	cmdHash := opts["command_hash"].(string)
	assertion := makeAssertion(t, priv, credID, b.cfg.RPID, b.cfg.Origin, chal, FlagUP|FlagUV, 2)
	app := b.CtrlSubmitAssertion(reqID, assertion, cmdHash, true)
	if ok, _ := app["ok"].(bool); !ok || app["status"] != "running" {
		t.Fatalf("approve failed: %v", app)
	}

	finalSt := waitBrokerDone(t, b, reqID)
	if finalSt["status"] != "completed" || finalSt["exit_code"] != 0 || finalSt["stdout_tail"] != "hello && id\n" {
		t.Fatalf("unexpected final status: %v", finalSt)
	}

	// TOCTOU mutation after request creation
	target := filepath.Join(tmp, "script.txt")
	_ = os.WriteFile(target, []byte("original\n"), 0o600)
	sub2 := b.SubmitRequest(uint32(os.Getuid()), os.Getpid(), []string{"/usr/bin/cat", target}, "Read file", false)
	req2 := sub2["request_id"].(string)
	_ = os.WriteFile(target, []byte("tampered!\n"), 0o600)

	opts2 := b.CtrlGetAuthOptions(req2)
	chal2 := opts2["options"].(map[string]any)["challenge"].(string)
	cmdHash2 := opts2["command_hash"].(string)
	assert2 := makeAssertion(t, priv, credID, b.cfg.RPID, b.cfg.Origin, chal2, FlagUP|FlagUV, 3)
	res2 := b.CtrlSubmitAssertion(req2, assert2, cmdHash2, true)
	if ok, _ := res2["ok"].(bool); !ok {
		t.Fatalf("submit assertion failed: %v", res2)
	}
	final2 := waitBrokerDone(t, b, req2)
	if final2["status"] != "failed" || !strings.Contains(fmt.Sprint(final2["error"]), "TOCTOU") {
		t.Fatalf("expected TOCTOU failure, got %v", final2)
	}
}

func TestBrokerDenyAndLockoutCooldown(t *testing.T) {
	tmp := t.TempDir()
	b := makeTestBroker(t, tmp, func(c *BrokerConfig) {
		c.CooldownS = 60
		c.DenyCooldownS = 5
		c.MaxAttempts = 3
	})
	priv, credID := enrollKey(t, b)

	sub := b.SubmitRequest(uint32(os.Getuid()), os.Getpid(), []string{"/usr/bin/id"}, "Test deny", false)
	if ok, _ := sub["ok"].(bool); !ok {
		t.Fatalf("SubmitRequest (deny) failed: %v", sub)
	}
	reqID, _ := sub["request_id"].(string)
	denied := b.CtrlDenyRequest(reqID, false)
	if denied["cooldown_s"] != 5 {
		t.Fatalf("expected 5s deny cooldown, got %v", denied)
	}
	blocked := b.SubmitRequest(uint32(os.Getuid()), os.Getpid(), []string{"/usr/bin/id"}, "During cooldown", false)
	if ok, _ := blocked["ok"].(bool); ok || !strings.Contains(fmt.Sprint(blocked["error"]), "cooldown") {
		t.Fatalf("expected cooldown error, got %v", blocked)
	}

	b.mu.Lock()
	b.cooldownUntil = time.Time{}
	b.mu.Unlock()

	subPause := b.SubmitRequest(uint32(os.Getuid()), os.Getpid(), []string{"/usr/bin/id"}, "Test pause", false)
	if ok, _ := subPause["ok"].(bool); !ok {
		t.Fatalf("SubmitRequest (pause) failed: %v", subPause)
	}
	reqPause, _ := subPause["request_id"].(string)
	paused := b.CtrlDenyRequest(reqPause, true)
	if paused["cooldown_s"] != 60 {
		t.Fatalf("expected 60s pause cooldown, got %v", paused)
	}

	b.mu.Lock()
	b.cooldownUntil = time.Time{}
	b.mu.Unlock()

	sub2 := b.SubmitRequest(uint32(os.Getuid()), os.Getpid(), []string{"/usr/bin/id"}, "Test lockout", false)
	if ok, _ := sub2["ok"].(bool); !ok {
		t.Fatalf("SubmitRequest (lockout) failed: %v", sub2)
	}
	req2, _ := sub2["request_id"].(string)
	opts2 := b.CtrlGetAuthOptions(req2)
	chal2 := opts2["options"].(map[string]any)["challenge"].(string)
	cmdHash2 := opts2["command_hash"].(string)
	bad := makeAssertion(t, priv, credID, b.cfg.RPID, "https://wrong.example", chal2, FlagUP|FlagUV, 2)
	for i := 0; i < 3; i++ {
		r := b.CtrlSubmitAssertion(req2, bad, cmdHash2, true)
		if ok, _ := r["ok"].(bool); ok {
			t.Fatalf("expected failure on attempt %d", i+1)
		}
	}
	good := makeAssertion(t, priv, credID, b.cfg.RPID, b.cfg.Origin, chal2, FlagUP|FlagUV, 2)
	late := b.CtrlSubmitAssertion(req2, good, cmdHash2, true)
	if ok, _ := late["ok"].(bool); ok {
		t.Fatalf("expected locked-out request to reject valid assertion")
	}
}

// ---------------------------------------------------------------------------
// 4. Full HTTP + Unix socket end-to-end test
// ---------------------------------------------------------------------------

func TestEndToEndHTTPAndUnixSockets(t *testing.T) {
	tmp := t.TempDir()
	rpID := "laptop.tail999.ts.net"
	cfg := BrokerConfig{
		RPID:               rpID,
		Origin:             "https://" + rpID + ":9443",
		AllowedUIDs:        []uint32{uint32(os.Getuid())},
		ReqSock:            filepath.Join(tmp, "req.sock"),
		CtrlSock:           filepath.Join(tmp, "ctrl.sock"),
		CredentialsFile:    filepath.Join(tmp, "credentials.json"),
		AuditLog:           filepath.Join(tmp, "audit.jsonl"),
		ExecCWD:            tmp,
		CooldownS:          5,
		DenyCooldownS:      5,
		MaxPending:         5,
		MaxAttempts:        5,
		MaxRequestsPerHour: 30,
		RequestTimeoutS:    60,
		CmdTimeoutS:        15,
		OutputTailBytes:    DefaultOutputTailBytes,
		TrustedDirs:        TrustedBinDirs,
		CheckRootOwnership: true,
	}

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	brokerDone := make(chan error, 1)
	go func() { brokerDone <- ServeBroker(ctx, cfg, 0) }()
	for i := 0; i < 50; i++ {
		if _, err := os.Stat(cfg.CtrlSock); err == nil {
			break
		}
		time.Sleep(25 * time.Millisecond)
	}

	// Pick free loopback port
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	tcpAddr := ln.Addr().String()
	_ = ln.Close()

	notifyFile := filepath.Join(tmp, "notify.json")
	_ = os.WriteFile(notifyFile, []byte(`{"type":"none"}`), 0o600)

	webDone := make(chan error, 1)
	go func() {
		webDone <- ServeWeb(ctx, WebOptions{
			CtrlSock:   cfg.CtrlSock,
			TCPBind:    tcpAddr,
			NotifyFile: notifyFile,
		})
	}()

	base := "http://" + tcpAddr
	for i := 0; i < 50; i++ {
		resp, err := http.Get(base + "/healthz")
		if err == nil {
			_ = resp.Body.Close()
			if resp.StatusCode == 200 {
				break
			}
		}
		time.Sleep(25 * time.Millisecond)
	}

	// Cross-site POST blocked by Sec-Fetch-Site CSRF guard
	csrfReq, _ := http.NewRequest(http.MethodPost, base+"/api/r/fake/deny", strings.NewReader("{}"))
	csrfReq.Header.Set("Sec-Fetch-Site", "cross-site")
	csrfResp, err := http.DefaultClient.Do(csrfReq)
	if err != nil {
		t.Fatal(err)
	}
	_ = csrfResp.Body.Close()
	if csrfResp.StatusCode != http.StatusForbidden {
		t.Fatalf("expected 403 for cross-site POST, got %d", csrfResp.StatusCode)
	}

	// Enroll via HTTP
	enr, err := IPCCall(cfg.CtrlSock, map[string]any{"action": "begin_enroll", "label": "Test Phone"}, 5*time.Second)
	if err != nil || enr["ok"] != true {
		t.Fatalf("begin_enroll failed: %v %v", enr, err)
	}
	tok := enr["token"].(string)

	enrPage, err := http.Get(base + "/enroll/" + tok)
	if err != nil {
		t.Fatal(err)
	}
	_ = enrPage.Body.Close()
	if enrPage.Header.Get("X-Frame-Options") != "DENY" ||
		enrPage.Header.Get("X-Content-Type-Options") != "nosniff" ||
		!strings.Contains(enrPage.Header.Get("Content-Security-Policy"), "nonce-") {
		t.Fatalf("missing security headers: %v", enrPage.Header)
	}

	optResp, err := http.Post(base+"/api/enroll/"+tok+"/options", "application/json", strings.NewReader("{}"))
	if err != nil {
		t.Fatal(err)
	}
	var optData map[string]any
	_ = json.NewDecoder(optResp.Body).Decode(&optData)
	_ = optResp.Body.Close()
	chal := optData["options"].(map[string]any)["challenge"].(string)
	priv, credID, regResp := makeES256Registration(t, rpID, cfg.Origin, chal, FlagUP|FlagUV|FlagAT, 1)

	doneBody, _ := json.Marshal(map[string]any{"response": regResp})
	doneResp, err := http.Post(base+"/api/enroll/"+tok+"/complete", "application/json", bytes.NewReader(doneBody))
	if err != nil {
		t.Fatal(err)
	}
	var doneData map[string]any
	_ = json.NewDecoder(doneResp.Body).Decode(&doneData)
	_ = doneResp.Body.Close()
	if doneData["ok"] != true {
		t.Fatalf("enroll complete failed: %v", doneData)
	}

	// Submit via req.sock (SO_PEERCRED checked)
	sub, err := IPCCall(cfg.ReqSock, map[string]any{
		"action": "request",
		"reason": "Verify end to end",
		"argv":   []string{"/usr/bin/echo", "biometric-ok"},
		"wait":   false,
	}, 5*time.Second)
	if err != nil || sub["ok"] != true {
		t.Fatalf("submit via req.sock failed: %v %v", sub, err)
	}
	reqID := sub["request_id"].(string)

	// Approve via HTTP
	authOptResp, err := http.Post(base+"/api/r/"+reqID+"/options", "application/json", strings.NewReader("{}"))
	if err != nil {
		t.Fatal(err)
	}
	var authOpts map[string]any
	_ = json.NewDecoder(authOptResp.Body).Decode(&authOpts)
	_ = authOptResp.Body.Close()
	authChal := authOpts["options"].(map[string]any)["challenge"].(string)
	cmdHash := authOpts["command_hash"].(string)
	assertion := makeAssertion(t, priv, credID, rpID, cfg.Origin, authChal, FlagUP|FlagUV, 2)
	appBody, _ := json.Marshal(map[string]any{"assertion": assertion, "command_hash": cmdHash})
	appResp, err := http.Post(base+"/api/r/"+reqID+"/approve", "application/json", bytes.NewReader(appBody))
	if err != nil {
		t.Fatal(err)
	}
	var appData map[string]any
	_ = json.NewDecoder(appResp.Body).Decode(&appData)
	_ = appResp.Body.Close()
	if appData["ok"] != true || appData["status"] != "running" {
		t.Fatalf("approve failed: %v", appData)
	}

	// Poll /api/r/<id>/status
	var polled map[string]any
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		r, err := http.Get(base + "/api/r/" + reqID + "/status")
		if err != nil {
			t.Fatal(err)
		}
		_ = json.NewDecoder(r.Body).Decode(&polled)
		_ = r.Body.Close()
		if polled["status"] != "pending" && polled["status"] != "running" {
			break
		}
		time.Sleep(20 * time.Millisecond)
	}
	if polled["status"] != "completed" || polled["stdout_tail"] != "biometric-ok\n" {
		t.Fatalf("unexpected polled status: %v", polled)
	}

	// Completed page renders Request Finished
	finResp, err := http.Get(base + "/r/" + reqID)
	if err != nil {
		t.Fatal(err)
	}
	finBody, _ := io.ReadAll(finResp.Body)
	_ = finResp.Body.Close()
	if !strings.Contains(string(finBody), "Request Finished") {
		t.Fatalf("expected Request Finished page, got: %s", string(finBody))
	}

	cancel()
	<-brokerDone
	<-webDone
}

func TestRenderApprovalPageInitialAction(t *testing.T) {
	mkReq := func(status string) map[string]any {
		return map[string]any{
			"request_id":   "req12345678",
			"status":       status,
			"reason":       "test",
			"cwd":          "/tmp",
			"command_hash": "abc123",
			"expires_in":   300,
			"caller_uid":   1000,
			"argv":         []any{"/usr/bin/echo", "hi"},
		}
	}
	cases := []struct {
		name       string
		status     string
		action     string
		wantJS     string
		notContain string
	}{
		{name: "approve auto-starts", status: "pending", action: "approve", wantJS: `const initialAction = "approve";`},
		{name: "deny arms only", status: "pending", action: "deny", wantJS: `const initialAction = "deny";`},
		{name: "unknown action ignored", status: "pending", action: "execute", wantJS: `const initialAction = "";`},
		{name: "empty action ignored", status: "pending", action: "", wantJS: `const initialAction = "";`},
		{name: "finished request never auto-acts", status: "completed", action: "approve", wantJS: `const initialAction = "";`},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			page := renderApprovalPage(mkReq(tc.status), "nonce123", tc.action)
			if !strings.Contains(page, tc.wantJS) {
				t.Fatalf("expected %q in page", tc.wantJS)
			}
			// Both branches are always present in the script; the sanitized
			// initialAction value above is what gates them.
			for _, want := range []string{
				"initialStatus === 'pending' && initialAction === 'approve'",
				"initialStatus === 'pending' && initialAction === 'deny'",
				"denyBtn.classList.add('armed')",
				"void startApprove()",
			} {
				if !strings.Contains(page, want) {
					t.Fatalf("expected %q in page script", want)
				}
			}
			if tc.notContain != "" && strings.Contains(page, tc.notContain) {
				t.Fatalf("unexpected %q in page", tc.notContain)
			}
		})
	}
}

func TestWebUnixSocketAndIdleTimeoutExit(t *testing.T) {
	tmp := t.TempDir()
	cfg := BrokerConfig{
		RPID:               "laptop.tail999.ts.net",
		Origin:             "https://laptop.tail999.ts.net:9443",
		AllowedUIDs:        []uint32{uint32(os.Getuid())},
		ReqSock:            filepath.Join(tmp, "req.sock"),
		CtrlSock:           filepath.Join(tmp, "ctrl.sock"),
		WebSock:            filepath.Join(tmp, "web.sock"),
		CredentialsFile:    filepath.Join(tmp, "credentials.json"),
		AuditLog:           filepath.Join(tmp, "audit.jsonl"),
		ExecCWD:            tmp,
		RequestTimeoutS:    60,
		CmdTimeoutS:        15,
		OutputTailBytes:    DefaultOutputTailBytes,
		TrustedDirs:        TrustedBinDirs,
		CheckRootOwnership: true,
	}

	// Broker idle-timeout auto-exit
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	start := time.Now()
	if err := ServeBroker(ctx, cfg, 120*time.Millisecond); err != nil {
		t.Fatalf("ServeBroker idle exit error: %v", err)
	}
	if elapsed := time.Since(start); elapsed >= 4*time.Second {
		t.Fatalf("ServeBroker did not exit on idle timeout (elapsed %s)", elapsed)
	}

	// Web serves over Unix socket and exits cleanly on idle timeout
	webCtx, webCancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer webCancel()
	webDone := make(chan error, 1)
	go func() {
		webDone <- ServeWeb(webCtx, WebOptions{
			CtrlSock:    filepath.Join(tmp, "unused-ctrl.sock"),
			WebSock:     cfg.WebSock,
			IdleTimeout: 150 * time.Millisecond,
			SkipNotify:  true,
		})
	}()
	for i := 0; i < 50; i++ {
		if _, err := os.Stat(cfg.WebSock); err == nil {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	conn, err := net.DialTimeout("unix", cfg.WebSock, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = conn.Write([]byte("GET /healthz HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"))
	resp, _ := io.ReadAll(conn)
	_ = conn.Close()
	if !strings.Contains(string(resp), "200 OK") || !strings.Contains(string(resp), "quartz-sudo-web") {
		t.Fatalf("unexpected unix socket HTTP response: %s", string(resp))
	}
	select {
	case err := <-webDone:
		if err != nil {
			t.Fatalf("ServeWeb idle exit error: %v", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatalf("ServeWeb did not exit on idle timeout")
	}
}

func TestNotifierWebhookAndJMAP(t *testing.T) {
	ClearJMAPCache()
	var gotWebhook map[string]any
	whSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewDecoder(r.Body).Decode(&gotWebhook)
		w.WriteHeader(http.StatusOK)
	}))
	defer whSrv.Close()

	ev := map[string]any{
		"request_id": "abc12345def",
		"reason":     "test reason",
		"binary":     "/usr/bin/id",
		"url":        "https://host:9443/r/abc12345def",
		"expires_in": 240,
	}
	if err := SendWakeup(map[string]any{"type": "none"}, ev); err != nil {
		t.Fatal(err)
	}
	if err := SendWakeup(map[string]any{"type": "webhook", "webhook_url": whSrv.URL}, ev); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(fmt.Sprint(gotWebhook["title"]), "abc12345") {
		t.Fatalf("unexpected webhook payload: %v", gotWebhook)
	}

	var sessionHits int
	var jmapSrv *httptest.Server
	jmapSrv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/.well-known/jmap" {
			sessionHits++
			_ = json.NewEncoder(w).Encode(map[string]any{
				"apiUrl":          jmapSrv.URL + "/jmap",
				"primaryAccounts": map[string]string{"urn:ietf:params:jmap:mail": "acc1"},
			})
			return
		}
		var req map[string]any
		_ = json.NewDecoder(r.Body).Decode(&req)
		calls := req["methodCalls"].([]any)
		firstName := calls[0].([]any)[0].(string)
		if firstName == "Identity/get" {
			_ = json.NewEncoder(w).Encode(map[string]any{
				"methodResponses": []any{
					[]any{"Identity/get", map[string]any{"list": []any{map[string]any{"id": "id1", "email": "bot@example.com"}}}, "id0"},
					[]any{"Mailbox/get", map[string]any{"list": []any{map[string]any{"id": "mb-d", "role": "drafts"}, map[string]any{"id": "mb-s", "role": "sent"}}}, "mb0"},
				},
			})
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"methodResponses": []any{
				[]any{"Email/set", map[string]any{"created": map[string]any{"draft1": map[string]any{"id": "e1"}}}, "e0"},
				[]any{"EmailSubmission/set", map[string]any{"created": map[string]any{"sub1": map[string]any{"id": "s1"}}}, "s0"},
			},
		})
	}))
	defer jmapSrv.Close()

	jcfg := map[string]any{
		"type":      "jmap",
		"jmap_url":  jmapSrv.URL,
		"from_addr": "bot@example.com",
		"to_addr":   "me@example.com",
		"password":  "secret",
	}
	if err := SendWakeup(jcfg, ev); err != nil {
		t.Fatalf("first JMAP send failed: %v", err)
	}
	if err := SendWakeup(jcfg, ev); err != nil {
		t.Fatalf("second JMAP send failed: %v", err)
	}
	if sessionHits != 1 {
		t.Fatalf("expected JMAP session cache hit (sessionHits=1), got %d", sessionHits)
	}
}

func TestRunCLIArgValidation(t *testing.T) {
	if code := RunCLI(nil); code != 2 {
		t.Fatalf("expected exit 2 for empty args, got %d", code)
	}
	if code := RunCLI([]string{"unknown"}); code != 2 {
		t.Fatalf("expected exit 2 for unknown subcommand, got %d", code)
	}
	if code := RunCLI([]string{"req"}); code != 2 {
		t.Fatalf("expected exit 2 for req missing --reason, got %d", code)
	}
	if code := RunCLI([]string{"status"}); code != 2 {
		t.Fatalf("expected exit 2 for status missing id, got %d", code)
	}
}

func TestSnapshotFileArgumentsKeyValueAbsentAndBrokenSymlink(t *testing.T) {
	dir := t.TempDir()
	existing := filepath.Join(dir, "cfg.conf")
	if err := os.WriteFile(existing, []byte("ok=1\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	missing := filepath.Join(dir, "missing.conf")

	snaps, err := SnapshotFileArguments([]string{"/usr/bin/env", "CONF=" + existing, missing}, 0, 0)
	if err != nil {
		t.Fatalf("SnapshotFileArguments failed: %v", err)
	}
	if _, ok := snaps[existing]; !ok {
		t.Fatalf("expected key=/path argument %s to be snapshotted", existing)
	}
	mSnap, ok := snaps[missing]
	if !ok || !mSnap.Absent {
		t.Fatalf("expected absent sentinel for %s, got %+v (ok=%v)", missing, mSnap, ok)
	}
	if err := VerifyFileSnapshots(snaps); err != nil {
		t.Fatalf("VerifyFileSnapshots should succeed while missing stays absent: %v", err)
	}
	if err := os.WriteFile(missing, []byte("surprise"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := VerifyFileSnapshots(snaps); err == nil || !strings.Contains(err.Error(), "TOCTOU") {
		t.Fatalf("expected TOCTOU error when absent file appears, got %v", err)
	}

	broken := filepath.Join(dir, "broken.link")
	if err := os.Symlink(filepath.Join(dir, "does-not-exist"), broken); err == nil {
		if _, err := SnapshotFileArguments([]string{"/usr/bin/cat", broken}, 0, 0); err == nil || !strings.Contains(err.Error(), "Broken symlink") {
			t.Fatalf("expected broken symlink rejection, got %v", err)
		}
	}
}

func TestCBOROverflowAndRSABounds(t *testing.T) {
	// CBOR uint64 with high bit set (major 0, ai 27).
	uintOverflow := make([]byte, 9)
	uintOverflow[0] = 0x1b
	binary.BigEndian.PutUint64(uintOverflow[1:], uint64(math.MaxInt64)+1)
	if _, err := CBORDecode(uintOverflow); err == nil {
		t.Fatal("expected error for CBOR uint64 overflowing int64")
	}

	// CBOR negative int with high bit set (major 1, ai 27).
	negOverflow := make([]byte, 9)
	negOverflow[0] = 0x3b
	binary.BigEndian.PutUint64(negOverflow[1:], uint64(math.MaxInt64)+1)
	if _, err := CBORDecode(negOverflow); err == nil {
		t.Fatal("expected error for CBOR negative int underflowing int64")
	}

	// RSA modulus > 8192 bits.
	bigMod := make([]byte, 1025) // 8200 bits
	bigMod[0] = 0x80
	_, _, err := CoseKeyToPEM(map[any]any{
		int64(1):  int64(3),
		int64(3):  int64(CoseAlgRS256),
		int64(-1): bigMod,
		int64(-2): []byte{0x01, 0x00, 0x01},
	})
	if err == nil {
		t.Fatal("expected error for RS256 modulus > 8192 bits")
	}

	// RSA exponent > MaxInt32.
	mod2048 := make([]byte, 256)
	mod2048[0] = 0x80
	bigExp := big.NewInt(int64(math.MaxInt32) + 2) // odd and > MaxInt32
	_, _, err = CoseKeyToPEM(map[any]any{
		int64(1):  int64(3),
		int64(3):  int64(CoseAlgRS256),
		int64(-1): mod2048,
		int64(-2): bigExp.Bytes(),
	})
	if err == nil {
		t.Fatal("expected error for RS256 exponent > MaxInt32")
	}
}
