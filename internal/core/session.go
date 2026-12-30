package core

import (
	"bufio"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

const (
	// OriginCLI marks sessions created from the terminal.
	OriginCLI = "cli"
	// OriginChannel marks sessions driven over a channel (e.g. email/ACP).
	OriginChannel = "channel"
)

// Session record types matching Python Quartz's kernel/records.py.
const (
	recordMeta       = "meta"
	recordMetaPatch  = "meta_patch"
	recordMessage    = "message"
	recordCompaction = "compaction"
	recordUsage      = "usage"
)

var (
	// ErrSessionLocked is returned when another handle or process holds the session lock.
	ErrSessionLocked = errors.New("core: session is locked")
)

// DefaultSessionsDir returns the sessions directory, honoring SESSION_DIR.
func DefaultSessionsDir() (string, error) {
	if env := strings.TrimSpace(os.Getenv("SESSION_DIR")); env != "" {
		return expandHomePath(env)
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return "", fmt.Errorf("core: resolve home dir: %w", err)
	}
	return filepath.Abs(filepath.Join(home, ".quartz", "sessions"))
}

func expandHomePath(p string) (string, error) {
	if p == "~" || strings.HasPrefix(p, "~/") {
		home, err := os.UserHomeDir()
		if err != nil {
			return "", fmt.Errorf("core: resolve home dir: %w", err)
		}
		if p == "~" {
			p = home
		} else {
			p = filepath.Join(home, p[2:])
		}
	}
	return filepath.Abs(p)
}

func newSessionID() string {
	var b [3]byte
	_, _ = rand.Read(b[:])
	return fmt.Sprintf("%s-%s", time.Now().UTC().Format("20060102-150405"), hex.EncodeToString(b[:]))
}

func resolveSessionJSONL(sessionID, sessionsDir string) (string, error) {
	if strings.TrimSpace(sessionID) == "" {
		return "", fmt.Errorf("core: invalid session ID %q", sessionID)
	}
	if sessionID == "." || sessionID == ".." ||
		strings.ContainsAny(sessionID, "/\\\x00") ||
		filepath.Base(sessionID) != sessionID {
		return "", fmt.Errorf("core: invalid session ID %q", sessionID)
	}
	root, err := filepath.Abs(sessionsDir)
	if err != nil {
		return "", err
	}
	target := filepath.Join(root, sessionID+".jsonl")
	if filepath.Dir(target) != root {
		return "", fmt.Errorf("core: session ID %q escapes sessions directory", sessionID)
	}
	return target, nil
}

// SessionOption configures a newly created Session.
type SessionOption func(*Session)

// WithSessionID sets an explicit session ID (primarily for tests or pre-assigned IDs).
func WithSessionID(id string) SessionOption {
	return func(s *Session) {
		if strings.TrimSpace(id) != "" {
			s.ID = strings.TrimSpace(id)
		}
	}
}

// WithOrigin sets the session origin (OriginCLI or OriginChannel).
func WithOrigin(origin string) SessionOption {
	return func(s *Session) {
		if origin == OriginCLI || origin == OriginChannel {
			s.Origin = origin
		} else {
			s.Origin = OriginCLI
		}
	}
}

// WithModelConfig sets the initial provider/model/effort metadata.
func WithModelConfig(provider, model, effort string) SessionOption {
	return func(s *Session) {
		s.Provider = strings.TrimSpace(provider)
		s.Model = strings.TrimSpace(model)
		s.Effort = strings.TrimSpace(effort)
	}
}

// Session is an append-only JSONL conversation log compatible with Python
// Quartz's session_codec.py format, including ACP direct-agent bindings.
type Session struct {
	ID            string
	SessionsDir   string
	JSONLPath     string
	Cwd           string
	CreatedAt     string
	Origin        string
	Name          string
	ProgressEvery *int

	Provider string
	Model    string
	Effort   string

	// Direct-agent ACP binding fields matching Python Session.
	ACPSessionID    string
	ACPCwd          string
	ACPModel        string
	ACPThoughtLevel string
	ACPMode         string

	LastUsage map[string]int

	ioMu           sync.Mutex
	lockMu         sync.Mutex
	lockFile       *os.File
	pendingMeta    map[string]any
	persistedCount int
}

// CreateSession initializes a new Session log under sessionsDir (or DefaultSessionsDir).
func CreateSession(cwd, sessionsDir string, opts ...SessionOption) (*Session, error) {
	if strings.TrimSpace(sessionsDir) == "" {
		var err error
		sessionsDir, err = DefaultSessionsDir()
		if err != nil {
			return nil, err
		}
	} else {
		var err error
		sessionsDir, err = expandHomePath(sessionsDir)
		if err != nil {
			return nil, err
		}
	}
	absCwd, err := filepath.Abs(cwd)
	if err != nil {
		return nil, fmt.Errorf("core: resolve cwd: %w", err)
	}
	if err := os.MkdirAll(sessionsDir, 0o700); err != nil {
		return nil, fmt.Errorf("core: create sessions dir %s: %w", sessionsDir, err)
	}

	s := &Session{
		ID:          newSessionID(),
		SessionsDir: sessionsDir,
		Cwd:         absCwd,
		CreatedAt:   time.Now().UTC().Format(time.RFC3339Nano),
		Origin:      OriginCLI,
	}
	for _, opt := range opts {
		if opt != nil {
			opt(s)
		}
	}

	jsonlPath, err := resolveSessionJSONL(s.ID, s.SessionsDir)
	if err != nil {
		return nil, err
	}
	s.JSONLPath = jsonlPath

	meta := map[string]any{
		"type":       recordMeta,
		"id":         s.ID,
		"cwd":        s.Cwd,
		"created_at": s.CreatedAt,
		"origin":     s.Origin,
	}
	if s.Provider != "" {
		meta["provider"] = s.Provider
	}
	if s.Model != "" {
		meta["model"] = s.Model
	}
	if s.Effort != "" {
		meta["effort"] = s.Effort
	}
	s.pendingMeta = meta
	return s, nil
}

// LoadSession loads an existing JSONL session log, replaying meta, meta_patch,
// message, compaction, and usage records in order. Corrupt lines are skipped.
func LoadSession(sessionID, sessionsDir string) (*Session, []Message, error) {
	if strings.TrimSpace(sessionsDir) == "" {
		var err error
		sessionsDir, err = DefaultSessionsDir()
		if err != nil {
			return nil, nil, err
		}
	} else {
		var err error
		sessionsDir, err = expandHomePath(sessionsDir)
		if err != nil {
			return nil, nil, err
		}
	}
	jsonlPath, err := resolveSessionJSONL(sessionID, sessionsDir)
	if err != nil {
		return nil, nil, err
	}

	f, err := os.Open(jsonlPath)
	if err != nil {
		return nil, nil, err
	}
	defer func() { _ = f.Close() }()

	s := &Session{
		ID:          sessionID,
		SessionsDir: sessionsDir,
		JSONLPath:   jsonlPath,
		Origin:      OriginCLI,
	}
	var messages []Message

	scanner := bufio.NewScanner(f)
	// Support large multimodal JSONL lines (up to 64 MiB).
	scanner.Buffer(make([]byte, 0, 64*1024), 64*1024*1024)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" {
			continue
		}
		var rec map[string]json.RawMessage
		if err := json.Unmarshal([]byte(line), &rec); err != nil {
			continue
		}
		var recType string
		if rawType, ok := rec["type"]; ok {
			_ = json.Unmarshal(rawType, &recType)
		}
		switch recType {
		case recordMeta:
			applyMetaRaw(s, rec)
		case recordMetaPatch:
			if rawPatch, ok := rec["patch"]; ok {
				var patch map[string]json.RawMessage
				if json.Unmarshal(rawPatch, &patch) == nil {
					applyMetaRaw(s, patch)
				}
			}
		case recordMessage:
			if rawMsg, ok := rec["message"]; ok {
				var msg Message
				if json.Unmarshal(rawMsg, &msg) == nil {
					messages = append(messages, msg)
				}
			}
		case recordCompaction:
			if rawMsgs, ok := rec["messages"]; ok {
				var compacted []Message
				if json.Unmarshal(rawMsgs, &compacted) == nil {
					messages = compacted
				}
			}
		case recordUsage:
			if rawUsage, ok := rec["usage"]; ok {
				s.LastUsage = parseSafeIntMap(rawUsage)
			}
		}
	}
	if err := scanner.Err(); err != nil {
		return nil, nil, fmt.Errorf("core: scan session %s: %w", jsonlPath, err)
	}

	s.persistedCount = len(messages)
	messages = RepairDanglingToolCalls(messages)
	return s, messages, nil
}

func applyMetaRaw(s *Session, fields map[string]json.RawMessage) {
	strVal := func(key string) (val string, present bool, isNull bool) {
		raw, ok := fields[key]
		if !ok {
			return "", false, false
		}
		trimmed := strings.TrimSpace(string(raw))
		if trimmed == "null" {
			return "", true, true
		}
		var str string
		if err := json.Unmarshal(raw, &str); err != nil {
			return "", true, true
		}
		return strings.TrimSpace(str), true, false
	}

	if v, ok, _ := strVal("cwd"); ok && v != "" {
		s.Cwd = v
	}
	if v, ok, _ := strVal("created_at"); ok && v != "" {
		s.CreatedAt = v
	}
	if v, ok, _ := strVal("origin"); ok {
		if v == OriginCLI || v == OriginChannel {
			s.Origin = v
		} else {
			s.Origin = OriginCLI
		}
	}
	if v, ok, isNull := strVal("name"); ok {
		if isNull || v == "" {
			s.Name = ""
		} else {
			s.Name = v
		}
	}
	if v, ok, isNull := strVal("provider"); ok {
		if isNull {
			s.Provider = ""
		} else {
			s.Provider = v
		}
	}
	if v, ok, isNull := strVal("model"); ok {
		if isNull {
			s.Model = ""
		} else {
			s.Model = v
		}
	}
	if v, ok, isNull := strVal("effort"); ok {
		if isNull {
			s.Effort = ""
		} else {
			s.Effort = v
		}
	}
	if v, ok, isNull := strVal("acp_session_id"); ok {
		if isNull {
			s.ACPSessionID = ""
		} else {
			s.ACPSessionID = v
		}
	}
	if v, ok, isNull := strVal("acp_cwd"); ok {
		if isNull {
			s.ACPCwd = ""
		} else {
			s.ACPCwd = v
		}
	}
	if v, ok, isNull := strVal("acp_model"); ok {
		if isNull {
			s.ACPModel = ""
		} else {
			s.ACPModel = v
		}
	}
	if v, ok, isNull := strVal("acp_thought_level"); ok {
		if isNull {
			s.ACPThoughtLevel = ""
		} else {
			s.ACPThoughtLevel = v
		}
	}
	if v, ok, isNull := strVal("acp_mode"); ok {
		if isNull {
			s.ACPMode = ""
		} else {
			s.ACPMode = v
		}
	}
	if rawProg, ok := fields["progress_every"]; ok {
		var n int
		if json.Unmarshal(rawProg, &n) == nil && n >= 0 && n <= 1000 {
			s.ProgressEvery = &n
		} else {
			s.ProgressEvery = nil
		}
	}
}

func parseSafeIntMap(raw json.RawMessage) map[string]int {
	var m map[string]any
	if err := json.Unmarshal(raw, &m); err != nil {
		return nil
	}
	out := make(map[string]int, len(m))
	for k, v := range m {
		switch tv := v.(type) {
		case float64:
			out[k] = int(tv)
		case string:
			if n, err := strconv.Atoi(tv); err == nil {
				out[k] = n
			}
		}
	}
	return out
}

func (s *Session) ensureMetaWrittenLocked() error {
	if s.pendingMeta == nil {
		return nil
	}
	if err := s.appendRecordLocked(s.pendingMeta); err != nil {
		return err
	}
	s.pendingMeta = nil
	return nil
}

func (s *Session) appendRecordLocked(record any) error {
	data, err := json.Marshal(record)
	if err != nil {
		return fmt.Errorf("core: marshal session record: %w", err)
	}
	f, err := os.OpenFile(s.JSONLPath, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		return fmt.Errorf("core: open session log %s: %w", s.JSONLPath, err)
	}
	defer func() { _ = f.Close() }()
	if _, err := f.Write(append(data, '\n')); err != nil {
		return fmt.Errorf("core: append session log %s: %w", s.JSONLPath, err)
	}
	return nil
}

func (s *Session) updateMetaFields(patch map[string]any) error {
	if len(patch) == 0 {
		return nil
	}
	s.ioMu.Lock()
	defer s.ioMu.Unlock()

	if s.pendingMeta != nil {
		for k, v := range patch {
			if v == nil {
				delete(s.pendingMeta, k)
			} else {
				s.pendingMeta[k] = v
			}
		}
	}
	if _, err := os.Stat(s.JSONLPath); err != nil {
		return nil
	}
	return s.appendRecordLocked(map[string]any{
		"type":  recordMetaPatch,
		"patch": patch,
	})
}

func nilIfEmpty(v string) any {
	trimmed := strings.TrimSpace(v)
	if trimmed == "" {
		return nil
	}
	return trimmed
}

// SetName sets or clears the session's human-readable name.
func (s *Session) SetName(name string) error {
	cleaned := strings.Join(strings.Fields(name), " ")
	s.Name = cleaned
	return s.updateMetaFields(map[string]any{"name": nilIfEmpty(cleaned)})
}

// SetModelConfig persists non-empty provider/model/effort fields in session meta.
func (s *Session) SetModelConfig(provider, model, effort string) error {
	patch := make(map[string]any)
	if strings.TrimSpace(provider) != "" {
		s.Provider = strings.TrimSpace(provider)
		patch["provider"] = s.Provider
	}
	if strings.TrimSpace(model) != "" {
		s.Model = strings.TrimSpace(model)
		patch["model"] = s.Model
	}
	if strings.TrimSpace(effort) != "" {
		s.Effort = strings.TrimSpace(effort)
		patch["effort"] = s.Effort
	}
	return s.updateMetaFields(patch)
}

// SetACPBinding persists (or replaces) the session's direct-agent ACP binding.
// Empty model/thoughtLevel/mode clear those fields in session meta.
func (s *Session) SetACPBinding(sessionID, cwd, model, thoughtLevel, mode string) error {
	sid := strings.TrimSpace(sessionID)
	if sid == "" {
		return errors.New("core: acp session_id must be non-empty")
	}
	c := strings.TrimSpace(cwd)
	if c == "" {
		return errors.New("core: acp cwd must be non-empty")
	}
	s.ACPSessionID = sid
	s.ACPCwd = c
	s.ACPModel = strings.TrimSpace(model)
	s.ACPThoughtLevel = strings.TrimSpace(thoughtLevel)
	s.ACPMode = strings.TrimSpace(mode)

	return s.updateMetaFields(map[string]any{
		"acp_session_id":    sid,
		"acp_cwd":           c,
		"acp_model":         nilIfEmpty(s.ACPModel),
		"acp_thought_level": nilIfEmpty(s.ACPThoughtLevel),
		"acp_mode":          nilIfEmpty(s.ACPMode),
	})
}

// SaveMessages appends new messages to the JSONL log, or emits a compaction
// record when compacted is true or the message slice shrank.
func (s *Session) SaveMessages(messages []Message, compacted bool) error {
	s.ioMu.Lock()
	defer s.ioMu.Unlock()

	if len(messages) == 0 && s.persistedCount == 0 {
		return nil
	}
	if err := s.ensureMetaWrittenLocked(); err != nil {
		return err
	}
	if compacted || len(messages) < s.persistedCount {
		if err := s.appendRecordLocked(map[string]any{
			"type":     recordCompaction,
			"messages": messages,
		}); err != nil {
			return err
		}
		s.persistedCount = len(messages)
		return nil
	}

	newMsgs := messages[s.persistedCount:]
	if len(newMsgs) > 0 {
		f, err := os.OpenFile(s.JSONLPath, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
		if err != nil {
			return fmt.Errorf("core: open session log %s: %w", s.JSONLPath, err)
		}
		defer func() { _ = f.Close() }()
		for _, msg := range newMsgs {
			line, err := json.Marshal(map[string]any{
				"type":    recordMessage,
				"message": msg,
			})
			if err != nil {
				return fmt.Errorf("core: marshal message record: %w", err)
			}
			if _, err := f.Write(append(line, '\n')); err != nil {
				return fmt.Errorf("core: write message record: %w", err)
			}
		}
	}
	s.persistedCount = len(messages)
	return nil
}

// SaveUsage appends a usage record to the JSONL log.
func (s *Session) SaveUsage(usage map[string]int) error {
	s.ioMu.Lock()
	defer s.ioMu.Unlock()

	if err := s.ensureMetaWrittenLocked(); err != nil {
		return err
	}
	cp := make(map[string]int, len(usage))
	for k, v := range usage {
		cp[k] = v
	}
	s.LastUsage = cp
	return s.appendRecordLocked(map[string]any{
		"type":  recordUsage,
		"usage": cp,
	})
}

// Lock acquires an advisory non-blocking exclusive flock on <session_id>.lock.
func (s *Session) Lock() error {
	s.lockMu.Lock()
	defer s.lockMu.Unlock()
	if s.lockFile != nil {
		return nil
	}
	if err := os.MkdirAll(s.SessionsDir, 0o700); err != nil {
		return err
	}
	lockPath := filepath.Join(s.SessionsDir, s.ID+".lock")
	f, err := os.OpenFile(lockPath, os.O_CREATE|os.O_RDWR, 0o600)
	if err != nil {
		return err
	}
	if err := syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		_ = f.Close()
		return fmt.Errorf("%w: %s", ErrSessionLocked, s.ID)
	}
	_ = f.Truncate(0)
	_, _ = f.Seek(0, 0)
	_, _ = fmt.Fprintf(f, "%d\n", os.Getpid())
	s.lockFile = f
	return nil
}

// Unlock releases the advisory session lock if held.
func (s *Session) Unlock() {
	s.lockMu.Lock()
	defer s.lockMu.Unlock()
	if s.lockFile == nil {
		return
	}
	_ = syscall.Flock(int(s.lockFile.Fd()), syscall.LOCK_UN)
	_ = s.lockFile.Close()
	s.lockFile = nil
}

// RepairDanglingToolCalls strips or drops assistant tool_calls that lack
// matching tool responses immediately following the assistant message,
// drops standalone orphan RoleTool messages outside a matching assistant group,
// and filters out tool messages with unknown/unmatched ToolCallIDs.
func RepairDanglingToolCalls(messages []Message) []Message {
	repaired := make([]Message, 0, len(messages))
	n := len(messages)
	for i := 0; i < n; {
		msg := messages[i]
		// Drop orphan tool messages not preceded by a matching assistant tool_call group.
		if msg.Role == RoleTool {
			i++
			continue
		}
		if msg.Role != RoleAssistant || len(msg.ToolCalls) == 0 {
			repaired = append(repaired, msg)
			i++
			continue
		}

		expected := make(map[string]bool, len(msg.ToolCalls))
		for _, tc := range msg.ToolCalls {
			if tc.ID != "" {
				expected[tc.ID] = true
			}
		}
		j := i + 1
		found := make(map[string]bool)
		var toolMsgs []Message
		for j < n && messages[j].Role == RoleTool {
			id := messages[j].ToolCallID
			if id != "" && expected[id] && !found[id] {
				toolMsgs = append(toolMsgs, messages[j])
				found[id] = true
			}
			j++
		}
		allFound := len(expected) > 0 && len(found) == len(expected)
		if allFound {
			repaired = append(repaired, msg)
			repaired = append(repaired, toolMsgs...)
		} else if strings.TrimSpace(msg.TextContent()) != "" {
			cleaned := msg
			cleaned.ToolCalls = nil
			repaired = append(repaired, cleaned)
		}
		i = j
	}
	return repaired
}
