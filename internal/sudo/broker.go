package sudo

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"math"
	"net"
	"os"
	"os/exec"
	"os/user"
	"path/filepath"
	"strconv"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

const statusTailChars = 16_384

// BrokerConfig matches /etc/quartz-sudo/config.json produced by quartz sudo setup.
type BrokerConfig struct {
	RPID               string
	Origin             string
	AllowedUIDs        []uint32
	ReqSock            string
	CtrlSock           string
	WebSock            string
	CredentialsFile    string
	AuditLog           string
	RequestTimeoutS    int
	CmdTimeoutS        int
	CooldownS          int
	DenyCooldownS      int
	MaxPending         int
	MaxAttempts        int
	MaxRequestsPerHour int
	OutputTailBytes    int
	MaxHashFileBytes   int64
	TrustedDirs        []string
	CheckRootOwnership bool
	ExecCWD            string
	WebGroup           string
	ReqGroup           string
}

func defaultBrokerConfig() BrokerConfig {
	return BrokerConfig{
		ReqSock:            DefaultReqSock,
		CtrlSock:           DefaultCtrlSock,
		WebSock:            DefaultWebSock,
		CredentialsFile:    DefaultCredentialsFile,
		AuditLog:           DefaultAuditLog,
		RequestTimeoutS:    DefaultTimeoutSeconds,
		CmdTimeoutS:        DefaultCmdTimeoutSecs,
		CooldownS:          DefaultCooldownSeconds,
		DenyCooldownS:      DefaultDenyCooldownSecs,
		MaxPending:         MaxPendingRequests,
		MaxAttempts:        DefaultMaxAttempts,
		MaxRequestsPerHour: DefaultMaxReqsPerHour,
		OutputTailBytes:    DefaultOutputTailBytes,
		MaxHashFileBytes:   DefaultMaxHashFileBytes,
		TrustedDirs:        append([]string(nil), TrustedBinDirs...),
		CheckRootOwnership: true,
		ExecCWD:            DefaultExecCWD,
		WebGroup:           "sudobroker",
		ReqGroup:           "",
	}
}

// LoadBrokerConfig reads config.json with full compatibility with BrokerConfig.from_file.
func LoadBrokerConfig(path string) (BrokerConfig, error) {
	cfg := defaultBrokerConfig()
	raw, err := os.ReadFile(path)
	if err != nil {
		return cfg, err
	}
	var data map[string]any
	if err := json.Unmarshal(raw, &data); err != nil {
		return cfg, err
	}
	rpID, ok := data["rp_id"].(string)
	if !ok || rpID == "" {
		return cfg, errors.New("config.json missing rp_id")
	}
	cfg.RPID = rpID
	port := DefaultPort
	if v, ok := asInt(data["port"]); ok {
		port = v
	}
	if orig, ok := data["origin"].(string); ok && orig != "" {
		cfg.Origin = orig
	} else {
		cfg.Origin = fmt.Sprintf("https://%s:%d", rpID, port)
	}
	if uids, ok := data["allowed_uids"].([]any); ok {
		for _, u := range uids {
			if n, ok := asInt(u); ok {
				cfg.AllowedUIDs = append(cfg.AllowedUIDs, uint32(n))
			}
		}
	}
	if s, ok := data["req_sock"].(string); ok && s != "" {
		cfg.ReqSock = s
	}
	if s, ok := data["ctrl_sock"].(string); ok && s != "" {
		cfg.CtrlSock = s
	}
	if s, ok := data["web_sock"].(string); ok && s != "" {
		cfg.WebSock = s
	}
	if s, ok := data["credentials_file"].(string); ok && s != "" {
		cfg.CredentialsFile = s
	}
	if s, ok := data["audit_log"].(string); ok && s != "" {
		cfg.AuditLog = s
	}
	if v, ok := asInt(data["request_timeout_s"]); ok {
		cfg.RequestTimeoutS = v
	}
	if v, ok := asInt(data["cmd_timeout_s"]); ok {
		cfg.CmdTimeoutS = v
	}
	if v, ok := asInt(data["cooldown_s"]); ok {
		cfg.CooldownS = v
	}
	if v, ok := asInt(data["deny_cooldown_s"]); ok {
		cfg.DenyCooldownS = v
	}
	if v, ok := asInt(data["max_pending"]); ok {
		cfg.MaxPending = v
	}
	if v, ok := asInt(data["max_attempts"]); ok {
		cfg.MaxAttempts = v
	}
	if v, ok := asInt(data["max_requests_per_hour"]); ok {
		cfg.MaxRequestsPerHour = v
	}
	if v, ok := asInt(data["output_tail_bytes"]); ok {
		cfg.OutputTailBytes = v
	}
	if v, ok := asInt(data["max_hash_file_bytes"]); ok {
		cfg.MaxHashFileBytes = int64(v)
	}
	if dirs, ok := data["trusted_dirs"].([]any); ok {
		td := make([]string, 0, len(dirs))
		for _, d := range dirs {
			if s, ok := d.(string); ok {
				td = append(td, s)
			}
		}
		cfg.TrustedDirs = td
	}
	if b, ok := data["check_root_ownership"].(bool); ok {
		cfg.CheckRootOwnership = b
	}
	if s, ok := data["exec_cwd"].(string); ok && s != "" {
		cfg.ExecCWD = s
	}
	if s, ok := data["web_group"].(string); ok {
		cfg.WebGroup = s
	}
	if s, ok := data["req_group"].(string); ok {
		cfg.ReqGroup = s
	}
	return cfg, nil
}

var fixedEnv = map[string]string{
	"PATH":            "/usr/sbin:/usr/bin:/sbin:/bin",
	"HOME":            "/root",
	"LANG":            "C.UTF-8",
	"LC_ALL":          "C.UTF-8",
	"DEBIAN_FRONTEND": "noninteractive",
	"PAGER":           "cat",
	"SYSTEMD_PAGER":   "cat",
	"GIT_PAGER":       "cat",
	"NO_COLOR":        "1",
}

type pendingRequest struct {
	requestID      string
	callerUID      uint32
	callerPID      int
	reason         string
	resolvedBinary string
	argv           []string
	fileSnapshots  map[string]FileSnapshot
	commandHash    string
	challengeB64   string
	createdWall    float64
	expiresAt      time.Time
	cwd            string
	status         string
	verifying      bool
	attempts       int
	approvedByCred string
	result         map[string]any
	doneCh         chan struct{}
	doneOnce       sync.Once
}

func (r *pendingRequest) markDone() {
	r.doneOnce.Do(func() {
		close(r.doneCh)
	})
}

func (r *pendingRequest) publicView() map[string]any {
	rem := int(time.Until(r.expiresAt).Seconds())
	if rem < 0 {
		rem = 0
	}
	return map[string]any{
		"request_id":      r.requestID,
		"status":          r.status,
		"caller_uid":      r.callerUID,
		"caller_pid":      r.callerPID,
		"reason":          r.reason,
		"resolved_binary": r.resolvedBinary,
		"argv":            r.argv,
		"file_snapshots":  r.fileSnapshots,
		"command_hash":    r.commandHash,
		"cwd":             r.cwd,
		"expires_in":      rem,
		"attempts":        r.attempts,
		"created_at":      r.createdWall,
	}
}

type pendingEnrollment struct {
	token        string
	challengeB64 string
	label        string
	expiresAt    time.Time
	completing   bool
	result       map[string]any
	doneCh       chan struct{}
	doneOnce     sync.Once
}

func (e *pendingEnrollment) markDone() {
	e.doneOnce.Do(func() {
		close(e.doneCh)
	})
}

// SudoBroker is the core state machine and command executor for the privileged sudo broker.
type SudoBroker struct {
	cfg BrokerConfig

	mu            sync.Mutex
	pending       map[string]*pendingRequest
	pendingOrder  []string
	history       map[string]map[string]any
	historyOrder  []string
	cooldownUntil time.Time
	requestTimes  []time.Time
	enrollment    *pendingEnrollment
	notifyQueue   []map[string]any
	notifyCh      chan struct{}

	auditMu sync.Mutex
	credMu  sync.Mutex
}

// NewSudoBroker constructs a new SudoBroker instance.
func NewSudoBroker(cfg BrokerConfig) *SudoBroker {
	if cfg.MaxPending <= 0 {
		cfg.MaxPending = MaxPendingRequests
	}
	if cfg.MaxAttempts <= 0 {
		cfg.MaxAttempts = DefaultMaxAttempts
	}
	if cfg.MaxRequestsPerHour <= 0 {
		cfg.MaxRequestsPerHour = DefaultMaxReqsPerHour
	}
	if cfg.OutputTailBytes <= 0 {
		cfg.OutputTailBytes = DefaultOutputTailBytes
	}
	if cfg.RequestTimeoutS <= 0 {
		cfg.RequestTimeoutS = DefaultTimeoutSeconds
	}
	if cfg.CmdTimeoutS <= 0 {
		cfg.CmdTimeoutS = DefaultCmdTimeoutSecs
	}
	if cfg.ExecCWD == "" {
		cfg.ExecCWD = DefaultExecCWD
	}
	return &SudoBroker{
		cfg:      cfg,
		pending:  make(map[string]*pendingRequest),
		history:  make(map[string]map[string]any),
		notifyCh: make(chan struct{}),
	}
}

func (b *SudoBroker) audit(event string, fields map[string]any) {
	if b.cfg.AuditLog == "" {
		return
	}
	rec := map[string]any{
		"ts":    float64(time.Now().UnixNano()) / 1e9,
		"event": event,
	}
	for k, v := range fields {
		rec[k] = v
	}
	line, err := json.Marshal(rec)
	if err != nil {
		return
	}
	line = append(line, '\n')

	b.auditMu.Lock()
	defer b.auditMu.Unlock()
	if err := os.MkdirAll(filepath.Dir(b.cfg.AuditLog), 0o700); err != nil {
		log.Printf("Failed to create audit log dir: %v", err)
		return
	}
	f, err := os.OpenFile(b.cfg.AuditLog, os.O_WRONLY|os.O_CREATE|os.O_APPEND, 0o600)
	if err != nil {
		log.Printf("Failed to open audit log: %v", err)
		return
	}
	_, _ = f.Write(line)
	_ = f.Close()
}

func (b *SudoBroker) expireLocked(now time.Time) {
	var kept []string
	for _, rid := range b.pendingOrder {
		req := b.pending[rid]
		if req == nil {
			continue
		}
		if req.status == "pending" && !now.Before(req.expiresAt) {
			delete(b.pending, rid)
			req.status = "expired"
			req.result = map[string]any{"ok": false, "status": "expired", "error": "Approval request timed out"}
			b.recordHistoryLocked(req)
			go b.audit("request_expired", map[string]any{"request_id": req.requestID, "caller_uid": req.callerUID})
			req.markDone()
			continue
		}
		kept = append(kept, rid)
	}
	b.pendingOrder = kept

	if b.enrollment != nil && !now.Before(b.enrollment.expiresAt) {
		enr := b.enrollment
		enr.result = map[string]any{"ok": false, "error": "Enrollment token expired"}
		enr.markDone()
		b.enrollment = nil
	}
}

func (b *SudoBroker) removePendingLocked(rid string) {
	delete(b.pending, rid)
	for i, id := range b.pendingOrder {
		if id == rid {
			b.pendingOrder = append(b.pendingOrder[:i], b.pendingOrder[i+1:]...)
			return
		}
	}
}

func (b *SudoBroker) recordHistoryLocked(req *pendingRequest) {
	if _, exists := b.history[req.requestID]; !exists {
		b.historyOrder = append(b.historyOrder, req.requestID)
	}
	b.history[req.requestID] = map[string]any{
		"request_id":   req.requestID,
		"status":       req.status,
		"result":       req.result,
		"command_hash": req.commandHash,
		"created_at":   req.createdWall,
	}
	for len(b.historyOrder) > 64 {
		oldest := b.historyOrder[0]
		b.historyOrder = b.historyOrder[1:]
		delete(b.history, oldest)
	}
}

func (b *SudoBroker) uidAllowed(uid uint32) bool {
	if len(b.cfg.AllowedUIDs) == 0 {
		return true
	}
	for _, allowed := range b.cfg.AllowedUIDs {
		if allowed == uid {
			return true
		}
	}
	return false
}

func randomB64URL(n int) string {
	buf := make([]byte, n)
	_, _ = rand.Read(buf)
	return B64URLEncode(buf)
}

func (b *SudoBroker) HasActiveWork() bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.expireLocked(time.Now())
	return len(b.pending) > 0 || b.enrollment != nil
}

// SubmitRequest validates and enqueues a privileged command request.
func (b *SudoBroker) SubmitRequest(callerUID uint32, callerPID int, argv []string, reason string, wait bool) map[string]any {
	if !b.uidAllowed(callerUID) {
		b.audit("request_rejected_uid", map[string]any{"caller_uid": callerUID, "caller_pid": callerPID})
		return map[string]any{"ok": false, "error": fmt.Sprintf("UID %d is not allowed to submit sudo requests", callerUID)}
	}

	resolvedBin, cleanArgv, err := ValidateCommand(argv, reason, b.cfg.TrustedDirs, b.cfg.CheckRootOwnership)
	if err != nil {
		b.audit("request_rejected_validation", map[string]any{"caller_uid": callerUID, "error": err.Error()})
		return map[string]any{"ok": false, "error": err.Error()}
	}
	fileSnaps, err := SnapshotFileArguments(cleanArgv, b.cfg.MaxHashFileBytes, DefaultMaxTotalHashB)
	if err != nil {
		b.audit("request_rejected_validation", map[string]any{"caller_uid": callerUID, "error": err.Error()})
		return map[string]any{"ok": false, "error": err.Error()}
	}

	creds, err := LoadCredentials(b.cfg.CredentialsFile)
	if err != nil {
		b.audit("request_rejected_creds_corrupt", map[string]any{"error": err.Error()})
		return map[string]any{"ok": false, "error": "Credentials store is unreadable or corrupt; fix in terminal"}
	}
	if len(creds) == 0 {
		return map[string]any{"ok": false, "error": "No passkey enrolled. Run `sudo quartz sudo enroll` first."}
	}

	now := time.Now()
	b.mu.Lock()
	b.expireLocked(now)

	if now.Before(b.cooldownUntil) {
		waitS := int(b.cooldownUntil.Sub(now).Seconds()) + 1
		b.mu.Unlock()
		b.audit("request_rejected_cooldown", map[string]any{"caller_uid": callerUID, "wait_s": waitS})
		return map[string]any{"ok": false, "error": fmt.Sprintf("Broker in cooldown; retry in %ds", waitS)}
	}

	cutoff := now.Add(-time.Hour)
	keptTimes := b.requestTimes[:0]
	for _, ts := range b.requestTimes {
		if !ts.Before(cutoff) {
			keptTimes = append(keptTimes, ts)
		}
	}
	b.requestTimes = keptTimes
	if len(b.requestTimes) >= b.cfg.MaxRequestsPerHour {
		b.mu.Unlock()
		b.audit("request_rejected_rate_limit", map[string]any{"caller_uid": callerUID})
		return map[string]any{"ok": false, "error": "Hourly request limit reached"}
	}

	maxPending := b.cfg.MaxPending
	if maxPending < 1 {
		maxPending = 1
	}
	if len(b.pending) >= maxPending {
		pendingIDs := append([]string(nil), b.pendingOrder...)
		b.mu.Unlock()
		first := ""
		if len(pendingIDs) > 0 {
			first = pendingIDs[0]
		}
		return map[string]any{
			"ok":                  false,
			"error":               fmt.Sprintf("Too many pending requests (max %d)", maxPending),
			"pending_request_id":  first,
			"pending_request_ids": pendingIDs,
		}
	}

	reqID := randomB64URL(12)
	cmdHash := CanonicalCommandHash(reqID, resolvedBin, cleanArgv, fileSnaps)
	nonce := make([]byte, 32)
	_, _ = rand.Read(nonce)
	chalSum := sha256.Sum256(append(nonce, []byte(cmdHash)...))
	challengeB64 := B64URLEncode(chalSum[:])

	req := &pendingRequest{
		requestID:      reqID,
		callerUID:      callerUID,
		callerPID:      callerPID,
		reason:         reason,
		resolvedBinary: resolvedBin,
		argv:           cleanArgv,
		fileSnapshots:  fileSnaps,
		commandHash:    cmdHash,
		challengeB64:   challengeB64,
		createdWall:    float64(now.UnixNano()) / 1e9,
		expiresAt:      now.Add(time.Duration(b.cfg.RequestTimeoutS) * time.Second),
		cwd:            b.cfg.ExecCWD,
		status:         "pending",
		doneCh:         make(chan struct{}),
	}
	b.pending[reqID] = req
	b.pendingOrder = append(b.pendingOrder, reqID)
	b.requestTimes = append(b.requestTimes, now)
	b.notifyQueue = append(b.notifyQueue, map[string]any{
		"type":       "approval_needed",
		"request_id": reqID,
		"reason":     reason,
		"binary":     resolvedBin,
		"url":        fmt.Sprintf("%s/r/%s", b.cfg.Origin, reqID),
		"expires_in": b.cfg.RequestTimeoutS,
	})
	close(b.notifyCh)
	b.notifyCh = make(chan struct{})
	b.mu.Unlock()

	b.audit("request_created", map[string]any{
		"request_id":   reqID,
		"caller_uid":   callerUID,
		"caller_pid":   callerPID,
		"binary":       resolvedBin,
		"argv":         cleanArgv,
		"command_hash": cmdHash,
		"file_count":   len(fileSnaps),
	})

	if !wait {
		return map[string]any{
			"ok":         true,
			"status":     "pending",
			"request_id": reqID,
			"url":        fmt.Sprintf("%s/r/%s", b.cfg.Origin, reqID),
			"expires_in": b.cfg.RequestTimeoutS,
		}
	}

	waitTimer := time.NewTimer(time.Duration(b.cfg.RequestTimeoutS+b.cfg.CmdTimeoutS+15) * time.Second)
	defer waitTimer.Stop()
	select {
	case <-req.doneCh:
	case <-waitTimer.C:
	}

	b.mu.Lock()
	b.expireLocked(time.Now())
	res := req.result
	b.mu.Unlock()
	if res != nil {
		return res
	}
	return map[string]any{"ok": false, "status": "expired", "error": "Request timed out"}
}

func (b *SudoBroker) GetStatus(requestID string) map[string]any {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.expireLocked(time.Now())
	if req, ok := b.pending[requestID]; ok {
		view := req.publicView()
		view["url"] = fmt.Sprintf("%s/r/%s", b.cfg.Origin, requestID)
		view["ok"] = true
		return view
	}
	if hist, ok := b.history[requestID]; ok {
		cp := make(map[string]any, len(hist)+1)
		cp["ok"] = true
		for k, v := range hist {
			cp[k] = v
		}
		return cp
	}
	return map[string]any{"ok": false, "error": "Unknown request_id"}
}

// ListPendingForUID returns active pending requests submitted by callerUID.
func (b *SudoBroker) ListPendingForUID(callerUID uint32) map[string]any {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.expireLocked(time.Now())
	items := make([]map[string]any, 0, len(b.pendingOrder))
	for _, rid := range b.pendingOrder {
		req := b.pending[rid]
		if req != nil && req.callerUID == callerUID && req.status == "pending" {
			view := req.publicView()
			view["url"] = fmt.Sprintf("%s/r/%s", b.cfg.Origin, rid)
			items = append(items, view)
		}
	}
	return map[string]any{"ok": true, "requests": items}
}

func (b *SudoBroker) CtrlListPending() map[string]any {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.expireLocked(time.Now())
	items := make([]map[string]any, 0, len(b.pendingOrder))
	for _, rid := range b.pendingOrder {
		if req := b.pending[rid]; req != nil {
			items = append(items, req.publicView())
		}
	}
	return map[string]any{"ok": true, "requests": items}
}

func (b *SudoBroker) CtrlGetRequest(requestID string) map[string]any {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.expireLocked(time.Now())
	if req, ok := b.pending[requestID]; ok {
		view := req.publicView()
		view["cwd"] = b.cfg.ExecCWD
		return map[string]any{"ok": true, "request": view}
	}
	if hist, ok := b.history[requestID]; ok {
		return map[string]any{"ok": true, "request": hist}
	}
	return map[string]any{"ok": false, "error": "Request not found or expired"}
}

func boundTail(v any, limit int) string {
	s, _ := v.(string)
	if len(s) <= limit {
		return s
	}
	return "[...truncated...]\n" + s[len(s)-limit:]
}

func (b *SudoBroker) CtrlGetStatus(requestID string) map[string]any {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.expireLocked(time.Now())
	if req, ok := b.pending[requestID]; ok {
		rem := int(time.Until(req.expiresAt).Seconds())
		if rem < 0 {
			rem = 0
		}
		res := req.result
		if res == nil {
			res = map[string]any{}
		}
		return map[string]any{
			"ok":          true,
			"request_id":  req.requestID,
			"status":      req.status,
			"exit_code":   res["exit_code"],
			"duration_ms": res["duration_ms"],
			"stdout_tail": boundTail(res["stdout"], statusTailChars),
			"stderr_tail": boundTail(res["stderr"], statusTailChars),
			"error":       res["error"],
			"expires_in":  rem,
		}
	}
	if hist, ok := b.history[requestID]; ok {
		res, _ := hist["result"].(map[string]any)
		if res == nil {
			res = map[string]any{}
		}
		durMS := res["duration_ms"]
		if durMS == nil {
			if ds, ok := res["duration_s"].(float64); ok {
				durMS = int(math.Round(ds * 1000))
			}
		}
		st, _ := hist["status"].(string)
		if st == "" {
			st = "finished"
		}
		return map[string]any{
			"ok":          true,
			"request_id":  requestID,
			"status":      st,
			"exit_code":   res["exit_code"],
			"duration_ms": durMS,
			"stdout_tail": boundTail(res["stdout"], statusTailChars),
			"stderr_tail": boundTail(res["stderr"], statusTailChars),
			"error":       res["error"],
			"expires_in":  0,
		}
	}
	return map[string]any{"ok": false, "error": "Request not found or expired"}
}

func (b *SudoBroker) CtrlGetAuthOptions(requestID string) map[string]any {
	b.credMu.Lock()
	creds, err := LoadCredentials(b.cfg.CredentialsFile)
	b.credMu.Unlock()
	if err != nil {
		return map[string]any{"ok": false, "error": fmt.Sprintf("Credentials error: %v", err)}
	}
	if len(creds) == 0 {
		return map[string]any{"ok": false, "error": "No enrolled passkeys"}
	}

	b.mu.Lock()
	defer b.mu.Unlock()
	b.expireLocked(time.Now())
	req, ok := b.pending[requestID]
	if !ok || req.status != "pending" {
		return map[string]any{"ok": false, "error": "Request is no longer pending"}
	}
	allow := make([]map[string]any, 0, len(creds))
	for _, c := range creds {
		allow = append(allow, map[string]any{
			"type":       "public-key",
			"id":         c.CredentialID,
			"transports": c.Transports,
		})
	}
	timeoutMS := int(time.Until(req.expiresAt).Milliseconds())
	if timeoutMS < 15_000 {
		timeoutMS = 15_000
	}
	return map[string]any{
		"ok": true,
		"options": map[string]any{
			"challenge":        req.challengeB64,
			"rpId":             b.cfg.RPID,
			"timeout":          timeoutMS,
			"userVerification": "required",
			"allowCredentials": allow,
		},
		"command_hash": req.commandHash,
	}
}

func (b *SudoBroker) CtrlSubmitAssertion(requestID string, assertion map[string]any, commandHash string, hasCommandHash bool) map[string]any {
	b.mu.Lock()
	b.expireLocked(time.Now())
	req, ok := b.pending[requestID]
	if !ok || req.status != "pending" {
		b.mu.Unlock()
		return map[string]any{"ok": false, "error": "Request is no longer pending"}
	}
	if req.verifying {
		b.mu.Unlock()
		return map[string]any{"ok": false, "status": 409, "error": "Verification already in progress"}
	}
	if hasCommandHash && commandHash != req.commandHash {
		b.mu.Unlock()
		return map[string]any{"ok": false, "error": "Command hash mismatch"}
	}
	req.verifying = true
	challengeB64 := req.challengeB64
	b.mu.Unlock()

	clearVerifying := func() {
		b.mu.Lock()
		req.verifying = false
		b.mu.Unlock()
	}

	b.credMu.Lock()
	creds, err := LoadCredentials(b.cfg.CredentialsFile)
	if err != nil {
		b.credMu.Unlock()
		clearVerifying()
		b.audit("auth_failed_creds_corrupt", map[string]any{"request_id": requestID, "error": err.Error()})
		return map[string]any{"ok": false, "error": "Credentials store corrupt"}
	}

	matched, err := VerifyAssertion(assertion, creds, challengeB64, b.cfg.RPID, b.cfg.Origin)
	if err != nil {
		b.credMu.Unlock()
		b.mu.Lock()
		req.verifying = false
		b.expireLocked(time.Now())
		var attempts int
		lockedOut := false
		stillPending := b.pending[requestID] == req && req.status == "pending"
		if stillPending {
			req.attempts++
			attempts = req.attempts
			if attempts >= b.cfg.MaxAttempts {
				lockedOut = true
				req.status = "failed"
				req.result = map[string]any{"ok": false, "status": "locked_out", "error": "Too many failed verification attempts"}
				b.cooldownUntil = time.Now().Add(time.Duration(b.cfg.CooldownS) * time.Second)
				b.recordHistoryLocked(req)
				b.removePendingLocked(requestID)
				req.markDone()
			}
		} else {
			attempts = req.attempts
		}
		b.mu.Unlock()
		b.audit("auth_failed", map[string]any{"request_id": requestID, "attempts": attempts, "error": err.Error()})
		if lockedOut {
			b.audit("request_locked_out", map[string]any{"request_id": requestID})
			return map[string]any{"ok": false, "status": 429, "error": "Too many failed attempts; request cancelled"}
		}
		if !stillPending {
			return map[string]any{"ok": false, "error": "Request is no longer pending"}
		}
		code := 401
		if err.Error() == "Unknown credential id" {
			code = 404
		}
		return map[string]any{"ok": false, "status": code, "error": err.Error()}
	}

	// Persist updated sign_count atomically BEFORE executing the command.
	if err := SaveCredentials(b.cfg.CredentialsFile, creds); err != nil {
		b.credMu.Unlock()
		clearVerifying()
		b.audit("creds_save_failed", map[string]any{"request_id": requestID, "error": err.Error()})
		return map[string]any{"ok": false, "error": "Failed to persist credential counter"}
	}
	credID := matched.CredentialID
	signCount := matched.SignCount
	b.credMu.Unlock()

	b.mu.Lock()
	req.verifying = false
	b.expireLocked(time.Now())
	if b.pending[requestID] != req || req.status != "pending" {
		b.mu.Unlock()
		return map[string]any{"ok": false, "error": "Request is no longer pending"}
	}
	req.status = "running"
	req.approvedByCred = credID
	b.mu.Unlock()

	b.audit("request_approved", map[string]any{
		"request_id":    requestID,
		"credential_id": credID,
		"sign_count":    signCount,
	})

	go b.runApprovedRequest(req)
	return map[string]any{
		"ok":         true,
		"auth_ok":    true,
		"status":     "running",
		"request_id": requestID,
	}
}

func (b *SudoBroker) runApprovedRequest(req *pendingRequest) {
	execRes := b.executeCommand(req)
	b.mu.Lock()
	if ok, _ := execRes["ok"].(bool); ok {
		req.status = "completed"
	} else {
		req.status = "failed"
	}
	req.result = execRes
	b.recordHistoryLocked(req)
	b.removePendingLocked(req.requestID)
	req.markDone()
	b.mu.Unlock()
}

func (b *SudoBroker) CtrlDenyRequest(requestID string, pause bool) map[string]any {
	b.mu.Lock()
	b.expireLocked(time.Now())
	req, ok := b.pending[requestID]
	if !ok || req.status != "pending" {
		b.mu.Unlock()
		return map[string]any{"ok": false, "error": "Request is no longer pending"}
	}
	cooldown := b.cfg.DenyCooldownS
	if pause {
		cooldown = b.cfg.CooldownS
	}
	req.status = "denied"
	req.result = map[string]any{"ok": false, "status": "denied", "error": "Request denied by user"}
	b.cooldownUntil = time.Now().Add(time.Duration(cooldown) * time.Second)
	b.recordHistoryLocked(req)
	b.removePendingLocked(requestID)
	req.markDone()
	b.mu.Unlock()

	b.audit("request_denied", map[string]any{"request_id": requestID, "cooldown_s": cooldown, "pause": pause})
	return map[string]any{"ok": true, "status": "denied", "cooldown_s": cooldown}
}

// ---------------------------------------------------------------------------
// One-time passkey enrollment
// ---------------------------------------------------------------------------

func (b *SudoBroker) CtrlBeginEnroll(label string, ttlS int) map[string]any {
	if label == "" {
		label = "Phone Passkey"
	}
	if ttlS <= 0 {
		ttlS = 180
	}
	token := randomB64URL(24)
	chal := randomB64URL(32)
	enr := &pendingEnrollment{
		token:        token,
		challengeB64: chal,
		label:        label,
		expiresAt:    time.Now().Add(time.Duration(ttlS) * time.Second),
		doneCh:       make(chan struct{}),
	}
	b.mu.Lock()
	if b.enrollment != nil {
		b.enrollment.result = map[string]any{"ok": false, "error": "Superseded by a newer enrollment"}
		b.enrollment.markDone()
	}
	b.enrollment = enr
	b.mu.Unlock()
	b.audit("enroll_started", map[string]any{"label": label, "ttl_s": ttlS})
	return map[string]any{
		"ok":         true,
		"token":      token,
		"url":        fmt.Sprintf("%s/enroll/%s", b.cfg.Origin, token),
		"expires_in": ttlS,
	}
}

func (b *SudoBroker) CtrlWaitEnroll(token string, timeoutS float64) map[string]any {
	if timeoutS <= 0 {
		timeoutS = 185.0
	}
	b.mu.Lock()
	enr := b.enrollment
	b.mu.Unlock()
	if enr == nil || enr.token != token {
		return map[string]any{"ok": false, "error": "No matching active enrollment"}
	}
	timer := time.NewTimer(time.Duration(timeoutS * float64(time.Second)))
	defer timer.Stop()
	select {
	case <-enr.doneCh:
	case <-timer.C:
	}
	b.mu.Lock()
	b.expireLocked(time.Now())
	res := enr.result
	b.mu.Unlock()
	if res != nil {
		return res
	}
	return map[string]any{"ok": false, "error": "Enrollment timed out"}
}

func (b *SudoBroker) CtrlGetEnrollOptions(token string) map[string]any {
	b.mu.Lock()
	b.expireLocked(time.Now())
	enr := b.enrollment
	if enr == nil || subtle.ConstantTimeCompare([]byte(enr.token), []byte(token)) != 1 {
		b.mu.Unlock()
		return map[string]any{"ok": false, "error": "Invalid or expired enrollment token"}
	}
	label := enr.label
	challengeB64 := enr.challengeB64
	expiresAt := enr.expiresAt
	b.mu.Unlock()

	b.credMu.Lock()
	creds, err := LoadCredentials(b.cfg.CredentialsFile)
	b.credMu.Unlock()
	if err != nil {
		return map[string]any{"ok": false, "error": fmt.Sprintf("Credentials store unreadable: %v", err)}
	}
	params := make([]map[string]any, 0, len(SupportedCoseAlgs))
	for _, alg := range SupportedCoseAlgs {
		params = append(params, map[string]any{"type": "public-key", "alg": alg})
	}
	excl := make([]map[string]any, 0, len(creds))
	for _, c := range creds {
		excl = append(excl, map[string]any{"type": "public-key", "id": c.CredentialID, "transports": c.Transports})
	}
	timeoutMS := int(time.Until(expiresAt).Milliseconds())
	if timeoutMS < 15_000 {
		timeoutMS = 15_000
	}
	return map[string]any{
		"ok":    true,
		"label": label,
		"options": map[string]any{
			"challenge": challengeB64,
			"rp":        map[string]any{"id": b.cfg.RPID, "name": "Quartz Sudo Broker"},
			"user": map[string]any{
				"id":          B64URLEncode([]byte("quartz-sudo-approver")),
				"name":        "approver@quartz-sudo",
				"displayName": "Quartz Sudo Approver",
			},
			"pubKeyCredParams":   params,
			"excludeCredentials": excl,
			"authenticatorSelection": map[string]any{
				"residentKey":        "required",
				"requireResidentKey": true,
				"userVerification":   "required",
			},
			"timeout":     timeoutMS,
			"attestation": "none",
		},
	}
}

func (b *SudoBroker) CtrlCompleteEnroll(token string, responseJSON map[string]any) map[string]any {
	b.mu.Lock()
	b.expireLocked(time.Now())
	enr := b.enrollment
	if enr == nil || subtle.ConstantTimeCompare([]byte(enr.token), []byte(token)) != 1 {
		b.mu.Unlock()
		return map[string]any{"ok": false, "error": "Invalid or expired enrollment token"}
	}
	if enr.completing {
		b.mu.Unlock()
		return map[string]any{"ok": false, "error": "Enrollment already in progress"}
	}
	enr.completing = true
	challengeB64 := enr.challengeB64
	label := enr.label
	b.mu.Unlock()

	clearCompleting := func() {
		b.mu.Lock()
		enr.completing = false
		b.mu.Unlock()
	}

	cred, err := VerifyRegistration(responseJSON, challengeB64, b.cfg.RPID, b.cfg.Origin, label)
	if err != nil {
		clearCompleting()
		b.audit("enroll_failed", map[string]any{"error": err.Error()})
		return map[string]any{"ok": false, "error": err.Error()}
	}

	b.mu.Lock()
	b.expireLocked(time.Now())
	if b.enrollment != enr {
		enr.completing = false
		b.mu.Unlock()
		return map[string]any{"ok": false, "error": "Invalid or expired enrollment token"}
	}
	b.mu.Unlock()

	b.credMu.Lock()
	creds, err := LoadCredentials(b.cfg.CredentialsFile)
	if err != nil {
		b.credMu.Unlock()
		clearCompleting()
		return map[string]any{"ok": false, "error": fmt.Sprintf("Credentials store unreadable: %v", err)}
	}
	for _, c := range creds {
		if c.CredentialID == cred.CredentialID {
			b.credMu.Unlock()
			clearCompleting()
			return map[string]any{"ok": false, "error": "Passkey already enrolled"}
		}
	}
	creds = append(creds, *cred)
	if err := SaveCredentials(b.cfg.CredentialsFile, creds); err != nil {
		b.credMu.Unlock()
		clearCompleting()
		return map[string]any{"ok": false, "error": err.Error()}
	}
	b.credMu.Unlock()

	res := map[string]any{
		"ok":            true,
		"credential_id": cred.CredentialID,
		"alg":           cred.Alg,
		"label":         cred.Label,
	}
	b.mu.Lock()
	enr.completing = false
	if b.enrollment == enr {
		enr.result = res
		enr.markDone()
		b.enrollment = nil
	}
	b.mu.Unlock()

	b.audit("enroll_succeeded", map[string]any{
		"credential_id": cred.CredentialID,
		"alg":           cred.Alg,
		"label":         cred.Label,
	})
	return res
}

func (b *SudoBroker) CtrlWaitNotify(ctx context.Context, timeoutS float64) map[string]any {
	if timeoutS <= 0 {
		timeoutS = 25.0
	}
	deadline := time.Now().Add(time.Duration(timeoutS * float64(time.Second)))
	for {
		b.mu.Lock()
		if len(b.notifyQueue) > 0 {
			ev := b.notifyQueue[0]
			b.notifyQueue = b.notifyQueue[1:]
			b.mu.Unlock()
			return map[string]any{"ok": true, "event": ev}
		}
		ch := b.notifyCh
		b.mu.Unlock()

		rem := time.Until(deadline)
		if rem <= 0 {
			return map[string]any{"ok": true, "event": nil}
		}
		timer := time.NewTimer(rem)
		select {
		case <-ch:
			timer.Stop()
		case <-timer.C:
			return map[string]any{"ok": true, "event": nil}
		case <-ctx.Done():
			timer.Stop()
			return map[string]any{"ok": true, "event": nil}
		}
	}
}

// ---------------------------------------------------------------------------
// Command execution (no shell, TOCTOU re-check, bounded tail, process-group kill)
// ---------------------------------------------------------------------------

// tailRing is a fixed-capacity ring buffer with zero allocations after init.
type tailRing struct {
	buf       []byte
	pos       int
	full      bool
	truncated bool
}

func (r *tailRing) write(p []byte) {
	cap := len(r.buf)
	if cap == 0 || len(p) == 0 {
		return
	}
	if len(p) >= cap {
		if len(p) > cap || r.full || r.pos > 0 {
			r.truncated = true
		}
		copy(r.buf, p[len(p)-cap:])
		r.pos = 0
		r.full = true
		return
	}
	if r.full || r.pos+len(p) > cap {
		r.truncated = true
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

func (r *tailRing) result(prefix []byte) []byte {
	if !r.full {
		res := make([]byte, r.pos)
		copy(res, r.buf[:r.pos])
		return res
	}
	if !r.truncated {
		prefix = nil
	}
	res := make([]byte, len(prefix)+len(r.buf))
	n := copy(res, prefix)
	n += copy(res[n:], r.buf[r.pos:])
	copy(res[n:], r.buf[:r.pos])
	return res
}

func drainStreamTail(r io.Reader, maxBytes int, out *[]byte, wg *sync.WaitGroup) {
	defer wg.Done()
	if maxBytes <= 0 {
		_, _ = io.Copy(io.Discard, r)
		return
	}
	ring := tailRing{buf: make([]byte, maxBytes)}
	chunk := make([]byte, 8192)
	for {
		n, err := r.Read(chunk)
		if n > 0 {
			ring.write(chunk[:n])
		}
		if err != nil {
			break
		}
	}
	*out = ring.result([]byte("[...output truncated...]\n"))
}

func (b *SudoBroker) executeCommand(req *pendingRequest) map[string]any {
	started := time.Now()
	if _, _, err := ValidateCommand(req.argv, req.reason, b.cfg.TrustedDirs, b.cfg.CheckRootOwnership); err != nil {
		elapsed := time.Since(started)
		b.audit("exec_blocked_toctou", map[string]any{"request_id": req.requestID, "error": err.Error()})
		return map[string]any{
			"ok":          false,
			"status":      "blocked_toctou",
			"error":       err.Error(),
			"exit_code":   126,
			"duration_s":  math.Round(elapsed.Seconds()*1000) / 1000,
			"duration_ms": elapsed.Milliseconds(),
		}
	}
	if err := VerifyFileSnapshots(req.fileSnapshots); err != nil {
		elapsed := time.Since(started)
		b.audit("exec_blocked_toctou", map[string]any{"request_id": req.requestID, "error": err.Error()})
		return map[string]any{
			"ok":          false,
			"status":      "blocked_toctou",
			"error":       err.Error(),
			"exit_code":   126,
			"duration_s":  math.Round(elapsed.Seconds()*1000) / 1000,
			"duration_ms": elapsed.Milliseconds(),
		}
	}

	cmd := exec.Command(req.resolvedBinary, req.argv[1:]...)
	cmd.Dir = b.cfg.ExecCWD
	cmd.Stdin = nil // /dev/null
	env := make([]string, 0, len(fixedEnv))
	for k, v := range fixedEnv {
		if k == "HOME" && b.cfg.ExecCWD != "" && b.cfg.ExecCWD != "/" {
			v = b.cfg.ExecCWD
		}
		env = append(env, k+"="+v)
	}
	cmd.Env = env
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}

	stdoutPipe, err := cmd.StdoutPipe()
	if err != nil {
		elapsed := time.Since(started)
		b.audit("exec_error", map[string]any{"request_id": req.requestID, "error": err.Error()})
		return map[string]any{
			"ok":          false,
			"status":      "exec_error",
			"error":       err.Error(),
			"exit_code":   127,
			"duration_s":  math.Round(elapsed.Seconds()*1000) / 1000,
			"duration_ms": elapsed.Milliseconds(),
		}
	}
	stderrPipe, err := cmd.StderrPipe()
	if err != nil {
		_ = stdoutPipe.Close()
		elapsed := time.Since(started)
		b.audit("exec_error", map[string]any{"request_id": req.requestID, "error": err.Error()})
		return map[string]any{
			"ok":          false,
			"status":      "exec_error",
			"error":       err.Error(),
			"exit_code":   127,
			"duration_s":  math.Round(elapsed.Seconds()*1000) / 1000,
			"duration_ms": elapsed.Milliseconds(),
		}
	}

	if err := cmd.Start(); err != nil {
		elapsed := time.Since(started)
		b.audit("exec_error", map[string]any{"request_id": req.requestID, "error": err.Error()})
		return map[string]any{
			"ok":          false,
			"status":      "exec_error",
			"error":       err.Error(),
			"exit_code":   127,
			"duration_s":  math.Round(elapsed.Seconds()*1000) / 1000,
			"duration_ms": elapsed.Milliseconds(),
		}
	}

	var stdoutBytes, stderrBytes []byte
	var wg sync.WaitGroup
	wg.Add(2)
	go drainStreamTail(stdoutPipe, b.cfg.OutputTailBytes, &stdoutBytes, &wg)
	go drainStreamTail(stderrPipe, b.cfg.OutputTailBytes, &stderrBytes, &wg)

	// Per os/exec docs, all reads from StdoutPipe/StderrPipe must complete
	// BEFORE calling cmd.Wait() (Wait closes the read ends of the pipes).
	pipesDone := make(chan struct{})
	go func() {
		wg.Wait()
		close(pipesDone)
	}()

	timedOut := false
	timer := time.NewTimer(time.Duration(b.cfg.CmdTimeoutS) * time.Second)
	select {
	case <-pipesDone:
		timer.Stop()
	case <-timer.C:
		timedOut = true
		if cmd.Process != nil {
			_ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
			_ = cmd.Process.Kill()
		}
		grace := time.NewTimer(2 * time.Second)
		select {
		case <-pipesDone:
			grace.Stop()
		case <-grace.C:
			// A detached grandchild may still hold stdout/stderr open.
			_ = stdoutPipe.Close()
			_ = stderrPipe.Close()
			drainGrace := time.NewTimer(500 * time.Millisecond)
			select {
			case <-pipesDone:
				drainGrace.Stop()
			case <-drainGrace.C:
			}
		}
	}
	waitErr := cmd.Wait()

	exitCode := 0
	if waitErr != nil {
		var ee *exec.ExitError
		if errors.As(waitErr, &ee) {
			exitCode = ee.ExitCode()
		} else {
			exitCode = 127
		}
	}

	elapsed := time.Since(started)
	durationS := math.Round(elapsed.Seconds()*1000) / 1000
	b.audit("exec_finished", map[string]any{
		"request_id": req.requestID,
		"exit_code":  exitCode,
		"timed_out":  timedOut,
		"duration_s": durationS,
	})
	res := map[string]any{
		"ok":          !timedOut,
		"status":      "completed",
		"exit_code":   exitCode,
		"stdout":      string(stdoutBytes),
		"stderr":      string(stderrBytes),
		"duration_s":  durationS,
		"duration_ms": elapsed.Milliseconds(),
	}
	if timedOut {
		res["status"] = "timed_out"
		res["error"] = fmt.Sprintf("Command timed out after %ds", b.cfg.CmdTimeoutS)
	}
	return res
}

// ---------------------------------------------------------------------------
// Socket dispatchers & server
// ---------------------------------------------------------------------------

func parseArgv(v any) []string {
	raw, ok := v.([]any)
	if !ok {
		return nil
	}
	out := make([]string, 0, len(raw))
	for _, item := range raw {
		s, ok := item.(string)
		if !ok {
			return nil
		}
		out = append(out, s)
	}
	return out
}

func (b *SudoBroker) dispatchCtrl(ctx context.Context, uid uint32, msg map[string]any) map[string]any {
	action, _ := msg["action"].(string)
	switch action {
	case "list_pending":
		return b.CtrlListPending()
	case "get_request":
		rid, _ := msg["request_id"].(string)
		return b.CtrlGetRequest(rid)
	case "get_status":
		rid, _ := msg["request_id"].(string)
		return b.CtrlGetStatus(rid)
	case "get_auth_options":
		rid, _ := msg["request_id"].(string)
		return b.CtrlGetAuthOptions(rid)
	case "submit_assertion":
		rid, _ := msg["request_id"].(string)
		assertion, _ := msg["assertion"].(map[string]any)
		if assertion == nil {
			assertion = map[string]any{}
		}
		cmdHashVal, hasCmdHash := msg["command_hash"]
		cmdHash := ""
		if hasCmdHash && cmdHashVal != nil {
			cmdHash, _ = cmdHashVal.(string)
		} else {
			hasCmdHash = false
		}
		return b.CtrlSubmitAssertion(rid, assertion, cmdHash, hasCmdHash)
	case "deny_request":
		rid, _ := msg["request_id"].(string)
		pause, _ := msg["pause"].(bool)
		return b.CtrlDenyRequest(rid, pause)
	case "begin_enroll":
		if uid != 0 && os.Geteuid() == 0 {
			return map[string]any{"ok": false, "error": "Only root may start passkey enrollment"}
		}
		label, _ := msg["label"].(string)
		ttlS := 180
		if v, ok := asInt(msg["ttl_s"]); ok {
			ttlS = v
		}
		return b.CtrlBeginEnroll(label, ttlS)
	case "wait_enroll":
		if uid != 0 && os.Geteuid() == 0 {
			return map[string]any{"ok": false, "error": "Only root may wait for enrollment"}
		}
		tok, _ := msg["token"].(string)
		timeoutS := 185.0
		if v, ok := msg["timeout_s"].(float64); ok {
			timeoutS = v
		}
		return b.CtrlWaitEnroll(tok, timeoutS)
	case "get_enroll_options":
		tok, _ := msg["token"].(string)
		return b.CtrlGetEnrollOptions(tok)
	case "complete_enroll":
		tok, _ := msg["token"].(string)
		respObj, _ := msg["response"].(map[string]any)
		if respObj == nil {
			respObj = map[string]any{}
		}
		return b.CtrlCompleteEnroll(tok, respObj)
	case "wait_notify":
		timeoutS := 25.0
		if v, ok := msg["timeout_s"].(float64); ok {
			timeoutS = v
		}
		return b.CtrlWaitNotify(ctx, timeoutS)
	case "ping":
		return map[string]any{"ok": true, "service": "quartz-sudo-broker"}
	default:
		return map[string]any{"ok": false, "error": fmt.Sprintf("Unknown ctrl action: %q", action)}
	}
}

func bindUnixSocket(path string, mode os.FileMode, groupName string) (net.Listener, error) {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return nil, err
	}
	_ = os.Remove(path)
	old := syscall.Umask(0o077)
	ln, err := net.Listen("unix", path)
	syscall.Umask(old)
	if err != nil {
		return nil, err
	}
	if groupName != "" && os.Geteuid() == 0 {
		if grp, err := user.LookupGroup(groupName); err == nil {
			if gid, err := strconv.Atoi(grp.Gid); err == nil {
				_ = os.Chown(path, 0, gid)
			}
		} else {
			log.Printf("Group %q not found; leaving socket group as default", groupName)
		}
	}
	if err := os.Chmod(path, mode); err != nil {
		_ = ln.Close()
		return nil, err
	}
	return ln, nil
}

// ServeBroker runs the broker on req.sock and ctrl.sock (using systemd socket
// activation when LISTEN_PID/LISTEN_FDS are set). If idleTimeout > 0, it exits
// cleanly after idleTimeout with no pending requests, enrollment, or active calls.
func ServeBroker(ctx context.Context, cfg BrokerConfig, idleTimeout time.Duration) error {
	broker := NewSudoBroker(cfg)
	var reqLn, ctrlLn net.Listener

	sdListeners, activated, err := SystemdListeners()
	if err != nil {
		return err
	}
	if activated {
		reqLn = sdListeners["req"]
		ctrlLn = sdListeners["ctrl"]
		for name, ln := range sdListeners {
			if name != "req" && name != "ctrl" {
				_ = ln.Close()
			}
		}
		if reqLn == nil || ctrlLn == nil {
			if reqLn != nil {
				_ = reqLn.Close()
			}
			if ctrlLn != nil {
				_ = ctrlLn.Close()
			}
			return errors.New("systemd activation missing required 'req' or 'ctrl' socket")
		}
	} else {
		reqMode := os.FileMode(0o660)
		if cfg.ReqGroup == "" {
			reqMode = 0o666
		}
		reqLn, err = bindUnixSocket(cfg.ReqSock, reqMode, cfg.ReqGroup)
		if err != nil {
			return err
		}
		ctrlLn, err = bindUnixSocket(cfg.CtrlSock, 0o660, cfg.WebGroup)
		if err != nil {
			_ = reqLn.Close()
			return err
		}
		// Ensure the unprivileged web UI's runtime socket directory exists across
		// reboots (critical on macOS where /var/run is cleared on every boot and
		// _www cannot create /var/run/quartz-sudo-web itself).
		if cfg.WebSock != "" && os.Geteuid() == 0 {
			webDir := filepath.Dir(cfg.WebSock)
			if err := os.MkdirAll(webDir, 0o770); err != nil {
				log.Printf("Warning: could not create web socket dir %s: %v", webDir, err)
			} else {
				if cfg.WebGroup != "" {
					if grp, err := user.LookupGroup(cfg.WebGroup); err == nil {
						if gid, err := strconv.Atoi(grp.Gid); err == nil {
							_ = os.Chown(webDir, 0, gid)
						}
					}
				}
				_ = os.Chmod(webDir, 0o770)
			}
		}
	}
	defer reqLn.Close()
	defer ctrlLn.Close()

	srvCtx, cancel := context.WithCancel(ctx)
	defer cancel()

	var lastActivity atomic.Int64
	lastActivity.Store(time.Now().UnixNano())
	var activeConns atomic.Int64
	reqSem := make(chan struct{}, 16)
	ctrlSem := make(chan struct{}, 32)

	touch := func() {
		lastActivity.Store(time.Now().UnixNano())
	}

	acceptLoop := func(ln net.Listener, isCtrl bool) {
		sem := reqSem
		if isCtrl {
			sem = ctrlSem
		}
		var tempDelay time.Duration
		for {
			conn, err := ln.Accept()
			if err != nil {
				if srvCtx.Err() != nil || errors.Is(err, net.ErrClosed) {
					return
				}
				if tempDelay == 0 {
					tempDelay = 5 * time.Millisecond
				} else {
					tempDelay *= 2
				}
				if max := 1 * time.Second; tempDelay > max {
					tempDelay = max
				}
				log.Printf("quartz-sudo-broker accept error (isCtrl=%v): %v; retrying in %s", isCtrl, err, tempDelay)
				select {
				case <-srvCtx.Done():
					return
				case <-time.After(tempDelay):
				}
				continue
			}
			tempDelay = 0
			select {
			case sem <- struct{}{}:
			default:
				_ = conn.Close()
				continue
			}
			go func(c net.Conn) {
				defer func() {
					<-sem
					_ = c.Close()
				}()
				pid, uid, _, err := GetPeerCred(c)
				if err != nil {
					_ = SendJSONLine(c, map[string]any{"ok": false, "error": err.Error()})
					return
				}
				if !isCtrl && !broker.uidAllowed(uid) {
					_ = SendJSONLine(c, map[string]any{"ok": false, "error": fmt.Sprintf("UID %d is not allowed to use req.sock", uid)})
					return
				}
				if isCtrl {
					_ = c.SetReadDeadline(time.Now().Add(30 * time.Second))
					msg, err := RecvJSONLine(c, MaxIPCMessageBytes)
					if err != nil {
						_ = SendJSONLine(c, map[string]any{"ok": false, "error": err.Error()})
						return
					}
					_ = c.SetReadDeadline(time.Time{})
					action, _ := msg["action"].(string)
					if action != "wait_notify" {
						touch()
						activeConns.Add(1)
						defer func() {
							touch()
							activeConns.Add(-1)
						}()
					}
					resp := broker.dispatchCtrl(srvCtx, uid, msg)
					_ = SendJSONLine(c, resp)
					return
				}
				// req.sock
				touch()
				activeConns.Add(1)
				defer func() {
					touch()
					activeConns.Add(-1)
				}()
				_ = c.SetReadDeadline(time.Now().Add(10 * time.Second))
				msg, err := RecvJSONLine(c, MaxIPCMessageBytes)
				if err != nil {
					_ = SendJSONLine(c, map[string]any{"ok": false, "error": err.Error()})
					return
				}
				_ = c.SetReadDeadline(time.Time{})
				action, _ := msg["action"].(string)
				if action == "" {
					action = "request"
				}
				var resp map[string]any
				switch action {
				case "request":
					wait := true
					if w, ok := msg["wait"].(bool); ok {
						wait = w
					}
					reason, _ := msg["reason"].(string)
					resp = broker.SubmitRequest(uid, pid, parseArgv(msg["argv"]), reason, wait)
				case "status":
					if !broker.uidAllowed(uid) {
						resp = map[string]any{"ok": false, "error": fmt.Sprintf("UID %d is not allowed to query sudo status", uid)}
					} else {
						rid, _ := msg["request_id"].(string)
						resp = broker.GetStatus(rid)
					}
				case "list_pending":
					if !broker.uidAllowed(uid) {
						resp = map[string]any{"ok": false, "error": fmt.Sprintf("UID %d is not allowed to list pending sudo requests", uid)}
					} else {
						resp = broker.ListPendingForUID(uid)
					}
				case "ping":
					resp = map[string]any{"ok": true, "service": "quartz-sudo-broker"}
				default:
					resp = map[string]any{"ok": false, "error": fmt.Sprintf("Unknown action: %q", action)}
				}
				_ = SendJSONLine(c, resp)
			}(conn)
		}
	}

	go acceptLoop(reqLn, false)
	go acceptLoop(ctrlLn, true)
	log.Printf("quartz-sudo-broker listening on %s and %s (activated=%v, idle_timeout=%s)",
		cfg.ReqSock, cfg.CtrlSock, activated, idleTimeout)

	if idleTimeout > 0 {
		poll := idleTimeout / 4
		if poll > time.Second {
			poll = time.Second
		}
		if poll < 20*time.Millisecond {
			poll = 20 * time.Millisecond
		}
		ticker := time.NewTicker(poll)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				cancel()
				return nil
			case <-ticker.C:
				if activeConns.Load() == 0 && !broker.HasActiveWork() {
					idle := time.Since(time.Unix(0, lastActivity.Load()))
					if idle >= idleTimeout {
						log.Printf("quartz-sudo-broker idle for %s; exiting cleanly", idle.Truncate(time.Millisecond))
						cancel()
						return nil
					}
				}
			}
		}
	}

	<-ctx.Done()
	cancel()
	return nil
}
