package channels

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"strings"
	"syscall"
	"time"
)

const DefaultStatusSocket = "/run/quartz-mail/status.sock"

// DefaultStatusSocketPath returns QUARTZ_MAIL_STATUS_SOCKET or /run/quartz-mail/status.sock.
func DefaultStatusSocketPath() string {
	if v := strings.TrimSpace(os.Getenv("QUARTZ_MAIL_STATUS_SOCKET")); v != "" {
		return v
	}
	return DefaultStatusSocket
}

// ProgressStep is a single step rendered inside quartz-mail's Live Progress Card.
type ProgressStep struct {
	State string `json:"state"` // done | active | pending | error
	Text  string `json:"text"`
}

// ProgressApproval represents a pending quartz sudo biometric approval block.
type ProgressApproval struct {
	URL       string `json:"url"`
	Binary    string `json:"binary,omitempty"`
	Reason    string `json:"reason,omitempty"`
	ExpiresAt string `json:"expires_at,omitempty"`
}

// ProgressDraftPayload is sent to POST /v1/progress on the quartz-mail status socket.
type ProgressDraftPayload struct {
	RFCMessageID string            `json:"rfc_message_id"`
	AgentName    string            `json:"agent_name,omitempty"`
	AgentEmail   string            `json:"agent_email,omitempty"`
	StatusLine   string            `json:"status_line,omitempty"`
	Status       string            `json:"status,omitempty"`
	Steps        []ProgressStep    `json:"steps,omitempty"`
	Todos        []ProgressStep    `json:"todos,omitempty"`
	StartedAt    string            `json:"started_at,omitempty"`
	Approval     *ProgressApproval `json:"approval,omitempty"`
}

// StatusClient talks to quartz-mail's scoped local Unix socket or remote
// token-authenticated HTTP API to update qz-* workflow keywords and $draft+qz-progress drafts.
type StatusClient struct {
	socketPath  string
	remoteURL   string
	bearerToken string
	httpClient  *http.Client
	remoteHTTP  *http.Client
}

func loadStatusTokenFromEnv() string {
	if fp := strings.TrimSpace(os.Getenv("QUARTZ_MAIL_STATUS_TOKEN_FILE")); fp != "" {
		if raw, err := os.ReadFile(fp); err == nil {
			return strings.TrimSpace(string(raw))
		}
	}
	return strings.TrimSpace(os.Getenv("QUARTZ_MAIL_STATUS_TOKEN"))
}

// NewStatusClient creates a StatusClient targeting socketPath (or QUARTZ_MAIL_STATUS_URL when set).
func NewStatusClient(socketPath string) *StatusClient {
	p := strings.TrimSpace(socketPath)
	remoteURL := strings.TrimRight(strings.TrimSpace(os.Getenv("QUARTZ_MAIL_STATUS_URL")), "/")
	token := loadStatusTokenFromEnv()
	if p == "" && (remoteURL == "" || token == "") {
		return nil
	}
	dialer := &net.Dialer{Timeout: 2 * time.Second}
	return &StatusClient{
		socketPath:  p,
		remoteURL:   remoteURL,
		bearerToken: token,
		httpClient: &http.Client{
			Timeout: 6 * time.Second,
			Transport: &http.Transport{
				DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
					return dialer.DialContext(ctx, "unix", p)
				},
			},
		},
		remoteHTTP: &http.Client{Timeout: 8 * time.Second},
	}
}

func (c *StatusClient) available() bool {
	if c == nil {
		return false
	}
	if c.remoteURL != "" && c.bearerToken != "" {
		return true
	}
	return c.socketPath != ""
}

func (c *StatusClient) doJSON(ctx context.Context, method, path string, payload any) error {
	if !c.available() {
		return nil
	}
	body, err := json.Marshal(payload)
	if err != nil {
		return err
	}
	reqCtx, cancel := context.WithTimeout(ctx, 8*time.Second)
	defer cancel()

	var (
		req      *http.Request
		client   *http.Client
		isRemote = c.remoteURL != "" && c.bearerToken != ""
	)
	if isRemote {
		subpath := strings.TrimPrefix(path, "/v1")
		req, err = http.NewRequestWithContext(reqCtx, method, c.remoteURL+subpath, bytes.NewReader(body))
		if err != nil {
			return err
		}
		req.Header.Set("Authorization", "Bearer "+c.bearerToken)
		client = c.remoteHTTP
	} else {
		req, err = http.NewRequestWithContext(reqCtx, method, "http://unix"+path, bytes.NewReader(body))
		if err != nil {
			return err
		}
		client = c.httpClient
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := client.Do(req)
	if err != nil {
		if !isRemote && (errors.Is(err, os.ErrNotExist) || errors.Is(err, syscall.ENOENT)) {
			return nil
		}
		return err
	}
	defer func() {
		_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4096))
		_ = resp.Body.Close()
	}()
	if resp.StatusCode >= 400 {
		return fmt.Errorf("status api %s %s HTTP %d", method, path, resp.StatusCode)
	}
	return nil
}

// SetStatus sets (or clears when status=="") a qz-* keyword on the user's thread.
func (c *StatusClient) SetStatus(ctx context.Context, rfcMessageID, status string) error {
	if strings.TrimSpace(rfcMessageID) == "" {
		return nil
	}
	return c.doJSON(ctx, http.MethodPost, "/v1/status", map[string]string{
		"rfc_message_id": strings.TrimSpace(rfcMessageID),
		"status":         strings.TrimSpace(status),
	})
}

// UpsertProgress creates or replaces the live $draft+qz-progress card on the user's thread.
func (c *StatusClient) UpsertProgress(ctx context.Context, payload ProgressDraftPayload) error {
	if strings.TrimSpace(payload.RFCMessageID) == "" {
		return nil
	}
	return c.doJSON(ctx, http.MethodPost, "/v1/progress", payload)
}

// DeleteProgress removes any active $draft+qz-progress draft on the user's thread.
func (c *StatusClient) DeleteProgress(ctx context.Context, rfcMessageID string) error {
	if strings.TrimSpace(rfcMessageID) == "" {
		return nil
	}
	return c.doJSON(ctx, http.MethodDelete, "/v1/progress", map[string]string{
		"rfc_message_id": strings.TrimSpace(rfcMessageID),
	})
}
