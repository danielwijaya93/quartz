package core

import (
	"bufio"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"
)

type sessionMetaEntry struct {
	ID      string
	Name    string
	Cwd     string
	ModTime time.Time
}

func scanSessionMetas(sessionsDir string) ([]sessionMetaEntry, error) {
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
	entries, err := os.ReadDir(sessionsDir)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, nil
		}
		return nil, err
	}
	applyFields := func(item *sessionMetaEntry, fields map[string]json.RawMessage) {
		if raw, ok := fields["name"]; ok {
			trimmed := strings.TrimSpace(string(raw))
			if trimmed == "null" {
				item.Name = ""
			} else {
				var n string
				if json.Unmarshal(raw, &n) == nil {
					item.Name = strings.TrimSpace(n)
				}
			}
		}
		if raw, ok := fields["cwd"]; ok {
			trimmed := strings.TrimSpace(string(raw))
			if trimmed == "null" {
				item.Cwd = ""
			} else {
				var c string
				if json.Unmarshal(raw, &c) == nil && strings.TrimSpace(c) != "" {
					item.Cwd = strings.TrimSpace(c)
				}
			}
		}
	}

	var out []sessionMetaEntry
	for _, entry := range entries {
		if entry.IsDir() || !strings.HasSuffix(entry.Name(), ".jsonl") {
			continue
		}
		id := strings.TrimSuffix(entry.Name(), ".jsonl")
		info, err := entry.Info()
		if err != nil {
			continue
		}
		item := sessionMetaEntry{ID: id, ModTime: info.ModTime()}
		f, err := os.Open(filepath.Join(sessionsDir, entry.Name()))
		if err == nil {
			sc := bufio.NewScanner(f)
			sc.Buffer(make([]byte, 0, 64*1024), 64*1024*1024)
			for sc.Scan() {
				line := strings.TrimSpace(sc.Text())
				if line == "" {
					continue
				}
				var rec map[string]json.RawMessage
				if json.Unmarshal([]byte(line), &rec) != nil {
					continue
				}
				var recType string
				if rawType, ok := rec["type"]; ok {
					_ = json.Unmarshal(rawType, &recType)
				}
				switch recType {
				case recordMeta:
					applyFields(&item, rec)
				case recordMetaPatch:
					if rawPatch, ok := rec["patch"]; ok {
						var patch map[string]json.RawMessage
						if json.Unmarshal(rawPatch, &patch) == nil {
							applyFields(&item, patch)
						}
					}
				}
			}
			_ = f.Close()
		}
		out = append(out, item)
	}
	sort.Slice(out, func(i, j int) bool {
		return out[i].ModTime.After(out[j].ModTime)
	})
	return out, nil
}

// ResolveSession loads a session by exact ID, unique ID prefix, or session name
// (preferring matches in cwd when multiple sessions share a name).
func ResolveSession(idOrName, cwd, sessionsDir string) (*Session, []Message, error) {
	idOrName = strings.TrimSpace(idOrName)
	if idOrName == "" {
		return nil, nil, errors.New("empty session ID or name")
	}
	// Fast path: exact ID.
	if s, msgs, err := LoadSession(idOrName, sessionsDir); err == nil {
		return s, msgs, nil
	}
	metas, err := scanSessionMetas(sessionsDir)
	if err != nil {
		return nil, nil, err
	}
	absCwd, _ := filepath.Abs(cwd)
	// 1. Exact name match in cwd, then anywhere.
	for _, pass := range []bool{true, false} {
		for _, m := range metas {
			if !strings.EqualFold(m.Name, idOrName) {
				continue
			}
			if pass && absCwd != "" && m.Cwd != absCwd {
				continue
			}
			return LoadSession(m.ID, sessionsDir)
		}
	}
	// 2. Prefix match on ID (most recent first).
	var matches []string
	for _, m := range metas {
		if strings.HasPrefix(m.ID, idOrName) {
			matches = append(matches, m.ID)
		}
	}
	if len(matches) == 1 {
		return LoadSession(matches[0], sessionsDir)
	}
	if len(matches) > 1 {
		return nil, nil, fmt.Errorf("ambiguous session prefix %q matches %d sessions", idOrName, len(matches))
	}
	return nil, nil, fmt.Errorf("no session named or with ID %q found", idOrName)
}

// LatestSession loads the most recently modified session for cwd, falling back
// to the most recently modified session overall if none match cwd.
func LatestSession(cwd, sessionsDir string) (*Session, []Message, error) {
	metas, err := scanSessionMetas(sessionsDir)
	if err != nil {
		return nil, nil, err
	}
	if len(metas) == 0 {
		return nil, nil, errors.New("no previous session found")
	}
	absCwd, _ := filepath.Abs(cwd)
	if absCwd != "" {
		for _, m := range metas {
			if m.Cwd == absCwd {
				return LoadSession(m.ID, sessionsDir)
			}
		}
	}
	return LoadSession(metas[0].ID, sessionsDir)
}

// ForkSession creates a new session initialized with a copy of origMsgs.
func ForkSession(orig *Session, origMsgs []Message, cwd, sessionsDir string) (*Session, []Message, error) {
	if cwd == "" && orig != nil {
		cwd = orig.Cwd
	}
	var opts []SessionOption
	if orig != nil {
		if orig.Provider != "" || orig.Model != "" || orig.Effort != "" {
			opts = append(opts, WithModelConfig(orig.Provider, orig.Model, orig.Effort))
		}
	}
	forked, err := CreateSession(cwd, sessionsDir, opts...)
	if err != nil {
		return nil, nil, err
	}
	copied := append([]Message(nil), origMsgs...)
	if len(copied) > 0 {
		if err := forked.SaveMessages(copied, false); err != nil {
			return nil, nil, err
		}
	}
	return forked, copied, nil
}
