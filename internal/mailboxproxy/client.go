package mailboxproxy

import (
	"context"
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

// downloadSink receives binary stream frames for one download_attachment call.
// The destination file is opened lazily with O_CREATE|O_EXCL|O_WRONLY on the first
// data or EOF frame, preserving atomic no-overwrite semantics while avoiding
// creating empty files when the server reports no attachment ({path: nil}).
type downloadSink struct {
	mu           sync.Mutex
	destDir      string
	filename     string
	attachmentID string
	file         *os.File
	path         string
	eof          bool
	err          error
}

func (s *downloadSink) ensureOpenLocked() error {
	if s.file != nil {
		return nil
	}
	if err := os.MkdirAll(s.destDir, 0o755); err != nil {
		return err
	}
	f, path, err := openFileUnique(s.filename, s.attachmentID, s.destDir)
	if err != nil {
		return err
	}
	s.file = f
	s.path = path
	return nil
}

func (s *downloadSink) handleFrame(flags byte, data []byte) {
	s.mu.Lock()
	defer s.mu.Unlock()
	switch flags {
	case binFlagData:
		if s.err != nil || s.eof {
			return
		}
		if err := s.ensureOpenLocked(); err != nil {
			s.err = err
			return
		}
		if _, err := s.file.Write(data); err != nil {
			s.abortLocked(err)
		}
	case binFlagEOF:
		if s.err != nil || s.eof {
			return
		}
		if err := s.ensureOpenLocked(); err != nil {
			s.err = err
			return
		}
		if err := s.file.Close(); err != nil {
			s.file = nil
			_ = os.Remove(s.path)
			s.path = ""
			s.err = err
			return
		}
		s.file = nil
		s.eof = true
	case binFlagAbort:
		msg := strings.TrimSpace(string(data))
		if msg == "" {
			msg = "mailbox proxy attachment stream aborted"
		}
		s.abortLocked(errors.New(msg))
	}
}

func (s *downloadSink) abortLocked(err error) {
	if s.err == nil {
		s.err = err
	}
	if s.file != nil {
		_ = s.file.Close()
		s.file = nil
	}
	if s.path != "" {
		_ = os.Remove(s.path)
		s.path = ""
	}
}

func (s *downloadSink) abort(err error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.eof {
		s.abortLocked(err)
	}
}

func (s *downloadSink) result() (string, bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.path, s.eof, s.err
}

// clientConn wraps an rpcConn with its per-connection download sink table.
type clientConn struct {
	rpc         *rpcConn
	downloadsMu sync.Mutex
	downloads   map[uint64]*downloadSink
}

func newClientConn(
	netConn net.Conn,
	onRequest func(ctx context.Context, method string, args map[string]any) (any, error),
	onEvent func(ctx context.Context, obj map[string]any),
) *clientConn {
	cc := &clientConn{
		downloads: make(map[uint64]*downloadSink),
	}
	rpc := newRPCConn(netConn, onRequest, onEvent)
	rpc.onBinary = cc.onBinary
	rpc.onClose = cc.onClose
	cc.rpc = rpc
	return cc
}

func (cc *clientConn) onBinary(streamID uint64, flags byte, data []byte) {
	cc.downloadsMu.Lock()
	sink := cc.downloads[streamID]
	cc.downloadsMu.Unlock()
	if sink != nil {
		sink.handleFrame(flags, data)
	}
}

func (cc *clientConn) onClose() {
	cc.downloadsMu.Lock()
	pending := cc.downloads
	cc.downloads = make(map[uint64]*downloadSink)
	cc.downloadsMu.Unlock()
	for _, sink := range pending {
		sink.abort(ErrClosed)
	}
}

func (cc *clientConn) registerDownload(streamID uint64, sink *downloadSink) {
	cc.downloadsMu.Lock()
	cc.downloads[streamID] = sink
	cc.downloadsMu.Unlock()
}

func (cc *clientConn) unregisterDownload(streamID uint64) {
	cc.downloadsMu.Lock()
	delete(cc.downloads, streamID)
	cc.downloadsMu.Unlock()
}

// Client speaks the mailbox proxy Unix socket JSON-RPC protocol to a Server.
type Client struct {
	socketPath     string
	requestTimeout time.Duration
	reconnect      bool

	mu            sync.Mutex
	name          string
	selfAddress   string
	conn          *clientConn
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

func (c *Client) ensureConnected(ctx context.Context) (*clientConn, error) {
	c.mu.Lock()
	if c.conn != nil && !c.conn.rpc.isClosed() {
		conn := c.conn
		c.mu.Unlock()
		return conn, nil
	}
	c.mu.Unlock()

	c.connectMu.Lock()
	defer c.connectMu.Unlock()

	c.mu.Lock()
	if c.conn != nil && !c.conn.rpc.isClosed() {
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
	conn := newClientConn(netConn, c.handleReverse, c.onEvent)
	closedCh := make(chan struct{})

	c.mu.Lock()
	c.conn = conn
	c.closedCh = closedCh
	needInfo := c.selfAddress == ""
	c.mu.Unlock()

	go func() {
		conn.rpc.run()
		close(closedCh)
	}()

	if needInfo {
		infoCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
		defer cancel()
		if res, err := conn.rpc.call(infoCtx, "info", nil); err == nil {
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
				conn.rpc.close()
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
	return conn.rpc.call(callCtx, method, args)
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
	res, err := conn.rpc.call(callCtx, "catch_up", map[string]any{
		"has_known":   hasKnown,
		"has_unknown": hasUnknown,
	})
	if err != nil {
		return 0, err
	}
	if err := conn.rpc.drainEvents(ctx); err != nil {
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

func (c *Client) uploadAttachments(ctx context.Context, conn *clientConn, atts []jmap.OutboundAttachment) ([]map[string]any, []uint64, error) {
	if len(atts) == 0 {
		return []map[string]any{}, nil, nil
	}
	out := make([]map[string]any, 0, len(atts))
	opened := make([]uint64, 0, len(atts))
	abortAll := func() {
		for _, sid := range opened {
			_ = conn.rpc.writeBinaryFrame(sid, binFlagAbort, nil)
		}
	}
	for _, att := range atts {
		// Verify local file is readable before asking the server to allocate a temp file.
		if _, err := os.Stat(att.Path); err != nil {
			abortAll()
			return nil, nil, err
		}
		callCtx, cancel := context.WithTimeout(ctx, c.requestTimeout)
		res, err := conn.rpc.call(callCtx, "begin_upload", map[string]any{
			"filename":     att.Filename,
			"content_type": att.ContentType,
		})
		cancel()
		if err != nil {
			abortAll()
			return nil, nil, err
		}
		m, _ := res.(map[string]any)
		sid, ok := uint64Arg(m, "stream_id")
		if !ok || sid == 0 {
			abortAll()
			return nil, nil, errors.New("mailbox proxy begin_upload returned invalid stream_id")
		}
		opened = append(opened, sid)
		if _, err := conn.rpc.streamFile(sid, att.Path); err != nil {
			abortAll()
			return nil, nil, err
		}
		out = append(out, map[string]any{
			"stream_id":    sid,
			"filename":     att.Filename,
			"content_type": att.ContentType,
		})
	}
	return out, opened, nil
}

// SendReply sends a reply via the proxy server, streaming attachments in binary chunks.
func (c *Client) SendReply(ctx context.Context, reply jmap.OutboundReply) (*string, error) {
	conn, err := c.ensureConnected(ctx)
	if err != nil {
		return nil, err
	}
	atts, opened, err := c.uploadAttachments(ctx, conn, reply.Attachments)
	if err != nil {
		return nil, err
	}
	callCtx, cancel := context.WithTimeout(ctx, c.requestTimeout)
	defer cancel()
	res, err := conn.rpc.call(callCtx, "send_reply", map[string]any{
		"thread_id":   reply.ThreadID,
		"in_reply_to": reply.InReplyTo,
		"text":        reply.Text,
		"html":        reply.HTML,
		"subject":     reply.Subject,
		"recipient":   reply.Recipient,
		"attachments": atts,
	})
	if err != nil {
		for _, sid := range opened {
			_ = conn.rpc.writeBinaryFrame(sid, binFlagAbort, nil)
		}
		return nil, err
	}
	m, _ := res.(map[string]any)
	return optionalStringArg(m, "message_id"), nil
}

// SendNewThread sends a new email thread via the proxy server, streaming attachments in binary chunks.
func (c *Client) SendNewThread(ctx context.Context, msg jmap.OutboundMessage) (jmap.OutboundSent, error) {
	conn, err := c.ensureConnected(ctx)
	if err != nil {
		return jmap.OutboundSent{}, err
	}
	atts, opened, err := c.uploadAttachments(ctx, conn, msg.Attachments)
	if err != nil {
		return jmap.OutboundSent{}, err
	}
	callCtx, cancel := context.WithTimeout(ctx, c.requestTimeout)
	defer cancel()
	res, err := conn.rpc.call(callCtx, "send_new_thread", map[string]any{
		"recipient":   msg.Recipient,
		"subject":     msg.Subject,
		"text":        msg.Text,
		"html":        msg.HTML,
		"attachments": atts,
	})
	if err != nil {
		for _, sid := range opened {
			_ = conn.rpc.writeBinaryFrame(sid, binFlagAbort, nil)
		}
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

// DownloadAttachment streams an attachment into a unique exclusive file in destDir via the proxy server.
func (c *Client) DownloadAttachment(ctx context.Context, msg jmap.InboundMessage, att jmap.InboundAttachment, destDir string) (string, error) {
	conn, err := c.ensureConnected(ctx)
	if err != nil {
		return "", err
	}
	filename := att.Filename
	if filename == "" {
		filename = "attachment"
	}
	streamID := conn.rpc.allocStreamID()
	sink := &downloadSink{
		destDir:      destDir,
		filename:     filename,
		attachmentID: att.AttachmentID,
	}
	conn.registerDownload(streamID, sink)
	defer conn.unregisterDownload(streamID)

	callCtx, cancel := context.WithTimeout(ctx, c.requestTimeout)
	defer cancel()
	res, err := conn.rpc.call(callCtx, "download_attachment", map[string]any{
		"message":    msg,
		"attachment": att,
		"stream_id":  streamID,
	})
	if err != nil {
		sink.abort(err)
		return "", err
	}
	m, _ := res.(map[string]any)
	if m == nil || m["path"] == nil {
		sink.abort(errors.New("no attachment returned"))
		return "", nil
	}
	savedPath, eof, sinkErr := sink.result()
	if sinkErr != nil {
		return "", sinkErr
	}
	if !eof || savedPath == "" {
		sink.abort(errors.New("incomplete attachment stream"))
		return "", errors.New("mailbox proxy returned incomplete attachment stream")
	}
	return savedPath, nil
}

func openFileUnique(filename, attachmentID, destDir string) (*os.File, string, error) {
	safe := jmap.SanitizeFilename(filename)
	candidate := filepath.Join(destDir, safe)
	if f, err := os.OpenFile(candidate, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600); err == nil {
		return f, candidate, nil
	} else if !errors.Is(err, os.ErrExist) {
		return nil, "", err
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
		if f, err := os.OpenFile(trial, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600); err == nil {
			return f, trial, nil
		} else if !errors.Is(err, os.ErrExist) {
			return nil, "", err
		}
	}
	return nil, "", fmt.Errorf("could not allocate unique attachment path for %q in %s", safe, destDir)
}

// Close stops any active subscription and closes the Unix socket connection.
func (c *Client) Close() error {
	c.mu.Lock()
	c.stopping = true
	conn := c.conn
	c.conn = nil
	c.mu.Unlock()
	if conn != nil && !conn.rpc.isClosed() {
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		_, _ = conn.rpc.call(ctx, "stop", nil)
		cancel()
		conn.rpc.close()
	}
	return nil
}
