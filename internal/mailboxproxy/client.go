package mailboxproxy

import (
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"log"
	"net"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/danielwijaya93/quartz/internal/jmap"
)

// Client speaks the mailbox proxy Unix socket JSON-RPC protocol to a Server.
type Client struct {
	socketPath     string
	requestTimeout time.Duration
	reconnect      bool

	mu            sync.Mutex
	name          string
	selfAddress   string
	conn          *rpcConn
	handler       jmap.MessageHandler
	isKnown       func(string) bool
	filterUnknown func([]string) []string
	stopping      bool
	closedCh      chan struct{}
	connectMu     sync.Mutex
}

// NewClient creates a new mailbox proxy Client.
func NewClient(socketPath, name, selfAddress string) *Client {
	if name == "" {
		name = "email"
	}
	closedCh := make(chan struct{})
	close(closedCh)
	return &Client{
		socketPath:     socketPath,
		name:           name,
		selfAddress:    selfAddress,
		requestTimeout: 120 * time.Second,
		closedCh:       closedCh,
	}
}

// Name returns the channel name.
func (c *Client) Name() string {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.name
}

// SelfAddress returns the mailbox address.
func (c *Client) SelfAddress() string {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.selfAddress
}

// SetKnownCheck registers a known-message predicate invoked via reverse RPC.
func (c *Client) SetKnownCheck(fn func(string) bool) {
	c.mu.Lock()
	c.isKnown = fn
	c.mu.Unlock()
}

// SetUnknownFilter registers a batched unknown-ID filter invoked via reverse RPC.
func (c *Client) SetUnknownFilter(fn func([]string) []string) {
	c.mu.Lock()
	c.filterUnknown = fn
	c.mu.Unlock()
}

func (c *Client) ensureConnected(ctx context.Context) (*rpcConn, error) {
	c.mu.Lock()
	if c.conn != nil && !c.conn.isClosed() {
		conn := c.conn
		c.mu.Unlock()
		return conn, nil
	}
	c.mu.Unlock()

	c.connectMu.Lock()
	defer c.connectMu.Unlock()

	c.mu.Lock()
	if c.conn != nil && !c.conn.isClosed() {
		conn := c.conn
		c.mu.Unlock()
		return conn, nil
	}
	c.mu.Unlock()

	d := net.Dialer{}
	netConn, err := d.DialContext(ctx, "unix", c.socketPath)
	if err != nil {
		return nil, err
	}
	conn := newRPCConn(netConn, c.handleReverse, c.onEvent)
	closedCh := make(chan struct{})

	c.mu.Lock()
	c.conn = conn
	c.closedCh = closedCh
	needInfo := c.selfAddress == ""
	c.mu.Unlock()

	go func() {
		conn.run()
		close(closedCh)
	}()

	if needInfo {
		infoCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
		defer cancel()
		if res, err := conn.call(infoCtx, "info", nil); err == nil {
			if m, ok := res.(map[string]any); ok {
				c.mu.Lock()
				if c.name == "" {
					if n := stringArg(m, "name"); n != "" {
						c.name = n
					}
				}
				c.selfAddress = stringArg(m, "self_address")
				c.mu.Unlock()
			}
		}
	}
	return conn, nil
}

func (c *Client) handleReverse(_ context.Context, method string, args map[string]any) (any, error) {
	c.mu.Lock()
	isKnown := c.isKnown
	filterUnknown := c.filterUnknown
	c.mu.Unlock()

	switch method {
	case "filter_known":
		mid := stringArg(args, "id")
		if isKnown == nil {
			return false, nil
		}
		return isKnown(mid), nil
	case "filter_unknown":
		ids := stringSliceArg(args, "ids")
		if filterUnknown != nil {
			return filterUnknown(ids), nil
		}
		if isKnown == nil {
			return ids, nil
		}
		out := make([]string, 0, len(ids))
		for _, mid := range ids {
			if !isKnown(mid) {
				out = append(out, mid)
			}
		}
		return out, nil
	default:
		return nil, fmt.Errorf("unknown reverse mailbox proxy method: %s", method)
	}
}

func (c *Client) onEvent(ctx context.Context, obj map[string]any) {
	event := stringArg(obj, "event")
	switch event {
	case "message":
		c.mu.Lock()
		handler := c.handler
		c.mu.Unlock()
		if handler == nil {
			return
		}
		msg := inboundFromMap(mapArg(obj, "message"))
		if err := handler(ctx, msg); err != nil {
			log.Printf("mailbox proxy message handler failed: %v", err)
		}
	case "closed":
		if errStr := stringArg(obj, "error"); errStr != "" {
			log.Printf("mailbox proxy stream closed with error: %s", errStr)
		}
		c.mu.Lock()
		ch := c.closedCh
		conn := c.conn
		c.mu.Unlock()
		select {
		case <-ch:
		default:
			if conn != nil {
				conn.close()
			}
		}
	}
}

func (c *Client) call(ctx context.Context, method string, args map[string]any) (any, error) {
	conn, err := c.ensureConnected(ctx)
	if err != nil {
		return nil, err
	}
	callCtx, cancel := context.WithTimeout(ctx, c.requestTimeout)
	defer cancel()
	return conn.call(callCtx, method, args)
}

// DiscoverSession requests session discovery from the proxy server.
func (c *Client) DiscoverSession(ctx context.Context) (*jmap.Session, error) {
	res, err := c.call(ctx, "discover_session", nil)
	if err != nil {
		return nil, err
	}
	m, _ := res.(map[string]any)
	return sessionFromMap(m), nil
}

// CatchUp runs catch_up on the proxy server and drains pushed events before returning.
func (c *Client) CatchUp(ctx context.Context, onMessage jmap.MessageHandler) (int, error) {
	c.mu.Lock()
	prev := c.handler
	c.handler = onMessage
	hasKnown := c.isKnown != nil
	hasUnknown := c.filterUnknown != nil
	c.mu.Unlock()
	defer func() {
		c.mu.Lock()
		c.handler = prev
		c.mu.Unlock()
	}()

	conn, err := c.ensureConnected(ctx)
	if err != nil {
		return 0, err
	}
	callCtx, cancel := context.WithTimeout(ctx, c.requestTimeout)
	defer cancel()
	res, err := conn.call(callCtx, "catch_up", map[string]any{
		"has_known":   hasKnown,
		"has_unknown": hasUnknown,
	})
	if err != nil {
		return 0, err
	}
	if err := conn.drainEvents(ctx); err != nil {
		return 0, err
	}
	m, _ := res.(map[string]any)
	count := 0
	if f, ok := m["count"].(float64); ok {
		count = int(f)
	}
	return count, nil
}

// Start subscribes to inbound messages pushed by the proxy server.
func (c *Client) Start(ctx context.Context, onMessage jmap.MessageHandler) error {
	c.mu.Lock()
	c.handler = onMessage
	c.stopping = false
	hasKnown := c.isKnown != nil
	hasUnknown := c.filterUnknown != nil
	c.mu.Unlock()

	_, err := c.call(ctx, "start", map[string]any{
		"has_known":   hasKnown,
		"has_unknown": hasUnknown,
	})
	if err != nil {
		return err
	}

	c.mu.Lock()
	closedCh := c.closedCh
	c.mu.Unlock()

	select {
	case <-closedCh:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

func serializeAttachments(atts []jmap.OutboundAttachment) ([]map[string]any, error) {
	out := make([]map[string]any, 0, len(atts))
	for _, att := range atts {
		data, err := os.ReadFile(att.Path)
		if err != nil {
			return nil, err
		}
		out = append(out, map[string]any{
			"filename":     att.Filename,
			"content_type": att.ContentType,
			"data_b64":     base64.StdEncoding.EncodeToString(data),
		})
	}
	return out, nil
}

// SendReply sends a reply via the proxy server.
func (c *Client) SendReply(ctx context.Context, reply jmap.OutboundReply) (*string, error) {
	atts, err := serializeAttachments(reply.Attachments)
	if err != nil {
		return nil, err
	}
	res, err := c.call(ctx, "send_reply", map[string]any{
		"thread_id":   reply.ThreadID,
		"in_reply_to": reply.InReplyTo,
		"text":        reply.Text,
		"html":        reply.HTML,
		"subject":     reply.Subject,
		"recipient":   reply.Recipient,
		"attachments": atts,
	})
	if err != nil {
		return nil, err
	}
	m, _ := res.(map[string]any)
	return optionalStringArg(m, "message_id"), nil
}

// SendNewThread sends a new email thread via the proxy server.
func (c *Client) SendNewThread(ctx context.Context, msg jmap.OutboundMessage) (jmap.OutboundSent, error) {
	atts, err := serializeAttachments(msg.Attachments)
	if err != nil {
		return jmap.OutboundSent{}, err
	}
	res, err := c.call(ctx, "send_new_thread", map[string]any{
		"recipient":   msg.Recipient,
		"subject":     msg.Subject,
		"text":        msg.Text,
		"html":        msg.HTML,
		"attachments": atts,
	})
	if err != nil {
		return jmap.OutboundSent{}, err
	}
	m, _ := res.(map[string]any)
	return jmap.OutboundSent{
		ThreadID:  stringArg(m, "thread_id"),
		MessageID: optionalStringArg(m, "message_id"),
	}, nil
}

// SetKeywords patches JMAP keywords on messageID via the proxy server.
func (c *Client) SetKeywords(ctx context.Context, messageID string, keywords map[string]*bool) error {
	kw := make(map[string]any, len(keywords))
	for k, v := range keywords {
		if v == nil {
			kw[k] = nil
		} else {
			kw[k] = *v
		}
	}
	_, err := c.call(ctx, "set_keywords", map[string]any{
		"message_id": messageID,
		"keywords":   kw,
	})
	return err
}

// MarkProcessed marks an inbound message as processed via the proxy server.
func (c *Client) MarkProcessed(ctx context.Context, msg jmap.InboundMessage) error {
	_, err := c.call(ctx, "mark_processed", map[string]any{
		"message": msg,
	})
	return err
}

// DownloadAttachment downloads an attachment into destDir via the proxy server.
func (c *Client) DownloadAttachment(ctx context.Context, msg jmap.InboundMessage, att jmap.InboundAttachment, destDir string) (string, error) {
	res, err := c.call(ctx, "download_attachment", map[string]any{
		"message":    msg,
		"attachment": att,
	})
	if err != nil {
		return "", err
	}
	m, _ := res.(map[string]any)
	if m == nil || m["path"] == nil {
		return "", nil
	}
	if err := os.MkdirAll(destDir, 0o755); err != nil {
		return "", err
	}
	filename := stringArg(m, "filename")
	if filename == "" {
		filename = att.Filename
	}
	data, err := base64.StdEncoding.DecodeString(stringArg(m, "data_b64"))
	if err != nil {
		return "", err
	}
	return writeFileUnique(filename, att.AttachmentID, destDir, data)
}

func writeFileUnique(filename, attachmentID, destDir string, data []byte) (string, error) {
	safe := jmap.SanitizeFilename(filename)
	candidate := filepath.Join(destDir, safe)
	if ok, err := tryWriteExclusive(candidate, data); err != nil {
		return "", err
	} else if ok {
		return candidate, nil
	}

	ext := filepath.Ext(safe)
	stem := strings.TrimSuffix(safe, ext)
	var b strings.Builder
	for _, r := range attachmentID {
		if (r >= 'a' && r <= 'z') || (r >= 'A' && r <= 'Z') || (r >= '0' && r <= '9') {
			b.WriteRune(r)
			if b.Len() >= 12 {
				break
			}
		}
	}
	short := b.String()
	for idx := 0; idx < 1000; idx++ {
		var name string
		if short != "" {
			name = fmt.Sprintf("%s_%s%d%s", stem, short, idx, ext)
		} else {
			name = fmt.Sprintf("%s-%d%s", stem, idx, ext)
		}
		trial := filepath.Join(destDir, name)
		if ok, err := tryWriteExclusive(trial, data); err != nil {
			return "", err
		} else if ok {
			return trial, nil
		}
	}
	return "", fmt.Errorf("could not allocate unique attachment path for %q in %s", safe, destDir)
}

func tryWriteExclusive(path string, data []byte) (bool, error) {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600)
	if err != nil {
		if errors.Is(err, os.ErrExist) {
			return false, nil
		}
		return false, err
	}
	if _, err := f.Write(data); err != nil {
		_ = f.Close()
		_ = os.Remove(path)
		return false, err
	}
	if err := f.Close(); err != nil {
		_ = os.Remove(path)
		return false, err
	}
	return true, nil
}

// Close stops any active subscription and closes the Unix socket connection.
func (c *Client) Close() error {
	c.mu.Lock()
	c.stopping = true
	conn := c.conn
	c.conn = nil
	c.mu.Unlock()
	if conn != nil && !conn.isClosed() {
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		_, _ = conn.call(ctx, "stop", nil)
		cancel()
		conn.close()
	}
	return nil
}
