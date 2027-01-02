package channels

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"mime"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/danielwijaya93/quartz/internal/jmap"
)

// MailboxTransport is satisfied by both *jmap.Client and *mailboxproxy.Client.
type MailboxTransport interface {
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

// Compile-time check that *jmap.Client satisfies MailboxTransport.
var _ MailboxTransport = (*jmap.Client)(nil)

// MaxInboundImageBytes is the maximum size of an inbound raster image attachment
// encoded into TurnRequest.Images (10 MiB).
const MaxInboundImageBytes = 10 * 1024 * 1024

// DefaultAckAfter is the default delay before sending an interim ack email.
const DefaultAckAfter = 300 * time.Second

// InboundImage holds a base64-encoded raster image attachment from an inbound message.
type InboundImage struct {
	Filename   string
	MimeType   string
	DataBase64 string
}

// TurnRequest is passed to TurnHandler for each inbound message turn.
type TurnRequest struct {
	Channel            string
	ThreadID           string
	SessionID          string
	Subject            string
	Prompt             string
	Message            jmap.InboundMessage
	DownloadedFiles    []string
	SkippedAttachments []string
	Images             []InboundImage
	IsFirstTurn        bool
	ScratchDir         string
	Progress           *ProgressTracker
}

// TurnResponse is returned by TurnHandler after processing a turn.
type TurnResponse struct {
	SessionID   string
	Text        string
	Attachments []jmap.OutboundAttachment
	NoReply     bool
}

// TurnHandler processes a single serialized channel turn.
type TurnHandler func(ctx context.Context, req TurnRequest) (TurnResponse, error)

// BackgroundWakeSink forwards idle background-event wakes (cron fires and
// background bash completions reported by the agent while no turn is running)
// to the gateway. It is a settable holder because the turn handler (which
// registers the wake callback on the ACP manager) is built before the gateway
// exists; the gateway registers itself once constructed.
type BackgroundWakeSink struct {
	mu sync.Mutex
	fn func(sessionID string, notice string)
}

// Set registers the wake callback. Safe to call once after gateway construction.
func (s *BackgroundWakeSink) Set(fn func(sessionID string, notice string)) {
	if s == nil {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.fn = fn
}

// Emit delivers a wake notice to the registered callback, if any.
func (s *BackgroundWakeSink) Emit(sessionID string, notice string) {
	if s == nil {
		return
	}
	s.mu.Lock()
	fn := s.fn
	s.mu.Unlock()
	if fn != nil {
		fn(sessionID, notice)
	}
}

// DefaultWakeDir returns the directory holding per-session wake files written
// by the Python ACP server (~/.quartz/wakes, or $QUARTZ_WAKE_DIR).
func DefaultWakeDir() string {
	if dir := strings.TrimSpace(os.Getenv("QUARTZ_WAKE_DIR")); dir != "" {
		return dir
	}
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return filepath.Join(".quartz", "wakes")
	}
	return filepath.Join(home, ".quartz", "wakes")
}

// maxWakesPerScan caps synthetic wake turns enqueued by one reconciling scan,
// so a burst of overdue alarms after downtime cannot stampede cold starts.
const maxWakesPerScan = 3

// wakeScanInterval is how often the gateway reconciles wake files from disk.
// Push wakes (live ACP notification) are immediate; the scan is the safety
// net for missed pushes and helper-process death.
const wakeScanInterval = 10 * time.Second

// wakeFile mirrors the per-session JSON written by the Python ACP server.
type wakeFile struct {
	SessionID string   `json:"session_id"`
	Pending   bool     `json:"pending"`
	NextDue   *float64 `json:"next_due"`
}

type wakeFileSig struct {
	mtimeNS int64
	size    int64
	ino     uint64
}

type cachedWakeFile struct {
	sig wakeFileSig
	wf  wakeFile
	ok  bool
}

func makeWakeFileSig(info os.FileInfo) wakeFileSig {
	sig := wakeFileSig{
		mtimeNS: info.ModTime().UnixNano(),
		size:    info.Size(),
	}
	if st, ok := info.Sys().(*syscall.Stat_t); ok && st != nil {
		sig.ino = uint64(st.Ino)
	}
	return sig
}

// GatewayConfig configures ChannelGateway.
type GatewayConfig struct {
	Cwd                 string
	Channel             string
	Provider            string
	Model               string
	Effort              string
	ACPDirect           bool
	ACPAgent            string
	IdleTimeout         time.Duration
	CatchupInterval     time.Duration
	AckAfter            time.Duration
	MaxRepliesPerWindow int
	RateLimitWindow     time.Duration
	ProcessBacklog      bool
	MaxAttachmentBytes  int64
	StatusSocket        string
	// WakeSink, when set, receives idle background wakes from the ACP
	// manager. The CLI builds it and registers the gateway's handler on it.
	WakeSink *BackgroundWakeSink
	// WakeDir holds per-session wake files scanned by the gateway.
	// Defaults to DefaultWakeDir().
	WakeDir string
	// NoReplyEnabled is the startup value of the NO_REPLY suppression
	// toggle. When NoReplyLoader is set, the gateway consults it per turn
	// instead, so config.json edits apply without a daemon restart.
	NoReplyEnabled bool
	NoReplyLoader  func() bool
}

type threadQueue struct {
	mu      sync.Mutex
	pending []jmap.InboundMessage
	running bool
	cancel  context.CancelFunc
}

// ChannelGateway routes inbound messages from a MailboxTransport to serialized per-thread turns.
type ChannelGateway struct {
	transport    MailboxTransport
	store        *Store
	guard        *InboundGuard
	handler      TurnHandler
	statusClient *StatusClient
	cfg          GatewayConfig
	channel      string

	mu      sync.Mutex
	threads map[string]*threadQueue
	// rateLimitNoticed tracks thread IDs that have already received a circuit-breaker
	// notice in the current burst; kept on ChannelGateway rather than threadQueue so
	// notice deduplication survives idle threadQueue cleanup between sequential arrivals.
	rateLimitNoticed map[string]bool
	wg               sync.WaitGroup
	// runCtx is the context passed to Run; wake turns run under it so gateway
	// shutdown cancels them like any other turn.
	runCtx context.Context
	// wakeInflight tracks thread IDs with a synthetic wake turn queued or
	// running, so duplicate wakes (push + scan) coalesce into one turn.
	wakeInflight map[string]bool
	// wakeCache caches parsed wake files keyed by filename + (mtime, size, ino)
	// so unchanged files skip os.ReadFile + json.Unmarshal on every scan.
	wakeCache map[string]cachedWakeFile
}

// NewGateway constructs a ChannelGateway.
func NewGateway(
	transport MailboxTransport,
	store *Store,
	guard *InboundGuard,
	handler TurnHandler,
	cfg GatewayConfig,
) *ChannelGateway {
	ch := strings.TrimSpace(cfg.Channel)
	if ch == "" && transport != nil {
		ch = strings.TrimSpace(transport.Name())
	}
	if ch == "" {
		ch = "email"
	}
	if cfg.Cwd == "" {
		if home, err := os.UserHomeDir(); err == nil && home != "" {
			cfg.Cwd = home
		} else {
			cfg.Cwd = "."
		}
	}
	if cfg.CatchupInterval <= 0 {
		cfg.CatchupInterval = 5 * time.Minute
	}
	if cfg.IdleTimeout <= 0 {
		cfg.IdleTimeout = 30 * time.Minute
	}
	if cfg.MaxRepliesPerWindow <= 0 {
		cfg.MaxRepliesPerWindow = DefaultRateLimitReplies
	}
	if cfg.RateLimitWindow <= 0 {
		cfg.RateLimitWindow = DefaultRateLimitWindow
	}
	statusSock := strings.TrimSpace(cfg.StatusSocket)
	if statusSock == "" {
		statusSock = DefaultStatusSocketPath()
	}
	if strings.TrimSpace(cfg.WakeDir) == "" {
		cfg.WakeDir = DefaultWakeDir()
	}
	return &ChannelGateway{
		transport:        transport,
		store:            store,
		guard:            guard,
		handler:          handler,
		statusClient:     NewStatusClient(statusSock),
		cfg:              cfg,
		channel:          ch,
		threads:          make(map[string]*threadQueue),
		rateLimitNoticed: make(map[string]bool),
		wakeInflight:     make(map[string]bool),
		wakeCache:        make(map[string]cachedWakeFile),
	}
}

// noReplyEnabled reports the current NO_REPLY suppression setting, preferring
// the hot-reload loader when one is configured.
func (g *ChannelGateway) noReplyEnabled() bool {
	if g.cfg.NoReplyLoader != nil {
		return g.cfg.NoReplyLoader()
	}
	return g.cfg.NoReplyEnabled
}

// Channel returns the gateway channel name.
func (g *ChannelGateway) Channel() string { return g.channel }

// Run executes the full gateway lifecycle:
// DiscoverSession -> CatchUp -> live Start loop + periodic catch-up -> clean shutdown on ctx cancellation.
func (g *ChannelGateway) Run(ctx context.Context) error {
	g.mu.Lock()
	g.runCtx = ctx
	g.mu.Unlock()
	if g.transport == nil {
		return fmt.Errorf("gateway transport is nil")
	}
	if g.store == nil {
		return fmt.Errorf("gateway store is nil")
	}
	if g.guard == nil {
		return fmt.Errorf("gateway guard is nil")
	}
	if g.handler == nil {
		return fmt.Errorf("gateway turn handler is nil")
	}

	g.transport.SetKnownCheck(func(messageID string) bool {
		known, err := g.store.IsInboundKnown(g.channel, messageID)
		return err == nil && known
	})
	g.transport.SetUnknownFilter(func(ids []string) []string {
		unknown, err := g.store.FilterUnknownInbound(g.channel, ids)
		if err != nil {
			return ids
		}
		return unknown
	})

	if _, err := g.store.ResetStaleWorkingThreads(g.channel); err != nil {
		log.Printf("channels: reset stale working threads failed: %v", err)
	}
	if _, err := g.store.ResetQueuedInbound(g.channel); err != nil {
		log.Printf("channels: reset queued inbound failed: %v", err)
	}

	if _, err := g.transport.DiscoverSession(ctx); err != nil {
		return fmt.Errorf("discover session: %w", err)
	}

	if err := g.initialCatchUp(ctx); err != nil {
		return err
	}

	// Start periodic catch-up loop alongside live push stream.
	catchupCtx, cancelCatchup := context.WithCancel(ctx)
	var catchupWG sync.WaitGroup
	catchupWG.Add(1)
	go func() {
		defer catchupWG.Done()
		g.periodicCatchUp(catchupCtx)
	}()
	catchupWG.Add(1)
	go func() {
		defer catchupWG.Done()
		g.wakeScanLoop(catchupCtx)
	}()

	startErr := g.transport.Start(ctx, g.HandleInbound)
	cancelCatchup()
	catchupWG.Wait()
	g.Wait()
	_ = g.transport.Close()

	if ctx.Err() != nil {
		return nil
	}
	return startErr
}

func (g *ChannelGateway) initialCatchUp(ctx context.Context) error {
	initialized, err := g.store.IsChannelInitialized(g.channel)
	if err != nil {
		return fmt.Errorf("check channel initialized: %w", err)
	}
	if !initialized && !g.cfg.ProcessBacklog {
		// Record baseline inbox messages as skipped so first startup does not reply to history.
		_, err := g.transport.CatchUp(ctx, func(_ context.Context, msg jmap.InboundMessage) error {
			ch := msg.Channel
			if ch == "" {
				ch = g.channel
			}
			_, _ = g.store.ClaimInbound(ch, msg.MessageID, msg.ThreadID, ExtractEmailAddress(msg.Sender), "skipped")
			return nil
		})
		if err != nil {
			return fmt.Errorf("baseline catch-up: %w", err)
		}
		if err := g.store.MarkChannelInitialized(g.channel); err != nil {
			return fmt.Errorf("mark channel initialized: %w", err)
		}
		return nil
	}
	if _, err := g.transport.CatchUp(ctx, g.HandleInbound); err != nil {
		return fmt.Errorf("catch-up: %w", err)
	}
	if !initialized {
		if err := g.store.MarkChannelInitialized(g.channel); err != nil {
			return fmt.Errorf("mark channel initialized: %w", err)
		}
	}
	return nil
}

func (g *ChannelGateway) periodicCatchUp(ctx context.Context) {
	ticker := time.NewTicker(g.cfg.CatchupInterval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			if _, err := g.transport.CatchUp(ctx, g.HandleInbound); err != nil && ctx.Err() == nil {
				log.Printf("channels: periodic catch-up failed: %v", err)
			}
		}
	}
}

// HandleInbound validates, deduplicates, and enqueues an inbound message onto its thread worker.
func (g *ChannelGateway) HandleInbound(ctx context.Context, msg jmap.InboundMessage) error {
	if msg.Channel == "" {
		msg.Channel = g.channel
	}
	sender := ExtractEmailAddress(msg.Sender)
	decision := g.guard.CheckInbound(msg)
	if !decision.Allowed() {
		log.Printf("channels: dropping message %s (%s): %s", msg.MessageID, decision.Action, decision.Reason)
		if decision.Action == ActionIgnoreSelf || decision.Action == ActionIgnoreAuto {
			_, _ = g.store.ClaimInbound(msg.Channel, msg.MessageID, msg.ThreadID, sender, "ignored")
		} else {
			_, _ = g.store.ClaimInbound(msg.Channel, msg.MessageID, msg.ThreadID, sender, "rejected")
		}
		return nil
	}

	claimed, err := g.store.ClaimInbound(msg.Channel, msg.MessageID, msg.ThreadID, sender, "queued")
	if err != nil {
		return fmt.Errorf("claim inbound %s: %w", msg.MessageID, err)
	}
	if !claimed {
		return nil
	}

	g.enqueue(ctx, msg)
	return nil
}

// HandleBackgroundWake starts a follow-up turn for an idle session whose
// cron job fired or background bash job finished (reported by the agent as a
// `quartz_bg_wake` update). The wake notice is only a notification: the
// queued kernel events themselves are drained and injected by the turn loop,
// exactly as a mid-turn completion would be.
func (g *ChannelGateway) HandleBackgroundWake(sessionID string, notice string) {
	g.enqueueWake(sessionID, notice)
}

// enqueueWake resolves a session to its email thread and enqueues a synthetic
// wake turn, coalescing duplicates per thread while a wake is in flight.
// The synthetic message reuses the thread's last real message ID so the reply
// threads onto the user's last email (mirroring the sudo approval resume).
// Returns true if a turn was enqueued.
func (g *ChannelGateway) enqueueWake(sessionID string, notice string) bool {
	sessionID = strings.TrimSpace(sessionID)
	if sessionID == "" || g.store == nil {
		return false
	}
	rec, err := g.store.GetThreadBySessionID(sessionID)
	if err != nil {
		log.Printf("channels: bg wake lookup for session %s failed: %v", sessionID, err)
		return false
	}
	if rec == nil {
		log.Printf("channels: bg wake for unknown session %s; dropping", sessionID)
		return false
	}
	g.mu.Lock()
	if g.wakeInflight[rec.ThreadID] {
		g.mu.Unlock()
		return false
	}
	g.wakeInflight[rec.ThreadID] = true
	ctx := g.runCtx
	g.mu.Unlock()
	if ctx == nil {
		ctx = context.Background()
	}
	if ctx.Err() != nil {
		g.clearWakeInflight(rec.ThreadID)
		return false
	}
	ch := rec.Channel
	if ch == "" {
		ch = g.channel
	}
	msgID := strings.TrimSpace(rec.LastMessageID)
	if msgID == "" {
		msgID = fmt.Sprintf("quartz-bg-wake-%d", time.Now().UnixNano())
	}
	g.enqueue(ctx, jmap.InboundMessage{
		Channel:        ch,
		ThreadID:       rec.ThreadID,
		MessageID:      msgID,
		Sender:         rec.LastSender,
		Subject:        rec.Subject,
		Text:           FormatBackgroundWakePrompt(notice, g.noReplyEnabled()),
		Timestamp:      time.Now().UTC().Format(time.RFC3339),
		Headers:        map[string]string{},
		BackgroundWake: true,
	})
	return true
}

func (g *ChannelGateway) clearWakeInflight(threadID string) {
	g.mu.Lock()
	defer g.mu.Unlock()
	delete(g.wakeInflight, threadID)
}

// wakeScanLoop reconciles wake files from disk on an interval. It is the
// safety net for missed pushes and for helper-process death: Python writes
// pending/next_due per session, and due entries enqueue wake turns even if
// no live notification ever arrived.
func (g *ChannelGateway) wakeScanLoop(ctx context.Context) {
	g.scanDueWakes(ctx)
	ticker := time.NewTicker(wakeScanInterval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			g.scanDueWakes(ctx)
		}
	}
}

// scanDueWakes enqueues wake turns for due wake files (at most
// maxWakesPerScan per call). Returns the number enqueued.
func (g *ChannelGateway) scanDueWakes(ctx context.Context) int {
	dir := strings.TrimSpace(g.cfg.WakeDir)
	if dir == "" {
		return 0
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		g.mu.Lock()
		if len(g.wakeCache) > 0 {
			clear(g.wakeCache)
		}
		g.mu.Unlock()
		return 0
	}

	present := make(map[string]struct{}, len(entries))
	for _, entry := range entries {
		if !entry.IsDir() && strings.HasSuffix(entry.Name(), ".json") {
			present[entry.Name()] = struct{}{}
		}
	}
	g.mu.Lock()
	for name := range g.wakeCache {
		if _, ok := present[name]; !ok {
			delete(g.wakeCache, name)
		}
	}
	g.mu.Unlock()

	now := float64(time.Now().UnixNano()) / 1e9
	enqueued := 0
	for _, entry := range entries {
		if enqueued >= maxWakesPerScan || ctx.Err() != nil {
			break
		}
		name := entry.Name()
		if entry.IsDir() || !strings.HasSuffix(name, ".json") {
			continue
		}
		info, err := entry.Info()
		if err != nil {
			continue
		}
		sig := makeWakeFileSig(info)

		g.mu.Lock()
		cached, hit := g.wakeCache[name]
		g.mu.Unlock()

		var wf wakeFile
		if hit && cached.sig == sig {
			if !cached.ok {
				continue
			}
			wf = cached.wf
		} else {
			data, err := os.ReadFile(filepath.Join(dir, name))
			if err != nil {
				continue
			}
			if err := json.Unmarshal(data, &wf); err != nil {
				log.Printf("channels: ignoring unreadable wake file %s: %v", name, err)
				g.mu.Lock()
				g.wakeCache[name] = cachedWakeFile{sig: sig, ok: false}
				g.mu.Unlock()
				continue
			}
			ok := strings.TrimSpace(wf.SessionID) != ""
			g.mu.Lock()
			g.wakeCache[name] = cachedWakeFile{sig: sig, wf: wf, ok: ok}
			g.mu.Unlock()
			if !ok {
				continue
			}
		}

		sessionID := strings.TrimSpace(wf.SessionID)
		due := wf.Pending || (wf.NextDue != nil && *wf.NextDue <= now)
		if !due {
			continue
		}
		if g.enqueueWake(sessionID, "") {
			enqueued++
		}
	}
	return enqueued
}

func (g *ChannelGateway) enqueue(ctx context.Context, msg jmap.InboundMessage) {
	g.mu.Lock()
	tq, ok := g.threads[msg.ThreadID]
	if !ok {
		tq = &threadQueue{}
		g.threads[msg.ThreadID] = tq
	}
	tq.mu.Lock()
	g.mu.Unlock()

	if tq.running && g.guard != nil && g.guard.ClassifyMidTurn(msg.Text) == IntentAbort {
		cancel := tq.cancel
		tq.mu.Unlock()
		if cancel != nil {
			cancel()
		}
		ch := msg.Channel
		if ch == "" {
			ch = g.channel
		}
		if err := g.store.MarkProcessed(ch, msg.MessageID); err != nil {
			log.Printf("channels: ERROR mark_processed failed for abort message %s: %v", msg.MessageID, err)
		}
		return
	}

	tq.pending = append(tq.pending, msg)
	shouldStart := !tq.running
	if shouldStart {
		tq.running = true
		g.wg.Add(1)
	}
	tq.mu.Unlock()

	if shouldStart {
		go g.runThreadWorker(ctx, msg.ThreadID, tq)
	}
}

func (g *ChannelGateway) runThreadWorker(ctx context.Context, threadID string, tq *threadQueue) {
	defer g.wg.Done()
	for {
		g.mu.Lock()
		tq.mu.Lock()
		if ctx.Err() != nil || len(tq.pending) == 0 {
			tq.running = false
			tq.cancel = nil
			if g.threads[threadID] == tq {
				delete(g.threads, threadID)
			}
			tq.mu.Unlock()
			g.mu.Unlock()
			return
		}
		msg := tq.pending[0]
		tq.pending = tq.pending[1:]
		tq.mu.Unlock()
		g.mu.Unlock()

		g.processMessage(ctx, threadID, tq, msg)
	}
}

// Wait blocks until all currently queued per-thread worker goroutines finish.
func (g *ChannelGateway) Wait() {
	g.wg.Wait()
}

func (g *ChannelGateway) processMessage(ctx context.Context, threadID string, tq *threadQueue, msg jmap.InboundMessage) {
	if msg.BackgroundWake {
		defer g.clearWakeInflight(threadID)
	}
	ch := msg.Channel
	if ch == "" {
		ch = g.channel
	}
	sender := ExtractEmailAddress(msg.Sender)
	subject := strings.TrimSpace(msg.Subject)

	// Check outbound rate limit before running turn.
	recent, err := g.store.CountRecentOutbound(ch, threadID, g.guard.RateLimitWindow(), time.Time{})
	if err != nil {
		log.Printf("channels: rate count failed for thread %s: %v", threadID, err)
	} else {
		rateDecision := g.guard.CheckOutboundRate(recent)
		if !rateDecision.Allowed() {
			log.Printf("channels: skipping turn for rate-limited thread %s: %s", threadID, rateDecision.Reason)
			g.sendRateLimitNoticeOnce(ctx, threadID, msg.MessageID, sender, subject)
			if err := g.store.UpdateInboundStatus(ch, msg.MessageID, "error"); err != nil {
				log.Printf("channels: update inbound status=error failed for thread %s message %s: %v", threadID, msg.MessageID, err)
			}
			return
		}
		g.mu.Lock()
		delete(g.rateLimitNoticed, threadID)
		g.mu.Unlock()
	}

	existing, err := g.store.GetThread(ch, threadID)
	if err != nil {
		log.Printf("channels: get thread %s failed: %v", threadID, err)
	}
	isFirstTurn := existing == nil
	sessionID := ""
	if existing != nil {
		sessionID = existing.SessionID
		if subject == "" {
			subject = existing.Subject
		}
	}

	title := NormalizeSessionTitle(subject, 60)
	if existing != nil {
		_ = g.store.SetThreadStatus(ch, threadID, "working", msg.MessageID, sender)
	}

	scratchDir := g.threadScratchDir(threadID)
	downloaded, skipped, images := g.downloadAttachments(ctx, msg, scratchDir)

	prompt := FormatInboundPrompt(msg, downloaded, skipped, isFirstTurn)
	start := time.Now()
	rfcMsgID, _ := headerValueRaw(msg.Headers, "message-id")
	agentName := "Quartz"
	agentEmail := ""
	if g.transport != nil {
		agentEmail = g.transport.SelfAddress()
	}
	lowerEmail := strings.ToLower(agentEmail)
	if g.cfg.ACPDirect || strings.HasPrefix(lowerEmail, "agy@") {
		agentName = "Agy"
	} else if strings.HasPrefix(lowerEmail, "macmini@") {
		agentName = "Mac Mini"
	}

	turnCtx, turnCancel := context.WithCancel(ctx)
	tq.mu.Lock()
	tq.cancel = turnCancel
	tq.mu.Unlock()
	defer func() {
		tq.mu.Lock()
		tq.cancel = nil
		tq.mu.Unlock()
		turnCancel()
	}()

	progress := NewProgressTracker(turnCtx, g.statusClient, ProgressTrackerConfig{
		RFCMessageID: rfcMsgID,
		AgentName:    agentName,
		AgentEmail:   agentEmail,
	})
	if progress != nil {
		progress.Start()
	}

	stopAck := g.startAckTimer(turnCtx, threadID, msg.MessageID, sender, subject, sessionID)
	resp, turnErr := g.handler(turnCtx, TurnRequest{
		Channel:            ch,
		ThreadID:           threadID,
		SessionID:          sessionID,
		Subject:            subject,
		Prompt:             prompt,
		Message:            msg,
		DownloadedFiles:    downloaded,
		SkippedAttachments: skipped,
		Images:             images,
		IsFirstTurn:        isFirstTurn,
		ScratchDir:         scratchDir,
		Progress:           progress,
	})
	stopAck()
	pendingApprovalReqID := ""
	if progress != nil {
		pendingApprovalReqID = progress.PendingApprovalReqID()
		progress.Close()
	}
	elapsed := time.Since(start)

	if turnErr != nil {
		if ctx.Err() != nil {
			// Graceful shutdown: leave inbound_messages.status = 'queued' for retry on restart.
			log.Printf("channels: turn canceled during shutdown for thread %s message %s; keeping queued", threadID, msg.MessageID)
			if existing != nil {
				_ = g.store.SetThreadStatus(ch, threadID, "idle", msg.MessageID, sender)
			}
			if g.statusClient != nil && rfcMsgID != "" {
				_ = g.statusClient.DeleteProgress(context.Background(), rfcMsgID)
				_ = g.statusClient.SetStatus(context.Background(), rfcMsgID, "")
			}
			return
		}
		if errors.Is(turnErr, context.Canceled) && turnCtx.Err() != nil {
			// Mid-turn user abort via ClassifyMidTurn.
			log.Printf("channels: turn aborted by user for thread %s message %s", threadID, msg.MessageID)
			if err := g.store.MarkProcessed(ch, msg.MessageID); err != nil {
				log.Printf("channels: ERROR mark_processed failed for aborted thread %s message %s: %v", threadID, msg.MessageID, err)
			}
			if existing != nil {
				_ = g.store.SetThreadStatus(ch, threadID, "idle", msg.MessageID, sender)
			}
			if g.statusClient != nil && rfcMsgID != "" {
				_ = g.statusClient.DeleteProgress(context.Background(), rfcMsgID)
				_ = g.statusClient.SetStatus(context.Background(), rfcMsgID, "")
			}
			return
		}
		log.Printf("channels: turn failed for thread %s message %s: %v", threadID, msg.MessageID, turnErr)
		if err := g.store.UpdateInboundStatus(ch, msg.MessageID, "error"); err != nil {
			log.Printf("channels: update inbound status=error failed for thread %s message %s: %v", threadID, msg.MessageID, err)
		}
		if existing != nil {
			_ = g.store.SetThreadStatus(ch, threadID, "idle", msg.MessageID, sender)
		}
		if g.statusClient != nil && rfcMsgID != "" {
			_ = g.statusClient.DeleteProgress(context.Background(), rfcMsgID)
			_ = g.statusClient.SetStatus(context.Background(), rfcMsgID, "qz-error")
		}
		return
	}

	newSessionID := strings.TrimSpace(resp.SessionID)
	if newSessionID == "" {
		newSessionID = sessionID
	}

	// Send reply unless suppressed. Empty text and an explicit handler
	// NoReply always suppress; the NO_REPLY sentinel suppresses only when
	// the toggle is enabled (hot-reloaded from config.json per turn).
	suppressed := resp.NoReply || strings.TrimSpace(resp.Text) == ""
	suppressReason := ""
	switch {
	case resp.NoReply:
		suppressReason = "handler_no_reply"
	case strings.TrimSpace(resp.Text) == "":
		suppressReason = "empty_text"
	case g.noReplyEnabled() && IsNoReply(resp.Text):
		suppressed = true
		suppressReason = "no_reply_sentinel"
	}
	if suppressed {
		log.Printf("channels: suppressed outbound reply thread %s session %s wake=%v reason=%s", threadID, newSessionID, msg.BackgroundWake, suppressReason)
	}
	if !suppressed {
		footer := formatTurnFooter(newSessionID, elapsed, g.cfg.ACPDirect)
		htmlBody := RenderMarkdownHTML(resp.Text, footer)
		inReplyTo := msg.MessageID
		reply := jmap.OutboundReply{
			ThreadID:    threadID,
			InReplyTo:   &inReplyTo,
			Text:        resp.Text,
			HTML:        &htmlBody,
			Attachments: normalizeOutboundAttachments(resp.Attachments),
		}
		if subject != "" {
			s := subject
			reply.Subject = &s
		}
		if sender != "" {
			r := sender
			reply.Recipient = &r
		}
		sentID, sendErr := g.transport.SendReply(ctx, reply)
		if sendErr != nil {
			log.Printf("channels: send_reply failed for thread %s: %v", threadID, sendErr)
			if err := g.store.UpdateInboundStatus(ch, msg.MessageID, "error"); err != nil {
				log.Printf("channels: update inbound status=error failed for thread %s message %s: %v", threadID, msg.MessageID, err)
			}
			if existing != nil {
				_ = g.store.SetThreadStatus(ch, threadID, "idle", msg.MessageID, sender)
			}
			if g.statusClient != nil && rfcMsgID != "" {
				if err := g.statusClient.DeleteProgress(context.Background(), rfcMsgID); err != nil {
					log.Printf("channels: delete progress failed for %s: %v", rfcMsgID, err)
				}
				if err := g.statusClient.SetStatus(context.Background(), rfcMsgID, "qz-error"); err != nil {
					log.Printf("channels: set status qz-error failed for %s: %v", rfcMsgID, err)
				}
			}
			return
		}
		providerID := ""
		if sentID != nil {
			providerID = *sentID
		}
		if err := g.store.RecordOutbound(ch, threadID, msg.MessageID, providerID); err != nil {
			log.Printf("channels: ERROR record outbound failed for thread %s message %s: %v", threadID, msg.MessageID, err)
		}
	}

	// Solidify: if the turn ended with an unresolved quartz sudo approval, keep the
	// qz-needs-approval badge + Approve/Deny card alive and automatically resume the
	// agent as soon as the user approves/denies; otherwise delete the card and mark qz-done.
	if g.statusClient != nil && rfcMsgID != "" {
		if pendingApprovalReqID != "" {
			origMsg := msg
			g.wg.Add(1)
			go func() {
				defer g.wg.Done()
				watchApprovalAfterTurn(ctx, g.statusClient, rfcMsgID, pendingApprovalReqID, nil, func(reqID string, res map[string]any) {
					if ctx.Err() != nil {
						return
					}
					resumeMsg := origMsg
					resumeMsg.Text = FormatSudoResolutionPrompt(reqID, res)
					resumeMsg.RawText = resumeMsg.Text
					resumeMsg.Attachments = nil
					g.enqueue(ctx, resumeMsg)
				})
			}()
		} else {
			if err := g.statusClient.DeleteProgress(ctx, rfcMsgID); err != nil {
				log.Printf("channels: delete progress failed for %s: %v", rfcMsgID, err)
			}
			if err := g.statusClient.SetStatus(ctx, rfcMsgID, "qz-done"); err != nil {
				log.Printf("channels: set status qz-done failed for %s: %v", rfcMsgID, err)
			}
		}
	}

	// Commit processed state locally before best-effort JMAP mark_processed to avoid
	// duplicate replies if the process dies or JMAP fails after SendReply succeeded.
	if err := g.store.MarkProcessed(ch, msg.MessageID); err != nil {
		log.Printf("channels: ERROR local mark_processed failed for thread %s message %s: %v (duplicate reply risk on retry)", threadID, msg.MessageID, err)
	}
	if err := g.transport.MarkProcessed(ctx, msg); err != nil {
		log.Printf("channels: mark_processed failed for %s: %v", msg.MessageID, err)
	}

	if newSessionID != "" || isFirstTurn {
		if _, err := g.store.UpsertThread(ch, threadID, newSessionID, title, msg.MessageID, sender, "idle"); err != nil {
			log.Printf("channels: ERROR upsert thread failed for thread %s message %s: %v", threadID, msg.MessageID, err)
		}
	} else {
		if err := g.store.SetThreadStatus(ch, threadID, "idle", msg.MessageID, sender); err != nil {
			log.Printf("channels: set thread status=idle failed for thread %s message %s: %v", threadID, msg.MessageID, err)
		}
	}
}

func (g *ChannelGateway) sendRateLimitNoticeOnce(
	ctx context.Context,
	threadID, inReplyTo, recipient, subject string,
) {
	g.mu.Lock()
	if g.rateLimitNoticed[threadID] {
		g.mu.Unlock()
		return
	}
	g.rateLimitNoticed[threadID] = true
	g.mu.Unlock()

	limit := g.guard.MaxRepliesPerWindow()
	win := FormatRateLimitWindow(g.guard.RateLimitWindow())
	text := fmt.Sprintf(
		"Reply circuit breaker tripped (%d replies in %s) — pausing replies on this thread until the window resets.",
		limit, win,
	)
	htmlBody := RenderMarkdownHTML(text, "")
	reply := jmap.OutboundReply{
		ThreadID:  threadID,
		InReplyTo: &inReplyTo,
		Text:      text,
		HTML:      &htmlBody,
	}
	if subject != "" {
		reply.Subject = &subject
	}
	if recipient != "" {
		reply.Recipient = &recipient
	}
	if _, err := g.transport.SendReply(ctx, reply); err != nil {
		log.Printf("channels: send rate-limit notice failed for thread %s: %v", threadID, err)
	}
}

func (g *ChannelGateway) threadScratchDir(threadID string) string {
	safe := SanitizeFilename(threadID)
	if safe == "" || safe == "attachment" {
		safe = "thread"
	}
	base := g.cfg.Cwd
	if home, err := os.UserHomeDir(); err == nil && home != "" {
		base = home
	}
	return filepath.Join(base, ".quartz", "scratch", "inbound", safe)
}

func (g *ChannelGateway) startAckTimer(
	ctx context.Context,
	threadID, inReplyTo, recipient, subject, sessionID string,
) func() {
	if g.cfg.AckAfter <= 0 || (inReplyTo == "" && recipient == "") {
		return func() {}
	}
	ackCtx, cancelAck := context.WithCancel(ctx)
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		timer := time.NewTimer(g.cfg.AckAfter)
		defer timer.Stop()
		select {
		case <-ackCtx.Done():
			return
		case <-timer.C:
		}
		ackText := "Still working on this — I'll send the full reply once it finishes."
		if sessionID != "" {
			ackText = fmt.Sprintf("Still working on this (session %s) — I'll send the full reply once it finishes.", sessionID)
		}
		htmlBody := RenderMarkdownHTML(ackText, "")
		reply := jmap.OutboundReply{
			ThreadID: threadID,
			Text:     ackText,
			HTML:     &htmlBody,
		}
		if inReplyTo != "" {
			id := inReplyTo
			reply.InReplyTo = &id
		}
		if subject != "" {
			s := subject
			reply.Subject = &s
		}
		if recipient != "" {
			r := recipient
			reply.Recipient = &r
		}
		if _, err := g.transport.SendReply(ackCtx, reply); err != nil && ackCtx.Err() == nil {
			log.Printf("channels: interim ack email failed for thread %s: %v", threadID, err)
		}
	}()
	return func() {
		cancelAck()
		wg.Wait()
	}
}

func isAllowedImageMIME(mt string) bool {
	switch mt {
	case "image/png", "image/jpeg", "image/gif", "image/webp":
		return true
	default:
		return false
	}
}

func resolveAttachmentMIME(contentType, pathOrName string) string {
	ct := strings.ToLower(strings.TrimSpace(contentType))
	if idx := strings.IndexByte(ct, ';'); idx >= 0 {
		ct = strings.TrimSpace(ct[:idx])
	}
	if ct != "" && ct != "application/octet-stream" {
		return ct
	}
	if ext := filepath.Ext(pathOrName); ext != "" {
		if guessed := mime.TypeByExtension(ext); guessed != "" {
			if idx := strings.IndexByte(guessed, ';'); idx >= 0 {
				guessed = strings.TrimSpace(guessed[:idx])
			}
			return strings.ToLower(guessed)
		}
	}
	if ct != "" {
		return ct
	}
	return "application/octet-stream"
}

func normalizeOutboundAttachments(atts []jmap.OutboundAttachment) []jmap.OutboundAttachment {
	if len(atts) == 0 {
		return nil
	}
	out := make([]jmap.OutboundAttachment, len(atts))
	for i, att := range atts {
		if att.Filename == "" && att.Path != "" {
			att.Filename = filepath.Base(att.Path)
		}
		if strings.TrimSpace(att.ContentType) == "" {
			name := att.Filename
			if name == "" {
				name = att.Path
			}
			att.ContentType = resolveAttachmentMIME("", name)
		}
		out[i] = att
	}
	return out
}

func (g *ChannelGateway) downloadAttachments(ctx context.Context, msg jmap.InboundMessage, destDir string) ([]string, []string, []InboundImage) {
	if len(msg.Attachments) == 0 {
		return nil, nil, nil
	}
	if err := os.MkdirAll(destDir, 0o755); err != nil {
		var skipped []string
		for _, att := range msg.Attachments {
			skipped = append(skipped, fmt.Sprintf("%s (mkdir failed: %v)", att.Filename, err))
		}
		return nil, skipped, nil
	}
	var downloaded []string
	var skipped []string
	var images []InboundImage
	for _, att := range msg.Attachments {
		if g.cfg.MaxAttachmentBytes > 0 && att.Size != nil && *att.Size > g.cfg.MaxAttachmentBytes {
			limitMB := float64(g.cfg.MaxAttachmentBytes) / (1024 * 1024)
			skipped = append(skipped, fmt.Sprintf("%s (exceeds %.0f MB limit)", att.Filename, limitMB))
			continue
		}
		saved, err := g.transport.DownloadAttachment(ctx, msg, att, destDir)
		if err != nil {
			skipped = append(skipped, fmt.Sprintf("%s (download failed: %v)", att.Filename, err))
			continue
		}
		if saved == "" {
			skipped = append(skipped, fmt.Sprintf("%s (skipped or exceeds size limit)", att.Filename))
			continue
		}
		if g.cfg.MaxAttachmentBytes > 0 {
			if info, statErr := os.Stat(saved); statErr == nil && !info.IsDir() && info.Size() > g.cfg.MaxAttachmentBytes {
				_ = os.Remove(saved)
				limitMB := float64(g.cfg.MaxAttachmentBytes) / (1024 * 1024)
				skipped = append(skipped, fmt.Sprintf("%s (exceeds %.0f MB limit)", att.Filename, limitMB))
				continue
			}
		}
		downloaded = append(downloaded, saved)

		imgMIME := resolveAttachmentMIME(att.ContentType, saved)
		if isAllowedImageMIME(imgMIME) {
			info, statErr := os.Stat(saved)
			if statErr == nil && !info.IsDir() && info.Size() <= MaxInboundImageBytes {
				if data, readErr := os.ReadFile(saved); readErr == nil && len(data) <= MaxInboundImageBytes {
					images = append(images, InboundImage{
						Filename:   filepath.Base(saved),
						MimeType:   imgMIME,
						DataBase64: base64.StdEncoding.EncodeToString(data),
					})
				}
			}
		}
	}
	return downloaded, skipped, images
}

func formatTurnFooter(sessionID string, elapsed time.Duration, acpDirect bool) string {
	if sessionID == "" {
		return ""
	}
	var dur string
	if elapsed < 10*time.Second {
		dur = fmt.Sprintf("%.1fs", elapsed.Seconds())
	} else {
		dur = fmt.Sprintf("%ds", int(elapsed.Round(time.Second).Seconds()))
	}
	if acpDirect {
		return fmt.Sprintf("session: %s · %s · agy -r %s", sessionID, dur, sessionID)
	}
	return fmt.Sprintf("session: %s · %s · quartz -r %s", sessionID, dur, sessionID)
}
