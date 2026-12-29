// Package mailboxproxy implements the Unix socket JSON-RPC mailbox proxy
// daemon and client wire-compatible with Quartz's Python MailboxProxyServer
// and ProxyMailboxAdapter.
package mailboxproxy

import (
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"sync"
	"sync/atomic"
	"syscall"
)

const (
	// MaxFrameBytes is the maximum permitted frame payload size (64 MiB), matching Python _MAX_FRAME_BYTES.
	MaxFrameBytes = 64 * 1024 * 1024
	headerSize    = 8
)

// ErrClosed is returned when operating on a closed RPC connection.
var ErrClosed = errors.New("mailbox proxy connection closed")

// PeerUID returns the UID of the peer process on a Unix domain socket via SO_PEERCRED.
func PeerUID(conn net.Conn) (int, error) {
	uc, ok := conn.(*net.UnixConn)
	if !ok {
		return -1, fmt.Errorf("connection is not a Unix socket (%T)", conn)
	}
	raw, err := uc.SyscallConn()
	if err != nil {
		return -1, err
	}
	var (
		ucred   *syscall.Ucred
		sockErr error
	)
	if err := raw.Control(func(fd uintptr) {
		ucred, sockErr = syscall.GetsockoptUcred(int(fd), syscall.SOL_SOCKET, syscall.SO_PEERCRED)
	}); err != nil {
		return -1, err
	}
	if sockErr != nil {
		return -1, sockErr
	}
	return int(ucred.Uid), nil
}

type pendingResult struct {
	result any
	err    error
}

type rpcConn struct {
	conn      net.Conn
	onRequest func(ctx context.Context, method string, args map[string]any) (any, error)
	onEvent   func(ctx context.Context, obj map[string]any)

	writeMu sync.Mutex

	mu      sync.Mutex
	pending map[int64]chan pendingResult
	closed  bool

	nextID atomic.Int64

	eventMu    sync.Mutex
	eventCond  *sync.Cond
	eventQueue []map[string]any
	eventBusy  bool
	eventDone  bool

	baseCtx    context.Context
	baseCancel context.CancelFunc
	wg         sync.WaitGroup
}

func newRPCConn(
	conn net.Conn,
	onRequest func(ctx context.Context, method string, args map[string]any) (any, error),
	onEvent func(ctx context.Context, obj map[string]any),
) *rpcConn {
	baseCtx, baseCancel := context.WithCancel(context.Background())
	rc := &rpcConn{
		conn:       conn,
		onRequest:  onRequest,
		onEvent:    onEvent,
		pending:    make(map[int64]chan pendingResult),
		baseCtx:    baseCtx,
		baseCancel: baseCancel,
	}
	rc.eventCond = sync.NewCond(&rc.eventMu)
	return rc
}

func (c *rpcConn) isClosed() bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.closed
}

func (c *rpcConn) writeFrame(obj map[string]any) error {
	payload, err := json.Marshal(obj)
	if err != nil {
		return err
	}
	if len(payload) > MaxFrameBytes {
		return fmt.Errorf("mailbox proxy frame too large: %d", len(payload))
	}
	frame := make([]byte, headerSize+len(payload))
	binary.BigEndian.PutUint64(frame[:headerSize], uint64(len(payload)))
	copy(frame[headerSize:], payload)

	c.writeMu.Lock()
	defer c.writeMu.Unlock()
	for len(frame) > 0 {
		n, err := c.conn.Write(frame)
		if err != nil {
			return err
		}
		frame = frame[n:]
	}
	return nil
}

func (c *rpcConn) readFrame() (map[string]any, error) {
	var hdr [headerSize]byte
	if _, err := io.ReadFull(c.conn, hdr[:]); err != nil {
		return nil, err
	}
	size := binary.BigEndian.Uint64(hdr[:])
	if size > MaxFrameBytes {
		return nil, fmt.Errorf("mailbox proxy frame too large: %d", size)
	}
	payload := make([]byte, size)
	if _, err := io.ReadFull(c.conn, payload); err != nil {
		return nil, err
	}
	var obj map[string]any
	if err := json.Unmarshal(payload, &obj); err != nil {
		return nil, err
	}
	return obj, nil
}

func (c *rpcConn) call(ctx context.Context, method string, args map[string]any) (any, error) {
	if args == nil {
		args = map[string]any{}
	}
	id := c.nextID.Add(1)
	ch := make(chan pendingResult, 1)

	c.mu.Lock()
	if c.closed {
		c.mu.Unlock()
		return nil, ErrClosed
	}
	c.pending[id] = ch
	c.mu.Unlock()

	defer func() {
		c.mu.Lock()
		delete(c.pending, id)
		c.mu.Unlock()
	}()

	err := c.writeFrame(map[string]any{
		"type":   "request",
		"id":     id,
		"method": method,
		"args":   args,
	})
	if err != nil {
		return nil, err
	}

	select {
	case res := <-ch:
		return res.result, res.err
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

func (c *rpcConn) sendEvent(payload map[string]any) error {
	if c.isClosed() {
		return ErrClosed
	}
	frame := make(map[string]any, len(payload)+1)
	for k, v := range payload {
		frame[k] = v
	}
	frame["type"] = "event"
	return c.writeFrame(frame)
}

func (c *rpcConn) enqueueEvent(obj map[string]any) {
	c.eventMu.Lock()
	if c.eventDone {
		c.eventMu.Unlock()
		return
	}
	c.eventQueue = append(c.eventQueue, obj)
	c.eventCond.Signal()
	c.eventMu.Unlock()
}

func (c *rpcConn) drainEvents(ctx context.Context) error {
	done := make(chan struct{})
	go func() {
		c.eventMu.Lock()
		for !c.eventDone && (len(c.eventQueue) > 0 || c.eventBusy) {
			c.eventCond.Wait()
		}
		c.eventMu.Unlock()
		close(done)
	}()
	select {
	case <-done:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

func (c *rpcConn) runEvents() {
	defer c.wg.Done()
	for {
		c.eventMu.Lock()
		for !c.eventDone && len(c.eventQueue) == 0 {
			c.eventCond.Wait()
		}
		if c.eventDone && len(c.eventQueue) == 0 {
			c.eventCond.Broadcast()
			c.eventMu.Unlock()
			return
		}
		obj := c.eventQueue[0]
		c.eventQueue = c.eventQueue[1:]
		c.eventBusy = true
		c.eventMu.Unlock()

		func() {
			defer func() {
				if r := recover(); r != nil {
					log.Printf("mailbox proxy event handler panic: %v", r)
				}
			}()
			c.onEvent(c.baseCtx, obj)
		}()

		c.eventMu.Lock()
		c.eventBusy = false
		c.eventCond.Broadcast()
		c.eventMu.Unlock()
	}
}

func (c *rpcConn) run() {
	if c.onEvent != nil {
		c.wg.Add(1)
		go c.runEvents()
	}
	defer c.close()

	for !c.isClosed() {
		obj, err := c.readFrame()
		if err != nil {
			return
		}
		kind, _ := obj["type"].(string)
		switch kind {
		case "response":
			rawID, ok := obj["id"].(float64)
			if !ok {
				continue
			}
			id := int64(rawID)
			c.mu.Lock()
			ch, exists := c.pending[id]
			if exists {
				delete(c.pending, id)
			}
			c.mu.Unlock()
			if !exists {
				continue
			}
			if rawErr, hasErr := obj["error"]; hasErr && rawErr != nil && rawErr != "" {
				ch <- pendingResult{err: errors.New(fmt.Sprint(rawErr))}
			} else {
				ch <- pendingResult{result: obj["result"]}
			}
		case "request":
			c.wg.Add(1)
			go c.dispatch(obj)
		case "event":
			if c.onEvent != nil {
				c.enqueueEvent(obj)
			}
		}
	}
}

func (c *rpcConn) dispatch(obj map[string]any) {
	defer c.wg.Done()
	reqID := obj["id"]
	method, _ := obj["method"].(string)
	args, _ := obj["args"].(map[string]any)
	if args == nil {
		args = map[string]any{}
	}
	if c.onRequest == nil {
		_ = c.writeFrame(map[string]any{
			"type":  "response",
			"id":    reqID,
			"error": "RuntimeError: no request handler on this connection",
		})
		return
	}
	res, err := c.onRequest(c.baseCtx, method, args)
	if err != nil {
		_ = c.writeFrame(map[string]any{
			"type":  "response",
			"id":    reqID,
			"error": err.Error(),
		})
		return
	}
	_ = c.writeFrame(map[string]any{
		"type":   "response",
		"id":     reqID,
		"result": res,
	})
}

func (c *rpcConn) close() {
	c.mu.Lock()
	if c.closed {
		c.mu.Unlock()
		return
	}
	c.closed = true
	pending := c.pending
	c.pending = make(map[int64]chan pendingResult)
	c.mu.Unlock()

	c.baseCancel()
	for _, ch := range pending {
		ch <- pendingResult{err: ErrClosed}
	}
	c.eventMu.Lock()
	c.eventDone = true
	c.eventCond.Broadcast()
	c.eventMu.Unlock()
	_ = c.conn.Close()
}
