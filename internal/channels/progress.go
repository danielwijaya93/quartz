package channels

import (
	"context"
	"encoding/json"
	"fmt"
	"log"
	"regexp"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/danielwijaya93/quartz/internal/sudo"
)

const (
	defaultProgressFlushInterval = 1500 * time.Millisecond
	defaultSudoPollInterval      = 2 * time.Second
	maxVisibleProgressSteps      = 12
	maxPlanEntries               = 50
	maxStepTextRunes             = 120
)

// ProgressSink is the subset of StatusClient used by ProgressTracker (enables unit testing).
type ProgressSink interface {
	UpsertProgress(ctx context.Context, payload ProgressDraftPayload) error
}

// ProgressTrackerConfig configures a per-turn ProgressTracker.
type ProgressTrackerConfig struct {
	RFCMessageID    string
	AgentName       string
	AgentEmail      string
	FlushInterval   time.Duration
	SudoPollEvery   time.Duration
	SudoReqSock     string
	SudoStatusFn    func(reqID string) (map[string]any, error)
	SudoListPending func() (map[string]any, error)
}

type trackedToolStep struct {
	ID     string
	State  string
	Text   string
	Active bool
}

// ProgressTracker streams live tool-call steps and quartz sudo biometric approval
// prompts into a thread's $draft+qz-progress card via quartz-mail's status socket.
type ProgressTracker struct {
	ctx             context.Context
	cancel          context.CancelFunc
	sink            ProgressSink
	rfcMessageID    string
	agentName       string
	agentEmail      string
	flushInterval   time.Duration
	sudoPollEvery   time.Duration
	sudoStatusFn    func(reqID string) (map[string]any, error)
	sudoListPending func() (map[string]any, error)

	mu            sync.Mutex
	steps         []trackedToolStep
	todos         []ProgressStep
	startedAt     time.Time
	stepIndex     map[string]int
	statusLine    string
	approval      *ProgressApproval
	approvalReqID string
	seenSudoIDs   map[string]bool
	resolvedSudo  map[string]bool
	syncWatcherOn bool

	dirty          bool
	flushImmediate bool
	lastFlush      time.Time
	flushRunning   bool
	flushWake      chan struct{}
	closed         bool
	flushWG        sync.WaitGroup
	watcherWG      sync.WaitGroup
	syntheticID    int
}

// NewProgressTracker creates a ProgressTracker bound to turnCtx.
// Returns nil if sink is nil or cfg.RFCMessageID is empty.
func NewProgressTracker(turnCtx context.Context, sink ProgressSink, cfg ProgressTrackerConfig) *ProgressTracker {
	msgID := strings.TrimSpace(cfg.RFCMessageID)
	if sink == nil || msgID == "" {
		return nil
	}
	if turnCtx == nil {
		turnCtx = context.Background()
	}
	ctx, cancel := context.WithCancel(turnCtx)

	flushInterval := cfg.FlushInterval
	if flushInterval <= 0 {
		flushInterval = defaultProgressFlushInterval
	}
	sudoPoll := cfg.SudoPollEvery
	if sudoPoll <= 0 {
		sudoPoll = defaultSudoPollInterval
	}
	reqSock := strings.TrimSpace(cfg.SudoReqSock)
	if reqSock == "" {
		reqSock = sudo.DefaultReqSock
	}
	statusFn := cfg.SudoStatusFn
	if statusFn == nil {
		statusFn = func(reqID string) (map[string]any, error) {
			return sudo.IPCCall(reqSock, map[string]any{
				"action":     "status",
				"request_id": reqID,
			}, 3*time.Second)
		}
	}
	listPendingFn := cfg.SudoListPending
	if listPendingFn == nil {
		listPendingFn = func() (map[string]any, error) {
			return sudo.IPCCall(reqSock, map[string]any{
				"action": "list_pending",
			}, 3*time.Second)
		}
	}

	return &ProgressTracker{
		ctx:             ctx,
		cancel:          cancel,
		sink:            sink,
		rfcMessageID:    msgID,
		agentName:       cfg.AgentName,
		agentEmail:      cfg.AgentEmail,
		flushInterval:   flushInterval,
		sudoPollEvery:   sudoPoll,
		sudoStatusFn:    statusFn,
		sudoListPending: listPendingFn,
		stepIndex:       make(map[string]int),
		startedAt:       time.Now(),
		statusLine:      "Working…",
		seenSudoIDs:     make(map[string]bool),
		resolvedSudo:    make(map[string]bool),
		flushWake:       make(chan struct{}, 1),
	}
}

// Start publishes the initial qz-running live progress draft.
func (t *ProgressTracker) Start() {
	if t == nil {
		return
	}
	t.flushNow()
}

// PendingApprovalReqID returns the active quartz sudo request_id if the turn
// still has an unresolved biometric approval waiting for the user.
func (t *ProgressTracker) PendingApprovalReqID() string {
	if t == nil {
		return ""
	}
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.approval == nil {
		return ""
	}
	return t.approvalReqID
}

// FormatSudoResolutionPrompt builds the automatic continuation prompt delivered
// to the agent when a post-turn quartz sudo request is approved, denied, or expired.
func FormatSudoResolutionPrompt(reqID string, res map[string]any) string {
	status, _ := res["status"].(string)
	if status == "" {
		status = "resolved"
	}
	var b strings.Builder
	fmt.Fprintf(&b, "[quartz-sudo] Request %s resolved with status: %s", reqID, status)

	resultMap, _ := res["result"].(map[string]any)
	if resultMap == nil {
		resultMap = res
	}
	if ec, ok := resultMap["exit_code"]; ok && ec != nil {
		fmt.Fprintf(&b, " (exit_code=%v)", ec)
	}
	b.WriteByte('\n')
	if out, _ := resultMap["stdout"].(string); strings.TrimSpace(out) != "" {
		fmt.Fprintf(&b, "stdout:\n%s\n", strings.TrimSpace(out))
	}
	if errOut, _ := resultMap["stderr"].(string); strings.TrimSpace(errOut) != "" {
		fmt.Fprintf(&b, "stderr:\n%s\n", strings.TrimSpace(errOut))
	}
	if errMsg, _ := resultMap["error"].(string); strings.TrimSpace(errMsg) != "" {
		fmt.Fprintf(&b, "error: %s\n", strings.TrimSpace(errMsg))
	}
	b.WriteString("\nContinue automatically with any remaining steps or report the final result.")
	return b.String()
}

// WatchApprovalAfterTurn spawns a bounded background watcher (up to 6 minutes)
// that polls quartz sudo status after a turn ends with a pending approval;
// once approved, denied, or expired, it removes the progress card and either
// invokes onResolved (to auto-resume the agent) or marks the thread qz-done/qz-error.
func WatchApprovalAfterTurn(
	ctx context.Context,
	statusClient *StatusClient,
	rfcMsgID string,
	reqID string,
	sudoStatusFn func(string) (map[string]any, error),
	onResolved func(reqID string, res map[string]any),
) {
	if statusClient == nil || strings.TrimSpace(rfcMsgID) == "" || strings.TrimSpace(reqID) == "" {
		return
	}
	go watchApprovalAfterTurn(ctx, statusClient, rfcMsgID, reqID, sudoStatusFn, onResolved)
}

func watchApprovalAfterTurn(
	ctx context.Context,
	statusClient *StatusClient,
	rfcMsgID string,
	reqID string,
	sudoStatusFn func(string) (map[string]any, error),
	onResolved func(reqID string, res map[string]any),
) {
	if statusClient == nil || strings.TrimSpace(rfcMsgID) == "" || strings.TrimSpace(reqID) == "" {
		return
	}
	if sudoStatusFn == nil {
		sudoStatusFn = func(id string) (map[string]any, error) {
			return sudo.IPCCall(sudo.DefaultReqSock, map[string]any{
				"action":     "status",
				"request_id": id,
			}, 3*time.Second)
		}
	}
	watchCtx, cancel := context.WithTimeout(ctx, 6*time.Minute)
	defer cancel()
	ticker := time.NewTicker(defaultSudoPollInterval)
	defer ticker.Stop()
	for {
		select {
		case <-watchCtx.Done():
			return
		case <-ticker.C:
			res, err := sudoStatusFn(reqID)
			if err != nil || res == nil {
				continue
			}
			st, _ := res["status"].(string)
			ok, hasOK := res["ok"].(bool)
			if (st != "" && st != "pending") || (hasOK && !ok) {
				if err := statusClient.DeleteProgress(context.Background(), rfcMsgID); err != nil {
					log.Printf("channels: post-approval delete progress failed for %s: %v", rfcMsgID, err)
				}
				if onResolved != nil {
					onResolved(reqID, res)
					return
				}
				nextStatus := "qz-done"
				if st == "denied" || st == "expired" || st == "failed" {
					nextStatus = "qz-error"
				}
				if err := statusClient.SetStatus(context.Background(), rfcMsgID, nextStatus); err != nil {
					log.Printf("channels: post-approval set status %s failed for %s: %v", nextStatus, rfcMsgID, err)
				}
				return
			}
		}
	}
}

// Close stops all timers and background watchers and waits for any in-flight
// upsert to finish so the caller can safely delete the progress draft afterward.
func (t *ProgressTracker) Close() {
	if t == nil {
		return
	}
	t.mu.Lock()
	if t.closed {
		t.mu.Unlock()
		return
	}
	t.closed = true
	t.mu.Unlock()

	t.cancel()
	t.watcherWG.Wait()
	t.flushWG.Wait()
}

// HandleACPUpdate processes a raw ACP session/update notification payload.
func (t *ProgressTracker) HandleACPUpdate(update map[string]any) {
	if t == nil || update == nil {
		return
	}
	kind, _ := update["sessionUpdate"].(string)
	if kind == "plan" {
		t.recordPlan(update)
		return
	}
	if kind != "tool_call" && kind != "tool_call_update" {
		return
	}
	toolID := extractString(update, "toolCallId", "tool_call_id")
	title := extractString(update, "title")
	toolKind := extractString(update, "kind")
	status := extractString(update, "status")
	inputVal := firstPresentField(update, "rawInput", "args")
	outputVal := firstPresentField(update, "rawOutput", "content")

	t.recordToolCall(toolID, title, toolKind, status, inputVal, outputVal)
}

// recordPlan stores the agent's plan from a standard ACP `plan` session update
// (full-list snapshot: entries carry content + pending/in_progress/completed
// status). An empty entries list clears the plan. Agents that never emit
// `plan` (e.g. Antigravity today) simply leave todos empty and the card
// falls back to the tool-call activity steps.
func (t *ProgressTracker) recordPlan(update map[string]any) {
	entries, _ := update["entries"].([]any)
	todos := make([]ProgressStep, 0, len(entries))
	for _, raw := range entries {
		m, _ := raw.(map[string]any)
		if m == nil {
			continue
		}
		text := formatStepText(extractString(m, "content", "text"), "")
		if text == "" {
			continue
		}
		state := "pending"
		switch strings.ToLower(strings.TrimSpace(extractString(m, "status"))) {
		case "completed":
			state = "done"
		case "in_progress", "active", "running":
			state = "active"
		case "failed", "error":
			state = "error"
		}
		todos = append(todos, ProgressStep{State: state, Text: text})
		if len(todos) >= maxPlanEntries {
			break
		}
	}

	t.mu.Lock()
	defer t.mu.Unlock()
	if t.closed {
		return
	}
	t.todos = todos
	t.scheduleFlushLocked(false)
}

// RecordToolCall records or updates an individual tool-call step and inspects
// tool inputs/outputs for quartz sudo approval prompts.
func (t *ProgressTracker) RecordToolCall(id, title, kind, status, inputText, outputText string) {
	t.recordToolCall(id, title, kind, status, inputText, outputText)
}

func (t *ProgressTracker) recordToolCall(id, title, kind, status string, inputVal, outputVal any) {
	if t == nil {
		return
	}

	stepState := mapToolStatusToStepState(status)
	stepText := formatStepText(title, kind)

	var detectedReqID string
	var detectedApproval *ProgressApproval
	if outputVal != nil {
		detectedReqID, detectedApproval = DetectSudoApprovalValue(outputVal)
	}

	startSyncWatch := false

	t.mu.Lock()
	if t.closed {
		t.mu.Unlock()
		return
	}
	if id == "" {
		t.syntheticID++
		id = fmt.Sprintf("step-%d", t.syntheticID)
	}
	if idx, ok := t.stepIndex[id]; ok {
		if stepText != "" {
			t.steps[idx].Text = stepText
		}
		if status != "" || t.steps[idx].State == "" {
			t.steps[idx].State = stepState
		}
		t.steps[idx].Active = t.steps[idx].State == "active"
	} else {
		if stepText == "" {
			stepText = "Running tool…"
		}
		t.stepIndex[id] = len(t.steps)
		t.steps = append(t.steps, trackedToolStep{
			ID:     id,
			State:  stepState,
			Text:   stepText,
			Active: stepState == "active",
		})
	}

	if stepState == "active" && !t.syncWatcherOn && looksLikeSyncSudoReqValue(title, inputVal) {
		t.syncWatcherOn = true
		startSyncWatch = true
	}

	t.scheduleFlushLocked(false)
	t.mu.Unlock()

	if detectedReqID != "" && detectedApproval != nil {
		t.activateSudoApproval(detectedReqID, detectedApproval)
	}
	if startSyncWatch {
		t.startSyncSudoWatcher()
	}
}

// SetApproval marks the thread qz-needs-approval and immediately flushes the
// progress card with the biometric approval block.
func (t *ProgressTracker) SetApproval(reqID string, approval *ProgressApproval) {
	if t == nil || approval == nil || strings.TrimSpace(approval.URL) == "" {
		return
	}
	t.mu.Lock()
	if t.closed {
		t.mu.Unlock()
		return
	}
	cp := *approval
	t.approval = &cp
	t.approvalReqID = reqID
	t.statusLine = "Waiting for biometric approval"
	t.dirty = true
	t.mu.Unlock()

	t.flushNow()
}

// ClearApproval clears the active approval block (if reqID matches or is empty)
// and immediately reverts the thread status to qz-running.
func (t *ProgressTracker) ClearApproval(reqID string) {
	if t == nil {
		return
	}
	t.mu.Lock()
	if t.closed || t.approval == nil {
		t.mu.Unlock()
		return
	}
	if reqID != "" && t.approvalReqID != "" && t.approvalReqID != reqID {
		t.mu.Unlock()
		return
	}
	if reqID != "" {
		t.resolvedSudo[reqID] = true
	}
	t.approval = nil
	t.approvalReqID = ""
	t.statusLine = "Working…"
	t.dirty = true
	t.mu.Unlock()

	t.flushNow()
}

func (t *ProgressTracker) activateSudoApproval(reqID string, base *ProgressApproval) {
	t.mu.Lock()
	if t.closed || t.resolvedSudo[reqID] || t.seenSudoIDs[reqID] {
		t.mu.Unlock()
		return
	}
	t.seenSudoIDs[reqID] = true
	t.mu.Unlock()

	enriched := *base
	if res, err := t.sudoStatusFn(reqID); err == nil && res != nil {
		if st, _ := res["status"].(string); st != "" && st != "pending" {
			t.mu.Lock()
			t.resolvedSudo[reqID] = true
			t.mu.Unlock()
			return
		}
		enrichApprovalFromStatus(&enriched, res)
	}

	t.SetApproval(reqID, &enriched)

	t.watcherWG.Add(1)
	go func() {
		defer t.watcherWG.Done()
		t.watchSudoRequest(reqID)
	}()
}

func (t *ProgressTracker) watchSudoRequest(reqID string) {
	ticker := time.NewTicker(t.sudoPollEvery)
	defer ticker.Stop()
	for {
		select {
		case <-t.ctx.Done():
			return
		case <-ticker.C:
			res, err := t.sudoStatusFn(reqID)
			if err != nil || res == nil {
				continue
			}
			st, _ := res["status"].(string)
			if st != "" && st != "pending" {
				t.ClearApproval(reqID)
				return
			}
			if ok, hasOK := res["ok"].(bool); hasOK && !ok {
				t.ClearApproval(reqID)
				return
			}
		}
	}
}

func (t *ProgressTracker) startSyncSudoWatcher() {
	t.watcherWG.Add(1)
	go func() {
		defer t.watcherWG.Done()
		defer func() {
			t.mu.Lock()
			t.syncWatcherOn = false
			t.mu.Unlock()
		}()

		ticker := time.NewTicker(t.sudoPollEvery)
		defer ticker.Stop()

		checkOnce := func() bool {
			res, err := t.sudoListPending()
			if err != nil || res == nil {
				return false
			}
			ok, _ := res["ok"].(bool)
			if !ok {
				return false
			}
			rawList, _ := res["requests"].([]any)
			for _, item := range rawList {
				m, _ := item.(map[string]any)
				if m == nil {
					continue
				}
				rid, _ := m["request_id"].(string)
				u, _ := m["url"].(string)
				if rid == "" || u == "" {
					continue
				}
				app := &ProgressApproval{URL: u}
				enrichApprovalFromStatus(app, m)
				t.activateSudoApproval(rid, app)
				return true
			}
			return false
		}

		// Quick initial check after a short grace period for the broker to register the request.
		// Polling is kept here rather than adding a long-poll wait_status RPC on req.sock,
		// because req.sock holds a small fixed connection semaphore (16 slots) and tracks
		// activeConns for broker idle shutdown.
		select {
		case <-t.ctx.Done():
			return
		case <-time.After(350 * time.Millisecond):
		}
		if checkOnce() {
			return
		}

		for {
			select {
			case <-t.ctx.Done():
				return
			case <-ticker.C:
				if !t.hasActiveSteps() {
					return
				}
				if checkOnce() {
					return
				}
			}
		}
	}()
}

func (t *ProgressTracker) hasActiveSteps() bool {
	t.mu.Lock()
	defer t.mu.Unlock()
	for _, s := range t.steps {
		if s.Active {
			return true
		}
	}
	return false
}

func (t *ProgressTracker) scheduleFlushLocked(immediate bool) {
	if t.closed {
		return
	}
	t.dirty = true
	if immediate {
		t.flushImmediate = true
	}
	select {
	case t.flushWake <- struct{}{}:
	default:
	}
	if !t.flushRunning {
		t.flushRunning = true
		t.flushWG.Add(1)
		go t.flushLoop()
	}
}

func (t *ProgressTracker) flushLoop() {
	defer t.flushWG.Done()
	var timer *time.Timer
	stopTimer := func() {
		if timer != nil {
			if !timer.Stop() {
				select {
				case <-timer.C:
				default:
				}
			}
			timer = nil
		}
	}
	defer stopTimer()

	for {
		t.mu.Lock()
		if t.closed {
			t.flushRunning = false
			t.mu.Unlock()
			return
		}
		if !t.dirty {
			t.mu.Unlock()
			select {
			case <-t.ctx.Done():
				t.mu.Lock()
				t.flushRunning = false
				t.mu.Unlock()
				return
			case <-t.flushWake:
				continue
			}
		}
		if !t.flushImmediate && !t.lastFlush.IsZero() {
			wait := t.flushInterval - time.Since(t.lastFlush)
			if wait > 0 {
				t.mu.Unlock()
				stopTimer()
				timer = time.NewTimer(wait)
				select {
				case <-t.ctx.Done():
					t.mu.Lock()
					t.flushRunning = false
					t.mu.Unlock()
					return
				case <-t.flushWake:
					continue
				case <-timer.C:
					timer = nil
					continue
				}
			}
		}
		if t.closed {
			t.flushRunning = false
			t.mu.Unlock()
			return
		}
		payload := t.buildPayloadLocked()
		t.dirty = false
		t.flushImmediate = false
		t.lastFlush = time.Now()
		t.mu.Unlock()

		if err := t.sink.UpsertProgress(t.ctx, payload); err != nil {
			log.Printf("channels: progress upsert failed for %s: %v", t.rfcMessageID, err)
		}
	}
}

func (t *ProgressTracker) buildPayloadLocked() ProgressDraftPayload {
	status := "qz-running"
	if t.approval != nil {
		status = "qz-needs-approval"
	}
	var steps []ProgressStep
	if len(t.steps) == 0 {
		steps = []ProgressStep{{State: "active", Text: "Processing your request…"}}
	} else if len(t.steps) <= maxVisibleProgressSteps {
		steps = make([]ProgressStep, len(t.steps))
		for i, s := range t.steps {
			steps[i] = ProgressStep{State: s.State, Text: s.Text}
		}
	} else {
		trimmed := len(t.steps) - (maxVisibleProgressSteps - 1)
		steps = make([]ProgressStep, 0, maxVisibleProgressSteps)
		steps = append(steps, ProgressStep{
			State: "done",
			Text:  fmt.Sprintf("Completed %d earlier step(s)", trimmed),
		})
		for _, s := range t.steps[trimmed:] {
			steps = append(steps, ProgressStep{State: s.State, Text: s.Text})
		}
	}

	var todos []ProgressStep
	if len(t.todos) > 0 {
		todos = make([]ProgressStep, len(t.todos))
		copy(todos, t.todos)
	}
	startedAt := ""
	if !t.startedAt.IsZero() {
		startedAt = t.startedAt.Format(time.RFC3339)
	}

	var appCopy *ProgressApproval
	if t.approval != nil {
		cp := *t.approval
		appCopy = &cp
	}

	return ProgressDraftPayload{
		RFCMessageID: t.rfcMessageID,
		AgentName:    t.agentName,
		AgentEmail:   t.agentEmail,
		StatusLine:   t.statusLine,
		Status:       status,
		Steps:        steps,
		Todos:        todos,
		StartedAt:    startedAt,
		Approval:     appCopy,
	}
}

func (t *ProgressTracker) flushNow() {
	t.mu.Lock()
	t.scheduleFlushLocked(true)
	t.mu.Unlock()
}

var (
	pendingLineRe = regexp.MustCompile(`(?i)\bpending\s+([a-zA-Z0-9_-]{8,})\s+(https?://[^\s"'<>]+)`)
	approveURLRe  = regexp.MustCompile(`(https?://[^\s"'<>]+/r/([a-zA-Z0-9_-]{8,}))`)
)

func detectSudoApprovalMap(obj map[string]any) (string, *ProgressApproval) {
	if obj == nil {
		return "", nil
	}
	reqID, _ := obj["request_id"].(string)
	u, _ := obj["url"].(string)
	u = normalizeApprovalURL(u, reqID)
	if reqID != "" && u != "" && isSafeSudoURL(u) {
		app := &ProgressApproval{URL: u}
		enrichApprovalFromStatus(app, obj)
		return reqID, app
	}
	return "", nil
}

// DetectSudoApprovalValue inspects a typed tool output value (string, map[string]any,
// or []any) directly without json.Marshal / json.Unmarshal round-trips.
func DetectSudoApprovalValue(v any) (string, *ProgressApproval) {
	return detectSudoApprovalValueDepth(v, 0)
}

func detectSudoApprovalValueDepth(v any, depth int) (string, *ProgressApproval) {
	if v == nil || depth > 4 {
		return "", nil
	}
	switch t := v.(type) {
	case string:
		return DetectSudoApproval(t)
	case map[string]any:
		if id, app := detectSudoApprovalMap(t); id != "" {
			return id, app
		}
		for _, key := range []string{"text", "output", "stdout", "stderr", "content", "result"} {
			if sub, ok := t[key]; ok && sub != nil {
				if id, app := detectSudoApprovalValueDepth(sub, depth+1); id != "" {
					return id, app
				}
			}
		}
	case []any:
		for _, item := range t {
			if id, app := detectSudoApprovalValueDepth(item, depth+1); id != "" {
				return id, app
			}
		}
	}
	return "", nil
}

// DetectSudoApproval inspects tool output text for a quartz sudo pending approval
// prompt (either `pending <req_id> <url>`, JSON `{"request_id":..., "url":...}`,
// or an explicit `/r/<req_id>` approval URL).
func DetectSudoApproval(output string) (string, *ProgressApproval) {
	if output == "" {
		return "", nil
	}
	hasReqID := strings.Contains(output, `"request_id"`)
	hasURL := strings.Contains(output, `"url"`)
	hasSlashR := strings.Contains(output, "/r/")
	hasPending := strings.Contains(output, "pending") || strings.Contains(output, "PENDING") || strings.Contains(output, "Pending")
	if !(hasReqID && hasURL) && !hasSlashR && !hasPending {
		return "", nil
	}

	trimmed := strings.TrimSpace(output)
	if trimmed == "" {
		return "", nil
	}

	// 1. Try JSON payload (e.g. `quartz sudo req --async --json`)
	if hasReqID && hasURL {
		if idx := strings.IndexByte(trimmed, '{'); idx >= 0 {
			var obj map[string]any
			if json.Unmarshal([]byte(trimmed[idx:]), &obj) == nil && obj != nil {
				if reqID, app := detectSudoApprovalMap(obj); reqID != "" {
					return reqID, app
				}
			}
		}
	}

	// 2. Try standard CLI async line: `pending <request_id> <url>`
	if hasPending {
		if m := pendingLineRe.FindStringSubmatch(trimmed); len(m) == 3 {
			reqID := m[1]
			u := normalizeApprovalURL(strings.TrimRight(m[2], ".,);]"), reqID)
			if u != "" && isSafeSudoURL(u) {
				return reqID, &ProgressApproval{URL: u}
			}
		}
	}

	// 3. Fallback: explicit `/r/<request_id>` URL
	if hasSlashR {
		if m := approveURLRe.FindStringSubmatch(trimmed); len(m) == 3 {
			reqID := m[2]
			u := normalizeApprovalURL(strings.TrimRight(m[1], ".,);]"), reqID)
			if u != "" && isSafeSudoURL(u) {
				return reqID, &ProgressApproval{URL: u}
			}
		}
	}

	return "", nil
}

// normalizeApprovalURL rebuilds an approval URL as <prefix>/r/<id>, dropping
// any trailing garbage captured after the ID. Tool output reaching the
// progress tracker can contain literal escaped sequences (e.g. a trailing
// `\n==` when a streamed line was JSON-escaped), which the URL regexes would
// otherwise capture verbatim; browsers then treat the backslash as a path
// separator and the sudo web handler rejects the ID as containing '/'.
func normalizeApprovalURL(raw string, reqID string) string {
	u := strings.TrimSpace(raw)
	idx := strings.Index(u, "/r/")
	if idx < 0 {
		return strings.TrimRight(u, ".,);]")
	}
	rest := u[idx+3:]
	end := len(rest)
	for i := 0; i < len(rest); i++ {
		c := rest[i]
		if (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '-' || c == '_' {
			continue
		}
		end = i
		break
	}
	id := rest[:end]
	if reqID != "" {
		id = reqID
	}
	if id == "" {
		return ""
	}
	return u[:idx+3] + id
}

func isSafeSudoURL(raw string) bool {
	u := strings.TrimSpace(raw)
	if strings.HasPrefix(u, "https://") {
		return true
	}
	if strings.HasPrefix(u, "http://localhost") || strings.HasPrefix(u, "http://127.0.0.1") || strings.HasPrefix(u, "http://[::1]") {
		return true
	}
	return false
}

func enrichApprovalFromStatus(app *ProgressApproval, m map[string]any) {
	if app == nil || m == nil {
		return
	}
	if rawURL, ok := m["url"].(string); ok && isSafeSudoURL(rawURL) {
		if normalized := normalizeApprovalURL(rawURL, ""); normalized != "" {
			app.URL = normalized
		}
	}
	if app.Binary == "" {
		if b, _ := m["resolved_binary"].(string); b != "" {
			app.Binary = b
		} else if b, _ := m["binary"].(string); b != "" {
			app.Binary = b
		}
	}
	if app.Reason == "" {
		if r, _ := m["reason"].(string); r != "" {
			app.Reason = r
		}
	}
	if app.ExpiresAt == "" {
		switch v := m["expires_in"].(type) {
		case float64:
			if v > 0 {
				app.ExpiresAt = fmt.Sprintf("%ds", int(v))
			}
		case int:
			if v > 0 {
				app.ExpiresAt = fmt.Sprintf("%ds", v)
			}
		}
	}
}

func looksLikeSyncSudoReqValue(title string, rawInput any) bool {
	var hasSudoReq, hasAsync bool
	scan := func(s string) {
		if s == "" {
			return
		}
		if strings.Contains(s, "sudo req") || strings.Contains(strings.ToLower(s), "sudo req") {
			hasSudoReq = true
		}
		if strings.Contains(s, "--async") || strings.Contains(strings.ToLower(s), "--async") {
			hasAsync = true
		}
	}
	scan(title)
	if !hasAsync && rawInput != nil {
		var walk func(v any, depth int)
		walk = func(v any, depth int) {
			if hasAsync || depth > 3 || v == nil {
				return
			}
			switch t := v.(type) {
			case string:
				scan(t)
			case map[string]any:
				for k, val := range t {
					scan(k)
					walk(val, depth+1)
					if hasAsync {
						return
					}
				}
			case []any:
				for _, item := range t {
					walk(item, depth+1)
					if hasAsync {
						return
					}
				}
			}
		}
		walk(rawInput, 0)
	}
	return hasSudoReq && !hasAsync
}

func mapToolStatusToStepState(status string) string {
	switch strings.ToLower(strings.TrimSpace(status)) {
	case "completed", "done", "succeeded", "success":
		return "done"
	case "failed", "error", "cancelled", "canceled":
		return "error"
	case "pending", "queued":
		return "pending"
	default:
		return "active"
	}
}

func formatStepText(title, kind string) string {
	text := strings.TrimSpace(title)
	if text == "" {
		text = strings.TrimSpace(kind)
	}
	if text == "" {
		return ""
	}
	text = strings.Join(strings.Fields(text), " ")
	if utf8.RuneCountInString(text) <= maxStepTextRunes {
		return text
	}
	n := 0
	for i := range text {
		if n == maxStepTextRunes-1 {
			return text[:i] + "…"
		}
		n++
	}
	return text
}

func extractString(m map[string]any, keys ...string) string {
	for _, k := range keys {
		if v, ok := m[k].(string); ok && strings.TrimSpace(v) != "" {
			return v
		}
	}
	return ""
}

func firstPresentField(m map[string]any, keys ...string) any {
	for _, k := range keys {
		if v, ok := m[k]; ok && v != nil {
			if s, isStr := v.(string); isStr {
				if strings.TrimSpace(s) != "" {
					return s
				}
				continue
			}
			return v
		}
	}
	return nil
}
