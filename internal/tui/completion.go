package tui

import (
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
	"unicode"

	"github.com/danielwijaya93/quartz/internal/core"
)

const (
	completionFileLimit      = 200
	completionCacheTTL       = 5 * time.Second
	completionSuppressWindow = 200 * time.Millisecond
)

var completionIgnoreDirs = map[string]bool{
	".git":          true,
	"node_modules":  true,
	".venv":         true,
	"__pycache__":   true,
}

// DefaultSlashCommands returns Quartz's built-in slash commands and descriptions.
func DefaultSlashCommands() map[string]string {
	return map[string]string{
		"/login":    "Log in to a provider (OAuth or API key)",
		"/logout":   "Log out and remove stored provider credentials",
		"/model":    "Choose provider, model, and reasoning effort",
		"/effort":   "Set reasoning effort for the current model (this session)",
		"/settings": "Show or update user preferences (stored in ~/.quartz/config.json)",
		"/theme":    "Switch the colour theme (persisted; live preview in the terminal)",
		"/mcp":      "List, add, remove, enable, or disable MCP servers",
		"/session":  "Show active session ID and file paths",
		"/continue": "Pick and resume a previous session in this directory",
		"/rename":   "Name or rename the current session (or /rename clear)",
		"/usage":    "Show context window usage, cache hit rate, and session/historical cost",
		"/compact":  "Summarize older conversation messages to free context",
		"/prompt":   "Show the assembled system prompt",
		"/reset":    "Clear history, start a new session, and restart the kernel",
		"/scratch":  "Show or clear the active session's scratch folder (/scratch clear)",
		"/attach":   "Attach an image, audio, video, or PDF file (or /attach clear)",
		"/helpers":  "List available REPL helper functions (built-in and custom)",
		"/jobs":     "List, tail, or kill background jobs (/jobs [tail <pid> [lines] | kill <pid>])",
		"/schedule": "List, add, or cancel scheduled prompts (/schedule [<schedule> <prompt> | cancel <id|all>])",
		"/cron":     "Alias for /schedule",
		"/todo":     "Show or clear the active task checklist (/todo clear)",
		"/trace":    "Inspect recent IPython cell execution traces",
		"/verbose":  "Toggle verbose cell code/output panels without restarting (/verbose [on|off])",
		"/diff":     "Show git diff for the current workspace (/diff [--staged | <path>])",
		"/help":     "Show available slash commands",
		"/exit":     "Exit the agent",
		"/quit":     "Exit the agent",
	}
}

// CompletionCandidate is a single slash-command or @file completion option.
// Named CompletionCandidate to avoid colliding with renderer types.
type CompletionCandidate struct {
	Value   string
	Display string
	Meta    string
	Start   int
}

// CompletionEngine completes leading `/commands` (including discovered skills)
// and `@file` mentions in cwd.
type CompletionEngine struct {
	cwd      string
	homeDir  string
	commands map[string]string

	mu       sync.Mutex
	files    []string
	filesTS  time.Time
	skills   []core.SkillEntry
	skillsTS time.Time
}

// NewCompletionEngine creates a CompletionEngine rooted at cwd. If commands is
// nil, DefaultSlashCommands() is used.
func NewCompletionEngine(cwd string, commands map[string]string) *CompletionEngine {
	home, _ := os.UserHomeDir()
	return NewCompletionEngineWithHome(home, cwd, commands)
}

// NewCompletionEngineWithHome creates a CompletionEngine with an explicit homeDir
// for skill discovery (useful for isolated tests).
func NewCompletionEngineWithHome(homeDir, cwd string, commands map[string]string) *CompletionEngine {
	cmds := commands
	if cmds == nil {
		cmds = DefaultSlashCommands()
	}
	return &CompletionEngine{
		cwd:      cwd,
		homeDir:  homeDir,
		commands: cmds,
	}
}

// IsCompletionTrigger reports whether textBeforeCursor can open completions.
func IsCompletionTrigger(textBeforeCursor string) bool {
	if strings.HasPrefix(textBeforeCursor, "/") && !strings.ContainsAny(textBeforeCursor, " \t\n\r") {
		return true
	}
	_, word := currentWord(textBeforeCursor)
	return strings.HasPrefix(word, "@")
}

// Complete returns ranked completion candidates for the text left of the cursor.
func (e *CompletionEngine) Complete(textBeforeCursor string) []CompletionCandidate {
	if strings.HasPrefix(textBeforeCursor, "/") && !strings.ContainsAny(textBeforeCursor, " \t\n\r") {
		prefix := strings.ToLower(textBeforeCursor)
		seen := make(map[string]bool, len(e.commands))
		var out []CompletionCandidate
		for cmd, desc := range e.commands {
			low := strings.ToLower(cmd)
			seen[low] = true
			if strings.HasPrefix(low, prefix) {
				out = append(out, CompletionCandidate{
					Value:   cmd,
					Display: cmd,
					Meta:    desc,
					Start:   0,
				})
			}
		}
		for _, skill := range e.discoveredSkills() {
			cmd := "/" + skill.Name
			low := strings.ToLower(cmd)
			if seen[low] {
				continue
			}
			seen[low] = true
			if strings.HasPrefix(low, prefix) {
				meta := "[skill]"
				if desc := strings.TrimSpace(skill.Description); desc != "" {
					meta = "[skill] " + desc
				}
				out = append(out, CompletionCandidate{
					Value:   cmd,
					Display: cmd,
					Meta:    meta,
					Start:   0,
				})
			}
		}
		sort.Slice(out, func(i, j int) bool {
			li := strings.ToLower(out[i].Value)
			lj := strings.ToLower(out[j].Value)
			if prefix != "/" {
				iExact := li == prefix
				jExact := lj == prefix
				if iExact != jExact {
					return iExact
				}
			}
			iSkill := strings.HasPrefix(out[i].Meta, "[skill]")
			jSkill := strings.HasPrefix(out[j].Meta, "[skill]")
			if iSkill != jSkill {
				return !iSkill // built-in commands always above skills
			}
			if !iSkill {
				ri := slashCommandRank(li)
				rj := slashCommandRank(lj)
				if ri != rj {
					return ri < rj
				}
			}
			return li < lj
		})
		return out
	}

	start, word := currentWord(textBeforeCursor)
	if !strings.HasPrefix(word, "@") {
		return nil
	}
	needle := strings.ToLower(word[1:])
	files := e.workspaceFiles()

	type ranked struct {
		score int
		rel   string
	}
	var matches []ranked
	for _, rel := range files {
		if needle == "" {
			matches = append(matches, ranked{score: 0, rel: rel})
			continue
		}
		if s, ok := fuzzyScore(needle, strings.ToLower(rel)); ok {
			matches = append(matches, ranked{score: s, rel: rel})
		}
	}
	sort.Slice(matches, func(i, j int) bool {
		if matches[i].score != matches[j].score {
			return matches[i].score < matches[j].score
		}
		if len(matches[i].rel) != len(matches[j].rel) {
			return len(matches[i].rel) < len(matches[j].rel)
		}
		return matches[i].rel < matches[j].rel
	})

	out := make([]CompletionCandidate, len(matches))
	for i, m := range matches {
		out[i] = CompletionCandidate{
			Value:   "@" + m.rel,
			Display: m.rel,
			Start:   start,
		}
	}
	return out
}

// slashCommandOrder defines the ergonomic tier ordering for built-in slash commands:
// 1) Daily controls, 2) Workspace & tools, 3) Inspect, auth & meta.
// Skills are always grouped after all built-in commands (sorted A-Z).
var slashCommandOrder = []string{
	// Tier 1: Daily controls
	"/model", "/effort", "/settings", "/theme", "/continue", "/session", "/compact", "/reset",
	// Tier 2: Workspace & tools
	"/diff", "/attach", "/jobs", "/schedule", "/cron", "/mcp", "/todo", "/scratch",
	// Tier 3: Inspect, auth & meta
	"/usage", "/rename", "/prompt", "/helpers", "/verbose", "/trace", "/login", "/logout", "/help", "/exit", "/quit",
}

var slashCommandRankMap = func() map[string]int {
	m := make(map[string]int, len(slashCommandOrder))
	for i, cmd := range slashCommandOrder {
		m[cmd] = i
	}
	return m
}()

func slashCommandRank(cmd string) int {
	if r, ok := slashCommandRankMap[cmd]; ok {
		return r
	}
	return len(slashCommandOrder)
}

func (e *CompletionEngine) discoveredSkills() []core.SkillEntry {
	e.mu.Lock()
	if e.skills != nil && time.Since(e.skillsTS) < completionCacheTTL {
		cp := make([]core.SkillEntry, len(e.skills))
		copy(cp, e.skills)
		e.mu.Unlock()
		return cp
	}
	e.mu.Unlock()

	skills := core.DiscoverSkills(e.homeDir, e.cwd)
	if skills == nil {
		skills = []core.SkillEntry{}
	}

	e.mu.Lock()
	e.skills = skills
	e.skillsTS = time.Now()
	e.mu.Unlock()
	return skills
}

func (e *CompletionEngine) workspaceFiles() []string {
	e.mu.Lock()
	if e.files != nil && time.Since(e.filesTS) < completionCacheTTL {
		cp := make([]string, len(e.files))
		copy(cp, e.files)
		e.mu.Unlock()
		return cp
	}
	e.mu.Unlock()

	files := walkWorkspaceFiles(e.cwd, completionFileLimit)

	e.mu.Lock()
	e.files = files
	e.filesTS = time.Now()
	e.mu.Unlock()
	return files
}

func walkWorkspaceFiles(cwd string, limit int) []string {
	if cwd == "" {
		return nil
	}
	var results []string
	_ = filepath.WalkDir(cwd, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return nil
		}
		if d.IsDir() {
			if path != cwd && completionIgnoreDirs[d.Name()] {
				return filepath.SkipDir
			}
			return nil
		}
		rel, err := filepath.Rel(cwd, path)
		if err != nil {
			return nil
		}
		results = append(results, filepath.ToSlash(rel))
		if len(results) >= limit {
			return fs.SkipAll
		}
		return nil
	})
	sort.Strings(results)
	return results
}

func fuzzyScore(needle, candidateLow string) (int, bool) {
	base := candidateLow
	if idx := strings.LastIndexByte(candidateLow, '/'); idx >= 0 {
		base = candidateLow[idx+1:]
	}
	if strings.HasPrefix(base, needle) {
		return 0, true
	}
	if strings.Contains(base, needle) {
		return 1, true
	}
	if strings.Contains(candidateLow, needle) {
		return 2, true
	}
	// Subsequence match.
	ni := 0
	nRunes := []rune(needle)
	for _, r := range candidateLow {
		if r == nRunes[ni] {
			ni++
			if ni == len(nRunes) {
				return 3, true
			}
		}
	}
	return 0, false
}

func currentWord(s string) (start int, word string) {
	if s == "" {
		return 0, ""
	}
	runes := []rune(s)
	if unicode.IsSpace(runes[len(runes)-1]) {
		return len(runes), ""
	}
	i := len(runes) - 1
	for i >= 0 && !unicode.IsSpace(runes[i]) {
		i--
	}
	return i + 1, string(runes[i+1:])
}

// CompletionPopup holds open/close, selection, and brief post-accept suppression
// state for the inline completion list.
type CompletionPopup struct {
	Items         []CompletionCandidate
	Index         int
	Prefix        string
	suppressUntil time.Time
}

// NewCompletionPopup returns a closed CompletionPopup.
func NewCompletionPopup() *CompletionPopup {
	return &CompletionPopup{Index: -1}
}

// Visible reports whether the popup has candidates to display.
func (p *CompletionPopup) Visible() bool {
	return len(p.Items) > 0
}

// Selected returns the explicitly highlighted candidate, or nil.
func (p *CompletionPopup) Selected() *CompletionCandidate {
	if p.Index < 0 || p.Index >= len(p.Items) {
		return nil
	}
	c := p.Items[p.Index]
	return &c
}

// Accept returns the candidate to insert (highlighted row, or the top row if none).
func (p *CompletionPopup) Accept() *CompletionCandidate {
	if len(p.Items) == 0 {
		return nil
	}
	if p.Index >= 0 && p.Index < len(p.Items) {
		c := p.Items[p.Index]
		return &c
	}
	c := p.Items[0]
	return &c
}

// Update replaces the popup candidates, preserving selection only if the list is unchanged.
func (p *CompletionPopup) Update(prefix string, items []CompletionCandidate) {
	same := len(items) == len(p.Items)
	if same {
		for i := range items {
			if items[i].Value != p.Items[i].Value {
				same = false
				break
			}
		}
	}
	if !same {
		p.Index = -1
	}
	p.Prefix = prefix
	p.Items = items
}

// MoveUp moves selection up by one row, wrapping around.
func (p *CompletionPopup) MoveUp() {
	p.Cycle(-1)
}

// MoveDown moves selection down by one row, wrapping around.
func (p *CompletionPopup) MoveDown() {
	p.Cycle(1)
}

// Cycle moves selection by delta, wrapping around; opens onto an end if unselected.
func (p *CompletionPopup) Cycle(delta int) {
	n := len(p.Items)
	if n == 0 {
		return
	}
	if p.Index < 0 {
		if delta > 0 {
			p.Index = 0
		} else {
			p.Index = n - 1
		}
		return
	}
	p.Index = ((p.Index + delta) % n + n) % n
}

// Close clears the popup items and selection.
func (p *CompletionPopup) Close() {
	p.Items = nil
	p.Index = -1
}

// Suppress closes the popup and holds it shut briefly after an insertion.
func (p *CompletionPopup) Suppress() {
	p.suppressUntil = time.Now().Add(completionSuppressWindow)
	p.Close()
}

// IsSuppressed reports whether the post-accept suppression window is still active.
func (p *CompletionPopup) IsSuppressed() bool {
	return time.Now().Before(p.suppressUntil)
}
