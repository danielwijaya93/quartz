package tui

import (
	"fmt"
	"strings"

	"github.com/danielwijaya93/quartz/internal/background"
)

// InlineScreen is an interactive inline view rendered inside the dock overlay.
type InlineScreen interface {
	HandleEvent(ev InputEvent)
	RenderWithCursor(width int) (lines []string, cursorRow, cursorCol int)
	Done() bool
}

// SettingsValues holds the editable user preferences shown in SettingsScreen.
type SettingsValues struct {
	Theme                string
	AgentsProfile        string
	AgentsProfiles       []string
	Notifications        bool
	CompactReserveTokens int
	KeepRecentTokens     int
	ProgressEvery        int
	DefaultProvider      string
	DefaultModel         string
	DefaultEffort        string
}

// DefaultSettingsValues returns the default values for Reset Defaults.
func DefaultSettingsValues() SettingsValues {
	return SettingsValues{
		Theme:                DefaultTheme,
		AgentsProfile:        "default",
		Notifications:        true,
		CompactReserveTokens: 16384,
		KeepRecentTokens:     32000,
		ProgressEvery:        0,
	}
}

type settingKind int

const (
	settingTheme settingKind = iota
	settingAgents
	settingBool
	settingInt
	settingPicker
	settingAction
)

type settingItem struct {
	key         string
	label       string
	description string
	kind        settingKind
	presets     []int
}

var settingsItems = []settingItem{
	{
		key:         "theme",
		label:       "Theme",
		description: "Color theme for the dock and transcript.",
		kind:        settingTheme,
	},
	{
		key:         "agents",
		label:       "Agents Profile",
		description: "Global ~/.quartz/AGENTS.md profile (default, AGENTS.<name>.md, or off).",
		kind:        settingAgents,
	},
	{
		key:         "notifications",
		label:       "Notifications",
		description: "Send desktop/terminal notifications when a turn or job finishes.",
		kind:        settingBool,
	},
	{
		key:         "reserve",
		label:       "Reserve Tokens",
		description: "Tokens held back before auto-compaction triggers.",
		kind:        settingInt,
		presets:     []int{1024, 2048, 4096, 8192, 16384, 32768, 65536},
	},
	{
		key:         "keep",
		label:       "Keep Recent Tokens",
		description: "Approximate token budget of recent turns preserved verbatim.",
		kind:        settingInt,
		presets:     []int{4096, 8192, 16000, 32000, 64000, 128000},
	},
	{
		key:         "progress",
		label:       "Progress Every N Calls",
		description: "Emit a brief progress update every N calls (0 disables).",
		kind:        settingInt,
		presets:     []int{0, 1, 2, 3, 5, 10, 20},
	},
	{
		key:         "default_model",
		label:       "Default Model",
		description: "Provider, model, and effort new sessions start with. Opens the model picker.",
		kind:        settingPicker,
	},
	{
		key:         "reset",
		label:       "Reset Defaults",
		description: "Restore all settings to their default values.",
		kind:        settingAction,
	},
}

func stepPreset(current int, presets []int, delta int) int {
	if len(presets) == 0 {
		return current
	}
	for i, v := range presets {
		if v == current {
			idx := (i + delta) % len(presets)
			if idx < 0 {
				idx += len(presets)
			}
			return presets[idx]
		}
	}
	if delta > 0 {
		for _, v := range presets {
			if v > current {
				return v
			}
		}
		return presets[0]
	}
	for i := len(presets) - 1; i >= 0; i-- {
		if presets[i] < current {
			return presets[i]
		}
	}
	return presets[len(presets)-1]
}

// SettingsScreen is the flat inline /settings screen matching Python NativeSettingsScreen.
type SettingsScreen struct {
	vals            SettingsValues
	cursor          int
	done            bool
	openModelPicker bool
	status          string
	statusErr       bool
	onSave          func(SettingsValues) error
	onTheme         func(string)
}

// NewSettingsScreen creates a SettingsScreen initialized with vals.
func NewSettingsScreen(vals SettingsValues, onSave func(SettingsValues) error, onTheme func(string)) *SettingsScreen {
	if strings.TrimSpace(vals.Theme) == "" {
		vals.Theme = DefaultTheme
	}
	if strings.TrimSpace(vals.AgentsProfile) == "" {
		vals.AgentsProfile = "default"
	}
	if vals.CompactReserveTokens <= 0 {
		vals.CompactReserveTokens = 16384
	}
	if vals.KeepRecentTokens <= 0 {
		vals.KeepRecentTokens = 32000
	}
	return &SettingsScreen{
		vals:    vals,
		onSave:  onSave,
		onTheme: onTheme,
	}
}

// Done reports whether the screen has been dismissed.
func (s *SettingsScreen) Done() bool { return s.done }

// OpenModelPicker reports whether the user selected Default Model.
func (s *SettingsScreen) OpenModelPicker() bool { return s.openModelPicker }

// Values returns the current settings snapshot.
func (s *SettingsScreen) Values() SettingsValues { return s.vals }

func (s *SettingsScreen) itemValue(item settingItem) string {
	switch item.key {
	case "theme":
		return s.vals.Theme
	case "agents":
		return s.vals.AgentsProfile
	case "notifications":
		if s.vals.Notifications {
			return "on"
		}
		return "off"
	case "reserve":
		return fmt.Sprintf("%d", s.vals.CompactReserveTokens)
	case "keep":
		return fmt.Sprintf("%d", s.vals.KeepRecentTokens)
	case "progress":
		return fmt.Sprintf("%d", s.vals.ProgressEvery)
	case "default_model":
		if s.vals.DefaultProvider != "" && s.vals.DefaultModel != "" {
			lbl := s.vals.DefaultProvider + " / " + s.vals.DefaultModel
			if s.vals.DefaultEffort != "" {
				lbl += " · " + s.vals.DefaultEffort
			}
			return lbl
		}
		if s.vals.DefaultModel != "" {
			return s.vals.DefaultModel
		}
		return "(auto)"
	default:
		return "Restore defaults"
	}
}

func (s *SettingsScreen) persist(msg string) {
	s.statusErr = false
	if s.onSave != nil {
		if err := s.onSave(s.vals); err != nil {
			s.status = "Save failed: " + err.Error()
			s.statusErr = true
			return
		}
	}
	s.status = msg
}

func (s *SettingsScreen) step(item settingItem, delta int) {
	switch item.kind {
	case settingTheme:
		names := ThemeNames()
		idx := 0
		for i, n := range names {
			if n == s.vals.Theme {
				idx = i
				break
			}
		}
		idx = (idx + delta) % len(names)
		if idx < 0 {
			idx += len(names)
		}
		s.vals.Theme = names[idx]
		if s.onTheme != nil {
			s.onTheme(s.vals.Theme)
		}
		s.persist("Theme set to " + s.vals.Theme)
	case settingAgents:
		profiles := s.vals.AgentsProfiles
		if len(profiles) == 0 {
			profiles = []string{"default", "off"}
		}
		idx := -1
		for i, p := range profiles {
			if p == s.vals.AgentsProfile {
				idx = i
				break
			}
		}
		if idx < 0 {
			if delta < 0 {
				idx = len(profiles) - 1
			} else {
				idx = 0
			}
		} else {
			idx = (idx + delta) % len(profiles)
			if idx < 0 {
				idx += len(profiles)
			}
		}
		s.vals.AgentsProfile = profiles[idx]
		s.persist("Agents profile set to " + s.vals.AgentsProfile)
	case settingBool:
		s.vals.Notifications = !s.vals.Notifications
		state := "off"
		if s.vals.Notifications {
			state = "on"
		}
		s.persist("Notifications " + state)
	case settingInt:
		switch item.key {
		case "reserve":
			s.vals.CompactReserveTokens = stepPreset(s.vals.CompactReserveTokens, item.presets, delta)
			s.persist(fmt.Sprintf("Reserve tokens set to %d", s.vals.CompactReserveTokens))
		case "keep":
			s.vals.KeepRecentTokens = stepPreset(s.vals.KeepRecentTokens, item.presets, delta)
			s.persist(fmt.Sprintf("Keep recent tokens set to %d", s.vals.KeepRecentTokens))
		case "progress":
			s.vals.ProgressEvery = stepPreset(s.vals.ProgressEvery, item.presets, delta)
			s.persist(fmt.Sprintf("Progress every set to %d", s.vals.ProgressEvery))
		}
	case settingPicker:
		s.openModelPicker = true
		s.done = true
	case settingAction:
		prevModel := s.vals.DefaultModel
		prevProv := s.vals.DefaultProvider
		prevEffort := s.vals.DefaultEffort
		prevProfiles := s.vals.AgentsProfiles
		s.vals = DefaultSettingsValues()
		s.vals.DefaultModel = prevModel
		s.vals.DefaultProvider = prevProv
		s.vals.DefaultEffort = prevEffort
		s.vals.AgentsProfiles = prevProfiles
		if s.onTheme != nil {
			s.onTheme(s.vals.Theme)
		}
		s.persist("Settings reset to defaults")
	}
}

// HandleEvent processes a decoded terminal InputEvent.
func (s *SettingsScreen) HandleEvent(ev InputEvent) {
	if s.done {
		return
	}
	ke, ok := ev.(KeyEvent)
	if !ok {
		return
	}
	switch ke.Key {
	case "escape", "ctrl+c":
		s.done = true
	case "up", "ctrl+p":
		s.cursor = (s.cursor - 1 + len(settingsItems)) % len(settingsItems)
	case "down", "ctrl+n":
		s.cursor = (s.cursor + 1) % len(settingsItems)
	case "left", "shift+tab":
		s.step(settingsItems[s.cursor], -1)
	case "right", "tab", "enter", " ", "space":
		s.step(settingsItems[s.cursor], 1)
	}
}

// RenderWithCursor formats the settings screen inline for the dock overlay.
func (s *SettingsScreen) RenderWithCursor(width int) (lines []string, cursorRow, cursorCol int) {
	if width < 20 {
		width = 20
	}
	rule := "\x1b[2m" + strings.Repeat("─", width) + "\x1b[0m"
	lines = append(lines, rule, "  \x1b[1mSettings\x1b[0m", "")

	labelW := 24
	for _, it := range settingsItems {
		if len(it.label)+2 > labelW {
			labelW = len(it.label) + 2
		}
	}
	for i, it := range settingsItems {
		sel := i == s.cursor
		prefix := "  "
		if sel {
			prefix = "> "
		}
		val := s.itemValue(it)
		var row strings.Builder
		row.WriteString("  ")
		if sel {
			row.WriteString("\x1b[1;36m")
			row.WriteString(prefix)
			row.WriteString(fmt.Sprintf("%-*s", labelW, it.label))
			row.WriteString("\x1b[0m")
		} else {
			row.WriteString(prefix)
			row.WriteString(fmt.Sprintf("%-*s", labelW, it.label))
		}
		row.WriteString("\x1b[2m")
		row.WriteString(val)
		row.WriteString("\x1b[0m")
		lines = append(lines, row.String())
	}

	if s.cursor >= 0 && s.cursor < len(settingsItems) {
		lines = append(lines, "", "  \x1b[2m"+settingsItems[s.cursor].description+"\x1b[0m")
	}
	if s.status != "" {
		style := "\x1b[2m"
		if s.statusErr {
			style = "\x1b[31m"
		}
		lines = append(lines, "", "  "+style+s.status+"\x1b[0m")
	}
	lines = append(lines, "", "  \x1b[2mKeyboard: ↑/↓ Navigate  ←/→/Space/Enter Change  esc Close\x1b[0m")
	return lines, 0, 0
}

type loginStep int

const (
	loginStepProvider loginStep = iota
	loginStepBaseURL
	loginStepAPIKey
)

var loginProviders = []PickerOption{
	{ID: "opencode-go", Label: "OpenCode Go", Detail: "OpenCode Go subscription"},
	{ID: "openrouter", Label: "OpenRouter", Detail: "Claude, Gemini, GPT, DeepSeek via one key"},
	{ID: "openai", Label: "OpenAI", Detail: "GPT-4.1, o3, o4-mini"},
	{ID: "deepseek", Label: "DeepSeek", Detail: "DeepSeek direct API"},
	{ID: "custom", Label: "Custom", Detail: "Ollama, vLLM, LM Studio, LiteLLM, etc."},
}

// LoginScreen is the interactive inline /login flow:
// provider picker -> (optional base URL for custom) -> masked API key prompt.
type LoginScreen struct {
	step     loginStep
	picker   *PickerModal
	provider string
	baseURL  *TextBuffer
	apiKey   *TextBuffer
	done     bool
	saved    bool
	errMsg   string
	onSave   func(provider, apiKey, baseURL string) error
}

// NewLoginScreen creates a LoginScreen wired to onSave.
// Configured providers (optional) are annotated in the provider list.
func NewLoginScreen(configured map[string]bool, onSave func(provider, apiKey, baseURL string) error) *LoginScreen {
	opts := make([]PickerOption, len(loginProviders))
	for i, p := range loginProviders {
		opt := p
		if configured[p.ID] {
			opt.Detail = "configured · " + p.Detail
		}
		opts[i] = opt
	}
	return &LoginScreen{
		step:    loginStepProvider,
		picker:  NewPickerModal("Log in to Provider", opts, ""),
		baseURL: NewSingleLineTextBuffer(),
		apiKey:  NewSingleLineTextBuffer(),
		onSave:  onSave,
	}
}

// Done reports whether the login flow finished (saved or cancelled).
func (l *LoginScreen) Done() bool { return l.done }

// Saved reports whether credentials were persisted.
func (l *LoginScreen) Saved() bool { return l.saved }

// Provider returns the selected provider ID.
func (l *LoginScreen) Provider() string { return l.provider }

// ErrMessage returns any save error message.
func (l *LoginScreen) ErrMessage() string { return l.errMsg }

// HandleEvent processes a decoded terminal InputEvent.
func (l *LoginScreen) HandleEvent(ev InputEvent) {
	if l.done {
		return
	}
	switch l.step {
	case loginStepProvider:
		l.picker.HandleEvent(ev)
		if l.picker.Done() {
			if l.picker.Cancelled() || l.picker.Selected() == nil {
				l.done = true
				return
			}
			l.provider = l.picker.Selected().ID
			l.errMsg = ""
			if l.provider == "custom" {
				l.step = loginStepBaseURL
			} else {
				l.step = loginStepAPIKey
			}
		}
	case loginStepBaseURL:
		if ke, ok := ev.(KeyEvent); ok {
			switch ke.Key {
			case "escape":
				l.step = loginStepProvider
				l.picker = NewPickerModal("Log in to Provider", l.picker.options, l.provider)
				return
			case "ctrl+c":
				l.done = true
				return
			case "enter":
				l.step = loginStepAPIKey
				l.errMsg = ""
				return
			}
		}
		l.baseURL.HandleEditEvent(ev)
	case loginStepAPIKey:
		if ke, ok := ev.(KeyEvent); ok {
			switch ke.Key {
			case "escape":
				if l.provider == "custom" {
					l.step = loginStepBaseURL
				} else {
					l.step = loginStepProvider
					l.picker = NewPickerModal("Log in to Provider", l.picker.options, l.provider)
				}
				return
			case "ctrl+c":
				l.done = true
				return
			case "enter":
				key := strings.TrimSpace(l.apiKey.Text())
				if key == "" {
					l.errMsg = "API key cannot be empty."
					return
				}
				if l.onSave != nil {
					if err := l.onSave(l.provider, key, strings.TrimSpace(l.baseURL.Text())); err != nil {
						l.errMsg = err.Error()
						return
					}
				}
				l.saved = true
				l.done = true
				return
			}
		}
		l.apiKey.HandleEditEvent(ev)
	}
}

// RenderWithCursor formats the active login step for the dock overlay.
func (l *LoginScreen) RenderWithCursor(width int) (lines []string, cursorRow, cursorCol int) {
	if width < 20 {
		width = 20
	}
	switch l.step {
	case loginStepProvider:
		return l.picker.RenderWithCursor(width)
	case loginStepBaseURL:
		rule := "\x1b[2m" + strings.Repeat("─", width) + "\x1b[0m"
		prefix := "Base URL: "
		val := l.baseURL.Text()
		lines = []string{
			rule,
			"  \x1b[1mLog in to " + l.provider + "\x1b[0m",
			"",
			"  \x1b[2m" + prefix + "\x1b[0m" + val,
			"",
			"  \x1b[2mKeyboard: enter Continue  esc Back\x1b[0m",
		}
		return lines, 3, 2 + len(prefix) + l.baseURL.Cursor()
	default:
		rule := "\x1b[2m" + strings.Repeat("─", width) + "\x1b[0m"
		prefix := "API key: "
		masked := strings.Repeat("•", len([]rune(l.apiKey.Text())))
		lines = []string{
			rule,
			"  \x1b[1mLog in to " + l.provider + "\x1b[0m",
			"",
			"  \x1b[2m" + prefix + "\x1b[0m" + masked,
		}
		if l.errMsg != "" {
			lines = append(lines, "", "  \x1b[31m"+l.errMsg+"\x1b[0m")
		}
		lines = append(lines, "", "  \x1b[2mKeyboard: enter Save to ~/.quartz/auth.json  esc Back\x1b[0m")
		return lines, 3, 2 + len(prefix) + l.apiKey.Cursor()
	}
}

// JobsScreen is the interactive inline /jobs activity screen.
type JobsScreen struct {
	mgr      *background.Manager
	jobs     []*background.Job
	cursor   int
	status   string
	tailOut  string
	done     bool
	onOutput func(text string)
}

// NewJobsScreen creates a JobsScreen backed by mgr.
func NewJobsScreen(mgr *background.Manager, onOutput func(text string)) *JobsScreen {
	s := &JobsScreen{
		mgr:      mgr,
		onOutput: onOutput,
	}
	s.refresh()
	return s
}

// Done reports whether the screen has been dismissed.
func (j *JobsScreen) Done() bool { return j.done }

func (j *JobsScreen) refresh() {
	if j.mgr == nil {
		j.jobs = nil
		j.cursor = 0
		j.tailOut = ""
		return
	}
	j.jobs = j.mgr.List()
	if len(j.jobs) == 0 {
		j.cursor = 0
		j.tailOut = ""
		return
	}
	if j.cursor >= len(j.jobs) {
		j.cursor = len(j.jobs) - 1
	}
	if j.cursor < 0 {
		j.cursor = 0
	}
	j.tailOut = strings.TrimRight(j.jobs[j.cursor].Tail, "\r\n")
}

func (j *JobsScreen) killSelected() {
	if len(j.jobs) == 0 || j.mgr == nil {
		return
	}
	job := j.jobs[j.cursor]
	if job.Status != background.StatusRunning {
		j.status = fmt.Sprintf("Job #%s is already %s.", job.ID, job.Status)
		return
	}
	if err := j.mgr.Kill(job.ID); err != nil {
		j.status = "Kill failed: " + err.Error()
	} else {
		j.status = fmt.Sprintf("Killed job #%s (pid %d)", job.ID, job.PID)
	}
	j.refresh()
}

// HandleEvent processes a decoded terminal InputEvent.
func (j *JobsScreen) HandleEvent(ev InputEvent) {
	if j.done {
		return
	}
	ke, ok := ev.(KeyEvent)
	if !ok {
		return
	}
	switch ke.Key {
	case "escape", "ctrl+c", "q":
		j.done = true
	case "up", "ctrl+p":
		if len(j.jobs) > 0 {
			j.cursor = (j.cursor - 1 + len(j.jobs)) % len(j.jobs)
			j.status = ""
			j.refresh()
		}
	case "down", "ctrl+n":
		if len(j.jobs) > 0 {
			j.cursor = (j.cursor + 1) % len(j.jobs)
			j.status = ""
			j.refresh()
		}
	case "k":
		j.killSelected()
	case "enter":
		if len(j.jobs) == 0 {
			return
		}
		job := j.jobs[j.cursor]
		if job.Status == background.StatusRunning {
			j.killSelected()
			return
		}
		if j.onOutput != nil {
			body := strings.TrimRight(job.Tail, "\r\n")
			if body == "" {
				body = "(no output)"
			}
			j.onOutput(fmt.Sprintf("Job #%s [%s exit:%d] %s\n%s", job.ID, job.Status, job.ExitCode, job.Command, body))
			j.done = true
		}
	}
}

// RenderWithCursor formats the background jobs list and tail preview inline.
func (j *JobsScreen) RenderWithCursor(width int) (lines []string, cursorRow, cursorCol int) {
	if width < 20 {
		width = 20
	}
	j.refresh()
	rule := "\x1b[2m" + strings.Repeat("─", width) + "\x1b[0m"
	running := 0
	for _, job := range j.jobs {
		if job.Status == background.StatusRunning {
			running++
		}
	}
	title := "Activity"
	if running > 0 {
		title = fmt.Sprintf("Activity (%d running)", running)
	}
	lines = append(lines, rule, "  \x1b[1m"+title+"\x1b[0m", "")

	if len(j.jobs) == 0 {
		lines = append(lines, "    \x1b[2mNo background jobs.\x1b[0m")
	} else {
		maxRows := 8
		if len(j.jobs) < maxRows {
			maxRows = len(j.jobs)
		}
		start := j.cursor - maxRows/2
		if start < 0 {
			start = 0
		}
		if start > len(j.jobs)-maxRows {
			start = len(j.jobs) - maxRows
		}
		end := start + maxRows
		for i := start; i < end; i++ {
			job := j.jobs[i]
			sel := i == j.cursor
			prefix := "  "
			if sel {
				prefix = "> "
			}
			badge := "✓"
			if job.Status == background.StatusRunning {
				badge = "●"
			} else if job.Status == background.StatusFailed || job.Status == background.StatusKilled {
				badge = "✗"
			}
			cmd := firstLine(job.Command, max(12, width-32))
			detail := fmt.Sprintf("%s  exit:%d  %s", job.Status, job.ExitCode, FormatDuration(job.Duration))
			if job.Status == background.StatusRunning {
				detail = fmt.Sprintf("running  %s", FormatDuration(job.Duration))
			}
			row := fmt.Sprintf("%s%s #%-3s pid:%-6d %s", prefix, badge, job.ID, job.PID, cmd)
			if sel {
				lines = append(lines, "  \x1b[1;36m"+row+"\x1b[0m  \x1b[2m"+detail+"\x1b[0m")
			} else {
				lines = append(lines, "  "+row+"  \x1b[2m"+detail+"\x1b[0m")
			}
		}

		// Tail preview (last 5 lines).
		lines = append(lines, "", "  \x1b[2m"+strings.Repeat("─", min(width-4, 60))+"\x1b[0m")
		if j.tailOut == "" {
			lines = append(lines, "  \x1b[2m(no output yet)\x1b[0m")
		} else {
			tailLines := strings.Split(j.tailOut, "\n")
			if len(tailLines) > 5 {
				tailLines = tailLines[len(tailLines)-5:]
			}
			maxW := max(16, width-4)
			for _, tl := range tailLines {
				if CellWidth(tl) > maxW {
					tl = ClipCells(tl, maxW-1) + "…"
				}
				lines = append(lines, "  \x1b[2m"+tl+"\x1b[0m")
			}
		}
	}

	if j.status != "" {
		lines = append(lines, "", "  \x1b[2m"+j.status+"\x1b[0m")
	}
	lines = append(lines, "", "  \x1b[2mKeyboard: ↑/↓ Navigate  k Kill  enter Kill/Tail  esc Close\x1b[0m")
	return lines, 0, 0
}

// MCPServerStatus describes one configured MCP server for MCPScreen.
type MCPServerStatus struct {
	Name      string
	Transport string
	Enabled   bool
	Detail    string
}

// MCPScreen is the interactive inline /mcp status screen.
type MCPScreen struct {
	servers []MCPServerStatus
	cursor  int
	done    bool
}

// NewMCPScreen creates an MCPScreen showing servers.
func NewMCPScreen(servers []MCPServerStatus) *MCPScreen {
	cp := make([]MCPServerStatus, len(servers))
	copy(cp, servers)
	return &MCPScreen{servers: cp}
}

// Done reports whether the screen has been dismissed.
func (m *MCPScreen) Done() bool { return m.done }

// HandleEvent processes a decoded terminal InputEvent.
func (m *MCPScreen) HandleEvent(ev InputEvent) {
	if m.done {
		return
	}
	ke, ok := ev.(KeyEvent)
	if !ok {
		return
	}
	switch ke.Key {
	case "escape", "ctrl+c", "q", "enter":
		m.done = true
	case "up", "ctrl+p":
		if len(m.servers) > 0 {
			m.cursor = (m.cursor - 1 + len(m.servers)) % len(m.servers)
		}
	case "down", "ctrl+n":
		if len(m.servers) > 0 {
			m.cursor = (m.cursor + 1) % len(m.servers)
		}
	}
}

// RenderWithCursor formats the MCP servers status list inline.
func (m *MCPScreen) RenderWithCursor(width int) (lines []string, cursorRow, cursorCol int) {
	if width < 20 {
		width = 20
	}
	rule := "\x1b[2m" + strings.Repeat("─", width) + "\x1b[0m"
	lines = append(lines, rule, "  \x1b[1mMCP Servers\x1b[0m", "")

	if len(m.servers) == 0 {
		lines = append(lines, "    \x1b[2mNo MCP servers configured.\x1b[0m")
	} else {
		labelW := 18
		for _, s := range m.servers {
			if len(s.Name)+2 > labelW {
				labelW = len(s.Name) + 2
			}
		}
		for i, s := range m.servers {
			sel := i == m.cursor
			prefix := "  "
			if sel {
				prefix = "> "
			}
			state := "enabled"
			if !s.Enabled {
				state = "disabled"
			}
			detail := fmt.Sprintf("%s (%s)", state, s.Transport)
			if s.Detail != "" {
				detail += " · " + s.Detail
			}
			var row strings.Builder
			row.WriteString("  ")
			if sel {
				row.WriteString("\x1b[1;36m")
				row.WriteString(prefix)
				row.WriteString(fmt.Sprintf("%-*s", labelW, s.Name))
				row.WriteString("\x1b[0m")
			} else {
				row.WriteString(prefix)
				row.WriteString(fmt.Sprintf("%-*s", labelW, s.Name))
			}
			row.WriteString("\x1b[2m")
			row.WriteString(detail)
			row.WriteString("\x1b[0m")
			lines = append(lines, row.String())
		}
	}
	lines = append(lines, "", "  \x1b[2mKeyboard: ↑/↓ Navigate  esc Close\x1b[0m")
	return lines, 0, 0
}

const themePickerMaxVisible = 12

// ThemePickerScreen is the flat inline theme picker matching Python NativeThemePicker,
// with colored "■" swatches, live preview line, scrollable list, and revert on cancel.
type ThemePickerScreen struct {
	original  string
	names     []string
	cursor    int
	selected  string
	cancelled bool
	done      bool
	onPreview func(string)
}

// NewThemePickerScreen creates a ThemePickerScreen starting on current.
// onPreview is called immediately as the cursor moves and on Esc/Ctrl+C revert.
func NewThemePickerScreen(current string, onPreview func(string)) *ThemePickerScreen {
	names := ThemeNames()
	if strings.TrimSpace(current) == "" {
		current = DefaultTheme
	}
	cursor := 0
	for i, n := range names {
		if n == current {
			cursor = i
			break
		}
	}
	return &ThemePickerScreen{
		original:  current,
		names:     names,
		cursor:    cursor,
		onPreview: onPreview,
	}
}

// Done reports whether the picker has finished (selected or cancelled).
func (t *ThemePickerScreen) Done() bool { return t.done }

// Cancelled reports whether the user dismissed with Esc or Ctrl+C.
func (t *ThemePickerScreen) Cancelled() bool { return t.cancelled }

// SelectedTheme returns the confirmed theme name, or "" if cancelled/pending.
func (t *ThemePickerScreen) SelectedTheme() string { return t.selected }

func (t *ThemePickerScreen) preview() {
	if t.onPreview != nil && len(t.names) > 0 {
		t.onPreview(t.names[t.cursor])
	}
}

// HandleEvent processes a decoded terminal InputEvent.
func (t *ThemePickerScreen) HandleEvent(ev InputEvent) {
	if t.done {
		return
	}
	ke, ok := ev.(KeyEvent)
	if !ok {
		return
	}
	switch ke.Key {
	case "escape", "ctrl+c":
		if t.onPreview != nil {
			t.onPreview(t.original)
		}
		t.cancelled = true
		t.done = true
		return
	}
	if len(t.names) == 0 {
		return
	}
	switch ke.Key {
	case "up", "ctrl+p":
		t.cursor = (t.cursor - 1 + len(t.names)) % len(t.names)
		t.preview()
	case "down", "ctrl+n":
		t.cursor = (t.cursor + 1) % len(t.names)
		t.preview()
	case "home":
		t.cursor = 0
		t.preview()
	case "end":
		t.cursor = len(t.names) - 1
		t.preview()
	case "enter":
		t.selected = t.names[t.cursor]
		t.done = true
	}
}

// RenderWithCursor formats the theme picker inline with live preview and swatches.
func (t *ThemePickerScreen) RenderWithCursor(width int) (lines []string, cursorRow, cursorCol int) {
	if width < 20 {
		width = 20
	}
	activeName := t.original
	if len(t.names) > 0 {
		activeName = t.names[t.cursor]
	}
	pal := PaletteForName(activeName)
	rule := StyleText(pal.Muted, strings.Repeat("─", width))
	lines = append(lines, rule, "  "+StyleText(pal.Brand, "Theme"))

	preview := "  " +
		StyleText(pal.Accent, "› ") +
		StyleText(pal.Accent, "user prompt") +
		StyleText(pal.Muted, " · ") +
		StyleText(pal.Accent, "model · effort")
	lines = append(lines, preview, "")

	if len(t.names) == 0 {
		lines = append(lines, "  "+StyleText(pal.Muted, "No themes available."))
	} else {
		total := len(t.names)
		window := themePickerMaxVisible
		if total < window {
			window = total
		}
		half := window / 2
		start := t.cursor - half
		if start < 0 {
			start = 0
		}
		if maxStart := total - window; start > maxStart {
			start = maxStart
		}
		end := start + window

		maxName := 0
		for _, n := range t.names {
			if len(n) > maxName {
				maxName = len(n)
			}
		}

		if start > 0 {
			lines = append(lines, "  "+StyleText(pal.Muted, fmt.Sprintf("  ↑ %d more", start)))
		}
		for idx := start; idx < end; idx++ {
			name := t.names[idx]
			sel := idx == t.cursor
			prefix := "  "
			if sel {
				prefix = StyleText(pal.Accent, "> ")
			}
			swatch := SwatchANSI(name) + " "
			padded := fmt.Sprintf("%-*s", maxName, name)
			if sel {
				padded = StyleText(pal.Accent, padded)
			}
			suffix := ""
			if UsesTerminalPalette(name) {
				suffix = StyleText(pal.Muted, "  terminal palette")
			}
			lines = append(lines, "  "+prefix+swatch+padded+suffix)
		}
		if end < total {
			lines = append(lines, "  "+StyleText(pal.Muted, fmt.Sprintf("  ↓ %d more", total-end)))
		}
	}

	lines = append(lines, "", "  "+StyleText(pal.Muted, "Keyboard: ↑/↓ Preview  enter Select  esc Revert"))
	return lines, 0, 0
}

// ProviderOption describes one provider row in ProviderPickerScreen.
type ProviderOption struct {
	ID         string
	Label      string
	Configured bool
	AuthLabel  string
}

// ProviderPickerScreen is step 1 of the 2-step /model picker, matching Python's
// Provider picker modal.
type ProviderPickerScreen struct {
	options   []ProviderOption
	cursor    int
	selected  *ProviderOption
	cancelled bool
	done      bool
	pal       Palette
}

// NewProviderPickerScreen creates a ProviderPickerScreen pre-selecting currentID when present.
func NewProviderPickerScreen(options []ProviderOption, currentID string) *ProviderPickerScreen {
	cp := make([]ProviderOption, len(options))
	copy(cp, options)
	cursor := 0
	for i, opt := range cp {
		if currentID != "" && opt.ID == currentID {
			cursor = i
			break
		}
	}
	return &ProviderPickerScreen{
		options: cp,
		cursor:  cursor,
		pal:     PaletteForName(DefaultTheme),
	}
}

// SetPalette overrides the rendering palette for ProviderPickerScreen.
func (p *ProviderPickerScreen) SetPalette(pal Palette) {
	p.pal = pal
}

// Done reports whether the picker finished (selected or cancelled).
func (p *ProviderPickerScreen) Done() bool { return p.done }

// Cancelled reports whether the user dismissed with Esc or Ctrl+C.
func (p *ProviderPickerScreen) Cancelled() bool { return p.cancelled }

// Selected returns the confirmed ProviderOption, or nil if cancelled/pending.
func (p *ProviderPickerScreen) Selected() *ProviderOption { return p.selected }

// HandleEvent processes a decoded terminal InputEvent.
func (p *ProviderPickerScreen) HandleEvent(ev InputEvent) {
	if p.done {
		return
	}
	ke, ok := ev.(KeyEvent)
	if !ok {
		return
	}
	switch ke.Key {
	case "escape", "ctrl+c":
		p.cancelled = true
		p.done = true
		return
	}
	if len(p.options) == 0 {
		if ke.Key == "enter" {
			p.cancelled = true
			p.done = true
		}
		return
	}
	switch ke.Key {
	case "up", "ctrl+p":
		p.cursor = (p.cursor - 1 + len(p.options)) % len(p.options)
	case "down", "ctrl+n":
		p.cursor = (p.cursor + 1) % len(p.options)
	case "home":
		p.cursor = 0
	case "end":
		p.cursor = len(p.options) - 1
	case "enter":
		sel := p.options[p.cursor]
		p.selected = &sel
		p.done = true
	}
}

// RenderWithCursor formats the provider picker inline for the dock overlay.
func (p *ProviderPickerScreen) RenderWithCursor(width int) (lines []string, cursorRow, cursorCol int) {
	if width < 20 {
		width = 20
	}
	pal := p.pal
	rule := StyleText(pal.Muted, strings.Repeat("─", width))
	lines = append(lines, rule, "  "+StyleText(pal.Brand, "Provider"), "")

	if len(p.options) == 0 {
		lines = append(lines, "    "+StyleText(pal.Muted, "No providers available."))
	} else {
		labelW := 0
		for _, opt := range p.options {
			if w := CellWidth(opt.Label); w > labelW {
				labelW = w
			}
		}
		for i, opt := range p.options {
			sel := i == p.cursor
			prefix := "  "
			if sel {
				prefix = StyleText(pal.Accent, "> ")
			}
			label := opt.Label + strings.Repeat(" ", max(0, labelW-CellWidth(opt.Label)))
			if sel {
				label = StyleText(pal.Accent, label)
			}
			authLabel := strings.TrimSpace(opt.AuthLabel)
			if authLabel == "" {
				authLabel = "api key"
			}
			var status string
			if opt.Configured {
				status = StyleText(pal.Success, "logged in • "+authLabel)
			} else {
				status = StyleText(pal.Muted, "not configured • "+authLabel)
			}
			lines = append(lines, "  "+prefix+label+"   "+status)
		}
	}

	lines = append(lines, "", "  "+StyleText(pal.Muted, "Keyboard: ↑/↓ Navigate  enter Select  esc Cancel"))
	return lines, 0, 0
}

const modelPickerMaxVisible = 12

// ModelEffortPickerScreen is step 2 of the 2-step /model picker, matching Python's
// NativeModelPicker with live search filtering, custom model entry, scrollable list,
// and inline effort pill selector.
type ModelEffortPickerScreen struct {
	title          string
	models         []string
	matches        []string
	efforts        []string
	currentModel   string
	currentEffort  string
	allowCustom    bool
	filter         *TextBuffer
	cursor         int
	effortIdx      int
	chosenEffort   map[string]string
	selectedModel  string
	selectedEffort string
	cancelled      bool
	done           bool
	pal            Palette
}

// NewModelEffortPickerScreen creates a ModelEffortPickerScreen pre-selecting
// currentModel and currentEffort when present.
func NewModelEffortPickerScreen(title string, models []string, efforts []string, currentModel, currentEffort string, allowCustom bool) *ModelEffortPickerScreen {
	mCopy := make([]string, len(models))
	copy(mCopy, models)
	eCopy := make([]string, len(efforts))
	copy(eCopy, efforts)
	s := &ModelEffortPickerScreen{
		title:         title,
		models:        mCopy,
		efforts:       eCopy,
		currentModel:  strings.TrimSpace(currentModel),
		currentEffort: strings.TrimSpace(currentEffort),
		allowCustom:   allowCustom,
		filter:        NewSingleLineTextBuffer(),
		chosenEffort:  make(map[string]string),
		pal:           PaletteForName(DefaultTheme),
	}
	s.refilter()
	return s
}

// SetPalette overrides the rendering palette for ModelEffortPickerScreen.
func (m *ModelEffortPickerScreen) SetPalette(pal Palette) {
	m.pal = pal
}

// SelectedModel returns the confirmed model ID, or "" if cancelled/pending.
func (m *ModelEffortPickerScreen) SelectedModel() string { return m.selectedModel }

// SelectedEffort returns the confirmed effort level, or "" if none/cancelled.
func (m *ModelEffortPickerScreen) SelectedEffort() string { return m.selectedEffort }

// Done reports whether the picker finished (selected or cancelled).
func (m *ModelEffortPickerScreen) Done() bool { return m.done }

// Cancelled reports whether the user dismissed with Esc or Ctrl+C.
func (m *ModelEffortPickerScreen) Cancelled() bool { return m.cancelled }

func (m *ModelEffortPickerScreen) activeModel() string {
	if len(m.matches) > 0 && m.cursor >= 0 && m.cursor < len(m.matches) {
		return m.matches[m.cursor]
	}
	q := strings.TrimSpace(m.filter.Text())
	if m.allowCustom && q != "" {
		return q
	}
	return ""
}

func (m *ModelEffortPickerScreen) syncEffort() {
	if len(m.efforts) == 0 {
		m.effortIdx = 0
		return
	}
	model := m.activeModel()
	target := m.currentEffort
	if model != "" {
		if chosen, ok := m.chosenEffort[model]; ok && chosen != "" {
			target = chosen
		}
	}
	m.effortIdx = 0
	for i, eff := range m.efforts {
		if eff == target {
			m.effortIdx = i
			break
		}
	}
}

func (m *ModelEffortPickerScreen) refilter() {
	needle := strings.ToLower(strings.TrimSpace(m.filter.Text()))
	if needle == "" {
		m.matches = make([]string, len(m.models))
		copy(m.matches, m.models)
	} else {
		m.matches = m.matches[:0]
		for _, model := range m.models {
			if strings.Contains(strings.ToLower(model), needle) {
				m.matches = append(m.matches, model)
			}
		}
	}
	m.cursor = 0
	if needle == "" && m.currentModel != "" {
		for i, model := range m.matches {
			if model == m.currentModel {
				m.cursor = i
				break
			}
		}
	}
	m.syncEffort()
}

func (m *ModelEffortPickerScreen) cycleEffort(delta int) {
	if len(m.efforts) == 0 {
		return
	}
	m.effortIdx = (m.effortIdx + delta) % len(m.efforts)
	if m.effortIdx < 0 {
		m.effortIdx += len(m.efforts)
	}
	if model := m.activeModel(); model != "" {
		m.chosenEffort[model] = m.efforts[m.effortIdx]
	}
}

func (m *ModelEffortPickerScreen) moveCursor(key string) bool {
	n := len(m.matches)
	if n == 0 {
		return false
	}
	switch key {
	case "up", "ctrl+p":
		m.cursor = (m.cursor - 1 + n) % n
	case "down", "ctrl+n":
		m.cursor = (m.cursor + 1) % n
	case "pageup":
		m.cursor -= modelPickerMaxVisible
		if m.cursor < 0 {
			m.cursor = 0
		}
	case "pagedown":
		m.cursor += modelPickerMaxVisible
		if m.cursor >= n {
			m.cursor = n - 1
		}
	default:
		return false
	}
	m.syncEffort()
	return true
}

func (m *ModelEffortPickerScreen) accept() {
	model := m.activeModel()
	if model == "" {
		m.cancelled = true
		m.done = true
		return
	}
	m.selectedModel = model
	if len(m.efforts) > 0 && m.effortIdx >= 0 && m.effortIdx < len(m.efforts) {
		m.selectedEffort = m.efforts[m.effortIdx]
	} else {
		m.selectedEffort = m.currentEffort
	}
	m.done = true
}

// HandleEvent processes a decoded terminal InputEvent.
func (m *ModelEffortPickerScreen) HandleEvent(ev InputEvent) {
	if m.done {
		return
	}
	if ke, ok := ev.(KeyEvent); ok {
		switch ke.Key {
		case "escape", "ctrl+c":
			m.cancelled = true
			m.done = true
			return
		case "enter":
			m.accept()
			return
		case "tab":
			if len(m.efforts) > 0 {
				m.cycleEffort(1)
				return
			}
		case "shift+tab":
			if len(m.efforts) > 0 {
				m.cycleEffort(-1)
				return
			}
		case "left":
			if len(m.efforts) > 0 && m.filter.Text() == "" {
				m.cycleEffort(-1)
				return
			}
		case "right":
			if len(m.efforts) > 0 && m.filter.Text() == "" {
				m.cycleEffort(1)
				return
			}
		}
		if len(m.matches) > 0 && m.moveCursor(ke.Key) {
			return
		}
	}
	if m.filter.HandleEditEvent(ev) {
		m.refilter()
	}
}

// RenderWithCursor formats the model & inline effort picker for the dock overlay.
func (m *ModelEffortPickerScreen) RenderWithCursor(width int) (lines []string, cursorRow, cursorCol int) {
	if width < 20 {
		width = 20
	}
	pal := m.pal
	rule := StyleText(pal.Muted, strings.Repeat("─", width))
	searchPrefix := "Search: "
	searchText := m.filter.Text()
	lines = append(
		lines,
		rule,
		"  "+StyleText(pal.Brand, m.title),
		"  "+StyleText(pal.Muted, searchPrefix)+searchText,
		"",
	)

	if len(m.matches) == 0 {
		q := strings.TrimSpace(searchText)
		if m.allowCustom && q != "" {
			lines = append(lines, "  "+StyleText(pal.Accent, "> ")+StyleText(pal.Accent, "Use custom model: "+q))
		} else {
			lines = append(lines, "    "+StyleText(pal.Muted, "No matching models."))
		}
	} else {
		total := len(m.matches)
		window := modelPickerMaxVisible
		if total < window {
			window = total
		}
		start := m.cursor - window/2
		if start < 0 {
			start = 0
		}
		if maxStart := total - window; start > maxStart {
			start = maxStart
		}
		end := start + window

		if start > 0 {
			lines = append(lines, "  "+StyleText(pal.Muted, fmt.Sprintf("  ↑ %d more", start)))
		}
		for idx := start; idx < end; idx++ {
			model := m.matches[idx]
			if idx == m.cursor {
				lines = append(lines, "  "+StyleText(pal.Accent, "> ")+StyleText(pal.Accent, model))
			} else {
				lines = append(lines, "    "+model)
			}
		}
		if end < total {
			lines = append(lines, "  "+StyleText(pal.Muted, fmt.Sprintf("  ↓ %d more", total-end)))
		}
	}

	if len(m.efforts) > 0 {
		inv := pal.Inverse
		if inv == "" {
			inv = ansiInverse
		}
		var effLine strings.Builder
		effLine.WriteString("  ")
		effLine.WriteString(StyleText(pal.Muted, "Effort: "))
		for i, eff := range m.efforts {
			if i > 0 {
				effLine.WriteString("  ")
			}
			if i == m.effortIdx {
				effLine.WriteString(StyleText(inv+pal.Accent, " "+eff+" "))
			} else {
				effLine.WriteString(StyleText(pal.Muted, " "+eff+" "))
			}
		}
		lines = append(lines, "", effLine.String())
	}

	lines = append(lines, "", "  "+StyleText(pal.Muted, "Keyboard: ↑/↓ Model  ←/→ Effort  enter Select  esc Cancel"))
	return lines, 2, 2 + len(searchPrefix) + m.filter.Cursor()
}
