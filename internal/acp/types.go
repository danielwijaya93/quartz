package acp

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
)

// ClientError represents a JSON-RPC error response or transport failure from the ACP agent.
type ClientError struct {
	Message string
	Code    *int
	Data    any
	Err     error
}

func (e *ClientError) Error() string {
	if e.Code != nil {
		return fmt.Sprintf("acp error (%d): %s", *e.Code, e.Message)
	}
	return e.Message
}

func (e *ClientError) Unwrap() error { return e.Err }

// PermissionPolicy defines master switches per ACP v1 tool-call kind for non-interactive replies.
// Unknown kinds are always rejected.
type PermissionPolicy struct {
	Read    bool `json:"read"`
	Search  bool `json:"search"`
	Think   bool `json:"think"`
	Fetch   bool `json:"fetch"`
	Edit    bool `json:"edit"`
	Delete  bool `json:"delete"`
	Move    bool `json:"move"`
	Execute bool `json:"execute"`
	Other   bool `json:"other"`
}

// DefaultPermissionPolicy returns the default policy with all known kinds enabled.
// Effective permission still depends on session mode in Manager.
func DefaultPermissionPolicy() PermissionPolicy {
	return PermissionPolicy{
		Read:    true,
		Search:  true,
		Think:   true,
		Fetch:   true,
		Edit:    true,
		Delete:  true,
		Move:    true,
		Execute: true,
		Other:   true,
	}
}

// AllowsKind reports whether the policy enables the given ACP tool-call kind.
func (p PermissionPolicy) AllowsKind(kind string) bool {
	switch kind {
	case "read":
		return p.Read
	case "search":
		return p.Search
	case "think":
		return p.Think
	case "fetch":
		return p.Fetch
	case "edit":
		return p.Edit
	case "delete":
		return p.Delete
	case "move":
		return p.Move
	case "execute":
		return p.Execute
	case "other":
		return p.Other
	default:
		return false
	}
}

// AcpConfig holds user configuration for the ACP agent bridge (~/.quartz/acp.json).
type AcpConfig struct {
	Enabled             bool             `json:"enabled"`
	Command             string           `json:"command"`
	Args                []string         `json:"args"`
	Agent               string           `json:"agent,omitempty"`
	Model               string           `json:"model,omitempty"`
	ThoughtLevel        string           `json:"thought_level,omitempty"`
	Mode                string           `json:"mode"`
	TimeoutS            float64          `json:"timeout_s"`
	CancelGraceS        float64          `json:"cancel_grace_s"`
	IdleProcessTimeoutS float64          `json:"idle_process_timeout_s"`
	PermissionPolicy    PermissionPolicy `json:"permission_policy"`
}

// DefaultConfig returns an AcpConfig populated with default values.
func DefaultConfig() AcpConfig {
	return AcpConfig{
		Enabled:             true,
		Command:             "agy",
		Args:                nil,
		Mode:                "auto",
		TimeoutS:            1800.0,
		CancelGraceS:        3.0,
		IdleProcessTimeoutS: 1800.0,
		PermissionPolicy:    DefaultPermissionPolicy(),
	}
}

// ResolveCommand resolves the agent binary path, tolerating bare names and `~`.
// Bare names fall back to ~/.local/bin/<name> when present.
func (c AcpConfig) ResolveCommand() string {
	cmd := strings.TrimSpace(c.Command)
	if cmd == "" {
		cmd = "agy"
	}
	cmd = expandUser(os.ExpandEnv(cmd))
	if strings.ContainsRune(cmd, os.PathSeparator) {
		return cmd
	}
	if found, err := exec.LookPath(cmd); err == nil {
		return found
	}
	if home, err := os.UserHomeDir(); err == nil {
		fallback := filepath.Join(home, ".local", "bin", cmd)
		if info, err := os.Stat(fallback); err == nil && !info.IsDir() {
			return fallback
		}
	}
	return cmd
}

func expandUser(path string) string {
	if path == "~" {
		if home, err := os.UserHomeDir(); err == nil {
			return home
		}
		return path
	}
	if strings.HasPrefix(path, "~/") {
		if home, err := os.UserHomeDir(); err == nil {
			return filepath.Join(home, path[2:])
		}
	}
	return path
}

// SessionSettings configures per-session agent settings (model, thought level, mode).
// Empty Mode means "use the live config mode", filled in by the manager.
type SessionSettings struct {
	Model        string `json:"model,omitempty"`
	ThoughtLevel string `json:"thought_level,omitempty"`
	Mode         string `json:"mode,omitempty"`
}

// ToolCallSummary is one bounded tool-call record assembled from ACP session updates.
type ToolCallSummary struct {
	ToolCallID string `json:"tool_call_id"`
	Title      string `json:"title"`
	Kind       string `json:"kind"`
	Status     string `json:"status"`
	Summary    string `json:"summary"`
}

// PermissionOption is one selectable option in a session/request_permission payload.
type PermissionOption struct {
	OptionID string `json:"optionId"`
	Kind     string `json:"kind,omitempty"`
	Name     string `json:"name,omitempty"`
}

// PermissionRequest represents a session/request_permission reverse request from the agent.
type PermissionRequest struct {
	SessionID  string             `json:"sessionId"`
	ToolCallID string             `json:"toolCallId"`
	Title      string             `json:"title"`
	Kind       string             `json:"kind"`
	Options    []PermissionOption `json:"options,omitempty"`
}

// PermissionDecision is Quartz's reply to a permission request ("selected" or "cancelled").
type PermissionDecision struct {
	Outcome  string `json:"outcome"`
	OptionID string `json:"optionId,omitempty"`
}

// SelectedPermission creates a PermissionDecision selecting the given option ID.
func SelectedPermission(optionID string) PermissionDecision {
	return PermissionDecision{Outcome: "selected", OptionID: optionID}
}

// CancelledPermission creates a cancelled PermissionDecision.
func CancelledPermission() PermissionDecision {
	return PermissionDecision{Outcome: "cancelled"}
}

// ToWire encodes the decision into the ACP JSON-RPC result payload shape.
func (d PermissionDecision) ToWire() map[string]any {
	if d.Outcome == "selected" && d.OptionID != "" {
		return map[string]any{
			"outcome": map[string]any{
				"outcome":  "selected",
				"optionId": d.OptionID,
			},
		}
	}
	return map[string]any{
		"outcome": map[string]any{
			"outcome": "cancelled",
		},
	}
}

// InitializeResult holds the parsed response from the ACP initialize handshake.
type InitializeResult struct {
	ProtocolVersion *int           `json:"protocolVersion,omitempty"`
	AgentName       string         `json:"agentName,omitempty"`
	AgentVersion    string         `json:"agentVersion,omitempty"`
	AuthMethodIDs   []string       `json:"authMethodIds,omitempty"`
	Raw             map[string]any `json:"raw,omitempty"`
}

// SessionResult holds the parsed response from session/new, session/load, or session/resume.
type SessionResult struct {
	SessionID      string           `json:"sessionId"`
	Models         []string         `json:"models,omitempty"`
	CurrentModelID string           `json:"currentModelId,omitempty"`
	Modes          []string         `json:"modes,omitempty"`
	CurrentModeID  string           `json:"currentModeId,omitempty"`
	ConfigOptions  []map[string]any `json:"configOptions,omitempty"`
}

// TurnAttachment is a file recorded via attach_file during a turn, forwarded
// to channel gateways (e.g. email) via ACP `_meta.quartzAttachments`.
type TurnAttachment struct {
	Path        string `json:"path"`
	Filename    string `json:"filename"`
	ContentType string `json:"content_type,omitempty"`
}

// PromptResult is the bounded result of one ACP prompt turn.
type PromptResult struct {
	Text        string            `json:"text"`
	Attachments []TurnAttachment  `json:"attachments,omitempty"`
	ToolCalls   []ToolCallSummary `json:"tool_calls,omitempty"`
	StopReason  string            `json:"stop_reason"`
	SessionID   string            `json:"session_id"`
	Warnings    []string          `json:"warnings,omitempty"`
	ContextUsed *int              `json:"context_used,omitempty"`
	ContextSize *int              `json:"context_size,omitempty"`
	ElapsedS    float64           `json:"elapsed_s"`
}

// DoctorReport is the result of a no-prompt ACP health probe.
type DoctorReport struct {
	Command       string   `json:"command"`
	Found         bool     `json:"found"`
	AgentName     string   `json:"agent_name,omitempty"`
	AgentVersion  string   `json:"agent_version,omitempty"`
	AuthMethodIDs []string `json:"auth_method_ids,omitempty"`
	Models        []string `json:"models,omitempty"`
	Modes         []string `json:"modes,omitempty"`
	ThoughtLevels []string `json:"thought_levels,omitempty"`
	Error         string   `json:"error,omitempty"`
}
