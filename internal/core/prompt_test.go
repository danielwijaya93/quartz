package core

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func writeTestFile(t *testing.T, path, content string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatalf("mkdir %s: %v", filepath.Dir(path), err)
	}
	if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
		t.Fatalf("write %s: %v", path, err)
	}
}

func TestDiscoverSkillsAndOverridePrecedence(t *testing.T) {
	home := t.TempDir()
	cwd := t.TempDir()

	// Global .agents skill (quoted values)
	writeTestFile(t, filepath.Join(home, ".agents", "skills", "alpha", "SKILL.md"), `---
name: "alpha"
description: 'Global agents alpha'
---
# Alpha
`)

	// Global .agents skill overridden by .quartz/skills
	writeTestFile(t, filepath.Join(home, ".agents", "skills", "shared", "SKILL.md"), `---
name: shared
description: From home .agents
---
`)
	writeTestFile(t, filepath.Join(home, ".quartz", "skills", "shared", "SKILL.md"), `---
name: shared
description: >-
  From home .quartz
  folded description
---
`)

	// Global skill overridden by project .agents/skills
	writeTestFile(t, filepath.Join(home, ".quartz", "skills", "override-me", "SKILL.md"), `---
name: override-me
description: Global version
---
`)
	writeTestFile(t, filepath.Join(cwd, ".agents", "skills", "override-me", "SKILL.md"), `---
name: override-me
description: |
  Project version
  wins precedence
---
`)

	// Skill missing name falls back to directory name
	writeTestFile(t, filepath.Join(cwd, ".agents", "skills", "fallback-dir", "SKILL.md"), `---
description: No explicit name
---
`)

	// Invalid SKILL.md without frontmatter should be ignored
	writeTestFile(t, filepath.Join(cwd, ".agents", "skills", "no-frontmatter", "SKILL.md"), `# Just markdown
no frontmatter here
`)

	skills := DiscoverSkills(home, cwd)
	if len(skills) != 4 {
		t.Fatalf("expected 4 skills, got %d: %+v", len(skills), skills)
	}

	got := make(map[string]SkillEntry, len(skills))
	for _, s := range skills {
		got[s.Name] = s
	}

	if s := got["alpha"]; s.Description != "Global agents alpha" {
		t.Errorf("alpha desc = %q, want %q", s.Description, "Global agents alpha")
	}
	if s := got["shared"]; s.Description != "From home .quartz folded description" {
		t.Errorf("shared desc = %q, want %q", s.Description, "From home .quartz folded description")
	}
	if !strings.Contains(got["shared"].Path, filepath.Join(".quartz", "skills", "shared", "SKILL.md")) {
		t.Errorf("shared path = %q, expected .quartz/skills", got["shared"].Path)
	}
	if s := got["override-me"]; s.Description != "Project version wins precedence" {
		t.Errorf("override-me desc = %q, want %q", s.Description, "Project version wins precedence")
	}
	if !strings.HasPrefix(got["override-me"].Path, resolveAbsPath(cwd)) {
		t.Errorf("override-me path = %q, expected under cwd %q", got["override-me"].Path, cwd)
	}
	if s := got["fallback-dir"]; s.Description != "No explicit name" {
		t.Errorf("fallback-dir desc = %q, want %q", s.Description, "No explicit name")
	}
}

func TestLoadAgentsInstructions(t *testing.T) {
	home := t.TempDir()
	cwd := t.TempDir()

	// Empty when neither exists
	if got := LoadAgentsInstructions(home, cwd); got != "" {
		t.Fatalf("expected empty string, got %q", got)
	}

	globalPath := filepath.Join(home, ".quartz", "AGENTS.md")
	projectPath := filepath.Join(cwd, "AGENTS.md")
	writeTestFile(t, globalPath, "Global rule one.\n")
	writeTestFile(t, projectPath, "Project rule two.\n")

	got := LoadAgentsInstructions(home, cwd)
	if !strings.Contains(got, "Global rule one.") || !strings.Contains(got, "Project rule two.") {
		t.Fatalf("expected both global and project rules, got:\n%s", got)
	}
	if strings.Index(got, "Global rule one.") > strings.Index(got, "Project rule two.") {
		t.Fatalf("expected global AGENTS.md before project AGENTS.md, got:\n%s", got)
	}
	if !strings.Contains(got, resolveAbsPath(globalPath)) || !strings.Contains(got, resolveAbsPath(projectPath)) {
		t.Fatalf("expected file path headers in output, got:\n%s", got)
	}

	// Deduplication when cwd == <home>/.quartz
	deduped := LoadAgentsInstructions(home, filepath.Join(home, ".quartz"))
	if count := strings.Count(deduped, "Global rule one."); count != 1 {
		t.Fatalf("expected global AGENTS.md once when distinct check matches, got %d:\n%s", count, deduped)
	}
}

func TestBuildSystemPrompt(t *testing.T) {
	home := t.TempDir()
	cwd := t.TempDir()
	scratch := t.TempDir()

	writeTestFile(t, filepath.Join(home, ".quartz", "AGENTS.md"), "Use concise Go.")
	writeTestFile(t, filepath.Join(cwd, "AGENTS.md"), "Run race detector.")
	writeTestFile(t, filepath.Join(cwd, ".agents", "skills", "deploy", "SKILL.md"), `---
name: deploy
description: Deploy service safely
---
`)

	prompt := BuildSystemPrompt(PromptOptions{
		Cwd:             cwd,
		ScratchDir:      scratch,
		Channel:         "email",
		MCPToolsSummary: "2 configured: `docs` (4 tools), `mail` (3 tools).",
		HomeDir:         home,
	})

	required := []string{
		"You are Quartz",
		"view(",
		"edit(",
		"multi_edit(",
		"search_history(",
		"scratch()",
		"attach(",
		"view_image(",
		"load_skill(",
		"todo(",
		"## Bash Tool Guidance",
		cwd,
		scratch,
		"Date:",
		"## MCP Servers",
		"`docs` (4 tools)",
		"<skills>",
		"deploy",
		"Deploy service safely",
		"</skills>",
		"## Project Instructions",
		"Use concise Go.",
		"Run race detector.",
		"## Channel Mode (Email)",
		"NO_REPLY",
	}
	for _, needle := range required {
		if !strings.Contains(prompt, needle) {
			t.Errorf("prompt missing %q", needle)
		}
	}

	// Non-email channel should omit email-specific formatting note.
	tuiPrompt := BuildSystemPrompt(PromptOptions{
		Cwd:     cwd,
		Channel: "tui",
		HomeDir: home,
	})
	if strings.Contains(tuiPrompt, "## Channel Mode (Email)") {
		t.Errorf("tui prompt should not contain email channel note")
	}
	if strings.Contains(tuiPrompt, "## MCP Servers") {
		t.Errorf("prompt should omit MCP section when MCPToolsSummary is empty")
	}
	if strings.Contains(tuiPrompt, "## Session") {
		t.Errorf("prompt should omit Session section when ScratchDir is empty")
	}

	// Scratch section should remain last for KV-cache friendliness.
	if idx := strings.Index(prompt, "## Session"); idx < strings.Index(prompt, "## Channel Mode (Email)") {
		t.Errorf("expected ## Session at end of prompt")
	}
}
