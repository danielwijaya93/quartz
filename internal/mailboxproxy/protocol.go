// Package mailboxproxy implements the Unix socket JSON-RPC mailbox proxy
// daemon and client wire-compatible with Quartz's Python ProxyMailboxAdapter.
//
// Wire framing uses an 8-byte big-endian uint64 length header:
//   - Bit 63 clear (0): UTF-8 JSON-RPC frame (max MaxFrameBytes).
//   - Bit 63 set   (1): Raw binary stream frame whose payload is
//     [stream_id:8BE][flags:1][raw bytes...], allowing bounded-memory
//     attachment streaming interleaved cleanly with JSON-RPC frames.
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
	"os"
	"sync"
	"sync/atomic"
)

const (
	// MaxFrameBytes is the maximum permitted JSON frame payload size (64 MiB), matching Python _MAX_FRAME_BYTES.
	MaxFrameBytes = 64 * 1024 * 1024
	headerSize    = 8

	// binaryFrameFlag sets bit 63 of the 8-byte length header to mark a binary stream frame.
	binaryFrameFlag = uint64(1) << 63
	// binaryHeaderSize is the size of [stream_id:8BE][flags:1] inside a binary frame payload.
	binaryHeaderSize = 9
	// StreamChunkBytes is the chunk size used when streaming attachments (1 MiB).
	StreamChunkBytes = 1024 * 1024
	// MaxBinaryFrameBytes is the maximum permitted binary frame payload size (4 MiB + binary header).
	MaxBinaryFrameBytes = 4*1024*1024 + binaryHeaderSize

	binFlagData  byte = 0
	binFlagEOF   byte = 1
	binFlagAbort byte = 2
)

var streamBufPool = sync.Pool{
	New: func() any {
		b := make([]byte, StreamChunkBytes)
		return &b
	},
}

func getStreamBuf() *[]byte {
	return streamBufPool.Get().(*[]byte)
}

func putStreamBuf(b *[]byte) {
	if b != nil && cap(*b) >= StreamChunkBytes {
		*b = (*b)[:StreamChunkBytes]
		streamBufPool.Put(b)
	}
}

// ErrClosed is returned when operating on a closed RPC connection.
var ErrClosed = errors.New("mailbox proxy connection closed")

type pendingResult struct {
	result any
	err    error
}

type rpcConn struct {
	conn      net.Conn
	onRequest func(ctx context.Context, method string, args map[string]any) (any, error)
	onEvent   func(ctx context.Context, obj map[string]any)
	onBinary  func(streamID uint64, flags byte, data []byte)
	onClose   func()

	writeMu sync.Mutex

	mu      sync.Mutex
	pending map[int64]chan pendingResult
	closed  bool

	nextID       atomic.Int64
	nextStreamID atomic.Uint64

	binBuf []byte // reader-goroutine-only reusable buffer for binary frames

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

func (c *rpcConn) allocStreamID() uint64 {
	return c.nextStreamID.Add(1)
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
	var hdr [headerSize]byte
	binary.BigEndian.PutUint64(hdr[:], uint64(len(payload)))

	c.writeMu.Lock()
	defer c.writeMu.Unlock()
	bufs := net.Buffers{hdr[:], payload}
	_, err = bufs.WriteTo(c.conn)
	return err
}

func (c *rpcConn) writeBinaryFrame(streamID uint64, flags byte, data []byte) error {
	payloadLen := binaryHeaderSize + len(data)
	if payloadLen > MaxBinaryFrameBytes {
		return fmt.Errorf("mailbox proxy binary frame too large: %d", payloadLen)
	}
	var hdr [headerSize + binaryHeaderSize]byte
	binary.BigEndian.PutUint64(hdr[:headerSize], binaryFrameFlag|uint64(payloadLen))
	binary.BigEndian.PutUint64(hdr[headerSize:headerSize+8], streamID)
	hdr[headerSize+8] = flags

	c.writeMu.Lock()
	defer c.writeMu.Unlock()
	var bufs net.Buffers
	if len(data) > 0 {
		bufs = net.Buffers{hdr[:], data}
	} else {
		bufs = net.Buffers{hdr[:]}
	}
	_, err := bufs.WriteTo(c.conn)
	return err
}

// streamFile streams the regular file at path over streamID in StreamChunkBytes chunks
// followed by a binFlagEOF frame. It returns the total bytes sent.
func (c *rpcConn) streamFile(streamID uint64, path string) (int64, error) {
	f, err := os.Open(path)
	if err != nil {
		return 0, err
	}
	defer f.Close()

	buf := getStreamBuf()
	defer putStreamBuf(buf)

	var total int64
	for {
		n, readErr := f.Read(*buf)
		if n > 0 {
			if err := c.writeBinaryFrame(streamID, binFlagData, (*buf)[:n]); err != nil {
				return total, err
			}
			total += int64(n)
		}
		if readErr == io.EOF {
			break
		}
		if readErr != nil {
			return total, readErr
		}
	}
	if err := c.writeBinaryFrame(streamID, binFlagEOF, nil); err != nil {
		return total, err
	}
	return total, nil
}

func (c *rpcConn) readNextFrame() (isBinary bool, streamID uint64, flags byte, data []byte, obj map[string]any, err error) {
	var hdr [headerSize]byte
	if _, err := io.ReadFull(c.conn, hdr[:]); err != nil {
		return false, 0, 0, nil, nil, err
	}
	rawLen := binary.BigEndian.Uint64(hdr[:])
	if rawLen&binaryFrameFlag != 0 {
		size := rawLen &^ binaryFrameFlag
		if size < binaryHeaderSize || size > MaxBinaryFrameBytes {
			return false, 0, 0, nil, nil, fmt.Errorf("mailbox proxy invalid binary frame size: %d", size)
		}
		if cap(c.binBuf) < int(size) {
			c.binBuf = make([]byte, size)
		} else {
			c.binBuf = c.binBuf[:size]
		}
		if _, err := io.ReadFull(c.conn, c.binBuf); err != nil {
			return false, 0, 0, nil, nil, err
		}
		streamID = binary.BigEndian.Uint64(c.binBuf[:8])
		flags = c.binBuf[8]
		data = c.binBuf[binaryHeaderSize:size]
		return true, streamID, flags, data, nil, nil
	}
	if rawLen > MaxFrameBytes {
		return false, 0, 0, nil, nil, fmt.Errorf("mailbox proxy frame too large: %d", rawLen)
	}
	payload := make([]byte, rawLen)
	if _, err := io.ReadFull(c.conn, payload); err != nil {
		return false, 0, 0, nil, nil, err
	}
	if err := json.Unmarshal(payload, &obj); err != nil {
		return false, 0, 0, nil, nil, err
	}
	return false, 0, 0, nil, obj, nil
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
		isBin, streamID, flags, data, obj, err := c.readNextFrame()
		if err != nil {
			return
		}
		if isBin {
			if c.onBinary != nil {
				c.onBinary(streamID, flags, data)
			}
			continue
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
	onClose := c.onClose
	c.mu.Unlock()

	c.baseCancel()
	for _, ch := range pending {
		ch <- pendingResult{err: ErrClosed}
	}
	if onClose != nil {
		onClose()
	}
	c.eventMu.Lock()
	c.eventDone = true
	c.eventCond.Broadcast()
	c.eventMu.Unlock()
	_ = c.conn.Close()
}
