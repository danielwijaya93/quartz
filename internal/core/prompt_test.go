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
		"You are Quartz, a minimal coding agent.",
		"After each tool step the harness appends one `[harness]` line",
		"## REPL Functions",
		"read(*paths",
		"edit(path, edits=[(old, new), ...])",
		"write(path, content)",
		"attach_file(path",
		"view_image(path)",
		"update_todo(todos)",
		"bash(command, timeout=120",
		"cron(schedule, prompt=",
		cwd,
		scratch,
		"## MCP Servers",
		"`docs` (4 tools)",
		"## Skills",
		"`deploy`",
		"## Project Instructions",
		"Use concise Go.",
		"Run race detector.",
		"## Channel Mode",
		"quartz sudo req --async",
		"quartz sudo status",
		"NO_REPLY",
	}
	for _, needle := range required {
		if !strings.Contains(prompt, needle) {
			t.Errorf("prompt missing %q", needle)
		}
	}
	if strings.Contains(prompt, "Date:") {
		t.Errorf("prompt should not contain volatile Date: timestamp (breaks KV cache)")
	}

	// Non-email channel should omit email-specific channel mode note.
	tuiPrompt := BuildSystemPrompt(PromptOptions{
		Cwd:     cwd,
		Channel: "tui",
		HomeDir: home,
	})
	if strings.Contains(tuiPrompt, "## Channel Mode") {
		t.Errorf("tui prompt should not contain email channel note")
	}
	if strings.Contains(tuiPrompt, "## MCP Servers") {
		t.Errorf("prompt should omit MCP section when no MCP servers configured")
	}
	if strings.Contains(tuiPrompt, "## Session") {
		t.Errorf("prompt should omit Session section when ScratchDir is empty")
	}

	// Scratch section should remain last for KV-cache friendliness.
	if idx := strings.Index(prompt, "## Session"); idx < strings.Index(prompt, "## Channel Mode") {
		t.Errorf("expected ## Session at end of prompt")
	}
}

func TestListGlobalAgentsProfilesAndLoadForProfile(t *testing.T) {
	home := t.TempDir()
	cwd := t.TempDir()

	// Empty home still returns default and off.
	got := ListGlobalAgentsProfiles(home)
	if len(got) != 2 || got[0] != "default" || got[1] != "off" {
		t.Fatalf("empty ListGlobalAgentsProfiles = %v, want [default off]", got)
	}

	writeTestFile(t, filepath.Join(home, ".quartz", "AGENTS.md"), "Default global rule.")
	writeTestFile(t, filepath.Join(home, ".quartz", "AGENTS.frontier.md"), "Frontier global rule.")
	writeTestFile(t, filepath.Join(home, ".quartz", "AGENTS.alpha.md"), "Alpha global rule.")
	writeTestFile(t, filepath.Join(home, ".quartz", "AGENTS.default.md"), "Should be ignored.")
	writeTestFile(t, filepath.Join(home, ".quartz", "AGENTS.off.md"), "Should be ignored.")
	writeTestFile(t, filepath.Join(home, ".quartz", "AGENTS..md"), "Should be ignored.")
	writeTestFile(t, filepath.Join(cwd, "AGENTS.md"), "Project local rule.")

	got = ListGlobalAgentsProfiles(home)
	want := []string{"default", "alpha", "frontier", "off"}
	if len(got) != len(want) {
		t.Fatalf("ListGlobalAgentsProfiles = %v, want %v", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("ListGlobalAgentsProfiles[%d] = %q, want %q (all: %v)", i, got[i], want[i], got)
		}
	}

	// Default / empty profile loads AGENTS.md + project AGENTS.md.
	def := LoadAgentsInstructionsForProfile(home, cwd, "default")
	if !strings.Contains(def, "Default global rule.") || !strings.Contains(def, "Project local rule.") {
		t.Fatalf("default profile unexpected:\n%s", def)
	}
	if strings.Contains(def, "Frontier global rule.") {
		t.Fatalf("default profile should not include frontier rule:\n%s", def)
	}

	// Frontier profile loads AGENTS.frontier.md + project AGENTS.md.
	fr := LoadAgentsInstructionsForProfile(home, cwd, "frontier")
	if !strings.Contains(fr, "Frontier global rule.") || !strings.Contains(fr, "Project local rule.") {
		t.Fatalf("frontier profile unexpected:\n%s", fr)
	}
	if strings.Contains(fr, "Default global rule.") {
		t.Fatalf("frontier profile should not include default rule:\n%s", fr)
	}

	// Off profile skips global AGENTS.md but keeps project AGENTS.md.
	off := LoadAgentsInstructionsForProfile(home, cwd, "off")
	if strings.Contains(off, "Default global rule.") || strings.Contains(off, "Frontier global rule.") {
		t.Fatalf("off profile should skip global AGENTS.md:\n%s", off)
	}
	if !strings.Contains(off, "Project local rule.") {
		t.Fatalf("off profile should keep project AGENTS.md:\n%s", off)
	}

	// BuildSystemPrompt respects AgentsProfile.
	promptOff := BuildSystemPrompt(PromptOptions{
		Cwd:           cwd,
		HomeDir:       home,
		AgentsProfile: "off",
	})
	if strings.Contains(promptOff, "Default global rule.") {
		t.Errorf("BuildSystemPrompt(off) should skip global AGENTS.md")
	}
	promptFrontier := BuildSystemPrompt(PromptOptions{
		Cwd:           cwd,
		HomeDir:       home,
		AgentsProfile: "frontier",
	})
	if !strings.Contains(promptFrontier, "Frontier global rule.") {
		t.Errorf("BuildSystemPrompt(frontier) should include AGENTS.frontier.md")
	}
}

func TestExpandSkillPrompt(t *testing.T) {
	home := t.TempDir()
	cwd := t.TempDir()
	skillPath := filepath.Join(home, ".agents", "skills", "my-skill", "SKILL.md")
	writeTestFile(t, skillPath, "---\nname: my-skill\ndescription: Test skill\n---\n# Instructions\nDo the thing.\n")

	expanded, name := ExpandSkillPrompt("/my-skill arg1 arg2", home, cwd)
	if name != "my-skill" {
		t.Fatalf("matched name = %q, want %q", name, "my-skill")
	}
	if !strings.Contains(expanded, "/my-skill arg1 arg2") {
		t.Errorf("expanded prompt missing header:\n%s", expanded)
	}
	if !strings.Contains(expanded, `<skill name="my-skill" path="`+skillPath+`">`) {
		t.Errorf("expanded prompt missing <skill> tag:\n%s", expanded)
	}
	if !strings.Contains(expanded, "Do the thing.") {
		t.Errorf("expanded prompt missing SKILL.md body:\n%s", expanded)
	}

	// Non-matching slash command returns unchanged.
	unchanged, none := ExpandSkillPrompt("/nonexistent foo", home, cwd)
	if none != "" || unchanged != "/nonexistent foo" {
		t.Fatalf("expected unchanged output for unknown skill, got (%q, %q)", unchanged, none)
	}
}

func TestDumpSystemPromptForParity(t *testing.T) {
	if os.Getenv("QUARTZ_DUMP_PROMPT") != "1" {
		t.Skip("set QUARTZ_DUMP_PROMPT=1 to dump system prompt for parity comparison")
	}
	outPath := os.Getenv("QUARTZ_DUMP_PROMPT_OUT")
	prompt := BuildSystemPrompt(PromptOptions{
		Cwd:        os.Getenv("TEST_CWD"),
		HomeDir:    os.Getenv("TEST_HOME"),
		Channel:    os.Getenv("TEST_CHANNEL"),
		ScratchDir: os.Getenv("TEST_SCRATCH"),
	})
	if err := os.WriteFile(outPath, []byte(prompt), 0o600); err != nil {
		t.Fatalf("write prompt dump: %v", err)
	}
}
