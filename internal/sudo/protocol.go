// Package sudo implements the privileged sudo broker daemon, WebAuthn
// approval web UI, wake-up notifier, and CLI client with 100% on-disk and wire
// compatibility with the Python quartz.sudo implementation.
package sudo

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"time"
	"unicode"
)

const (
	DefaultConfigDir = "/etc/quartz-sudo"
	DefaultStateDir  = "/var/lib/quartz-sudo"
	DefaultLogDir    = "/var/log/quartz-sudo"

	DefaultReqSock          = DefaultRunDir + "/req.sock"
	DefaultCtrlSock         = DefaultRunDir + "/ctrl.sock"
	DefaultWebSock          = DefaultWebRunDir + "/web.sock"
	DefaultConfigFile       = DefaultConfigDir + "/config.json"
	DefaultNotifyFile       = DefaultConfigDir + "/notify.json"
	DefaultCredentialsFile  = DefaultConfigDir + "/credentials.json"
	DefaultAuditLog         = DefaultLogDir + "/audit.jsonl"
	DefaultPort             = 9443
	DefaultTimeoutSeconds   = 240
	DefaultCmdTimeoutSecs   = 120
	DefaultCooldownSeconds  = 300
	DefaultDenyCooldownSecs = 5
	MaxPendingRequests      = 5
	DefaultMaxAttempts      = 5
	DefaultMaxReqsPerHour   = 30
	DefaultOutputTailBytes  = 65_536
	DefaultMaxHashFileBytes = int64(256 * 1024 * 1024) // 256 MiB per file argument
	DefaultMaxTotalHashB    = int64(512 * 1024 * 1024) // 512 MiB total per request
	MaxIPCMessageBytes      = 262_144                  // 256 KiB
)

// TrustedBinDirs matches TRUSTED_BIN_DIRS in src/quartz/sudo/protocol.py.
var TrustedBinDirs = []string{
	"/usr/bin",
	"/usr/sbin",
	"/bin",
	"/sbin",
	"/usr/local/bin",
	"/usr/local/sbin",
	"/usr/lib",
	"/usr/libexec",
}

// forbiddenBidiChars matches _FORBIDDEN_BIDI_CHARS in protocol.py.
var forbiddenBidiChars = map[rune]bool{
	'\u200e': true, // LRM
	'\u200f': true, // RLM
	'\u202a': true, // LRE
	'\u202b': true, // RLE
	'\u202c': true, // PDF
	'\u202d': true, // LRO
	'\u202e': true, // RLO
	'\u2066': true, // LRI
	'\u2067': true, // RLI
	'\u2068': true, // FSI
	'\u2069': true, // PDI
	'\u061c': true, // ALM
	'\ufeff': true, // BOM / ZWNBSP
}

// ValidationError is returned when a sudo request fails security validation.
type ValidationError struct {
	Msg string
}

func (e *ValidationError) Error() string {
	return e.Msg
}

func validationErr(format string, args ...any) error {
	return &ValidationError{Msg: fmt.Sprintf(format, args...)}
}

// FileSnapshot records the identity and SHA-256 of a non-root file argument.
// Fields are ordered alphabetically to match Python's canonical json.dumps(sort_keys=True).
type FileSnapshot struct {
	Absent   bool   `json:"absent,omitempty"`
	Dev      uint64 `json:"dev"`
	Ino      uint64 `json:"ino"`
	Realpath string `json:"realpath"`
	SHA256   string `json:"sha256"`
	Size     int64  `json:"size"`
	UID      uint32 `json:"uid"`
}

// ValidateTextClean rejects control characters, newlines, and Unicode bidi/spoofing characters.
func ValidateTextClean(text, field string, maxLen int) error {
	if maxLen <= 0 {
		maxLen = 4096
	}
	// Match Python len(str) (rune count)
	runeCount := 0
	for _, r := range text {
		runeCount++
		if forbiddenBidiChars[r] {
			return validationErr("%s contains forbidden directional/invisible character U+%04X", field, r)
		}
		if r < 0x20 || r == 0x7f {
			return validationErr("%s contains forbidden control character U+%04X", field, r)
		}
		if unicode.In(r, unicode.Cc, unicode.Cf) {
			return validationErr("%s contains forbidden format/control character U+%04X", field, r)
		}
	}
	if runeCount > maxLen {
		return validationErr("%s exceeds maximum length (%d)", field, maxLen)
	}
	return nil
}

// CheckRootOwnedSafePath verifies that path and all parent directories are
// non-symlinks, root-owned, and non-writable by group/others.
func CheckRootOwnedSafePath(path string, expectFile bool) error {
	current := filepath.Clean(path)
	var checked []string
	for {
		checked = append(checked, current)
		parent := filepath.Dir(current)
		if parent == current {
			break
		}
		current = parent
	}

	for idx, part := range checked {
		var st syscall.Stat_t
		if err := syscall.Lstat(part, &st); err != nil {
			return validationErr("Cannot stat path component %s: %v", part, err)
		}
		ftype := st.Mode & syscall.S_IFMT
		if ftype == syscall.S_IFLNK {
			return validationErr("Symlink not allowed in resolved path component: %s", part)
		}
		if st.Uid != 0 {
			return validationErr("Path component %s is not owned by root (uid=%d)", part, st.Uid)
		}
		if st.Mode&(syscall.S_IWGRP|syscall.S_IWOTH) != 0 {
			return validationErr("Path component %s is writable by group or others", part)
		}
		if idx == 0 && expectFile {
			if ftype != syscall.S_IFREG {
				return validationErr("Program %s is not a regular file", part)
			}
			if st.Mode&syscall.S_IXUSR == 0 {
				return validationErr("Program %s is not executable", part)
			}
		}
	}
	return nil
}

func isWithinDir(target, dir string) bool {
	if target == dir {
		return false
	}
	rel, err := filepath.Rel(dir, target)
	if err != nil {
		return false
	}
	return rel != "." && rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator))
}

// ValidateCommand validates reason and argv, returning (resolvedBinary, argvCopy, error).
func ValidateCommand(argv []string, reason string, trustedDirs []string, checkRootOwnership bool) (string, []string, error) {
	if len(argv) == 0 {
		return "", nil, validationErr("Command argv must be a non-empty list")
	}
	if len(argv) > 128 {
		return "", nil, validationErr("Command has too many arguments (max 128)")
	}
	if strings.TrimSpace(reason) == "" {
		return "", nil, validationErr("Reason must be a non-empty string")
	}

	if err := ValidateTextClean(reason, "reason", 512); err != nil {
		return "", nil, err
	}
	for i, arg := range argv {
		if err := ValidateTextClean(arg, fmt.Sprintf("argv[%d]", i), 4096); err != nil {
			return "", nil, err
		}
	}

	prog := argv[0]
	if !filepath.IsAbs(prog) {
		return "", nil, validationErr("Program path must be absolute: %q", prog)
	}

	resolved, err := filepath.EvalSymlinks(prog)
	if err != nil {
		return "", nil, validationErr("Cannot resolve program path %q: %v", prog, err)
	}
	resolved = filepath.Clean(resolved)

	if len(trustedDirs) == 0 {
		trustedDirs = TrustedBinDirs
	}
	trusted := false
	for _, d := range trustedDirs {
		td, err := filepath.EvalSymlinks(d)
		if err != nil {
			continue
		}
		if isWithinDir(resolved, filepath.Clean(td)) {
			trusted = true
			break
		}
	}
	if !trusted {
		return "", nil, validationErr("Program %s is outside trusted directories: %v", resolved, trustedDirs)
	}

	if _, err := os.Stat(resolved); err != nil {
		return "", nil, validationErr("Program does not exist: %s", resolved)
	}

	if checkRootOwnership {
		if err := CheckRootOwnedSafePath(resolved, true); err != nil {
			return "", nil, err
		}
	}

	outArgv := make([]string, len(argv))
	copy(outArgv, argv)
	return resolved, outArgv, nil
}

func isUnresolvedRootOwnedSafeFile(path string) bool {
	if err := CheckRootOwnedSafePath(path, false); err != nil {
		return false
	}
	var st syscall.Stat_t
	if err := syscall.Lstat(path, &st); err != nil {
		return false
	}
	return st.Mode&syscall.S_IFMT == syscall.S_IFREG
}

func openNoFollowAndStat(path string) (*os.File, syscall.Stat_t, error) {
	var st syscall.Stat_t
	fd, err := syscall.Open(path, syscall.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_CLOEXEC|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, st, err
	}
	f := os.NewFile(uintptr(fd), path)
	if err := syscall.Fstat(fd, &st); err != nil {
		_ = f.Close()
		return nil, st, err
	}
	return f, st, nil
}

func hashOpenFileSHA256(f *os.File) (string, error) {
	h := sha256.New()
	if _, err := io.Copy(h, f); err != nil {
		return "", err
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

// SnapshotFileArguments hashes every existing regular file referenced in argv[1:]
// whose unresolved path is not root-owned end-to-end.
func SnapshotFileArguments(argv []string, maxFileBytes, maxTotalBytes int64) (map[string]FileSnapshot, error) {
	if maxFileBytes <= 0 {
		maxFileBytes = DefaultMaxHashFileBytes
	}
	if maxTotalBytes <= 0 {
		maxTotalBytes = DefaultMaxTotalHashB
	}
	snapshots := make(map[string]FileSnapshot)
	var totalBytes int64

	for i := 1; i < len(argv); i++ {
		arg := argv[i]
		candidate := arg
		if idx := strings.IndexByte(arg, '='); idx >= 0 {
			rhs := arg[idx+1:]
			if strings.HasPrefix(rhs, "/") {
				candidate = rhs
			}
		}
		if !strings.HasPrefix(candidate, "/") {
			continue
		}
		if isUnresolvedRootOwnedSafeFile(candidate) {
			continue
		}
		real, err := filepath.EvalSymlinks(candidate)
		if err != nil {
			// Check for a broken symlink (lstat succeeds with ModeSymlink).
			if linfo, lerr := os.Lstat(candidate); lerr == nil && linfo.Mode()&os.ModeSymlink != 0 {
				return nil, validationErr("Broken symlink file argument %s: %v", candidate, err)
			}
			// Record an absent sentinel for non-existent non-root paths so
			// TOCTOU creation before execution is rejected.
			if errors.Is(err, os.ErrNotExist) {
				snapshots[candidate] = FileSnapshot{Absent: true}
			}
			continue
		}
		f, st, err := openNoFollowAndStat(real)
		if err != nil {
			if errors.Is(err, syscall.ELOOP) {
				return nil, validationErr("Symlink rejected while opening file argument %s: %v", candidate, err)
			}
			continue
		}
		if st.Mode&syscall.S_IFMT != syscall.S_IFREG {
			_ = f.Close()
			continue
		}
		if st.Size > maxFileBytes {
			_ = f.Close()
			return nil, validationErr("Non-root file argument %s exceeds %d bytes", candidate, maxFileBytes)
		}
		totalBytes += st.Size
		if totalBytes > maxTotalBytes {
			_ = f.Close()
			return nil, validationErr("Total non-root file arguments exceed %d bytes", maxTotalBytes)
		}
		digest, err := hashOpenFileSHA256(f)
		_ = f.Close()
		if err != nil {
			continue
		}
		snapshots[candidate] = FileSnapshot{
			Dev:      uint64(st.Dev),
			Ino:      st.Ino,
			Realpath: real,
			SHA256:   digest,
			Size:     st.Size,
			UID:      st.Uid,
		}
	}
	return snapshots, nil
}

// VerifyFileSnapshots re-verifies every snapshotted file argument immediately before execution.
func VerifyFileSnapshots(snapshots map[string]FileSnapshot) error {
	for arg, expected := range snapshots {
		if expected.Absent {
			if _, err := os.Lstat(arg); err == nil {
				return validationErr("File argument %s appeared before execution (TOCTOU blocked)", arg)
			} else if !errors.Is(err, os.ErrNotExist) {
				return validationErr("File argument %s could not be verified absent before execution: %v", arg, err)
			}
			continue
		}
		real, err := filepath.EvalSymlinks(arg)
		if err != nil {
			return validationErr("File argument %s disappeared before execution: %v", arg, err)
		}
		if real != expected.Realpath {
			return validationErr("File argument %s realpath changed before execution (TOCTOU blocked)", arg)
		}
		f, st, err := openNoFollowAndStat(real)
		if err != nil {
			if errors.Is(err, syscall.ELOOP) {
				return validationErr("File argument %s replaced with symlink before execution (TOCTOU blocked): %v", arg, err)
			}
			return validationErr("File argument %s disappeared before execution: %v", arg, err)
		}
		if st.Mode&syscall.S_IFMT != syscall.S_IFREG ||
			st.Size != expected.Size ||
			uint64(st.Dev) != expected.Dev ||
			st.Ino != expected.Ino {
			_ = f.Close()
			return validationErr("File argument %s modified before execution (TOCTOU blocked)", arg)
		}
		digest, err := hashOpenFileSHA256(f)
		_ = f.Close()
		if err != nil {
			return validationErr("File argument %s disappeared before execution: %v", arg, err)
		}
		if digest != expected.SHA256 {
			return validationErr("File argument %s SHA-256 changed before execution (TOCTOU blocked)", arg)
		}
	}
	return nil
}

// canonicalPayload orders struct fields alphabetically to match Python's
// json.dumps(..., sort_keys=True, separators=(",", ":")).
type canonicalPayload struct {
	Argv      []string                `json:"argv"`
	Binary    string                  `json:"binary"`
	Files     map[string]FileSnapshot `json:"files"`
	RequestID string                  `json:"request_id"`
}

// CanonicalCommandHash returns the deterministic SHA-256 hex digest of the exact command payload.
func CanonicalCommandHash(requestID, resolvedBinary string, argv []string, fileSnapshots map[string]FileSnapshot) string {
	if fileSnapshots == nil {
		fileSnapshots = map[string]FileSnapshot{}
	}
	if argv == nil {
		argv = []string{}
	}
	raw, _ := json.Marshal(canonicalPayload{
		Argv:      argv,
		Binary:    resolvedBinary,
		Files:     fileSnapshots,
		RequestID: requestID,
	})
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:])
}

// SendJSONLine writes a single newline-delimited JSON object to conn.
func SendJSONLine(conn net.Conn, v any) error {
	raw, err := json.Marshal(v)
	if err != nil {
		return err
	}
	raw = append(raw, '\n')
	if len(raw) > MaxIPCMessageBytes {
		return errors.New("IPC message exceeds maximum size")
	}
	_, err = conn.Write(raw)
	return err
}

// RecvJSONLine reads a single newline-delimited JSON object from conn.
func RecvJSONLine(conn net.Conn, maxBytes int) (map[string]any, error) {
	if maxBytes <= 0 {
		maxBytes = MaxIPCMessageBytes
	}
	var buf []byte
	chunk := make([]byte, 4096)
	for {
		n, err := conn.Read(chunk)
		if n > 0 {
			data := chunk[:n]
			if idx := indexByte(data, '\n'); idx >= 0 {
				buf = append(buf, data[:idx]...)
				break
			}
			buf = append(buf, data...)
			if len(buf) > maxBytes {
				return nil, errors.New("IPC message exceeds maximum size")
			}
		}
		if err != nil {
			if errors.Is(err, io.EOF) {
				break
			}
			return nil, err
		}
	}
	if len(buf) == 0 {
		return nil, io.EOF
	}
	var obj map[string]any
	if err := json.Unmarshal(buf, &obj); err != nil {
		return nil, err
	}
	if obj == nil {
		return nil, errors.New("IPC message must be a JSON object")
	}
	return obj, nil
}

func indexByte(b []byte, c byte) int {
	for i, v := range b {
		if v == c {
			return i
		}
	}
	return -1
}

// IPCCall performs a single request/response JSON-line call over a Unix domain socket.
func IPCCall(sockPath string, payload map[string]any, timeout time.Duration) (map[string]any, error) {
	return ipcCallContext(context.Background(), sockPath, payload, timeout)
}

func ipcCallContext(ctx context.Context, sockPath string, payload map[string]any, timeout time.Duration) (map[string]any, error) {
	if timeout <= 0 {
		timeout = 30 * time.Second
	}
	dialer := net.Dialer{Timeout: timeout}
	conn, err := dialer.DialContext(ctx, "unix", sockPath)
	if err != nil {
		return nil, err
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(timeout))
	stop := context.AfterFunc(ctx, func() {
		_ = conn.SetDeadline(time.Now())
	})
	defer stop()
	if err := SendJSONLine(conn, payload); err != nil {
		return nil, err
	}
	return RecvJSONLine(conn, MaxIPCMessageBytes)
}
