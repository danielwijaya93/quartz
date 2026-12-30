package channels

import (
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"log"
	"mime"
	"os"
	"path/filepath"
	"strings"
	"sync"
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
}

type threadQueue struct {
	mu      sync.Mutex
	pending []jmap.InboundMessage
	running bool
	notice  bool // whether rate-limit notice has already been sent in this burst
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
	wg      sync.WaitGroup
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
	return &ChannelGateway{
		transport:    transport,
		store:        store,
		guard:        guard,
		handler:      handler,
		statusClient: NewStatusClient(statusSock),
		cfg:          cfg,
		channel:      ch,
		threads:      make(map[string]*threadQueue),
	}
}

// Channel returns the gateway channel name.
func (g *ChannelGateway) Channel() string { return g.channel }

// Run executes the full gateway lifecycle:
// DiscoverSession -> CatchUp -> live Start loop + periodic catch-up -> clean shutdown on ctx cancellation.
func (g *ChannelGateway) Run(ctx context.Context) error {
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
		_ = g.store.MarkProcessed(ch, msg.MessageID)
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
			g.sendRateLimitNoticeOnce(ctx, tq, threadID, msg.MessageID, sender, subject)
			_ = g.store.UpdateInboundStatus(ch, msg.MessageID, "error")
			return
		}
		tq.mu.Lock()
		tq.notice = false
		tq.mu.Unlock()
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
	rfcMsgID := strings.TrimSpace(msg.Headers["message-id"])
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
			_ = g.store.MarkProcessed(ch, msg.MessageID)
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
		_ = g.store.UpdateInboundStatus(ch, msg.MessageID, "error")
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

	// Send reply unless suppressed by NO_REPLY sentinel.
	if !resp.NoReply && !IsNoReply(resp.Text) {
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
			_ = g.store.UpdateInboundStatus(ch, msg.MessageID, "error")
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
		_ = g.store.RecordOutbound(ch, threadID, msg.MessageID, providerID)
	}

	// Solidify: if the turn ended with an unresolved quartz sudo approval, keep the
	// qz-needs-approval badge + Approve/Deny card alive and automatically resume the
	// agent as soon as the user approves/denies; otherwise delete the card and mark qz-done.
	if g.statusClient != nil && rfcMsgID != "" {
		if pendingApprovalReqID != "" {
			origMsg := msg
			WatchApprovalAfterTurn(ctx, g.statusClient, rfcMsgID, pendingApprovalReqID, nil, func(reqID string, res map[string]any) {
				if ctx.Err() != nil {
					return
				}
				resumeMsg := origMsg
				resumeMsg.Text = FormatSudoResolutionPrompt(reqID, res)
				resumeMsg.RawText = resumeMsg.Text
				resumeMsg.Attachments = nil
				g.enqueue(ctx, resumeMsg)
			})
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
	_ = g.store.MarkProcessed(ch, msg.MessageID)
	if err := g.transport.MarkProcessed(ctx, msg); err != nil {
		log.Printf("channels: mark_processed failed for %s: %v", msg.MessageID, err)
	}

	if newSessionID != "" || isFirstTurn {
		_, _ = g.store.UpsertThread(ch, threadID, newSessionID, title, msg.MessageID, sender, "idle")
	} else {
		_ = g.store.SetThreadStatus(ch, threadID, "idle", msg.MessageID, sender)
	}
}

func (g *ChannelGateway) sendRateLimitNoticeOnce(
	ctx context.Context,
	tq *threadQueue,
	threadID, inReplyTo, recipient, subject string,
) {
	tq.mu.Lock()
	if tq.notice {
		tq.mu.Unlock()
		return
	}
	tq.notice = true
	tq.mu.Unlock()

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
	_, _ = g.transport.SendReply(ctx, reply)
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
	done := make(chan struct{})
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		timer := time.NewTimer(g.cfg.AckAfter)
		defer timer.Stop()
		select {
		case <-done:
			return
		case <-ctx.Done():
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
		if _, err := g.transport.SendReply(ctx, reply); err != nil {
			log.Printf("channels: interim ack email failed for thread %s: %v", threadID, err)
		}
	}()
	return func() {
		close(done)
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
