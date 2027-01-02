package acp

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
	"unicode/utf8"
)

const (
	maxSessions       = 32
	textCapChars      = 24000
	summaryCapChars   = 300
	maxSummaryDepth   = 6
	maxSubQueueItems  = 512
	maxWakeQueueItems = 64
)

var (
	thoughtPreference = []string{"xhigh", "high", "medium", "low"}
	editModes         = []string{"accept-edits", "auto"}
	editKinds         = []string{"edit", "delete", "move"}
	autoOnlyKinds     = []string{"execute", "other"}
)

// UpdateSink receives session/update payloads for a single session.
type UpdateSink func(update map[string]any)

// BackgroundWakeHandler receives idle background-event notices for a session.
//
// It fires when the agent emits a `quartz_bg_wake` session update while no
// prompt turn is running (a cron job fired or a background bash job finished).
// The handler is expected to start a follow-up turn on that session, e.g. by
// enqueueing a synthetic message; the queued kernel events are then drained
// and injected by that turn's normal loop path.
type BackgroundWakeHandler func(sessionID string, notice string)

// SessionHandle represents a live binding between a caller key and one ACP session.
type SessionHandle struct {
	Key             string
	SessionID       string
	Cwd             string
	Model           string
	ThoughtLevel    string
	Mode            string
	LastUsed        time.Time
	Warnings        []string
	ConfigOptions   []map[string]any
	AvailableModels []string
	AvailableModes  []string

	clientRef *Client
}

// Settings returns the handle's current effective SessionSettings.
func (h *SessionHandle) Settings() SessionSettings {
	return SessionSettings{
		Model:        h.Model,
		ThoughtLevel: h.ThoughtLevel,
		Mode:         h.Mode,
	}
}

type asyncSink struct {
	sink    UpdateSink
	wg      *sync.WaitGroup
	mu      sync.Mutex
	items   []map[string]any
	running bool
	closed  bool
	lastSeq uint64
	doneSeq uint64
	waiters []updateWaiter
}

func newAsyncSink(sink UpdateSink, wg *sync.WaitGroup) *asyncSink {
	return &asyncSink{sink: sink, wg: wg}
}

func (s *asyncSink) enqueue(update map[string]any) {
	if s == nil || s.sink == nil {
		return
	}
	s.mu.Lock()
	if s.closed {
		s.mu.Unlock()
		return
	}
	if len(s.items) >= maxSubQueueItems {
		dropIdx := 0
		for i, item := range s.items {
			if asString(item["sessionUpdate"]) != "agent_message_chunk" {
				dropIdx = i
				break
			}
		}
		copy(s.items[dropIdx:], s.items[dropIdx+1:])
		s.items[len(s.items)-1] = update
	} else {
		s.items = append(s.items, update)
	}
	s.lastSeq++
	if !s.running {
		s.running = true
		if s.wg != nil {
			s.wg.Add(1)
		}
		go s.run()
	}
	s.mu.Unlock()
}

func (s *asyncSink) run() {
	if s.wg != nil {
		defer s.wg.Done()
	}
	for {
		s.mu.Lock()
		if len(s.items) == 0 {
			s.running = false
			s.doneSeq = s.lastSeq
			for _, w := range s.waiters {
				close(w.ch)
			}
			s.waiters = nil
			s.mu.Unlock()
			return
		}
		u := s.items[0]
		s.items[0] = nil
		s.items = s.items[1:]
		if len(s.items) == 0 {
			s.items = s.items[:0]
		}
		s.mu.Unlock()

		func() {
			defer func() { _ = recover() }()
			s.sink(u)
		}()

		s.mu.Lock()
		s.doneSeq++
		kept := s.waiters[:0]
		for _, w := range s.waiters {
			if s.doneSeq >= w.seq {
				close(w.ch)
				continue
			}
			kept = append(kept, w)
		}
		s.waiters = kept
		s.mu.Unlock()
	}
}

func (s *asyncSink) close() {
	if s == nil {
		return
	}
	s.mu.Lock()
	s.closed = true
	s.mu.Unlock()
}

func (s *asyncSink) drain(timeout time.Duration) {
	if s == nil {
		return
	}
	s.mu.Lock()
	if !s.running || s.doneSeq >= s.lastSeq {
		s.mu.Unlock()
		return
	}
	ch := make(chan struct{})
	s.waiters = append(s.waiters, updateWaiter{seq: s.lastSeq, ch: ch})
	s.mu.Unlock()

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

type wakeEvent struct {
	sessionID string
	notice    string
}

type turnAccumulator struct {
	mu             sync.Mutex
	extraSink      *asyncSink
	textParts      strings.Builder
	postToolParts  strings.Builder
	tools          map[string]*toolRecord
	toolOrder      []string
	attachments    []TurnAttachment
	attachmentSeen map[string]bool
	contextUsed    *int
	contextSize    *int
}

type toolRecord struct {
	title   string
	kind    string
	status  string
	summary string
}

func newTurnAccumulator(extraSink UpdateSink, wg *sync.WaitGroup) *turnAccumulator {
	var sink *asyncSink
	if extraSink != nil {
		sink = newAsyncSink(extraSink, wg)
	}
	return &turnAccumulator{
		extraSink:      sink,
		tools:          make(map[string]*toolRecord),
		attachmentSeen: make(map[string]bool),
	}
}

func (a *turnAccumulator) feed(update map[string]any) {
	a.mu.Lock()
	kind := asString(update["sessionUpdate"])
	switch kind {
	case "agent_message_chunk":
		content := asMap(update["content"])
		if text := asString(content["text"]); text != "" {
			a.textParts.WriteString(text)
			a.postToolParts.WriteString(text)
		}
	case "tool_call", "tool_call_update":
		if kind == "tool_call" {
			a.postToolParts.Reset()
		}
		a.recordTool(update)
		a.recordAttachments(update)
	case "usage_update":
		if v, ok := asInt(update["used"]); ok {
			a.contextUsed = &v
		}
		if v, ok := asInt(update["size"]); ok {
			a.contextSize = &v
		}
	}
	sink := a.extraSink
	a.mu.Unlock()

	if sink != nil {
		sink.enqueue(update)
	}
}

func (a *turnAccumulator) recordTool(update map[string]any) {
	toolID := asString(update["toolCallId"])
	if toolID == "" {
		toolID = asString(update["tool_call_id"])
	}
	rec, ok := a.tools[toolID]
	if !ok {
		rec = &toolRecord{}
		a.tools[toolID] = rec
		a.toolOrder = append(a.toolOrder, toolID)
	}
	if v := asString(update["title"]); v != "" {
		rec.title = v
	}
	if v := asString(update["kind"]); v != "" {
		rec.kind = v
	}
	if v := asString(update["status"]); v != "" {
		rec.status = v
	}
	if s := summaryText(update); s != "" {
		rec.summary = s
	}
}

// recordAttachments collects files forwarded as `_meta.quartzAttachments`
// on tool-call updates (attach_file calls in the Python agent). Entries are
// deduped by path+filename, preserving first-seen order.
func (a *turnAccumulator) recordAttachments(update map[string]any) {
	meta := asMap(update["_meta"])
	raw, ok := meta["quartzAttachments"].([]any)
	if !ok {
		return
	}
	for _, item := range raw {
		entry := asMap(item)
		path := strings.TrimSpace(asString(entry["path"]))
		if path == "" {
			continue
		}
		filename := strings.TrimSpace(asString(entry["name"]))
		if filename == "" {
			filename = filepath.Base(path)
		}
		key := path + "\x00" + filename
		if a.attachmentSeen[key] {
			continue
		}
		a.attachmentSeen[key] = true
		a.attachments = append(a.attachments, TurnAttachment{
			Path:        path,
			Filename:    filename,
			ContentType: strings.TrimSpace(asString(entry["mime_type"])),
		})
	}
}

func (a *turnAccumulator) snapshot() (postText, allText string, calls []ToolCallSummary, atts []TurnAttachment, ctxUsed, ctxSize *int) {
	a.mu.Lock()
	defer a.mu.Unlock()
	postText = a.postToolParts.String()
	allText = a.textParts.String()
	calls = make([]ToolCallSummary, 0, len(a.toolOrder))
	for _, id := range a.toolOrder {
		rec := a.tools[id]
		calls = append(calls, ToolCallSummary{
			ToolCallID: id,
			Title:      rec.title,
			Kind:       rec.kind,
			Status:     rec.status,
			Summary:    rec.summary,
		})
	}
	atts = append([]TurnAttachment(nil), a.attachments...)
	ctxUsed = a.contextUsed
	ctxSize = a.contextSize
	return
}

// ManagerOption configures a Manager.
type ManagerOption func(*Manager)

// WithCommandArgv overrides the subprocess command argv (useful for tests or custom wrappers).
func WithCommandArgv(argv []string) ManagerOption {
	return func(m *Manager) {
		if len(argv) > 0 {
			cp := make([]string, len(argv))
			copy(cp, argv)
			m.commandArgv = cp
		}
	}
}

type subscriber struct {
	id   uint64
	sink *asyncSink
}

// Manager owns one lazily spawned ACP agent subprocess and routes concurrent sessions over it.
type Manager struct {
	cwd         string
	config      AcpConfig
	commandArgv []string

	spawnMu sync.Mutex
	stateMu sync.Mutex

	client       *Client
	sessions     map[string]*SessionHandle
	bySessionID  map[string]*SessionHandle
	sessionLocks map[string]*sync.Mutex
	accumulators map[string]*turnAccumulator
	subscribers  map[string][]subscriber
	nextSubID    uint64
	subWG        sync.WaitGroup

	wakeHandlerMu sync.RWMutex
	wakeHandler   BackgroundWakeHandler
	wakeMu        sync.Mutex
	wakeQueue     []wakeEvent
	wakeRunning   bool
	wakeClosed    bool
	wakeWG        sync.WaitGroup

	activeOps     int
	idleTimer     *time.Timer
	idleGen       uint64
	nextEphemeral atomic.Int64
	closed        bool
	evictWG       sync.WaitGroup
}

// NewManager creates a Manager rooted at cwd. If cfg is nil, LoadConfig("") is used.
func NewManager(cwd string, cfg *AcpConfig, opts ...ManagerOption) *Manager {
	resolvedCwd := cwd
	if abs, err := filepath.Abs(expandUser(cwd)); err == nil {
		resolvedCwd = abs
	}
	var resolvedCfg AcpConfig
	if cfg != nil {
		resolvedCfg = *cfg
	} else {
		resolvedCfg = LoadConfig("")
	}
	m := &Manager{
		cwd:          resolvedCwd,
		config:       resolvedCfg,
		sessions:     make(map[string]*SessionHandle),
		bySessionID:  make(map[string]*SessionHandle),
		sessionLocks: make(map[string]*sync.Mutex),
		accumulators: make(map[string]*turnAccumulator),
		subscribers:  make(map[string][]subscriber),
	}
	for _, opt := range opts {
		if opt != nil {
			opt(m)
		}
	}
	return m
}

// Config returns a copy of the manager's AcpConfig.
func (m *Manager) Config() AcpConfig {
	return m.config
}

// Argv returns the subprocess command argv used when spawning the ACP agent.
func (m *Manager) Argv() []string {
	if len(m.commandArgv) > 0 {
		cp := make([]string, len(m.commandArgv))
		copy(cp, m.commandArgv)
		return cp
	}
	argv := []string{m.config.ResolveCommand(), "acp"}
	if m.config.Agent != "" {
		argv = append(argv, "--agent", m.config.Agent)
	}
	argv = append(argv, m.config.Args...)
	return argv
}

// SetBackgroundWakeHandler registers the handler for idle `quartz_bg_wake`
// session updates (see BackgroundWakeHandler). A nil handler disables routing.
func (m *Manager) SetBackgroundWakeHandler(h BackgroundWakeHandler) {
	m.wakeHandlerMu.Lock()
	defer m.wakeHandlerMu.Unlock()
	m.wakeHandler = h
}

func (m *Manager) backgroundWakeHandler() BackgroundWakeHandler {
	m.wakeHandlerMu.RLock()
	defer m.wakeHandlerMu.RUnlock()
	return m.wakeHandler
}

// Subscribe registers sink to receive session/update notifications for sessionID.
// The returned function unsubscribes the sink.
func (m *Manager) Subscribe(sessionID string, sink UpdateSink) func() {
	if sink == nil {
		return func() {}
	}
	sub := subscriber{sink: newAsyncSink(sink, &m.subWG)}
	m.stateMu.Lock()
	m.nextSubID++
	sub.id = m.nextSubID
	m.subscribers[sessionID] = append(m.subscribers[sessionID], sub)
	m.stateMu.Unlock()

	return func() {
		sub.sink.close()
		m.stateMu.Lock()
		defer m.stateMu.Unlock()
		subs := m.subscribers[sessionID]
		for i, s := range subs {
			if s.id == sub.id {
				m.subscribers[sessionID] = append(subs[:i], subs[i+1:]...)
				if len(m.subscribers[sessionID]) == 0 {
					delete(m.subscribers, sessionID)
				}
				return
			}
		}
	}
}

func (m *Manager) drainSubscribers(sessionID string, timeout time.Duration) {
	m.stateMu.Lock()
	var sinks []*asyncSink
	if len(m.subscribers[sessionID]) > 0 {
		sinks = make([]*asyncSink, len(m.subscribers[sessionID]))
		for i, s := range m.subscribers[sessionID] {
			sinks[i] = s.sink
		}
	}
	m.stateMu.Unlock()
	for _, s := range sinks {
		s.drain(timeout)
	}
}

// Close shuts down the ACP subprocess and clears cached sessions.
func (m *Manager) Close() error {
	m.stateMu.Lock()
	m.closed = true
	m.stopIdleTimerLocked()
	client := m.client
	m.client = nil
	m.sessions = make(map[string]*SessionHandle)
	m.bySessionID = make(map[string]*SessionHandle)
	for _, acc := range m.accumulators {
		acc.extraSink.close()
	}
	m.accumulators = make(map[string]*turnAccumulator)
	for _, subs := range m.subscribers {
		for _, s := range subs {
			s.sink.close()
		}
	}
	m.stateMu.Unlock()

	var closeErr error
	if client != nil {
		closeErr = client.Close()
	}
	m.wakeMu.Lock()
	m.wakeClosed = true
	m.wakeMu.Unlock()
	m.wakeWG.Wait()
	m.subWG.Wait()
	m.evictWG.Wait()
	return closeErr
}

// EnsureSession returns the live handle for sessionKey, creating or loading/resuming as needed.
func (m *Manager) EnsureSession(ctx context.Context, sessionKey, cwd string, settings *SessionSettings, resumeSessionID string) (*SessionHandle, error) {
	release := m.beginOp()
	defer release()

	lock := m.sessionLock(sessionKey)
	lock.Lock()
	defer lock.Unlock()

	return m.ensureSession(ctx, sessionKey, cwd, settings, resumeSessionID)
}

// RunPrompt ensures/loads the session (creating one if sessionID is empty or unavailable),
// applies settings, runs a single prompt turn, and returns the bounded PromptResult.
func (m *Manager) RunPrompt(
	ctx context.Context,
	sessionID string,
	cwd string,
	blocks []map[string]any,
	settings *SessionSettings,
	onUpdate UpdateSink,
) (PromptResult, error) {
	release := m.beginOp()
	defer release()

	sessionKey := sessionID
	ephemeral := false
	if sessionKey == "" {
		sessionKey = fmt.Sprintf("__ephemeral_%d__", m.nextEphemeral.Add(1))
		ephemeral = true
	}

	lock := m.sessionLock(sessionKey)
	lock.Lock()
	defer func() {
		lock.Unlock()
		if ephemeral {
			m.stateMu.Lock()
			delete(m.sessionLocks, sessionKey)
			m.stateMu.Unlock()
		}
	}()

	handle, err := m.ensureSession(ctx, sessionKey, cwd, settings, sessionID)
	if err != nil {
		return PromptResult{}, err
	}

	return m.executePromptLocked(ctx, handle, blocks, onUpdate)
}

// Doctor runs a no-prompt health probe against the configured ACP agent binary.
func (m *Manager) Doctor(ctx context.Context) DoctorReport {
	argv := m.Argv()
	binary := argv[0]
	found := false
	if info, err := os.Stat(binary); err == nil && !info.IsDir() {
		found = true
	} else if _, err := exec.LookPath(binary); err == nil {
		found = true
	}
	if !found {
		return DoctorReport{
			Command: binary,
			Found:   false,
			Error:   fmt.Sprintf("agent binary not found: %s", binary),
		}
	}

	release := m.beginOp()
	defer release()

	client, err := m.ensureClient(ctx)
	if err != nil {
		return DoctorReport{Command: binary, Found: true, Error: err.Error()}
	}
	initRes := client.InitializeResult()
	if initRes == nil {
		res, err := client.Initialize(ctx)
		if err != nil {
			tail := strings.TrimSpace(client.StderrTail())
			return DoctorReport{Command: binary, Found: true, Error: strings.TrimSpace(err.Error() + " " + tail)}
		}
		initRes = &res
	}
	probe, err := client.NewSession(ctx, m.cwd, nil)
	if err != nil {
		tail := strings.TrimSpace(client.StderrTail())
		return DoctorReport{Command: binary, Found: true, Error: strings.TrimSpace(err.Error() + " " + tail)}
	}
	_ = client.CloseSession(ctx, probe.SessionID)

	modelOpt := findOption(probe.ConfigOptions, "model")
	models := optionValues(modelOpt)
	if len(models) == 0 {
		models = probe.Models
	}
	thoughtOpt := findOption(probe.ConfigOptions, "thought_level")
	return DoctorReport{
		Command:       binary,
		Found:         true,
		AgentName:     initRes.AgentName,
		AgentVersion:  initRes.AgentVersion,
		AuthMethodIDs: initRes.AuthMethodIDs,
		Models:        models,
		Modes:         probe.Modes,
		ThoughtLevels: optionValues(thoughtOpt),
	}
}

func (m *Manager) beginOp() func() {
	m.stateMu.Lock()
	m.activeOps++
	m.stopIdleTimerLocked()
	m.stateMu.Unlock()

	return func() {
		m.stateMu.Lock()
		m.activeOps--
		if m.activeOps == 0 {
			m.scheduleIdleTimerLocked()
		}
		m.stateMu.Unlock()
	}
}

func (m *Manager) stopIdleTimerLocked() {
	m.idleGen++
	if m.idleTimer != nil {
		m.idleTimer.Stop()
		m.idleTimer = nil
	}
}

func (m *Manager) scheduleIdleTimerLocked() {
	m.stopIdleTimerLocked()
	if m.closed || m.activeOps > 0 || m.client == nil || m.config.IdleProcessTimeoutS <= 0 {
		return
	}
	gen := m.idleGen
	d := time.Duration(m.config.IdleProcessTimeoutS * float64(time.Second))
	m.idleTimer = time.AfterFunc(d, func() {
		m.stateMu.Lock()
		if gen != m.idleGen || m.closed || m.activeOps > 0 || m.client == nil {
			m.stateMu.Unlock()
			return
		}
		client := m.client
		m.client = nil
		m.sessions = make(map[string]*SessionHandle)
		m.bySessionID = make(map[string]*SessionHandle)
		m.accumulators = make(map[string]*turnAccumulator)
		m.stateMu.Unlock()
		_ = client.Close()
	})
}

func (m *Manager) sessionLock(sessionKey string) *sync.Mutex {
	m.stateMu.Lock()
	defer m.stateMu.Unlock()
	lock, ok := m.sessionLocks[sessionKey]
	if !ok {
		lock = &sync.Mutex{}
		m.sessionLocks[sessionKey] = lock
	}
	return lock
}

func (m *Manager) ensureClient(ctx context.Context) (*Client, error) {
	m.stateMu.Lock()
	existing := m.client
	closed := m.closed
	m.stateMu.Unlock()

	if existing != nil && existing.IsAlive() {
		return existing, nil
	}
	if closed {
		return nil, &ClientError{Message: "ACP manager is closed"}
	}

	m.spawnMu.Lock()
	defer m.spawnMu.Unlock()

	m.stateMu.Lock()
	if m.closed {
		m.stateMu.Unlock()
		return nil, &ClientError{Message: "ACP manager is closed"}
	}
	if m.client != nil && m.client.IsAlive() {
		c := m.client
		m.stateMu.Unlock()
		return c, nil
	}
	stale := m.client
	m.client = nil
	if stale != nil {
		m.sessions = make(map[string]*SessionHandle)
		m.bySessionID = make(map[string]*SessionHandle)
		m.accumulators = make(map[string]*turnAccumulator)
	}
	m.stateMu.Unlock()

	if stale != nil {
		_ = stale.Close()
	}

	argv := m.Argv()
	cancelGrace := time.Duration(m.config.CancelGraceS * float64(time.Second))
	if cancelGrace <= 0 {
		cancelGrace = defaultCancelGrace
	}
	client := NewClient(
		argv,
		WithCwd(m.cwd),
		WithOnUpdate(m.onSessionUpdate),
		WithPermissionHandler(m.decidePermission),
		WithCancelGrace(cancelGrace),
	)
	if err := client.Start(ctx); err != nil {
		_ = client.Close()
		if errors.Is(err, os.ErrNotExist) || errors.Is(err, exec.ErrNotFound) {
			return nil, &ClientError{
				Message: fmt.Sprintf("ACP agent binary not found (%q). Install the agent CLI or fix `command` in acp.json.", argv[0]),
			}
		}
		return nil, &ClientError{Message: fmt.Sprintf("ACP agent failed to start: %v", err)}
	}
	if _, err := client.Initialize(ctx); err != nil {
		tail := strings.TrimSpace(client.StderrTail())
		_ = client.Close()
		hint, _ := truncateRunes(tail, 300)
		if strings.Contains(strings.ToLower(err.Error()), "auth") {
			hint = "run `agy acp --login` in a local terminal first"
		}
		return nil, &ClientError{Message: strings.TrimSpace(fmt.Sprintf("ACP agent failed to start: %v %s", err, hint))}
	}

	m.stateMu.Lock()
	m.client = client
	m.stateMu.Unlock()
	return client, nil
}

func (m *Manager) closeClientClearSessionsLocked() *Client {
	m.stopIdleTimerLocked()
	client := m.client
	m.client = nil
	m.sessions = make(map[string]*SessionHandle)
	m.bySessionID = make(map[string]*SessionHandle)
	m.accumulators = make(map[string]*turnAccumulator)
	return client
}

func (m *Manager) enqueueBackgroundWake(sessionID, notice string) {
	if m.backgroundWakeHandler() == nil {
		return
	}
	m.wakeMu.Lock()
	if m.wakeClosed {
		m.wakeMu.Unlock()
		return
	}
	coalesced := false
	for i := range m.wakeQueue {
		if m.wakeQueue[i].sessionID == sessionID {
			if notice != "" {
				m.wakeQueue[i].notice = notice
			}
			coalesced = true
			break
		}
	}
	if !coalesced {
		if len(m.wakeQueue) >= maxWakeQueueItems {
			copy(m.wakeQueue, m.wakeQueue[1:])
			m.wakeQueue[len(m.wakeQueue)-1] = wakeEvent{sessionID: sessionID, notice: notice}
		} else {
			m.wakeQueue = append(m.wakeQueue, wakeEvent{sessionID: sessionID, notice: notice})
		}
	}
	if !m.wakeRunning {
		m.wakeRunning = true
		m.wakeWG.Add(1)
		go m.runBackgroundWakes()
	}
	m.wakeMu.Unlock()
}

func (m *Manager) runBackgroundWakes() {
	defer m.wakeWG.Done()
	for {
		m.wakeMu.Lock()
		if len(m.wakeQueue) == 0 {
			m.wakeRunning = false
			m.wakeMu.Unlock()
			return
		}
		ev := m.wakeQueue[0]
		m.wakeQueue[0] = wakeEvent{}
		m.wakeQueue = m.wakeQueue[1:]
		if len(m.wakeQueue) == 0 {
			m.wakeQueue = m.wakeQueue[:0]
		}
		m.wakeMu.Unlock()

		if h := m.backgroundWakeHandler(); h != nil {
			func() {
				defer func() { _ = recover() }()
				h(ev.sessionID, ev.notice)
			}()
		}
	}
}

func (m *Manager) onSessionUpdate(sessionID string, update map[string]any) {
	updateKind := asString(update["sessionUpdate"])
	if updateKind == "quartz_bg_wake" {
		// Idle background wake: never feed the turn accumulator or the
		// per-turn subscribers (there is no active turn to attribute it to).
		// Route it asynchronously to the registered handler so a slow lookup
		// never stalls update delivery or stdout reading.
		notice, _ := update["notice"].(string)
		m.enqueueBackgroundWake(sessionID, notice)
		return
	}
	m.stateMu.Lock()
	handle := m.bySessionID[sessionID]
	if handle != nil {
		switch updateKind {
		case "config_option_update":
			if opts := parseConfigOptions(update["configOptions"]); len(opts) > 0 {
				handle.ConfigOptions = opts
			}
		case "current_mode_update":
			if modeID := asString(update["currentModeId"]); modeID != "" {
				handle.Mode = modeID
			}
		}
	}
	acc := m.accumulators[sessionID]
	var subs []subscriber
	if len(m.subscribers[sessionID]) > 0 {
		subs = make([]subscriber, len(m.subscribers[sessionID]))
		copy(subs, m.subscribers[sessionID])
	}
	m.stateMu.Unlock()

	if acc != nil {
		acc.feed(update)
	}
	for _, sub := range subs {
		sub.sink.enqueue(update)
	}
}

func (m *Manager) decidePermission(req PermissionRequest) PermissionDecision {
	m.stateMu.Lock()
	handle := m.bySessionID[req.SessionID]
	mode := m.config.Mode
	if handle != nil && handle.Mode != "" {
		mode = handle.Mode
	}
	m.stateMu.Unlock()

	if m.policyDenialReason(req.Kind, mode) != "" {
		return CancelledPermission()
	}
	optID := pickAllowOption(req.Options)
	if optID == "" {
		return CancelledPermission()
	}
	return SelectedPermission(optID)
}

func (m *Manager) policyDenialReason(kind, mode string) string {
	if !m.config.PermissionPolicy.AllowsKind(kind) {
		return "policy_disabled"
	}
	if slices.Contains(editKinds, kind) && !slices.Contains(editModes, mode) {
		return "mode_disallowed"
	}
	if slices.Contains(autoOnlyKinds, kind) && mode != "auto" {
		return "mode_disallowed"
	}
	return ""
}

func (m *Manager) ensureSession(ctx context.Context, sessionKey, cwd string, settings *SessionSettings, resumeSessionID string) (*SessionHandle, error) {
	var base SessionSettings
	if settings != nil {
		base = *settings
	}
	target := SessionSettings{
		Model:        firstNonEmpty(base.Model, m.config.Model),
		ThoughtLevel: firstNonEmpty(base.ThoughtLevel, m.config.ThoughtLevel),
		Mode:         firstNonEmpty(base.Mode, m.config.Mode),
	}
	cwdStr := m.cwd
	if cwd != "" {
		if abs, err := filepath.Abs(expandUser(cwd)); err == nil {
			cwdStr = abs
		} else {
			cwdStr = cwd
		}
	}

	client, err := m.ensureClient(ctx)
	if err != nil {
		return nil, err
	}

	var (
		cached      *SessionHandle
		reuseCached bool
		needUpdate  bool
		probe       SessionResult
		candidateID = resumeSessionID
	)
	func() {
		m.stateMu.Lock()
		defer m.stateMu.Unlock()

		cached = m.sessions[sessionKey]
		if cached != nil && cached.Cwd == cwdStr && client.IsAlive() && cached.clientRef == client {
			reuseCached = true
			if needsSettingsUpdate(cached, target) {
				needUpdate = true
				modes := append([]string(nil), cached.AvailableModes...)
				if len(modes) == 0 && cached.Mode != "" {
					modes = []string{cached.Mode}
				}
				probe = SessionResult{
					SessionID:      cached.SessionID,
					Models:         cached.AvailableModels,
					CurrentModelID: cached.Model,
					Modes:          modes,
					CurrentModeID:  cached.Mode,
					ConfigOptions:  cached.ConfigOptions,
				}
			} else {
				cached.LastUsed = time.Now()
			}
			return
		}

		if cached != nil {
			if candidateID == "" {
				candidateID = cached.SessionID
			}
			delete(m.sessions, cached.Key)
			delete(m.bySessionID, cached.SessionID)
		}
	}()

	if reuseCached {
		if needUpdate {
			effective, warnings, opts, err := m.applySettings(ctx, client, probe, target)
			if err != nil {
				return nil, err
			}
			m.stateMu.Lock()
			cached.Model = effective.Model
			cached.ThoughtLevel = effective.ThoughtLevel
			if effective.Mode != "" {
				cached.Mode = effective.Mode
			}
			cached.Warnings = warnings
			cached.ConfigOptions = opts
			if len(probe.Modes) > 0 {
				cached.AvailableModes = probe.Modes
			}
			cached.LastUsed = time.Now()
			m.stateMu.Unlock()
		}
		return cached, nil
	}

	var res *SessionResult
	if candidateID != "" {
		if loaded, err := client.LoadSession(ctx, candidateID, cwdStr, nil); err == nil {
			res = &loaded
		} else if resumed, err := client.ResumeSession(ctx, candidateID, cwdStr); err == nil {
			res = &resumed
		}
	}
	if res == nil {
		created, err := client.NewSession(ctx, cwdStr, nil)
		if err != nil {
			return nil, err
		}
		res = &created
	}
	effective, warnings, opts, err := m.applySettings(ctx, client, *res, target)
	if err != nil {
		return nil, err
	}

	modes := res.Modes
	if len(modes) == 0 {
		modes = optionValues(findOption(opts, "mode"))
	}
	mode := effective.Mode
	if mode == "" {
		mode = "auto"
	}
	storedKey := sessionKey
	if strings.HasPrefix(sessionKey, "__ephemeral_") && res.SessionID != "" {
		storedKey = res.SessionID
	}
	handle := &SessionHandle{
		Key:             storedKey,
		SessionID:       res.SessionID,
		Cwd:             cwdStr,
		Model:           effective.Model,
		ThoughtLevel:    effective.ThoughtLevel,
		Mode:            mode,
		LastUsed:        time.Now(),
		Warnings:        warnings,
		ConfigOptions:   opts,
		AvailableModels: res.Models,
		AvailableModes:  modes,
		clientRef:       client,
	}

	m.stateMu.Lock()
	defer m.stateMu.Unlock()
	m.sessions[storedKey] = handle
	m.bySessionID[handle.SessionID] = handle
	m.evictOverCapacityLocked(ctx, handle)
	return handle, nil
}

func (m *Manager) applySettings(ctx context.Context, client *Client, res SessionResult, target SessionSettings) (SessionSettings, []string, []map[string]any, error) {
	var warnings []string
	options := res.ConfigOptions
	sid := res.SessionID

	modelOpt := findOption(options, "model")
	currentModel := firstNonEmpty(currentValue(modelOpt), res.CurrentModelID)
	desiredModel := firstNonEmpty(target.Model, currentModel)
	inferredThought := ""

	if desiredModel != "" && currentModel != desiredModel {
		valid := optionValues(modelOpt)
		if len(valid) > 0 && !slices.Contains(valid, desiredModel) {
			for _, suffix := range []string{"-xhigh", "-high", "-medium", "-low"} {
				if strings.HasSuffix(desiredModel, suffix) {
					candidate := strings.TrimSuffix(desiredModel, suffix)
					if slices.Contains(valid, candidate) {
						desiredModel = candidate
						inferredThought = suffix[1:]
						break
					}
				}
			}
		}
		if len(valid) > 0 && !slices.Contains(valid, desiredModel) {
			warnings = append(warnings, fmt.Sprintf("model %q unavailable; keeping %q", desiredModel, currentModel))
		} else if desiredModel != currentModel {
			updatedOpts, err := client.SetConfigOption(ctx, sid, "model", desiredModel)
			if err != nil {
				return SessionSettings{}, nil, nil, err
			}
			options = updatedOpts
			currentModel = desiredModel
		}
	}

	thoughtOpt := findOption(options, "thought_level")
	currentThought := currentValue(thoughtOpt)
	desiredThought := firstNonEmpty(target.ThoughtLevel, inferredThought, currentThought)
	chosenThought := currentThought

	if desiredThought != "" && currentThought != desiredThought {
		validT := optionValues(thoughtOpt)
		if slices.Contains(validT, desiredThought) {
			chosenThought = desiredThought
		} else if len(validT) > 0 {
			fallback := ""
			for _, pref := range thoughtPreference {
				if slices.Contains(validT, pref) {
					fallback = pref
					break
				}
			}
			if fallback == "" {
				fallback = validT[0]
			}
			chosenThought = fallback
			warnings = append(warnings, fmt.Sprintf("thought level %q unavailable for this model; using %q", desiredThought, chosenThought))
		}
		if chosenThought != "" && chosenThought != currentThought {
			updatedOpts, err := client.SetConfigOption(ctx, sid, "thought_level", chosenThought)
			if err != nil {
				return SessionSettings{}, nil, nil, err
			}
			options = updatedOpts
		}
	}

	modeOpt := findOption(options, "mode")
	currentMode := firstNonEmpty(res.CurrentModeID, currentValue(modeOpt), target.Mode, "auto")
	availableModes := res.Modes
	if len(availableModes) == 0 {
		availableModes = optionValues(modeOpt)
	}
	desiredMode := firstNonEmpty(target.Mode, currentMode)
	if len(availableModes) > 0 && !slices.Contains(availableModes, desiredMode) {
		warnings = append(warnings, fmt.Sprintf("mode %q unavailable; keeping %q", desiredMode, currentMode))
		desiredMode = currentMode
	} else if desiredMode != currentMode {
		if err := client.SetMode(ctx, sid, desiredMode); err != nil {
			return SessionSettings{}, nil, nil, err
		}
		currentMode = desiredMode
	}

	return SessionSettings{
		Model:        currentModel,
		ThoughtLevel: chosenThought,
		Mode:         currentMode,
	}, warnings, options, nil
}

func (m *Manager) executePromptLocked(ctx context.Context, handle *SessionHandle, blocks []map[string]any, onUpdate UpdateSink) (PromptResult, error) {
	client, err := m.ensureClient(ctx)
	if err != nil {
		return PromptResult{}, err
	}
	if client.ConsumeCancelTimedOut(handle.SessionID) {
		m.stateMu.Lock()
		stale := m.closeClientClearSessionsLocked()
		m.stateMu.Unlock()
		if stale != nil {
			_ = stale.Close()
		}
		return PromptResult{}, &ClientError{Message: "previous prompt cancellation timed out; session evicted — retry to resume"}
	}

	sendBlocks, err := filterBlocksForCapabilities(client, blocks)
	if err != nil {
		return PromptResult{}, err
	}

	acc := newTurnAccumulator(onUpdate, &m.subWG)
	m.stateMu.Lock()
	m.accumulators[handle.SessionID] = acc
	m.stateMu.Unlock()

	defer func() {
		acc.extraSink.close()
		m.stateMu.Lock()
		delete(m.accumulators, handle.SessionID)
		m.stateMu.Unlock()
	}()

	promptCtx := ctx
	if _, hasDeadline := ctx.Deadline(); !hasDeadline && m.config.TimeoutS > 0 {
		var cancel context.CancelFunc
		promptCtx, cancel = context.WithTimeout(ctx, time.Duration(m.config.TimeoutS*float64(time.Second)))
		defer cancel()
	}

	started := time.Now()
	stopReason, err := client.Prompt(promptCtx, handle.SessionID, sendBlocks)
	acc.extraSink.drain(promptUpdateDrainGrace)
	m.drainSubscribers(handle.SessionID, promptUpdateDrainGrace)
	if err != nil {
		if client.ConsumeCancelTimedOut(handle.SessionID) {
			m.stateMu.Lock()
			stale := m.closeClientClearSessionsLocked()
			m.stateMu.Unlock()
			if stale != nil {
				_ = stale.Close()
			}
		}
		return PromptResult{StopReason: stopReason, SessionID: handle.SessionID}, err
	}
	elapsed := time.Since(started).Seconds()

	m.stateMu.Lock()
	handle.LastUsed = time.Now()
	warnings := append([]string(nil), handle.Warnings...)
	m.stateMu.Unlock()

	return buildResult(acc, handle, warnings, stopReason, elapsed), nil
}

func (m *Manager) evictOverCapacityLocked(_ context.Context, keep *SessionHandle) {
	for len(m.sessions) > maxSessions {
		var stale *SessionHandle
		for _, h := range m.sessions {
			if h == keep {
				continue
			}
			if _, active := m.accumulators[h.SessionID]; active {
				continue
			}
			if stale == nil || h.LastUsed.Before(stale.LastUsed) {
				stale = h
			}
		}
		if stale == nil {
			return
		}
		delete(m.sessions, stale.Key)
		delete(m.bySessionID, stale.SessionID)
		if !m.closed && m.client != nil && m.client.IsAlive() {
			m.evictWG.Add(1)
			go func(c *Client, sid string) {
				defer m.evictWG.Done()
				_ = c.CloseSession(context.Background(), sid)
			}(m.client, stale.SessionID)
		}
	}
}

func filterBlocksForCapabilities(client *Client, blocks []map[string]any) ([]map[string]any, error) {
	init := client.InitializeResult()
	if init == nil {
		return blocks, nil
	}
	caps := asMap(init.Raw["agentCapabilities"])
	promptCaps := asMap(caps["promptCapabilities"])
	if imgAllowed, ok := promptCaps["image"].(bool); ok && !imgAllowed {
		kept := make([]map[string]any, 0, len(blocks))
		for _, b := range blocks {
			if asString(b["type"]) != "image" {
				kept = append(kept, b)
			}
		}
		if len(kept) == 0 && len(blocks) > 0 {
			return nil, &ClientError{Message: "prompt contained only image blocks, which this agent does not accept"}
		}
		return kept, nil
	}
	return blocks, nil
}

func buildResult(acc *turnAccumulator, handle *SessionHandle, handleWarnings []string, stopReason string, elapsed float64) PromptResult {
	postText, allText, toolCalls, attachments, ctxUsed, ctxSize := acc.snapshot()
	warnings := append([]string(nil), handleWarnings...)

	text := postText
	if strings.TrimSpace(text) == "" {
		text = allText
	}
	if strings.TrimSpace(text) == "" && len(toolCalls) > 0 {
		last := toolCalls[len(toolCalls)-1]
		label := firstNonEmpty(last.Title, last.Summary, "tool")
		text = fmt.Sprintf("Completed %d tool call(s); last: %s", len(toolCalls), label)
	}
	if truncated, didTruncate := truncateRunes(text, textCapChars); didTruncate {
		text = truncated + "\n[truncated]"
		warnings = append(warnings, "result text truncated")
	}
	return PromptResult{
		Text:        text,
		Attachments: attachments,
		ToolCalls:   toolCalls,
		StopReason:  stopReason,
		SessionID:   handle.SessionID,
		Warnings:    warnings,
		ContextUsed: ctxUsed,
		ContextSize: ctxSize,
		ElapsedS:    elapsed,
	}
}

func needsSettingsUpdate(h *SessionHandle, target SessionSettings) bool {
	return (target.Model != "" && target.Model != h.Model) ||
		(target.ThoughtLevel != "" && target.ThoughtLevel != h.ThoughtLevel) ||
		(target.Mode != "" && target.Mode != h.Mode)
}

func findOption(options []map[string]any, optionID string) map[string]any {
	for _, item := range options {
		if asString(item["id"]) == optionID {
			return item
		}
	}
	return nil
}

func optionValues(option map[string]any) []string {
	if option == nil {
		return nil
	}
	raw, ok := option["options"].([]any)
	if !ok {
		return nil
	}
	var out []string
	for _, item := range raw {
		m := asMap(item)
		if m["value"] != nil {
			out = append(out, fmt.Sprint(m["value"]))
		}
	}
	return out
}

func currentValue(option map[string]any) string {
	if option == nil || option["currentValue"] == nil {
		return ""
	}
	return fmt.Sprint(option["currentValue"])
}

func pickAllowOption(options []PermissionOption) string {
	for _, opt := range options {
		if opt.Kind == "allow_once" {
			return opt.OptionID
		}
	}
	for _, preferred := range []string{"allow_once", "allow"} {
		for _, opt := range options {
			if opt.OptionID == preferred && opt.Kind != "allow_always" {
				return opt.OptionID
			}
		}
	}
	for _, opt := range options {
		if strings.Contains(opt.OptionID, "allow") && !strings.Contains(opt.OptionID, "always") && opt.Kind != "allow_always" {
			return opt.OptionID
		}
	}
	return ""
}

type boundedRuneWriter struct {
	buf       strings.Builder
	remaining int
	full      bool
}

func newBoundedRuneWriter(maxRunes int) *boundedRuneWriter {
	w := &boundedRuneWriter{remaining: maxRunes}
	if maxRunes <= 0 {
		w.full = true
		return w
	}
	w.buf.Grow(min(maxRunes*2, 1024))
	return w
}

func (w *boundedRuneWriter) writeRune(r rune) {
	if w.full {
		return
	}
	w.buf.WriteRune(r)
	w.remaining--
	if w.remaining <= 0 {
		w.full = true
	}
}

func (w *boundedRuneWriter) writeASCII(s string) {
	for i := 0; i < len(s) && !w.full; i++ {
		w.buf.WriteByte(s[i])
		w.remaining--
		if w.remaining <= 0 {
			w.full = true
		}
	}
}

func (w *boundedRuneWriter) writeJSONString(s string) {
	w.writeRune('"')
	for _, r := range s {
		if w.full {
			return
		}
		switch r {
		case '"':
			w.writeASCII(`\"`)
		case '\\':
			w.writeASCII(`\\`)
		case '\n':
			w.writeASCII(`\n`)
		case '\r':
			w.writeASCII(`\r`)
		case '\t':
			w.writeASCII(`\t`)
		default:
			if r < 0x20 {
				w.writeASCII(`\u00`)
				const hex = "0123456789abcdef"
				w.writeRune(rune(hex[(r>>4)&0xf]))
				w.writeRune(rune(hex[r&0xf]))
			} else {
				w.writeRune(r)
			}
		}
	}
	w.writeRune('"')
}

func (w *boundedRuneWriter) writeValue(v any, depth int) {
	if w.full {
		return
	}
	if depth > maxSummaryDepth {
		w.writeASCII(`"..."`)
		return
	}
	switch t := v.(type) {
	case nil:
		w.writeASCII("null")
	case bool:
		if t {
			w.writeASCII("true")
		} else {
			w.writeASCII("false")
		}
	case string:
		w.writeJSONString(t)
	case float64:
		w.writeASCII(strconv.FormatFloat(t, 'f', -1, 64))
	case float32:
		w.writeASCII(strconv.FormatFloat(float64(t), 'f', -1, 32))
	case int:
		w.writeASCII(strconv.Itoa(t))
	case int64:
		w.writeASCII(strconv.FormatInt(t, 10))
	case uint:
		w.writeASCII(strconv.FormatUint(uint64(t), 10))
	case uint64:
		w.writeASCII(strconv.FormatUint(t, 10))
	case json.Number:
		w.writeASCII(t.String())
	case []any:
		w.writeRune('[')
		for i, item := range t {
			if w.full {
				return
			}
			if i > 0 {
				w.writeRune(',')
			}
			w.writeValue(item, depth+1)
		}
		w.writeRune(']')
	case map[string]any:
		w.writeRune('{')
		first := true
		if len(t) <= 64 {
			keys := make([]string, 0, len(t))
			for k := range t {
				keys = append(keys, k)
			}
			slices.Sort(keys)
			for _, k := range keys {
				if w.full {
					return
				}
				if !first {
					w.writeRune(',')
				}
				first = false
				w.writeJSONString(k)
				w.writeRune(':')
				w.writeValue(t[k], depth+1)
			}
		} else {
			for k, val := range t {
				if w.full {
					return
				}
				if !first {
					w.writeRune(',')
				}
				first = false
				w.writeJSONString(k)
				w.writeRune(':')
				w.writeValue(val, depth+1)
			}
		}
		w.writeRune('}')
	default:
		b, err := json.Marshal(v)
		if err != nil {
			for _, r := range fmt.Sprint(v) {
				if w.full {
					return
				}
				w.writeRune(r)
			}
			return
		}
		for _, r := range string(b) {
			if w.full {
				return
			}
			w.writeRune(r)
		}
	}
}

func summaryText(update map[string]any) string {
	for _, key := range []string{"rawOutput", "content", "rawInput", "args"} {
		v, ok := update[key]
		if !ok || v == nil {
			continue
		}
		if s, isStr := v.(string); isStr {
			truncated, _ := truncateRunes(s, summaryCapChars)
			return truncated
		}
		w := newBoundedRuneWriter(summaryCapChars)
		w.writeValue(v, 0)
		return w.buf.String()
	}
	return ""
}

func truncateRunes(s string, maxRunes int) (string, bool) {
	if maxRunes <= 0 {
		return "", len(s) > 0
	}
	if utf8.RuneCountInString(s) <= maxRunes {
		return s, false
	}
	n := 0
	for i := range s {
		if n == maxRunes {
			return s[:i], true
		}
		n++
	}
	return s, false
}

func firstNonEmpty(vals ...string) string {
	for _, v := range vals {
		if v != "" {
			return v
		}
	}
	return ""
}

func asInt(v any) (int, bool) {
	switch t := v.(type) {
	case float64:
		return int(t), true
	case int:
		return t, true
	case int64:
		return int(t), true
	default:
		return 0, false
	}
}
