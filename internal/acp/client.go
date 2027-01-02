package acp

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"os/exec"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

const (
	// maxReadLineBytes is the 16 MiB per-line framing limit matching Python's _READ_LIMIT_BYTES.
	maxReadLineBytes = 16 * 1024 * 1024
	// maxStderrTailBytes is the 64 KiB rolling stderr capture buffer.
	maxStderrTailBytes = 64 * 1024
	// stderrTailDisplayBytes caps StderrTail() output.
	stderrTailDisplayBytes = 4000
	// maxPendingUpdatesPerSession bounds buffered session/update events per session.
	maxPendingUpdatesPerSession = 512
	// promptUpdateDrainGrace bounds how long Prompt waits for already-enqueued
	// notifications to finish running on the async update worker before returning.
	promptUpdateDrainGrace = 250 * time.Millisecond
	defaultCancelGrace     = 3 * time.Second
)

// tailRing is a fixed-capacity ring buffer with zero allocations after init.
type tailRing struct {
	buf  []byte
	pos  int
	full bool
}

func newTailRing(capacity int) tailRing {
	if capacity <= 0 {
		return tailRing{}
	}
	return tailRing{buf: make([]byte, capacity)}
}

func (r *tailRing) write(p []byte) {
	cap := len(r.buf)
	if cap == 0 || len(p) == 0 {
		return
	}
	if len(p) >= cap {
		copy(r.buf, p[len(p)-cap:])
		r.pos = 0
		r.full = true
		return
	}
	n := copy(r.buf[r.pos:], p)
	if n < len(p) {
		r.full = true
		r.pos = copy(r.buf, p[n:])
		return
	}
	r.pos += n
	if r.pos == cap {
		r.pos = 0
		r.full = true
	}
}

func (r *tailRing) tailString(maxBytes int) string {
	cap := len(r.buf)
	if cap == 0 || maxBytes <= 0 {
		return ""
	}
	total := r.pos
	if r.full {
		total = cap
	}
	if total == 0 {
		return ""
	}
	want := min(total, maxBytes)
	if !r.full {
		return string(r.buf[r.pos-want : r.pos])
	}
	start := (r.pos - want + cap) % cap
	if start < r.pos {
		return string(r.buf[start:r.pos])
	}
	out := make([]byte, want)
	n := copy(out, r.buf[start:])
	copy(out[n:], r.buf[:r.pos])
	return string(out)
}

type updateEvent struct {
	sessionID string
	update    map[string]any
	seq       uint64
}

type updateWaiter struct {
	seq uint64
	ch  chan struct{}
}

type sessionUpdateQueue struct {
	items           []updateEvent
	running         bool
	lastEnqueuedSeq uint64
	doneSeq         uint64
	waiters         []updateWaiter
}

// SessionUpdateSink receives parsed session/update notifications.
type SessionUpdateSink func(sessionID string, update map[string]any)

// PermissionHandler decides how to reply to a session/request_permission reverse request.
type PermissionHandler func(req PermissionRequest) PermissionDecision

// ClientOption configures a Client.
type ClientOption func(*Client)

// WithCwd sets the working directory for the ACP subprocess.
func WithCwd(cwd string) ClientOption {
	return func(c *Client) { c.cwd = cwd }
}

// WithOnUpdate sets the session/update notification callback.
func WithOnUpdate(sink SessionUpdateSink) ClientOption {
	return func(c *Client) { c.onUpdate = sink }
}

// WithPermissionHandler sets the handler for session/request_permission reverse requests.
func WithPermissionHandler(h PermissionHandler) ClientOption {
	return func(c *Client) { c.permissionHandler = h }
}

// WithCancelGrace sets how long Prompt waits for the agent to finish after sending session/cancel.
func WithCancelGrace(d time.Duration) ClientOption {
	return func(c *Client) {
		if d > 0 {
			c.cancelGrace = d
		}
	}
}

type rpcResponse struct {
	result map[string]any
	err    error
}

type pendingPerm struct {
	rawID any
}

// Client owns a single ACP agent subprocess over stdio newline-delimited JSON-RPC.
type Client struct {
	argv              []string
	cwd               string
	onUpdate          SessionUpdateSink
	permissionHandler PermissionHandler
	cancelGrace       time.Duration

	startMu sync.Mutex
	writeMu sync.Mutex

	mu                     sync.Mutex
	cmd                    *exec.Cmd
	stdin                  io.WriteCloser
	stdout                 io.ReadCloser
	stderr                 io.ReadCloser
	alive                  bool
	readerDone             chan struct{}
	stderrDone             chan struct{}
	waitDone               chan struct{}
	pending                map[string]chan rpcResponse
	pendingPermissions     map[string]map[string]pendingPerm
	cancelTimedOutSessions map[string]bool
	initResult             *InitializeResult
	closed                 bool

	stderrMu   sync.Mutex
	stderrRing tailRing

	updateMu      sync.Mutex
	updateQueues  map[string]*sessionUpdateQueue
	nextUpdateSeq uint64
	updatesClosed bool
	updateWG      sync.WaitGroup

	nextID atomic.Int64
	wg     sync.WaitGroup
}

// NewClient constructs a Client for the given command argv. Call Start to spawn the subprocess.
func NewClient(argv []string, opts ...ClientOption) *Client {
	cp := make([]string, len(argv))
	copy(cp, argv)
	c := &Client{
		argv:                   cp,
		cancelGrace:            defaultCancelGrace,
		pending:                make(map[string]chan rpcResponse),
		pendingPermissions:     make(map[string]map[string]pendingPerm),
		cancelTimedOutSessions: make(map[string]bool),
		stderrRing:             newTailRing(maxStderrTailBytes),
		updateQueues:           make(map[string]*sessionUpdateQueue),
	}
	for _, opt := range opts {
		if opt != nil {
			opt(c)
		}
	}
	return c
}

// IsAlive reports whether the agent subprocess and reader loop are currently running.
func (c *Client) IsAlive() bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.alive
}

// InitializeResult returns the cached handshake result, or nil if Initialize has not completed.
func (c *Client) InitializeResult() *InitializeResult {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.initResult == nil {
		return nil
	}
	cp := *c.initResult
	return &cp
}

// StderrTail returns the trailing captured stderr output (up to 4000 bytes).
func (c *Client) StderrTail() string {
	c.stderrMu.Lock()
	defer c.stderrMu.Unlock()
	return c.stderrRing.tailString(stderrTailDisplayBytes)
}

// Start spawns the ACP agent subprocess and starts the stdout/stderr reader goroutines.
func (c *Client) Start(ctx context.Context) error {
	c.startMu.Lock()
	defer c.startMu.Unlock()

	c.mu.Lock()
	if c.alive {
		c.mu.Unlock()
		return nil
	}
	if c.closed {
		c.mu.Unlock()
		return &ClientError{Message: "ACP client is closed"}
	}
	c.mu.Unlock()

	if len(c.argv) == 0 {
		return &ClientError{Message: "ACP client argv is empty"}
	}
	if err := ctx.Err(); err != nil {
		return err
	}

	cmd := exec.Command(c.argv[0], c.argv[1:]...)
	if c.cwd != "" {
		cmd.Dir = c.cwd
	}
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}

	stdin, err := cmd.StdinPipe()
	if err != nil {
		return fmt.Errorf("acp stdin pipe: %w", err)
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		_ = stdin.Close()
		return fmt.Errorf("acp stdout pipe: %w", err)
	}
	stderr, err := cmd.StderrPipe()
	if err != nil {
		_ = stdin.Close()
		_ = stdout.Close()
		return fmt.Errorf("acp stderr pipe: %w", err)
	}

	if err := cmd.Start(); err != nil {
		_ = stdin.Close()
		_ = stdout.Close()
		_ = stderr.Close()
		return err
	}

	readerDone := make(chan struct{})
	stderrDone := make(chan struct{})
	waitDone := make(chan struct{})

	c.mu.Lock()
	c.cmd = cmd
	c.stdin = stdin
	c.stdout = stdout
	c.stderr = stderr
	c.alive = true
	c.readerDone = readerDone
	c.stderrDone = stderrDone
	c.waitDone = waitDone
	c.mu.Unlock()

	go func() {
		defer close(waitDone)
		_ = cmd.Wait()
	}()
	go c.stderrLoop(stderr, stderrDone)
	go c.readLoop(stdout, readerDone, cmd)
	return nil
}

// Close shuts down the subprocess, cancels pending requests and permissions, and waits for exit.
func (c *Client) Close() error {
	c.mu.Lock()
	c.closed = true
	cmd := c.cmd
	stdin := c.stdin
	stdout := c.stdout
	stderr := c.stderr
	c.cmd = nil
	c.stdin = nil
	c.stdout = nil
	c.stderr = nil
	c.alive = false
	readerDone := c.readerDone
	stderrDone := c.stderrDone
	waitDone := c.waitDone
	c.readerDone = nil
	c.stderrDone = nil
	c.waitDone = nil

	pending := c.pending
	c.pending = make(map[string]chan rpcResponse)
	c.pendingPermissions = make(map[string]map[string]pendingPerm)
	c.mu.Unlock()

	for _, ch := range pending {
		select {
		case ch <- rpcResponse{err: &ClientError{Message: "ACP client closed"}}:
		default:
		}
	}

	if stdin != nil {
		_ = stdin.Close()
	}

	if cmd != nil && cmd.Process != nil {
		pgid := cmd.Process.Pid
		_ = syscall.Kill(-pgid, syscall.SIGTERM)

		if waitDone != nil {
			select {
			case <-waitDone:
			case <-time.After(3 * time.Second):
				_ = syscall.Kill(-pgid, syscall.SIGKILL)
				select {
				case <-waitDone:
				case <-time.After(2 * time.Second):
				}
			}
		}
	}

	// Close stdout/stderr pipe read ends if a detached grandchild still holds
	// the write ends open so readerDone/stderrDone cannot hang Close().
	closedPipes := false
	closeStuckPipes := func() {
		if closedPipes {
			return
		}
		closedPipes = true
		if stdout != nil {
			_ = stdout.Close()
		}
		if stderr != nil {
			_ = stderr.Close()
		}
	}
	waitDoneOrClose := func(ch <-chan struct{}, deadline time.Time) {
		if ch == nil {
			return
		}
		if rem := time.Until(deadline); rem > 0 {
			t := time.NewTimer(rem)
			select {
			case <-ch:
				t.Stop()
				return
			case <-t.C:
			}
		} else {
			select {
			case <-ch:
				return
			default:
			}
		}
		closeStuckPipes()
		t := time.NewTimer(500 * time.Millisecond)
		select {
		case <-ch:
			t.Stop()
		case <-t.C:
		}
	}
	pipeDeadline := time.Now().Add(200 * time.Millisecond)
	waitDoneOrClose(readerDone, pipeDeadline)
	waitDoneOrClose(stderrDone, pipeDeadline)
	c.updateMu.Lock()
	c.updatesClosed = true
	c.updateMu.Unlock()
	c.updateWG.Wait()
	c.wg.Wait()
	return nil
}

func (c *Client) appendStderr(p []byte) {
	c.stderrMu.Lock()
	c.stderrRing.write(p)
	c.stderrMu.Unlock()
}

func (c *Client) stderrLoop(r io.Reader, done chan struct{}) {
	defer close(done)
	buf := make([]byte, 8192)
	for {
		n, err := r.Read(buf)
		if n > 0 {
			c.appendStderr(buf[:n])
		}
		if err != nil {
			return
		}
	}
}

func (c *Client) readLoop(r io.Reader, done chan struct{}, cmd *exec.Cmd) {
	var exitErr error
	defer func() {
		if exitErr == nil {
			exitErr = &ClientError{Message: "ACP agent process ended unexpectedly"}
		}
		c.failPending(exitErr)
		c.mu.Lock()
		if c.cmd == cmd {
			c.alive = false
		}
		c.mu.Unlock()
		close(done)
	}()

	sc := bufio.NewScanner(r)
	sc.Buffer(make([]byte, 64*1024), maxReadLineBytes)
	for sc.Scan() {
		line := bytes.TrimSpace(sc.Bytes())
		if len(line) == 0 {
			continue
		}
		var msg map[string]any
		if err := json.Unmarshal(line, &msg); err != nil || msg == nil {
			continue
		}
		c.dispatch(msg)
	}
	if err := sc.Err(); err != nil {
		c.mu.Lock()
		wasClosed := c.closed
		c.mu.Unlock()
		if !wasClosed {
			log.Printf("acp: readLoop scanner error: %v", err)
		}
		exitErr = &ClientError{Message: fmt.Sprintf("ACP reader error: %v", err), Err: err}
	}
}

func (c *Client) failPending(err error) {
	c.mu.Lock()
	pending := c.pending
	c.pending = make(map[string]chan rpcResponse)
	c.pendingPermissions = make(map[string]map[string]pendingPerm)
	c.mu.Unlock()
	for _, ch := range pending {
		select {
		case ch <- rpcResponse{err: err}:
		default:
		}
	}
}

func (c *Client) dispatch(msg map[string]any) {
	methodVal, hasMethod := msg["method"]
	rawID, hasID := msg["id"]
	if hasMethod && methodVal != nil {
		method, _ := methodVal.(string)
		params := asMap(msg["params"])
		if hasID && rawID != nil {
			c.wg.Add(1)
			go func() {
				defer c.wg.Done()
				c.handleReverse(rawID, method, params)
			}()
			return
		}
		c.handleNotification(method, params)
		return
	}

	if !hasID || rawID == nil {
		return
	}
	idKey := idString(rawID)

	c.mu.Lock()
	ch, ok := c.pending[idKey]
	if ok {
		delete(c.pending, idKey)
	}
	c.mu.Unlock()
	if !ok {
		return
	}

	if errMap, isErr := msg["error"].(map[string]any); isErr {
		msgText, _ := errMap["message"].(string)
		if msgText == "" {
			msgText = "ACP agent error"
		}
		var codePtr *int
		if codeFloat, ok := errMap["code"].(float64); ok {
			v := int(codeFloat)
			codePtr = &v
		}
		ch <- rpcResponse{
			err: &ClientError{
				Message: msgText,
				Code:    codePtr,
				Data:    errMap["data"],
			},
		}
		return
	}
	ch <- rpcResponse{result: asMap(msg["result"])}
}

func (c *Client) handleNotification(method string, params map[string]any) {
	if method != "session/update" || c.onUpdate == nil {
		return
	}
	sessionID := asString(params["sessionId"])
	update := asMap(params["update"])
	c.enqueueUpdate(sessionID, update)
}

func (c *Client) enqueueUpdate(sessionID string, update map[string]any) {
	c.updateMu.Lock()
	if c.updatesClosed {
		c.updateMu.Unlock()
		return
	}
	q := c.updateQueues[sessionID]
	if q == nil {
		q = &sessionUpdateQueue{}
		c.updateQueues[sessionID] = q
	}
	c.nextUpdateSeq++
	ev := updateEvent{
		sessionID: sessionID,
		update:    update,
		seq:       c.nextUpdateSeq,
	}
	if len(q.items) >= maxPendingUpdatesPerSession {
		coalesced := false
		if asString(update["sessionUpdate"]) == "tool_call_update" {
			tid := asString(update["toolCallId"])
			if tid == "" {
				tid = asString(update["tool_call_id"])
			}
			if tid != "" {
				for i := len(q.items) - 1; i >= 0; i-- {
					if asString(q.items[i].update["sessionUpdate"]) != "tool_call_update" {
						continue
					}
					existingID := asString(q.items[i].update["toolCallId"])
					if existingID == "" {
						existingID = asString(q.items[i].update["tool_call_id"])
					}
					if existingID == tid {
						q.items[i].update = update
						coalesced = true
						break
					}
				}
			}
		}
		if !coalesced {
			dropIdx := 0
			for i, item := range q.items {
				if asString(item.update["sessionUpdate"]) != "agent_message_chunk" {
					dropIdx = i
					break
				}
			}
			copy(q.items[dropIdx:], q.items[dropIdx+1:])
			q.items[len(q.items)-1] = ev
		}
	} else {
		q.items = append(q.items, ev)
	}
	q.lastEnqueuedSeq = ev.seq
	if !q.running {
		q.running = true
		c.updateWG.Add(1)
		go c.runSessionUpdates(sessionID)
	}
	c.updateMu.Unlock()
}

func notifyUpdateWaitersLocked(q *sessionUpdateQueue) {
	if len(q.waiters) == 0 {
		return
	}
	kept := q.waiters[:0]
	for _, w := range q.waiters {
		if q.doneSeq >= w.seq {
			close(w.ch)
			continue
		}
		kept = append(kept, w)
	}
	q.waiters = kept
}

func (c *Client) runSessionUpdates(sessionID string) {
	defer c.updateWG.Done()
	for {
		c.updateMu.Lock()
		q := c.updateQueues[sessionID]
		if q == nil || len(q.items) == 0 {
			if q != nil {
				q.running = false
				q.doneSeq = q.lastEnqueuedSeq
				notifyUpdateWaitersLocked(q)
				if len(q.waiters) == 0 {
					delete(c.updateQueues, sessionID)
				}
			}
			c.updateMu.Unlock()
			return
		}
		ev := q.items[0]
		q.items[0] = updateEvent{}
		q.items = q.items[1:]
		if len(q.items) == 0 {
			q.items = q.items[:0]
		}
		c.updateMu.Unlock()

		func() {
			defer func() { _ = recover() }()
			c.onUpdate(ev.sessionID, ev.update)
		}()

		c.updateMu.Lock()
		if ev.seq > q.doneSeq {
			q.doneSeq = ev.seq
		}
		notifyUpdateWaitersLocked(q)
		c.updateMu.Unlock()
	}
}

func (c *Client) waitUpdates(sessionID string, timeout time.Duration) {
	c.updateMu.Lock()
	q := c.updateQueues[sessionID]
	if q == nil || !q.running || q.doneSeq >= q.lastEnqueuedSeq {
		c.updateMu.Unlock()
		return
	}
	ch := make(chan struct{})
	q.waiters = append(q.waiters, updateWaiter{seq: q.lastEnqueuedSeq, ch: ch})
	c.updateMu.Unlock()

	if timeout <= 0 {
		<-ch
		return
	}
	timer := time.NewTimer(timeout)
	defer timer.Stop()
	select {
	case <-ch:
	case <-timer.C:
	}
}

func (c *Client) handleReverse(rawID any, method string, params map[string]any) {
	if method == "session/request_permission" {
		result, shouldReply := c.answerPermission(rawID, params)
		if !shouldReply {
			return
		}
		_ = c.sendObj(map[string]any{
			"jsonrpc": "2.0",
			"id":      rawID,
			"result":  result,
		})
		return
	}
	_ = c.sendObj(map[string]any{
		"jsonrpc": "2.0",
		"id":      rawID,
		"error": map[string]any{
			"code":    -32601,
			"message": fmt.Sprintf("Method not supported by this client: %s", method),
		},
	})
}

func (c *Client) answerPermission(rawID any, params map[string]any) (map[string]any, bool) {
	sessionID := asString(params["sessionId"])
	toolCall := asMap(params["toolCall"])
	toolCallID := asString(toolCall["toolCallId"])
	if toolCallID == "" {
		toolCallID = asString(toolCall["tool_call_id"])
	}
	var options []PermissionOption
	if rawOpts, ok := params["options"].([]any); ok {
		for _, item := range rawOpts {
			m := asMap(item)
			optID := asString(m["optionId"])
			if optID == "" {
				continue
			}
			options = append(options, PermissionOption{
				OptionID: optID,
				Kind:     asString(m["kind"]),
				Name:     asString(m["name"]),
			})
		}
	}
	req := PermissionRequest{
		SessionID:  sessionID,
		ToolCallID: toolCallID,
		Title:      asString(toolCall["title"]),
		Kind:       asString(toolCall["kind"]),
		Options:    options,
	}

	idKey := idString(rawID)
	c.mu.Lock()
	if c.pendingPermissions[sessionID] == nil {
		c.pendingPermissions[sessionID] = make(map[string]pendingPerm)
	}
	c.pendingPermissions[sessionID][idKey] = pendingPerm{rawID: rawID}
	c.mu.Unlock()

	decision := CancelledPermission()
	if c.permissionHandler != nil {
		func() {
			defer func() {
				if recover() != nil {
					decision = CancelledPermission()
				}
			}()
			decision = c.permissionHandler(req)
		}()
	}

	shouldReply := false
	c.mu.Lock()
	if m := c.pendingPermissions[sessionID]; m != nil {
		if _, exists := m[idKey]; exists {
			delete(m, idKey)
			shouldReply = true
		}
		if len(m) == 0 {
			delete(c.pendingPermissions, sessionID)
		}
	}
	c.mu.Unlock()
	if !shouldReply {
		return nil, false
	}
	return decision.ToWire(), true
}

func (c *Client) cancelPendingPermissions(sessionID string) {
	c.mu.Lock()
	pending := c.pendingPermissions[sessionID]
	delete(c.pendingPermissions, sessionID)
	c.mu.Unlock()
	for _, p := range pending {
		_ = c.sendObj(map[string]any{
			"jsonrpc": "2.0",
			"id":      p.rawID,
			"result":  CancelledPermission().ToWire(),
		})
	}
}

func (c *Client) sendObj(obj map[string]any) error {
	data, err := json.Marshal(obj)
	if err != nil {
		return err
	}
	data = append(data, '\n')

	c.writeMu.Lock()
	defer c.writeMu.Unlock()

	c.mu.Lock()
	stdin := c.stdin
	c.mu.Unlock()
	if stdin == nil {
		return &ClientError{Message: "ACP agent process is not running"}
	}
	if _, err := stdin.Write(data); err != nil {
		return &ClientError{Message: fmt.Sprintf("ACP agent pipe broken while sending %v: %v", obj["method"], err)}
	}
	return nil
}

// Request sends a JSON-RPC request and waits for the correlated response or ctx cancellation.
func (c *Client) Request(ctx context.Context, method string, params map[string]any) (map[string]any, error) {
	if !c.IsAlive() {
		if err := c.Start(ctx); err != nil {
			return nil, err
		}
	}
	if params == nil {
		params = map[string]any{}
	}
	reqID := c.nextID.Add(1)
	idKey := fmt.Sprintf("%d", reqID)
	ch := make(chan rpcResponse, 1)

	c.mu.Lock()
	c.pending[idKey] = ch
	c.mu.Unlock()

	if err := c.sendObj(map[string]any{
		"jsonrpc": "2.0",
		"id":      reqID,
		"method":  method,
		"params":  params,
	}); err != nil {
		c.mu.Lock()
		delete(c.pending, idKey)
		c.mu.Unlock()
		return nil, err
	}

	select {
	case resp := <-ch:
		return resp.result, resp.err
	case <-ctx.Done():
		c.mu.Lock()
		delete(c.pending, idKey)
		c.mu.Unlock()
		return nil, ctx.Err()
	}
}

// Notify sends a fire-and-forget JSON-RPC notification.
func (c *Client) Notify(method string, params map[string]any) error {
	if params == nil {
		params = map[string]any{}
	}
	return c.sendObj(map[string]any{
		"jsonrpc": "2.0",
		"method":  method,
		"params":  params,
	})
}

// Initialize performs the ACP initialize handshake.
func (c *Client) Initialize(ctx context.Context) (InitializeResult, error) {
	if _, hasDeadline := ctx.Deadline(); !hasDeadline {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, 30*time.Second)
		defer cancel()
	}
	result, err := c.Request(ctx, "initialize", map[string]any{
		"protocolVersion":    1,
		"clientCapabilities": map[string]any{},
		"clientInfo": map[string]any{
			"name":    "quartz",
			"version": "0",
		},
	})
	if err != nil {
		return InitializeResult{}, err
	}
	agentInfo := asMap(result["agentInfo"])
	var protoPtr *int
	if v, ok := result["protocolVersion"].(float64); ok {
		iv := int(v)
		protoPtr = &iv
	}
	var authIDs []string
	if rawAuth, ok := result["authMethods"].([]any); ok {
		for _, item := range rawAuth {
			if m := asMap(item); m["id"] != nil {
				authIDs = append(authIDs, fmt.Sprint(m["id"]))
			}
		}
	}
	initRes := InitializeResult{
		ProtocolVersion: protoPtr,
		AgentName:       asString(agentInfo["name"]),
		AgentVersion:    asString(agentInfo["version"]),
		AuthMethodIDs:   authIDs,
		Raw:             result,
	}
	c.mu.Lock()
	c.initResult = &initRes
	c.mu.Unlock()
	return initRes, nil
}

// NewSession calls session/new and returns the parsed SessionResult.
func (c *Client) NewSession(ctx context.Context, cwd string, mcpServers []map[string]any) (SessionResult, error) {
	if _, hasDeadline := ctx.Deadline(); !hasDeadline {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, 60*time.Second)
		defer cancel()
	}
	if mcpServers == nil {
		mcpServers = []map[string]any{}
	}
	res, err := c.Request(ctx, "session/new", map[string]any{
		"cwd":        cwd,
		"mcpServers": mcpServers,
	})
	if err != nil {
		return SessionResult{}, err
	}
	return parseSessionResult(res), nil
}

// LoadSession calls session/load and returns the parsed SessionResult.
func (c *Client) LoadSession(ctx context.Context, sessionID, cwd string, mcpServers []map[string]any) (SessionResult, error) {
	if _, hasDeadline := ctx.Deadline(); !hasDeadline {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, 60*time.Second)
		defer cancel()
	}
	if mcpServers == nil {
		mcpServers = []map[string]any{}
	}
	res, err := c.Request(ctx, "session/load", map[string]any{
		"sessionId":  sessionID,
		"cwd":        cwd,
		"mcpServers": mcpServers,
	})
	if err != nil {
		return SessionResult{}, err
	}
	parsed := parseSessionResult(res)
	if parsed.SessionID == "" {
		parsed.SessionID = sessionID
	}
	return parsed, nil
}

// ResumeSession calls session/resume and returns the parsed SessionResult.
func (c *Client) ResumeSession(ctx context.Context, sessionID, cwd string) (SessionResult, error) {
	if _, hasDeadline := ctx.Deadline(); !hasDeadline {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, 60*time.Second)
		defer cancel()
	}
	res, err := c.Request(ctx, "session/resume", map[string]any{
		"sessionId":  sessionID,
		"cwd":        cwd,
		"mcpServers": []map[string]any{},
	})
	if err != nil {
		return SessionResult{}, err
	}
	parsed := parseSessionResult(res)
	if parsed.SessionID == "" {
		parsed.SessionID = sessionID
	}
	return parsed, nil
}

// SetModel sets the session's model via session/set_config_option.
func (c *Client) SetModel(ctx context.Context, sessionID, modelID string) error {
	_, err := c.SetConfigOption(ctx, sessionID, "model", modelID)
	return err
}

// SetMode sets the session's mode via session/set_mode.
func (c *Client) SetMode(ctx context.Context, sessionID, modeID string) error {
	if _, hasDeadline := ctx.Deadline(); !hasDeadline {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, 30*time.Second)
		defer cancel()
	}
	_, err := c.Request(ctx, "session/set_mode", map[string]any{
		"sessionId": sessionID,
		"modeId":    modeID,
	})
	return err
}

// SetConfigOption calls session/set_config_option and returns the updated configOptions slice.
func (c *Client) SetConfigOption(ctx context.Context, sessionID, configID, value string) ([]map[string]any, error) {
	if _, hasDeadline := ctx.Deadline(); !hasDeadline {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, 30*time.Second)
		defer cancel()
	}
	res, err := c.Request(ctx, "session/set_config_option", map[string]any{
		"sessionId": sessionID,
		"configId":  configID,
		"value":     value,
	})
	if err != nil {
		return nil, err
	}
	return parseConfigOptions(res["configOptions"]), nil
}

// Cancel cancels pending permission requests for sessionID and sends session/cancel.
func (c *Client) Cancel(_ context.Context, sessionID string) error {
	c.cancelPendingPermissions(sessionID)
	return c.Notify("session/cancel", map[string]any{"sessionId": sessionID})
}

// CloseSession sends a best-effort session/close request.
func (c *Client) CloseSession(ctx context.Context, sessionID string) error {
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	_, err := c.Request(ctx, "session/close", map[string]any{"sessionId": sessionID})
	return err
}

// Prompt executes one session/prompt turn and returns the agent's stopReason.
// If ctx is cancelled or expires, Prompt sends session/cancel once and waits up to
// cancelGrace for the agent to respond. If the grace window expires, the session
// is marked cancel-timed-out so the Manager can evict the wedged subprocess.
func (c *Client) Prompt(ctx context.Context, sessionID string, blocks []map[string]any) (string, error) {
	if err := ctx.Err(); err != nil {
		return "", err
	}
	if !c.IsAlive() {
		if err := c.Start(ctx); err != nil {
			return "", err
		}
	}
	if blocks == nil {
		blocks = []map[string]any{}
	}

	reqID := c.nextID.Add(1)
	idKey := fmt.Sprintf("%d", reqID)
	ch := make(chan rpcResponse, 1)

	c.mu.Lock()
	c.pending[idKey] = ch
	c.mu.Unlock()

	if err := c.sendObj(map[string]any{
		"jsonrpc": "2.0",
		"id":      reqID,
		"method":  "session/prompt",
		"params": map[string]any{
			"sessionId": sessionID,
			"prompt":    blocks,
		},
	}); err != nil {
		c.mu.Lock()
		delete(c.pending, idKey)
		c.mu.Unlock()
		return "", err
	}

	select {
	case resp := <-ch:
		c.waitUpdates(sessionID, promptUpdateDrainGrace)
		if resp.err != nil {
			return "", resp.err
		}
		return extractStopReason(resp.result), nil
	case <-ctx.Done():
		origErr := ctx.Err()
		_ = c.Cancel(context.Background(), sessionID)

		timer := time.NewTimer(c.cancelGrace)
		defer timer.Stop()
		select {
		case resp := <-ch:
			c.waitUpdates(sessionID, promptUpdateDrainGrace)
			if resp.err != nil {
				return "", resp.err
			}
			stopReason := extractStopReason(resp.result)
			if errors.Is(origErr, context.Canceled) && stopReason != "" {
				return stopReason, nil
			}
			return stopReason, origErr
		case <-timer.C:
			c.mu.Lock()
			delete(c.pending, idKey)
			c.cancelTimedOutSessions[sessionID] = true
			c.mu.Unlock()
			return "", origErr
		}
	}
}

// ConsumeCancelTimedOut reports (once) whether sessionID's last cancel outlived the grace window.
func (c *Client) ConsumeCancelTimedOut(sessionID string) bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.cancelTimedOutSessions[sessionID] {
		delete(c.cancelTimedOutSessions, sessionID)
		return true
	}
	return false
}

func extractStopReason(result map[string]any) string {
	for _, key := range []string{"stopReason", "stop_reason"} {
		if s, ok := result[key].(string); ok {
			return s
		}
	}
	return ""
}

func parseSessionResult(raw map[string]any) SessionResult {
	modelsObj := asMap(raw["models"])
	var modelIDs []string
	if avail, ok := modelsObj["availableModels"].([]any); ok {
		for _, item := range avail {
			m := asMap(item)
			if s, ok := m["modelId"].(string); ok {
				modelIDs = append(modelIDs, s)
			}
		}
	}
	modesObj := asMap(raw["modes"])
	var modeIDs []string
	if avail, ok := modesObj["availableModes"].([]any); ok {
		for _, item := range avail {
			m := asMap(item)
			if m["id"] != nil {
				modeIDs = append(modeIDs, fmt.Sprint(m["id"]))
			}
		}
	}
	sid := asString(raw["sessionId"])
	if sid == "" {
		sid = asString(raw["session_id"])
	}
	return SessionResult{
		SessionID:      sid,
		Models:         modelIDs,
		CurrentModelID: asString(modelsObj["currentModelId"]),
		Modes:          modeIDs,
		CurrentModeID:  asString(modesObj["currentModeId"]),
		ConfigOptions:  parseConfigOptions(raw["configOptions"]),
	}
}

func parseConfigOptions(raw any) []map[string]any {
	slice, ok := raw.([]any)
	if !ok {
		return nil
	}
	out := make([]map[string]any, 0, len(slice))
	for _, item := range slice {
		if m, ok := item.(map[string]any); ok {
			out = append(out, m)
		}
	}
	return out
}

func asMap(v any) map[string]any {
	if m, ok := v.(map[string]any); ok {
		return m
	}
	return map[string]any{}
}

func asString(v any) string {
	if s, ok := v.(string); ok {
		return s
	}
	return ""
}

func idString(v any) string {
	switch t := v.(type) {
	case string:
		return t
	case float64:
		if t == float64(int64(t)) {
			return fmt.Sprintf("%d", int64(t))
		}
		return fmt.Sprintf("%g", t)
	case int64:
		return fmt.Sprintf("%d", t)
	case int:
		return fmt.Sprintf("%d", t)
	default:
		return fmt.Sprint(v)
	}
}

func joinErrors(errs ...error) error {
	var parts []string
	for _, err := range errs {
		if err != nil {
			parts = append(parts, err.Error())
		}
	}
	if len(parts) == 0 {
		return nil
	}
	return errors.New(strings.Join(parts, "; "))
}
