package sudo

import (
	"crypto/ecdsa"
	"crypto/ed25519"
	"crypto/elliptic"
	"crypto/rsa"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"math"
	"math/big"
	"os"
	"path/filepath"
	"time"
	"unicode/utf8"
)

const (
	CoseAlgES256 = -7
	CoseAlgEdDSA = -8
	CoseAlgRS256 = -257

	FlagUP = 0x01 // User Present
	FlagUV = 0x04 // User Verified (biometrics / PIN)
	FlagBE = 0x08 // Backup Eligibility
	FlagBS = 0x10 // Backup State
	FlagAT = 0x40 // Attested Credential Data included

	maxCBORDepth = 32
)

// SupportedCoseAlgs matches SUPPORTED_COSE_ALGS in src/quartz/sudo/webauthn.py.
var SupportedCoseAlgs = []int{CoseAlgEdDSA, CoseAlgES256, CoseAlgRS256}

// WebAuthnError is returned when WebAuthn registration or assertion verification fails.
type WebAuthnError struct {
	Msg string
}

func (e *WebAuthnError) Error() string {
	return e.Msg
}

func webAuthnErr(format string, args ...any) error {
	return &WebAuthnError{Msg: fmt.Sprintf(format, args...)}
}

// B64URLEncode encodes bytes as unpadded base64url.
func B64URLEncode(data []byte) string {
	return base64.RawURLEncoding.EncodeToString(data)
}

// B64URLDecode decodes unpadded (or padded) base64url text.
func B64URLDecode(text string) ([]byte, error) {
	if text == "" {
		return nil, webAuthnErr("Expected non-empty base64url string")
	}
	b, err := base64.RawURLEncoding.DecodeString(text)
	if err != nil {
		b2, err2 := base64.URLEncoding.DecodeString(text)
		if err2 != nil {
			return nil, webAuthnErr("Invalid base64url encoding: %v", err)
		}
		return b2, nil
	}
	return b, nil
}

// ---------------------------------------------------------------------------
// Minimal RFC 8949 CBOR decoder (subset needed for WebAuthn attestation & COSE)
// ---------------------------------------------------------------------------

func cborReadUint(data []byte, pos int, ai byte) (uint64, int, error) {
	switch {
	case ai < 24:
		return uint64(ai), pos, nil
	case ai == 24:
		if pos+1 > len(data) {
			return 0, pos, webAuthnErr("Truncated CBOR uint8")
		}
		return uint64(data[pos]), pos + 1, nil
	case ai == 25:
		if pos+2 > len(data) {
			return 0, pos, webAuthnErr("Truncated CBOR uint16")
		}
		return uint64(binary.BigEndian.Uint16(data[pos : pos+2])), pos + 2, nil
	case ai == 26:
		if pos+4 > len(data) {
			return 0, pos, webAuthnErr("Truncated CBOR uint32")
		}
		return uint64(binary.BigEndian.Uint32(data[pos : pos+4])), pos + 4, nil
	case ai == 27:
		if pos+8 > len(data) {
			return 0, pos, webAuthnErr("Truncated CBOR uint64")
		}
		return binary.BigEndian.Uint64(data[pos : pos+8]), pos + 8, nil
	default:
		return 0, pos, webAuthnErr("Unsupported CBOR additional info: %d", ai)
	}
}

func cborDecodeOne(data []byte, pos, depth int) (any, int, error) {
	if depth > maxCBORDepth {
		return nil, pos, webAuthnErr("CBOR nesting depth exceeded")
	}
	if pos >= len(data) {
		return nil, pos, webAuthnErr("Truncated CBOR input")
	}
	initial := data[pos]
	pos++
	major := initial >> 5
	ai := initial & 0x1f

	switch major {
	case 0: // unsigned int
		val, next, err := cborReadUint(data, pos, ai)
		if err != nil {
			return nil, next, err
		}
		if val > math.MaxInt64 {
			return nil, next, webAuthnErr("CBOR unsigned integer overflows int64")
		}
		return int64(val), next, nil
	case 1: // negative int
		val, next, err := cborReadUint(data, pos, ai)
		if err != nil {
			return nil, next, err
		}
		if val > math.MaxInt64 {
			return nil, next, webAuthnErr("CBOR negative integer underflows int64")
		}
		return -1 - int64(val), next, nil
	case 2: // byte string
		length, next, err := cborReadUint(data, pos, ai)
		if err != nil {
			return nil, next, err
		}
		if length > uint64(len(data)-next) {
			return nil, next, webAuthnErr("Truncated CBOR byte string")
		}
		end := next + int(length)
		cp := make([]byte, int(length))
		copy(cp, data[next:end])
		return cp, end, nil
	case 3: // text string
		length, next, err := cborReadUint(data, pos, ai)
		if err != nil {
			return nil, next, err
		}
		if length > uint64(len(data)-next) {
			return nil, next, webAuthnErr("Truncated CBOR text string")
		}
		end := next + int(length)
		raw := data[next:end]
		if !utf8.Valid(raw) {
			return nil, next, webAuthnErr("Malformed CBOR text string: invalid UTF-8")
		}
		return string(raw), end, nil
	case 4: // array
		length, next, err := cborReadUint(data, pos, ai)
		if err != nil {
			return nil, next, err
		}
		if length > uint64(len(data)-next) {
			return nil, next, webAuthnErr("Truncated CBOR array")
		}
		arr := make([]any, 0, int(length))
		for i := uint64(0); i < length; i++ {
			var item any
			item, next, err = cborDecodeOne(data, next, depth+1)
			if err != nil {
				return nil, next, err
			}
			arr = append(arr, item)
		}
		return arr, next, nil
	case 5: // map
		length, next, err := cborReadUint(data, pos, ai)
		if err != nil {
			return nil, next, err
		}
		if length > uint64(len(data)-next) {
			return nil, next, webAuthnErr("Truncated CBOR map")
		}
		mp := make(map[any]any, int(length))
		for i := uint64(0); i < length; i++ {
			var k, v any
			k, next, err = cborDecodeOne(data, next, depth+1)
			if err != nil {
				return nil, next, err
			}
			switch kt := k.(type) {
			case int64, string:
				// hashable Go map key
			case []byte:
				k = string(kt) // convert byte-string keys to string for map lookup
			default:
				return nil, next, webAuthnErr("CBOR map key must be int, str, or bytes")
			}
			v, next, err = cborDecodeOne(data, next, depth+1)
			if err != nil {
				return nil, next, err
			}
			mp[k] = v
		}
		return mp, next, nil
	case 6: // tag (skip tag number, decode inner value)
		_, next, err := cborReadUint(data, pos, ai)
		if err != nil {
			return nil, next, err
		}
		return cborDecodeOne(data, next, depth+1)
	case 7: // simple values
		switch ai {
		case 20:
			return false, pos, nil
		case 21:
			return true, pos, nil
		case 22, 23:
			return nil, pos, nil
		default:
			return nil, pos, webAuthnErr("Unsupported CBOR simple value: %d", ai)
		}
	default:
		return nil, pos, webAuthnErr("Unsupported CBOR major type: %d", major)
	}
}

// CBORDecode decodes the first CBOR item from data.
func CBORDecode(data []byte) (any, error) {
	val, _, err := cborDecodeOne(data, 0, 0)
	return val, err
}

// ---------------------------------------------------------------------------
// COSE key parsing & signature verification
// ---------------------------------------------------------------------------

func coseInt(m map[any]any, key int64) (int64, bool) {
	v, ok := m[key]
	if !ok {
		return 0, false
	}
	iv, ok := v.(int64)
	return iv, ok
}

func coseBytes(m map[any]any, key int64) ([]byte, bool) {
	v, ok := m[key]
	if !ok {
		return nil, false
	}
	bv, ok := v.([]byte)
	return bv, ok
}

func marshalPublicKeyPEM(pub any) (string, error) {
	der, err := x509.MarshalPKIXPublicKey(pub)
	if err != nil {
		return "", webAuthnErr("Failed to marshal public key: %v", err)
	}
	block := &pem.Block{Type: "PUBLIC KEY", Bytes: der}
	return string(pem.EncodeToMemory(block)), nil
}

// CoseKeyToPEM converts a decoded COSE public key map to (alg, pemString).
func CoseKeyToPEM(cose map[any]any) (int, string, error) {
	if cose == nil {
		return 0, "", webAuthnErr("COSE public key must be a CBOR map")
	}
	kty, _ := coseInt(cose, 1)
	alg, _ := coseInt(cose, 3)

	switch {
	case alg == CoseAlgES256 && kty == 2:
		crv, _ := coseInt(cose, -1)
		xBytes, xOK := coseBytes(cose, -2)
		yBytes, yOK := coseBytes(cose, -3)
		if crv != 1 || !xOK || !yOK || len(xBytes) != 32 || len(yBytes) != 32 {
			return 0, "", webAuthnErr("Invalid ES256 (P-256) COSE key parameters")
		}
		x := new(big.Int).SetBytes(xBytes)
		y := new(big.Int).SetBytes(yBytes)
		curve := elliptic.P256()
		if !curve.IsOnCurve(x, y) {
			return 0, "", webAuthnErr("Invalid ES256 (P-256) public key point: not on curve")
		}
		pub := &ecdsa.PublicKey{Curve: curve, X: x, Y: y}
		pemStr, err := marshalPublicKeyPEM(pub)
		return CoseAlgES256, pemStr, err

	case alg == CoseAlgEdDSA && kty == 1:
		crv, _ := coseInt(cose, -1)
		xBytes, xOK := coseBytes(cose, -2)
		if crv != 6 || !xOK || len(xBytes) != ed25519.PublicKeySize {
			return 0, "", webAuthnErr("Invalid EdDSA (Ed25519) COSE key parameters")
		}
		pub := ed25519.PublicKey(xBytes)
		pemStr, err := marshalPublicKeyPEM(pub)
		return CoseAlgEdDSA, pemStr, err

	case alg == CoseAlgRS256 && kty == 3:
		nBytes, nOK := coseBytes(cose, -1)
		eBytes, eOK := coseBytes(cose, -2)
		if !nOK || !eOK {
			return 0, "", webAuthnErr("Invalid RS256 COSE key parameters")
		}
		n := new(big.Int).SetBytes(nBytes)
		e := new(big.Int).SetBytes(eBytes)
		if n.BitLen() < 2048 || n.BitLen() > 8192 || e.Cmp(big.NewInt(3)) < 0 || e.Bit(0) == 0 || e.Cmp(big.NewInt(math.MaxInt32)) > 0 {
			return 0, "", webAuthnErr("Invalid RS256 modulus/exponent")
		}
		pub := &rsa.PublicKey{N: n, E: int(e.Int64())}
		pemStr, err := marshalPublicKeyPEM(pub)
		return CoseAlgRS256, pemStr, err
	}

	return 0, "", webAuthnErr("Unsupported COSE key type/algorithm: kty=%d, alg=%d", kty, alg)
}

// VerifyCoseSignature verifies a WebAuthn signature using the stored PEM public key.
func VerifyCoseSignature(alg int, publicKeyPEM string, signedData, signature []byte) error {
	block, _ := pem.Decode([]byte(publicKeyPEM))
	if block == nil {
		return webAuthnErr("Invalid PEM public key")
	}
	pub, err := x509.ParsePKIXPublicKey(block.Bytes)
	if err != nil {
		return webAuthnErr("Failed to parse public key: %v", err)
	}

	switch alg {
	case CoseAlgES256:
		ecPub, ok := pub.(*ecdsa.PublicKey)
		if !ok {
			return webAuthnErr("Stored key is not an EC public key")
		}
		digest := sha256.Sum256(signedData)
		if !ecdsa.VerifyASN1(ecPub, digest[:], signature) {
			return webAuthnErr("Invalid WebAuthn cryptographic signature")
		}
		return nil
	case CoseAlgEdDSA:
		edPub, ok := pub.(ed25519.PublicKey)
		if !ok {
			return webAuthnErr("Stored key is not an Ed25519 public key")
		}
		if !ed25519.Verify(edPub, signedData, signature) {
			return webAuthnErr("Invalid WebAuthn cryptographic signature")
		}
		return nil
	case CoseAlgRS256:
		rsaPub, ok := pub.(*rsa.PublicKey)
		if !ok {
			return webAuthnErr("Stored key is not an RSA public key")
		}
		digest := sha256.Sum256(signedData)
		if err := rsa.VerifyPKCS1v15(rsaPub, 5 /* crypto.SHA256 */, digest[:], signature); err != nil {
			return webAuthnErr("Invalid WebAuthn cryptographic signature")
		}
		return nil
	default:
		return webAuthnErr("Unsupported COSE algorithm: %d", alg)
	}
}

// ---------------------------------------------------------------------------
// Credential record & atomic store (100% compatible with credentials.json)
// ---------------------------------------------------------------------------

// StoredCredential matches StoredCredential in src/quartz/sudo/webauthn.py.
type StoredCredential struct {
	CredentialID string   `json:"credential_id"`
	Alg          int      `json:"alg"`
	PublicKeyPEM string   `json:"public_key_pem"`
	SignCount    uint32   `json:"sign_count"`
	Label        string   `json:"label"`
	Transports   []string `json:"transports"`
	AAGUID       string   `json:"aaguid"`
	BackedUp     bool     `json:"backed_up"`
	RegisteredAt float64  `json:"registered_at"`
	LastUsedAt   *float64 `json:"last_used_at"`
}

type credentialsFile struct {
	Version     int                `json:"version"`
	Credentials []StoredCredential `json:"credentials"`
}

// LoadCredentials loads stored WebAuthn credentials. Fails closed if file is corrupt.
func LoadCredentials(path string) ([]StoredCredential, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, nil
		}
		return nil, err
	}
	var raw map[string]json.RawMessage
	if err := json.Unmarshal(data, &raw); err != nil {
		return nil, webAuthnErr("Corrupt credentials file: %s", path)
	}
	credsRaw, ok := raw["credentials"]
	if !ok {
		return nil, webAuthnErr("Corrupt credentials file: %s", path)
	}
	var creds []StoredCredential
	if err := json.Unmarshal(credsRaw, &creds); err != nil {
		return nil, webAuthnErr("Corrupt credentials file: %s", path)
	}
	for i := range creds {
		if creds[i].Label == "" {
			creds[i].Label = "Phone Passkey"
		}
		if creds[i].Transports == nil {
			creds[i].Transports = []string{"internal", "hybrid"}
		}
	}
	return creds, nil
}

// SaveCredentials atomically writes + fsyncs + renames + fsyncs credentials.json (mode 0600).
func SaveCredentials(path string, creds []StoredCredential) error {
	dir := filepath.Dir(path)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	if creds == nil {
		creds = []StoredCredential{}
	}
	payload, err := json.MarshalIndent(credentialsFile{Version: 1, Credentials: creds}, "", "  ")
	if err != nil {
		return err
	}
	f, err := os.CreateTemp(dir, ".creds-*.tmp")
	if err != nil {
		return err
	}
	tmp := f.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(tmp)
		}
	}()
	if err := f.Chmod(0o600); err != nil {
		_ = f.Close()
		return err
	}
	if _, err := f.Write(payload); err != nil {
		_ = f.Close()
		return err
	}
	if err := f.Sync(); err != nil {
		_ = f.Close()
		return err
	}
	if err := f.Close(); err != nil {
		return err
	}
	if err := os.Rename(tmp, path); err != nil {
		return err
	}
	cleanup = false
	df, err := os.Open(dir)
	if err == nil {
		_ = df.Sync()
		_ = df.Close()
	}
	return nil
}

// ---------------------------------------------------------------------------
// Registration & assertion verification
// ---------------------------------------------------------------------------

func verifyClientData(clientDataB64, expectedType, expectedChallengeB64, expectedOrigin string) ([]byte, error) {
	raw, err := B64URLDecode(clientDataB64)
	if err != nil {
		return nil, err
	}
	var cd map[string]any
	if err := json.Unmarshal(raw, &cd); err != nil || cd == nil {
		return nil, webAuthnErr("Malformed clientDataJSON: %v", err)
	}
	if got, _ := cd["type"].(string); got != expectedType {
		return nil, webAuthnErr("Unexpected clientData type: %q", got)
	}
	if got, _ := cd["challenge"].(string); got != expectedChallengeB64 {
		return nil, webAuthnErr("WebAuthn challenge mismatch")
	}
	if got, _ := cd["origin"].(string); got != expectedOrigin {
		return nil, webAuthnErr("WebAuthn origin mismatch: got %q, expected %q", got, expectedOrigin)
	}
	if cross, ok := cd["crossOrigin"].(bool); ok && cross {
		return nil, webAuthnErr("Cross-origin WebAuthn ceremonies are forbidden")
	}
	return raw, nil
}

// VerifyRegistration verifies a WebAuthn navigator.credentials.create response.
func VerifyRegistration(responseJSON map[string]any, expectedChallengeB64, expectedRPID, expectedOrigin, label string) (*StoredCredential, error) {
	resp, ok := responseJSON["response"].(map[string]any)
	if !ok || resp == nil {
		return nil, webAuthnErr("Missing WebAuthn response object")
	}
	clientDataB64, _ := resp["clientDataJSON"].(string)
	if _, err := verifyClientData(clientDataB64, "webauthn.create", expectedChallengeB64, expectedOrigin); err != nil {
		return nil, err
	}
	attB64, _ := resp["attestationObject"].(string)
	attRaw, err := B64URLDecode(attB64)
	if err != nil {
		return nil, err
	}
	attVal, err := CBORDecode(attRaw)
	if err != nil {
		return nil, err
	}
	attMap, ok := attVal.(map[any]any)
	if !ok {
		return nil, webAuthnErr("Malformed attestationObject")
	}
	authData, ok := attMap["authData"].([]byte)
	if !ok {
		return nil, webAuthnErr("Malformed attestationObject")
	}
	if len(authData) < 55 {
		return nil, webAuthnErr("authData too short for attested credential data")
	}

	expectedRPHash := sha256.Sum256([]byte(expectedRPID))
	for i := 0; i < 32; i++ {
		if authData[i] != expectedRPHash[i] {
			return nil, webAuthnErr("rpIdHash mismatch")
		}
	}

	flags := authData[32]
	if flags&FlagUP == 0 {
		return nil, webAuthnErr("User Present (UP) flag not set")
	}
	if flags&FlagUV == 0 {
		return nil, webAuthnErr("User Verified (UV) biometric flag not set")
	}
	if flags&FlagAT == 0 {
		return nil, webAuthnErr("Attested credential data (AT) flag not set")
	}

	signCount := binary.BigEndian.Uint32(authData[33:37])
	a := authData[37:53]
	aaguid := fmt.Sprintf("%x-%x-%x-%x-%x", a[0:4], a[4:6], a[6:8], a[8:10], a[10:16])

	credIDLen := int(binary.BigEndian.Uint16(authData[53:55]))
	if credIDLen == 0 || credIDLen > 1023 {
		return nil, webAuthnErr("Invalid credential ID length: %d", credIDLen)
	}
	credIDEnd := 55 + credIDLen
	if credIDEnd >= len(authData) {
		return nil, webAuthnErr("Truncated credential ID in authData")
	}
	credIDB64 := B64URLEncode(authData[55:credIDEnd])

	coseVal, err := CBORDecode(authData[credIDEnd:])
	if err != nil {
		return nil, err
	}
	coseMap, ok := coseVal.(map[any]any)
	if !ok {
		return nil, webAuthnErr("COSE public key must be a CBOR map")
	}
	alg, pemStr, err := CoseKeyToPEM(coseMap)
	if err != nil {
		return nil, err
	}

	transports := []string{"internal", "hybrid"}
	if rawT, ok := resp["transports"].([]any); ok {
		parsed := make([]string, 0, len(rawT))
		allStr := true
		for _, item := range rawT {
			s, ok := item.(string)
			if !ok {
				allStr = false
				break
			}
			parsed = append(parsed, s)
		}
		if allStr {
			transports = parsed
		}
	}

	if label == "" {
		label = "Phone Passkey"
	}
	return &StoredCredential{
		CredentialID: credIDB64,
		Alg:          alg,
		PublicKeyPEM: pemStr,
		SignCount:    signCount,
		Label:        label,
		Transports:   transports,
		AAGUID:       aaguid,
		BackedUp:     flags&FlagBS != 0,
		RegisteredAt: float64(time.Now().UnixNano()) / 1e9,
	}, nil
}

// VerifyAssertion verifies a WebAuthn navigator.credentials.get assertion against
// credentials, updating sign_count and last_used_at in place on the matched credential.
func VerifyAssertion(responseJSON map[string]any, credentials []StoredCredential, expectedChallengeB64, expectedRPID, expectedOrigin string) (*StoredCredential, error) {
	credID, ok := responseJSON["id"].(string)
	if !ok || credID == "" {
		return nil, webAuthnErr("Missing credential id")
	}
	var matched *StoredCredential
	for i := range credentials {
		if credentials[i].CredentialID == credID {
			matched = &credentials[i]
			break
		}
	}
	if matched == nil {
		return nil, webAuthnErr("Unknown credential id")
	}

	resp, ok := responseJSON["response"].(map[string]any)
	if !ok || resp == nil {
		return nil, webAuthnErr("Missing WebAuthn assertion response")
	}
	clientDataB64, _ := resp["clientDataJSON"].(string)
	clientDataRaw, err := verifyClientData(clientDataB64, "webauthn.get", expectedChallengeB64, expectedOrigin)
	if err != nil {
		return nil, err
	}

	authDataB64, _ := resp["authenticatorData"].(string)
	authData, err := B64URLDecode(authDataB64)
	if err != nil {
		return nil, err
	}
	sigB64, _ := resp["signature"].(string)
	sig, err := B64URLDecode(sigB64)
	if err != nil {
		return nil, err
	}
	if len(authData) < 37 {
		return nil, webAuthnErr("authenticatorData too short")
	}

	expectedRPHash := sha256.Sum256([]byte(expectedRPID))
	for i := 0; i < 32; i++ {
		if authData[i] != expectedRPHash[i] {
			return nil, webAuthnErr("rpIdHash mismatch")
		}
	}

	flags := authData[32]
	if flags&FlagUP == 0 {
		return nil, webAuthnErr("User Present (UP) flag not set")
	}
	if flags&FlagUV == 0 {
		return nil, webAuthnErr("User Verified (UV) biometric flag not set")
	}

	signCount := binary.BigEndian.Uint32(authData[33:37])
	if (matched.SignCount > 0 || signCount > 0) && signCount <= matched.SignCount {
		return nil, webAuthnErr("Authenticator signCount did not increase (%d <= %d)", signCount, matched.SignCount)
	}

	cdHash := sha256.Sum256(clientDataRaw)
	signed := make([]byte, 0, len(authData)+len(cdHash))
	signed = append(signed, authData...)
	signed = append(signed, cdHash[:]...)
	if err := VerifyCoseSignature(matched.Alg, matched.PublicKeyPEM, signed, sig); err != nil {
		return nil, err
	}

	now := float64(time.Now().UnixNano()) / 1e9
	matched.SignCount = signCount
	matched.LastUsedAt = &now
	return matched, nil
}
