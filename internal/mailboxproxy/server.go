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
	"sort"
	"sync"
	"time"

	"github.com/danielwijaya93/quartz/internal/jmap"
	"github.com/danielwijaya93/quartz/internal/sudo"
)

// Adapter is the mailbox transport interface served by Server.
// *jmap.Client implements this interface directly.
type Adapter interface {
	Name() string
	SelfAddress() string
	SetKnownCheck(fn func(string) bool)
	SetUnknownFilter(fn func([]string) []string)
	DiscoverSession(ctx context.Context) (*jmap.Session, error)
	CatchUp(ctx context.Context, onMessage jmap.MessageHandler) (int, error)
	Start(ctx context.Context, onMessage jmap.MessageHandler) error
	SendReply(ctx context.Context, reply jmap.OutboundReply) (*string, error)
	SendNewThread(ctx context.Context, msg jmap.OutboundMessage) (jmap.OutboundSent, error)
	SetKeywords(ctx context.Context, messageID string, keywords map[string]*bool) error
	MarkProcessed(ctx context.Context, msg jmap.InboundMessage) error
	DownloadAttachment(ctx context.Context, msg jmap.InboundMessage, att jmap.InboundAttachment, destDir string) (string, error)
	Close() error
}

type filterPair struct {
	known   func(string) bool
	unknown func([]string) []string
}

// Server serves one Adapter over a Unix domain socket speaking length-prefixed JSON-RPC.
type Server struct {
	adapter     Adapter
	socketPath  string
	allowedUIDs map[int]bool // nil means allow all (only when explicitly disabled)
	allowedList []int        // sorted snapshot of allowedUIDs for rejection logging

	mu                 sync.Mutex
	listener           net.Listener
	socketActivated    bool
	connections        map[*rpcConn]bool
	opMu               sync.Mutex
	startMu            sync.Mutex
	catchUpActive      bool
	activeStartConn    *rpcConn
	activeStartCancel  context.CancelFunc
	activeStartDone    chan struct{}
	activeStartFilters filterPair
	closed             bool
	wg                 sync.WaitGroup
}

// NewServer constructs a Server listening at socketPath.
// If allowedUIDs is non-nil, every accepted connection must match one of the listed UIDs via SO_PEERCRED.
func NewServer(adapter Adapter, socketPath string, allowedUIDs []int) *Server {
	var allowed map[int]bool
	var allowedList []int
	if allowedUIDs != nil {
		allowed = make(map[int]bool, len(allowedUIDs))
		for _, u := range allowedUIDs {
			if !allowed[u] {
				allowed[u] = true
				allowedList = append(allowedList, u)
			}
		}
		sort.Ints(allowedList)
	}
	return &Server{
		adapter:     adapter,
		socketPath:  socketPath,
		allowedUIDs: allowed,
		allowedList: allowedList,
		connections: make(map[*rpcConn]bool),
	}
}

// Start reuses a systemd-activated socket when LISTEN_PID/LISTEN_FDS are set,
// or otherwise creates the parent directory, removes any stale socket, binds,
// chmods 0666, and begins accepting.
func (s *Server) Start() error {
	sdListeners, activated, err := sudo.SystemdListeners()
	if err != nil {
		return err
	}
	var ln net.Listener
	if activated {
		names := make([]string, 0, len(sdListeners))
		for name := range sdListeners {
			names = append(names, name)
		}
		sort.Strings(names)
		for i, name := range names {
			if i == 0 {
				ln = sdListeners[name]
			} else {
				_ = sdListeners[name].Close()
			}
		}
		if ln == nil {
			return errors.New("systemd activation provided no listener for mailbox proxy")
		}
	} else {
		if err := os.MkdirAll(filepath.Dir(s.socketPath), 0o755); err != nil {
			return err
		}
		_ = os.Remove(s.socketPath)
		ln, err = net.Listen("unix", s.socketPath)
		if err != nil {
			return err
		}
		if err := os.Chmod(s.socketPath, 0o666); err != nil { // peer UID is checked via SO_PEERCRED on every accept
			_ = ln.Close()
			return err
		}
	}

	s.mu.Lock()
	s.listener = ln
	s.socketActivated = activated
	s.mu.Unlock()

	s.wg.Add(1)
	go s.acceptLoop(ln)
	return nil
}

func (s *Server) acceptLoop(ln net.Listener) {
	defer s.wg.Done()
	for {
		conn, err := ln.Accept()
		if err != nil {
			if errors.Is(err, net.ErrClosed) {
				return
			}
			s.mu.Lock()
			closed := s.closed
			s.mu.Unlock()
			if closed {
				return
			}
			continue
		}
		uid, err := PeerUID(conn)
		if err != nil || !s.closeAllowed(uid) {
			log.Printf("mailbox proxy rejected peer uid=%d err=%v (allowed=%v)", uid, err, s.allowedList)
			_ = conn.Close()
			continue
		}
		s.wg.Add(1)
		go func(c net.Conn) {
			defer s.wg.Done()
			s.handleClient(c)
		}(conn)
	}
}

func (s *Server) closeAllowed(uid int) bool {
	if s.allowedUIDs == nil {
		return true
	}
	return s.allowedUIDs[uid]
}

func (s *Server) installFilterBridges(conn *rpcConn, hasKnown, hasUnknown bool) filterPair {
	var fp filterPair
	if hasKnown {
		fp.known = func(mid string) bool {
			ctx, cancel := context.WithTimeout(conn.baseCtx, 30*time.Second)
			defer cancel()
			res, err := conn.call(ctx, "filter_known", map[string]any{"id": mid})
			if err != nil {
				return false
			}
			b, _ := res.(bool)
			return b
		}
	}
	if hasUnknown {
		fp.unknown = func(ids []string) []string {
			ctx, cancel := context.WithTimeout(conn.baseCtx, 30*time.Second)
			defer cancel()
			res, err := conn.call(ctx, "filter_unknown", map[string]any{"ids": ids})
			if err != nil {
				log.Printf("mailbox proxy filter_unknown failed, failing open: %v", err)
				return ids
			}
			arr, ok := res.([]any)
			if !ok {
				log.Printf("mailbox proxy filter_unknown returned unexpected type %T, failing open", res)
				return ids
			}
			out := make([]string, 0, len(arr))
			for _, item := range arr {
				out = append(out, fmt.Sprint(item))
			}
			return out
		}
	}
	s.adapter.SetKnownCheck(fp.known)
	s.adapter.SetUnknownFilter(fp.unknown)
	return fp
}

func (s *Server) restoreFilterBridges(fp filterPair) {
	s.adapter.SetKnownCheck(fp.known)
	s.adapter.SetUnknownFilter(fp.unknown)
}

func (s *Server) handleClient(netConn net.Conn) {
	var (
		stateMu     sync.Mutex
		startCancel context.CancelFunc
		startDone   chan struct{}
	)

	var conn *rpcConn
	pushHandler := func(_ context.Context, msg jmap.InboundMessage) error {
		return conn.sendEvent(map[string]any{
			"event":   "message",
			"message": msg,
		})
	}

	dispatch := func(ctx context.Context, method string, args map[string]any) (any, error) {
		switch method {
		case "info":
			return map[string]any{
				"name":         s.adapter.Name(),
				"self_address": s.adapter.SelfAddress(),
			}, nil

		case "discover_session":
			sess, err := s.adapter.DiscoverSession(ctx)
			if err != nil {
				return nil, err
			}
			return sessionToMap(sess), nil

		case "catch_up":
			s.opMu.Lock()
			defer s.opMu.Unlock()
			s.mu.Lock()
			s.catchUpActive = true
			s.installFilterBridges(conn, boolArg(args, "has_known"), boolArg(args, "has_unknown"))
			s.mu.Unlock()
			defer func() {
				s.mu.Lock()
				s.catchUpActive = false
				s.restoreFilterBridges(s.activeStartFilters)
				s.mu.Unlock()
			}()
			count, err := s.adapter.CatchUp(ctx, pushHandler)
			if err != nil {
				return nil, err
			}
			return map[string]any{"count": count}, nil

		case "start":
			s.startMu.Lock()
			defer s.startMu.Unlock()

			stateMu.Lock()
			if startCancel != nil {
				select {
				case <-startDone:
					startCancel = nil
					startDone = nil
				default:
					stateMu.Unlock()
					return nil, errors.New("RuntimeError: mailbox proxy start already active on this connection")
				}
			}
			stateMu.Unlock()

			s.mu.Lock()
			prevCancel := s.activeStartCancel
			prevDone := s.activeStartDone
			s.mu.Unlock()
			if prevCancel != nil {
				prevCancel()
				if prevDone != nil {
					<-prevDone
				}
			}

			runCtx, cancel := context.WithCancel(conn.baseCtx)
			done := make(chan struct{})

			s.opMu.Lock()
			s.mu.Lock()
			fp := s.installFilterBridges(conn, boolArg(args, "has_known"), boolArg(args, "has_unknown"))
			s.activeStartConn = conn
			s.activeStartCancel = cancel
			s.activeStartDone = done
			s.activeStartFilters = fp
			s.mu.Unlock()
			s.opMu.Unlock()

			stateMu.Lock()
			startCancel = cancel
			startDone = done
			stateMu.Unlock()

			s.wg.Add(1)
			go func() {
				defer s.wg.Done()
				defer func() {
					cancel()
					s.mu.Lock()
					if s.activeStartDone == done {
						s.activeStartConn = nil
						s.activeStartCancel = nil
						s.activeStartDone = nil
						s.activeStartFilters = filterPair{}
						if !s.catchUpActive {
							s.restoreFilterBridges(filterPair{})
						}
					}
					s.mu.Unlock()
					stateMu.Lock()
					if startDone == done {
						startCancel = nil
						startDone = nil
					}
					stateMu.Unlock()
					close(done)
				}()

				err := s.adapter.Start(runCtx, pushHandler)
				if err != nil && !errors.Is(err, context.Canceled) {
					log.Printf("mailbox proxy adapter start ended with error: %v", err)
					_ = conn.sendEvent(map[string]any{
						"event": "closed",
						"error": err.Error(),
					})
					return
				}
				if runCtx.Err() == nil {
					_ = conn.sendEvent(map[string]any{"event": "closed"})
				}
			}()
			return map[string]any{"started": true}, nil

		case "stop":
			// Client disconnect: cancel only this connection's subscription.
			// Never close the shared adapter here.
			stateMu.Lock()
			cancel := startCancel
			done := startDone
			stateMu.Unlock()
			if cancel != nil {
				cancel()
				if done != nil {
					<-done
				}
			}
			return map[string]any{"stopped": true}, nil

		case "send_reply":
			td, err := os.MkdirTemp("", "quartz-proxy-*")
			if err != nil {
				return nil, err
			}
			defer os.RemoveAll(td)
			atts, err := materializeAttachments(args["attachments"], td)
			if err != nil {
				return nil, err
			}
			reply := jmap.OutboundReply{
				ThreadID:    stringArg(args, "thread_id"),
				InReplyTo:   optionalStringArg(args, "in_reply_to"),
				Text:        stringArg(args, "text"),
				HTML:        optionalStringArg(args, "html"),
				Attachments: atts,
				Subject:     optionalStringArg(args, "subject"),
				Recipient:   optionalStringArg(args, "recipient"),
			}
			msgID, err := s.adapter.SendReply(ctx, reply)
			if err != nil {
				return nil, err
			}
			return map[string]any{"message_id": msgID}, nil

		case "send_new_thread":
			td, err := os.MkdirTemp("", "quartz-proxy-*")
			if err != nil {
				return nil, err
			}
			defer os.RemoveAll(td)
			atts, err := materializeAttachments(args["attachments"], td)
			if err != nil {
				return nil, err
			}
			msg := jmap.OutboundMessage{
				Recipient:   stringArg(args, "recipient"),
				Subject:     stringArg(args, "subject"),
				Text:        stringArg(args, "text"),
				HTML:        optionalStringArg(args, "html"),
				Attachments: atts,
			}
			sent, err := s.adapter.SendNewThread(ctx, msg)
			if err != nil {
				return nil, err
			}
			return map[string]any{"thread_id": sent.ThreadID, "message_id": sent.MessageID}, nil

		case "mark_processed":
			msg := inboundFromMap(mapArg(args, "message"))
			if err := s.adapter.MarkProcessed(ctx, msg); err != nil {
				return nil, err
			}
			return map[string]any{"ok": true}, nil

		case "set_keywords":
			kwRaw := mapArg(args, "keywords")
			kw := make(map[string]*bool, len(kwRaw))
			for k, v := range kwRaw {
				if v == nil {
					kw[k] = nil
				} else if b, ok := v.(bool); ok {
					bc := b
					kw[k] = &bc
				}
			}
			if err := s.adapter.SetKeywords(ctx, stringArg(args, "message_id"), kw); err != nil {
				return nil, err
			}
			return map[string]any{"ok": true}, nil

		case "download_attachment":
			msg := inboundFromMap(mapArg(args, "message"))
			attMap := mapArg(args, "attachment")
			filename := stringArg(attMap, "filename")
			if filename == "" {
				filename = "attachment"
			}
			contentType := stringArg(attMap, "content_type")
			if contentType == "" {
				contentType = "application/octet-stream"
			}
			att := jmap.InboundAttachment{
				AttachmentID: stringArg(attMap, "attachment_id"),
				Filename:     filename,
				ContentType:  contentType,
				Size:         optionalInt64Arg(attMap, "size"),
			}
			td, err := os.MkdirTemp("", "quartz-proxy-dl-*")
			if err != nil {
				return nil, err
			}
			defer os.RemoveAll(td)
			savedPath, err := s.adapter.DownloadAttachment(ctx, msg, att, td)
			if err != nil {
				return nil, err
			}
			if savedPath == "" {
				return map[string]any{"path": nil}, nil
			}
			data, err := os.ReadFile(savedPath)
			if err != nil {
				return nil, err
			}
			return map[string]any{
				"path":         att.Filename,
				"filename":     att.Filename,
				"content_type": att.ContentType,
				"data_b64":     base64.StdEncoding.EncodeToString(data),
			}, nil

		default:
			return nil, fmt.Errorf("RuntimeError: unknown mailbox proxy method: %s", method)
		}
	}

	conn = newRPCConn(netConn, dispatch, nil)
	s.mu.Lock()
	s.connections[conn] = true
	s.mu.Unlock()

	defer func() {
		s.mu.Lock()
		delete(s.connections, conn)
		s.mu.Unlock()
		stateMu.Lock()
		cancel := startCancel
		done := startDone
		stateMu.Unlock()
		if cancel != nil {
			cancel()
			if done != nil {
				<-done
			}
		}
		conn.close()
	}()

	conn.run()
}

// Close closes all connections, stops accepting, closes the adapter, and removes the socket.
func (s *Server) Close() error {
	s.mu.Lock()
	if s.closed {
		s.mu.Unlock()
		return nil
	}
	s.closed = true
	ln := s.listener
	s.listener = nil
	conns := make([]*rpcConn, 0, len(s.connections))
	for c := range s.connections {
		conns = append(conns, c)
	}
	s.mu.Unlock()

	for _, c := range conns {
		c.close()
	}
	if ln != nil {
		_ = ln.Close()
	}
	if s.adapter != nil {
		_ = s.adapter.Close()
	}
	s.wg.Wait()
	if !s.socketActivated {
		_ = os.Remove(s.socketPath)
	}
	return nil
}

// Serialization helpers matching Python mailbox_proxy.py exactly.

func sessionToMap(sess *jmap.Session) map[string]any {
	caps := sess.Capabilities
	if caps == nil {
		caps = []string{}
	}
	sortedCaps := append([]string(nil), caps...)
	sort.Strings(sortedCaps)

	junk := sess.JunkMailboxIDs
	if junk == nil {
		junk = []string{}
	}
	sortedJunk := append([]string(nil), junk...)
	sort.Strings(sortedJunk)

	mb := sess.MailboxesByRole
	if mb == nil {
		mb = map[string]string{}
	}
	return map[string]any{
		"account_id":        sess.AccountID,
		"api_url":           sess.APIURL,
		"upload_url":        sess.UploadURL,
		"download_url":      sess.DownloadURL,
		"event_source_url":  sess.EventSourceURL,
		"capabilities":      sortedCaps,
		"mailboxes_by_role": mb,
		"junk_mailbox_ids":  sortedJunk,
		"identity_id":       sess.IdentityID,
		"identity_email":    sess.IdentityEmail,
	}
}

func sessionFromMap(data map[string]any) *jmap.Session {
	caps := stringSliceArg(data, "capabilities")
	if caps == nil {
		caps = []string{}
	}
	junk := stringSliceArg(data, "junk_mailbox_ids")
	if junk == nil {
		junk = []string{}
	}
	mb := make(map[string]string)
	for k, v := range mapArg(data, "mailboxes_by_role") {
		mb[k] = fmt.Sprint(v)
	}
	return &jmap.Session{
		AccountID:       stringArg(data, "account_id"),
		APIURL:          stringArg(data, "api_url"),
		UploadURL:       stringArg(data, "upload_url"),
		DownloadURL:     stringArg(data, "download_url"),
		EventSourceURL:  stringArg(data, "event_source_url"),
		Capabilities:    caps,
		MailboxesByRole: mb,
		JunkMailboxIDs:  junk,
		IdentityID:      optionalStringArg(data, "identity_id"),
		IdentityEmail:   optionalStringArg(data, "identity_email"),
	}
}

func inboundFromMap(data map[string]any) jmap.InboundMessage {
	labels := stringSliceArg(data, "labels")
	if labels == nil {
		labels = []string{}
	}
	headers := make(map[string]string)
	for k, v := range mapArg(data, "headers") {
		headers[k] = fmt.Sprint(v)
	}
	atts := make([]jmap.InboundAttachment, 0)
	if rawAtts, ok := data["attachments"].([]any); ok {
		for _, item := range rawAtts {
			m, ok := item.(map[string]any)
			if !ok {
				continue
			}
			ct := stringArg(m, "content_type")
			if ct == "" {
				ct = "application/octet-stream"
			}
			atts = append(atts, jmap.InboundAttachment{
				AttachmentID: stringArg(m, "attachment_id"),
				Filename:     stringArg(m, "filename"),
				ContentType:  ct,
				Size:         optionalInt64Arg(m, "size"),
			})
		}
	}
	return jmap.InboundMessage{
		Channel:         stringArg(data, "channel"),
		ThreadID:        stringArg(data, "thread_id"),
		MessageID:       stringArg(data, "message_id"),
		Sender:          stringArg(data, "sender"),
		SenderName:      optionalStringArg(data, "sender_name"),
		Subject:         stringArg(data, "subject"),
		Text:            stringArg(data, "text"),
		RawText:         stringArg(data, "raw_text"),
		Timestamp:       stringArg(data, "timestamp"),
		Labels:          labels,
		Headers:         headers,
		Attachments:     atts,
		IsAuthenticated: boolArg(data, "is_authenticated"),
		IsSpam:          boolArg(data, "is_spam"),
	}
}

func materializeAttachments(raw any, tmpdir string) ([]jmap.OutboundAttachment, error) {
	items, ok := raw.([]any)
	if !ok {
		return nil, nil
	}
	out := make([]jmap.OutboundAttachment, 0, len(items))
	for idx, entry := range items {
		m, ok := entry.(map[string]any)
		if !ok {
			continue
		}
		filename := stringArg(m, "filename")
		if filename == "" {
			filename = fmt.Sprintf("attachment-%d", idx)
		}
		safe := filepath.Base(filename)
		if safe == "" || safe == "." || safe == ".." {
			safe = fmt.Sprintf("attachment-%d", idx)
		}
		data, err := base64.StdEncoding.DecodeString(stringArg(m, "data_b64"))
		if err != nil {
			return nil, fmt.Errorf("invalid base64 attachment %q: %w", filename, err)
		}
		path := filepath.Join(tmpdir, fmt.Sprintf("%d-%s", idx, safe))
		if err := os.WriteFile(path, data, 0o600); err != nil {
			return nil, err
		}
		ct := stringArg(m, "content_type")
		if ct == "" {
			ct = "application/octet-stream"
		}
		out = append(out, jmap.OutboundAttachment{
			Path:        path,
			Filename:    filename,
			ContentType: ct,
		})
	}
	return out, nil
}

func stringArg(m map[string]any, key string) string {
	if m == nil {
		return ""
	}
	v, ok := m[key]
	if !ok || v == nil {
		return ""
	}
	if s, ok := v.(string); ok {
		return s
	}
	return fmt.Sprint(v)
}

func optionalStringArg(m map[string]any, key string) *string {
	if m == nil {
		return nil
	}
	v, ok := m[key]
	if !ok || v == nil {
		return nil
	}
	s := fmt.Sprint(v)
	return &s
}

func optionalInt64Arg(m map[string]any, key string) *int64 {
	if m == nil {
		return nil
	}
	v, ok := m[key]
	if !ok || v == nil {
		return nil
	}
	switch x := v.(type) {
	case float64:
		n := int64(x)
		return &n
	case int64:
		n := x
		return &n
	case int:
		n := int64(x)
		return &n
	default:
		return nil
	}
}

func boolArg(m map[string]any, key string) bool {
	if m == nil {
		return false
	}
	b, _ := m[key].(bool)
	return b
}

func mapArg(m map[string]any, key string) map[string]any {
	if m == nil {
		return nil
	}
	sub, _ := m[key].(map[string]any)
	return sub
}

func stringSliceArg(m map[string]any, key string) []string {
	if m == nil {
		return nil
	}
	raw, ok := m[key].([]any)
	if !ok {
		return nil
	}
	out := make([]string, 0, len(raw))
	for _, item := range raw {
		out = append(out, fmt.Sprint(item))
	}
	return out
}
