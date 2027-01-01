package channels

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"math"
	"mime"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"text/tabwriter"
	"time"

	"github.com/danielwijaya93/quartz/internal/jmap"
	"github.com/danielwijaya93/quartz/internal/mailboxproxy"
)

// CLIDeps injects I/O streams and turn-handler builders into RunCLI.
type CLIDeps struct {
	Stdout          io.Writer
	Stderr          io.Writer
	Stdin           io.Reader
	BuildHandler    func(cfg GatewayConfig) (TurnHandler, error)
	BuildACPHandler func(cfg GatewayConfig) (TurnHandler, error)
}

type stringSliceFlag []string

func (s *stringSliceFlag) String() string { return strings.Join(*s, ",") }
func (s *stringSliceFlag) Set(v string) error {
	*s = append(*s, v)
	return nil
}

type transportFlags struct {
	transport       string
	proxySocket     string
	inbox           string
	jmapURL         string
	jmapUsername    string
	passwordFile    string
	stateDB         string
	maxAttachmentMB float64
	insecureTLS     bool
}

func registerTransportFlags(fs *flag.FlagSet, tf *transportFlags, defaultStateDB string) {
	defaultTransport := strings.ToLower(strings.TrimSpace(os.Getenv("QUARTZ_CHANNEL_TRANSPORT")))
	if defaultTransport == "" {
		defaultTransport = "jmap"
	}
	fs.StringVar(&tf.transport, "transport", defaultTransport, "Email channel transport backend (jmap or mailbox-proxy)")
	fs.StringVar(&tf.proxySocket, "proxy-socket", os.Getenv("QUARTZ_MAILBOX_PROXY_SOCKET"), "Unix socket path of mailbox proxy")
	fs.StringVar(&tf.inbox, "inbox", os.Getenv("QUARTZ_CHANNEL_INBOX"), "Email inbox ID/address")
	fs.StringVar(&tf.jmapURL, "jmap-url", os.Getenv("QUARTZ_JMAP_URL"), "JMAP server base URL")
	fs.StringVar(&tf.jmapUsername, "jmap-username", os.Getenv("QUARTZ_JMAP_USERNAME"), "JMAP login username (defaults to --inbox)")
	fs.StringVar(&tf.passwordFile, "password-file", jmap.DefaultPasswordFile(), "Path to file containing JMAP password")
	fs.StringVar(&tf.stateDB, "state-db", defaultStateDB, "SQLite state database path")
	fs.Float64Var(&tf.maxAttachmentMB, "max-attachment-mb", 0, "Max attachment size in MB for JMAP inbound/outbound")
	fs.BoolVar(&tf.insecureTLS, "insecure-tls", false, "Disable TLS certificate verification for JMAP (UNSAFE)")
}

func buildTransport(tf transportFlags, inbox string, stderr io.Writer) (MailboxTransport, error) {
	transport := strings.ToLower(strings.TrimSpace(tf.transport))
	if transport == "" {
		transport = "jmap"
	}
	switch transport {
	case "mailbox-proxy":
		if strings.TrimSpace(tf.proxySocket) == "" {
			return nil, fmt.Errorf("--proxy-socket is required when --transport mailbox-proxy")
		}
		return mailboxproxy.NewClient(tf.proxySocket, "email", inbox), nil
	case "jmap":
		url := strings.TrimSpace(tf.jmapURL)
		if url == "" {
			return nil, fmt.Errorf("--jmap-url is required when --transport jmap (or set QUARTZ_JMAP_URL)")
		}
		username := strings.TrimSpace(tf.jmapUsername)
		if username == "" {
			username = inbox
		}
		password, err := jmap.LoadPassword("", tf.passwordFile)
		if err != nil {
			return nil, fmt.Errorf("load JMAP password: %w", err)
		}
		maxBytes := int64(jmap.DefaultMaxAttachmentBytes)
		if tf.maxAttachmentMB > 0 {
			if math.IsNaN(tf.maxAttachmentMB) || math.IsInf(tf.maxAttachmentMB, 0) {
				return nil, fmt.Errorf("--max-attachment-mb must be finite and > 0")
			}
			maxBytes = max(1, int64(tf.maxAttachmentMB*1024*1024))
		}
		if tf.insecureTLS && stderr != nil {
			fmt.Fprintln(stderr, "WARNING: --insecure-tls is enabled. TLS certificate verification is DISABLED for JMAP!")
		}
		return jmap.New(jmap.Config{
			ServerURL:                 url,
			Username:                  username,
			Password:                  password,
			Channel:                   "email",
			SelfAddress:               inbox,
			MaxAttachmentBytes:        maxBytes,
			MaxInboundAttachmentBytes: maxBytes,
			VerifyTLS:                 !tf.insecureTLS,
			InsecureSkipVerify:        tf.insecureTLS,
		}), nil
	default:
		return nil, fmt.Errorf("unsupported transport %q (choose 'jmap' or 'mailbox-proxy')", transport)
	}
}

func resolveAllowlist(explicit []string) []string {
	var out []string
	for _, s := range explicit {
		if trimmed := strings.ToLower(strings.TrimSpace(s)); trimmed != "" {
			out = append(out, trimmed)
		}
	}
	if len(out) == 0 {
		for _, s := range strings.Split(os.Getenv("QUARTZ_CHANNEL_ALLOW"), ",") {
			if trimmed := strings.ToLower(strings.TrimSpace(s)); trimmed != "" {
				out = append(out, trimmed)
			}
		}
	}
	return out
}

func resolveInternalDomains(explicit []string, inbox string) []string {
	if len(explicit) > 0 {
		var out []string
		seen := make(map[string]bool)
		for _, raw := range explicit {
			d := strings.TrimSuffix(strings.ToLower(strings.TrimSpace(raw)), ".")
			if idx := strings.LastIndexByte(d, '@'); idx >= 0 {
				d = d[idx+1:]
			}
			d = strings.Trim(d, "@")
			if d != "" && !seen[d] {
				seen[d] = true
				out = append(out, d)
			}
		}
		return out
	}
	if idx := strings.LastIndexByte(inbox, '@'); idx >= 0 {
		d := strings.TrimSuffix(strings.ToLower(strings.TrimSpace(inbox[idx+1:])), ".")
		if d != "" {
			return []string{d}
		}
	}
	return nil
}

// RunCLI executes the `quartz channel` CLI subcommands (email, send, status).
func RunCLI(args []string, deps CLIDeps) int {
	if deps.Stdout == nil {
		deps.Stdout = os.Stdout
	}
	if deps.Stderr == nil {
		deps.Stderr = os.Stderr
	}
	if deps.Stdin == nil {
		deps.Stdin = os.Stdin
	}
	if len(args) == 0 {
		fmt.Fprintln(deps.Stderr, "usage: quartz channel <email|send|status> [flags]")
		return 2
	}

	switch args[0] {
	case "email", "run":
		return runEmailCmd(args[1:], deps)
	case "send":
		return runSendCmd(args[1:], deps)
	case "status":
		return runStatusCmd(args[1:], deps)
	case "-h", "--help", "help":
		fmt.Fprintln(deps.Stdout, "usage: quartz channel <email|send|status> [flags]")
		return 0
	default:
		fmt.Fprintf(deps.Stderr, "unknown channel subcommand %q (expected email, send, or status)\n", args[0])
		return 2
	}
}

func loadDefaultAckAfterSeconds() float64 {
	const fallback = 0.0
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return fallback
	}
	data, err := os.ReadFile(filepath.Join(home, ".quartz", "config.json"))
	if err != nil {
		return fallback
	}
	var cfg struct {
		EmailAckAfterSeconds *float64 `json:"email_ack_after_seconds"`
	}
	if err := json.Unmarshal(data, &cfg); err != nil || cfg.EmailAckAfterSeconds == nil {
		return fallback
	}
	if *cfg.EmailAckAfterSeconds < 0 {
		return 0
	}
	return *cfg.EmailAckAfterSeconds
}

func runEmailCmd(args []string, deps CLIDeps) int {
	fs := flag.NewFlagSet("channel email", flag.ContinueOnError)
	fs.SetOutput(deps.Stderr)

	var tf transportFlags
	registerTransportFlags(fs, &tf, "")

	var (
		allow           stringSliceFlag
		internalDomains stringSliceFlag
		cwd             string
		acpDirect       bool
		acpAgent        string
		provider        string
		model           string
		effort          string
		maxReplies      int
		rateWindowSecs  float64
		requireAuth     bool
		allowUnauth     bool
		idleMinutes     float64
		catchupSeconds  float64
		ackAfterSeconds float64
		processBacklog  bool
	)
	home, _ := os.UserHomeDir()
	defaultAckAfter := loadDefaultAckAfterSeconds()
	fs.Var(&allow, "allow", "Allowed sender email address (repeatable)")
	fs.Var(&internalDomains, "internal-domain", "Internal domain whose mail may lack Authentication-Results (repeatable)")
	fs.StringVar(&cwd, "cwd", home, "Working directory for sessions")
	fs.BoolVar(&acpDirect, "acp-direct", false, "Forward email turns directly to the configured ACP agent")
	fs.StringVar(&acpAgent, "acp-agent", "", "ACP agent binary/command override")
	fs.StringVar(&provider, "provider", "", "LLM provider override")
	fs.StringVar(&model, "model", "", "Model override")
	fs.StringVar(&effort, "effort", "", "Reasoning effort override")
	fs.IntVar(&maxReplies, "max-replies-per-hour", DefaultRateLimitReplies, "Max outbound replies per rolling window per thread")
	fs.IntVar(&maxReplies, "max-replies", DefaultRateLimitReplies, "Alias for --max-replies-per-hour")
	fs.Float64Var(&rateWindowSecs, "rate-limit-window-seconds", DefaultRateLimitWindow.Seconds(), "Rolling rate-limit window in seconds")
	fs.BoolVar(&requireAuth, "require-auth", true, "Require sender authentication (default: true)")
	fs.BoolVar(&allowUnauth, "allow-unauthenticated", false, "Allow messages lacking authentication checks (UNSAFE)")
	fs.Float64Var(&idleMinutes, "idle-minutes", 30.0, "Idle timeout in minutes")
	fs.Float64Var(&catchupSeconds, "catchup-seconds", 300.0, "Periodic catch-up poll interval in seconds")
	fs.Float64Var(&ackAfterSeconds, "ack-after", defaultAckAfter, "Send an interim ack email after N seconds if a turn is still running (0 disables)")
	fs.BoolVar(&processBacklog, "process-backlog", false, "Process existing inbox history on first startup")

	if err := fs.Parse(args); err != nil {
		return 2
	}

	inbox := strings.TrimSpace(tf.inbox)
	if inbox == "" {
		fmt.Fprintln(deps.Stderr, "error: --inbox is required (or set QUARTZ_CHANNEL_INBOX)")
		return 2
	}
	allowlist := resolveAllowlist(allow)
	if len(allowlist) == 0 {
		fmt.Fprintln(deps.Stderr, "error: at least one allowed sender is required via --allow or QUARTZ_CHANNEL_ALLOW")
		return 2
	}
	if allowUnauth {
		requireAuth = false
	}

	stateDB := tf.stateDB
	if strings.TrimSpace(stateDB) == "" {
		if acpDirect {
			stateDB = DefaultACPStorePath()
		} else {
			stateDB = DefaultStorePath()
		}
	}

	var maxAttBytes int64
	if tf.maxAttachmentMB > 0 {
		maxAttBytes = max(1, int64(tf.maxAttachmentMB*1024*1024))
	}

	var ackAfter time.Duration
	if ackAfterSeconds > 0 && !math.IsNaN(ackAfterSeconds) && !math.IsInf(ackAfterSeconds, 0) {
		ackAfter = time.Duration(ackAfterSeconds * float64(time.Second))
	}

	wakeSink := &BackgroundWakeSink{}
	noReplyCache := newBoolConfigCache(defaultConfigJSONPath())
	noReplyEnabled := func() bool { return noReplyCache.Bool("no_reply_enabled", false) }
	cfg := GatewayConfig{
		WakeSink:            wakeSink,
		Cwd:                 cwd,
		Channel:             "email",
		Provider:            provider,
		Model:               model,
		Effort:              effort,
		ACPDirect:           acpDirect,
		ACPAgent:            acpAgent,
		IdleTimeout:         time.Duration(idleMinutes * float64(time.Minute)),
		CatchupInterval:     time.Duration(catchupSeconds * float64(time.Second)),
		AckAfter:            ackAfter,
		MaxRepliesPerWindow: maxReplies,
		RateLimitWindow:     time.Duration(rateWindowSecs * float64(time.Second)),
		ProcessBacklog:      processBacklog,
		MaxAttachmentBytes:  maxAttBytes,
		NoReplyEnabled:      noReplyEnabled(),
		NoReplyLoader:       noReplyEnabled,
	}

	transport, err := buildTransport(tf, inbox, deps.Stderr)
	if err != nil {
		fmt.Fprintf(deps.Stderr, "error: %v\n", err)
		return 2
	}
	store, err := NewStore(stateDB)
	if err != nil {
		fmt.Fprintf(deps.Stderr, "error: open state db: %v\n", err)
		_ = transport.Close()
		return 1
	}
	defer store.Close()

	var handler TurnHandler
	if acpDirect && deps.BuildACPHandler != nil {
		handler, err = deps.BuildACPHandler(cfg)
	} else if deps.BuildHandler != nil {
		handler, err = deps.BuildHandler(cfg)
	} else {
		err = fmt.Errorf("no turn handler configured")
	}
	if err != nil {
		fmt.Fprintf(deps.Stderr, "error: build handler: %v\n", err)
		_ = transport.Close()
		return 1
	}

	guard := NewInboundGuard(GuardConfig{
		SelfAddress:         inbox,
		Allowlist:           allowlist,
		RequireAuth:         requireAuth,
		MaxRepliesPerWindow: cfg.MaxRepliesPerWindow,
		RateLimitWindow:     cfg.RateLimitWindow,
		InternalDomains:     resolveInternalDomains(internalDomains, inbox),
	})

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	gw := NewGateway(transport, store, guard, handler, cfg)
	wakeSink.Set(gw.HandleBackgroundWake)
	if err := gw.Run(ctx); err != nil {
		fmt.Fprintf(deps.Stderr, "error: gateway exited: %v\n", err)
		return 1
	}
	return 0
}

// SendOptions configures SendProactiveEmail.
type SendOptions struct {
	Recipient      string
	Subject        string
	Text           string
	Attachments    []string
	SessionID      string
	ReplyToSession string
	ReplyToThread  string
	RenderHTML     bool
	Channel        string
}

// SendProactiveEmail initiates a brand-new email thread (or replies in-thread when
// ReplyToSession / ReplyToThread is set) via transport and records it in store.
func SendProactiveEmail(ctx context.Context, transport MailboxTransport, store *Store, opts SendOptions) (jmap.OutboundSent, error) {
	atts := make([]jmap.OutboundAttachment, 0, len(opts.Attachments))
	for _, rawPath := range opts.Attachments {
		abs, err := filepath.Abs(expandHome(rawPath))
		if err != nil {
			return jmap.OutboundSent{}, fmt.Errorf("resolve attachment %s: %w", rawPath, err)
		}
		info, err := os.Stat(abs)
		if err != nil || info.IsDir() {
			return jmap.OutboundSent{}, fmt.Errorf("attachment file not found: %s", rawPath)
		}
		ct := mime.TypeByExtension(filepath.Ext(abs))
		if ct == "" {
			ct = "application/octet-stream"
		}
		atts = append(atts, jmap.OutboundAttachment{
			Path:        abs,
			Filename:    filepath.Base(abs),
			ContentType: ct,
		})
	}

	var htmlPtr *string
	if opts.RenderHTML && strings.TrimSpace(opts.Text) != "" {
		rendered := RenderMarkdownHTML(opts.Text, "")
		htmlPtr = &rendered
	}

	ch := strings.TrimSpace(opts.Channel)
	if ch == "" {
		ch = transport.Name()
	}
	if ch == "" {
		ch = "email"
	}

	// In-thread reply path (keeps attachments & follow-ups in the same conversation)
	replySess := strings.TrimSpace(opts.ReplyToSession)
	replyThread := strings.TrimSpace(opts.ReplyToThread)
	if replySess != "" || replyThread != "" {
		if store == nil {
			return jmap.OutboundSent{}, fmt.Errorf("state-db is required for --reply-to-session / --reply-to-thread")
		}
		var rec *ThreadRecord
		var lookupErr error
		if replyThread != "" {
			rec, lookupErr = store.GetThread(ch, replyThread)
		} else {
			rec, lookupErr = store.GetThreadBySessionID(replySess)
		}
		if lookupErr != nil {
			return jmap.OutboundSent{}, fmt.Errorf("lookup thread: %w", lookupErr)
		}
		if rec == nil {
			return jmap.OutboundSent{}, fmt.Errorf("no existing thread found for session=%q thread=%q", replySess, replyThread)
		}
		reply := jmap.OutboundReply{
			ThreadID:    rec.ThreadID,
			Text:        opts.Text,
			HTML:        htmlPtr,
			Attachments: atts,
		}
		if rec.LastMessageID != "" {
			id := rec.LastMessageID
			reply.InReplyTo = &id
		}
		subj := strings.TrimSpace(opts.Subject)
		if subj == "" {
			subj = rec.Subject
		}
		if subj != "" {
			reply.Subject = &subj
		}
		rcpt := strings.TrimSpace(opts.Recipient)
		if rcpt == "" {
			rcpt = rec.LastSender
		}
		if rcpt != "" {
			reply.Recipient = &rcpt
		}
		sentID, err := transport.SendReply(ctx, reply)
		if err != nil {
			return jmap.OutboundSent{}, err
		}
		msgID := ""
		if sentID != nil {
			msgID = *sentID
		}
		_ = store.RecordOutbound(ch, rec.ThreadID, rec.LastMessageID, msgID)
		return jmap.OutboundSent{ThreadID: rec.ThreadID, MessageID: sentID}, nil
	}

	recipient := strings.TrimSpace(opts.Recipient)
	if recipient == "" {
		return jmap.OutboundSent{}, fmt.Errorf("recipient email address must not be empty")
	}
	subject := strings.TrimSpace(opts.Subject)
	if subject == "" {
		subject = "Quartz update"
	}

	sent, err := transport.SendNewThread(ctx, jmap.OutboundMessage{
		Recipient:   recipient,
		Subject:     subject,
		Text:        opts.Text,
		HTML:        htmlPtr,
		Attachments: atts,
	})
	if err != nil {
		return jmap.OutboundSent{}, err
	}

	if store != nil {
		msgID := ""
		if sent.MessageID != nil {
			msgID = *sent.MessageID
		}
		sid := strings.TrimSpace(opts.SessionID)
		if sid != "" {
			_, _ = store.BindOutboundThread(ch, sent.ThreadID, sid, subject, recipient, msgID)
		} else {
			_ = store.RecordOutbound(ch, sent.ThreadID, "", msgID)
		}
	}
	return sent, nil
}

func runSendCmd(args []string, deps CLIDeps) int {
	fs := flag.NewFlagSet("channel send", flag.ContinueOnError)
	fs.SetOutput(deps.Stderr)

	var tf transportFlags
	registerTransportFlags(fs, &tf, DefaultStorePath())

	var (
		to             string
		subject        string
		body           string
		attach         stringSliceFlag
		sessionID      string
		replyToSession string
		replyToThread  string
	)
	fs.StringVar(&to, "to", "", "Recipient email address")
	fs.StringVar(&subject, "subject", "", "Subject line for the new email thread (optional when replying in-thread)")
	fs.StringVar(&body, "body", "", "Plain-text/Markdown body (omit or '-' to read from stdin)")
	fs.Var(&attach, "attach", "Local file path to attach (repeatable)")
	fs.StringVar(&sessionID, "session-id", "", "Bind the new thread to this session ID in state.db")
	fs.StringVar(&replyToSession, "reply-to-session", "", "Reply in-thread to an existing session ID from state.db")
	fs.StringVar(&replyToThread, "reply-to-thread", "", "Reply in-thread to an existing thread ID from state.db")

	if err := fs.Parse(args); err != nil {
		return 2
	}

	inbox := strings.TrimSpace(tf.inbox)
	if inbox == "" {
		fmt.Fprintln(deps.Stderr, "error: --inbox is required (or set QUARTZ_CHANNEL_INBOX)")
		return 2
	}
	isInThread := strings.TrimSpace(replyToSession) != "" || strings.TrimSpace(replyToThread) != ""
	if !isInThread && strings.TrimSpace(subject) == "" {
		fmt.Fprintln(deps.Stderr, "error: --subject is required (or pass --reply-to-session / --reply-to-thread)")
		return 2
	}

	recipient := strings.TrimSpace(to)
	if recipient == "" {
		recipient = strings.TrimSpace(os.Getenv("QUARTZ_CHANNEL_TO"))
	}
	if recipient == "" {
		if allow := resolveAllowlist(nil); len(allow) > 0 {
			recipient = allow[0]
		}
	}
	if recipient == "" {
		fmt.Fprintln(deps.Stderr, "error: --to is required (or set QUARTZ_CHANNEL_TO / QUARTZ_CHANNEL_ALLOW)")
		return 2
	}

	text := body
	if text == "" || text == "-" {
		data, err := io.ReadAll(deps.Stdin)
		if err != nil {
			fmt.Fprintf(deps.Stderr, "error: read stdin: %v\n", err)
			return 1
		}
		text = string(data)
	}

	transport, err := buildTransport(tf, inbox, deps.Stderr)
	if err != nil {
		fmt.Fprintf(deps.Stderr, "error: %v\n", err)
		return 2
	}
	defer transport.Close()

	var store *Store
	if strings.TrimSpace(tf.stateDB) != "" {
		store, err = NewStore(tf.stateDB)
		if err != nil {
			fmt.Fprintf(deps.Stderr, "error: open state db: %v\n", err)
			return 1
		}
		defer store.Close()
	}

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	sent, err := SendProactiveEmail(ctx, transport, store, SendOptions{
		Recipient:      recipient,
		Subject:        subject,
		Text:           text,
		Attachments:    attach,
		SessionID:      sessionID,
		ReplyToSession: replyToSession,
		ReplyToThread:  replyToThread,
		RenderHTML:     true,
		Channel:        "email",
	})
	if err != nil {
		fmt.Fprintf(deps.Stderr, "error: send email: %v\n", err)
		return 1
	}

	msgID := ""
	if sent.MessageID != nil {
		msgID = *sent.MessageID
	}
	fmt.Fprintf(deps.Stdout, "sent thread_id=%s message_id=%s\n", sent.ThreadID, msgID)
	return 0
}

func runStatusCmd(args []string, deps CLIDeps) int {
	fs := flag.NewFlagSet("channel status", flag.ContinueOnError)
	fs.SetOutput(deps.Stderr)

	var stateDB string
	fs.StringVar(&stateDB, "state-db", DefaultStorePath(), "SQLite state database path")
	if err := fs.Parse(args); err != nil {
		return 2
	}

	store, err := NewStore(stateDB)
	if err != nil {
		fmt.Fprintf(deps.Stderr, "error: open state db: %v\n", err)
		return 1
	}
	defer store.Close()

	threads, err := store.ListThreads("", 100)
	if err != nil {
		fmt.Fprintf(deps.Stderr, "error: list threads: %v\n", err)
		return 1
	}
	if len(threads) == 0 {
		fmt.Fprintln(deps.Stdout, "No recorded threads.")
		return 0
	}

	tw := tabwriter.NewWriter(deps.Stdout, 0, 2, 2, ' ', 0)
	fmt.Fprintln(tw, "CHANNEL\tTHREAD\tSESSION\tSTATUS\tSENDER\tUPDATED\tSUBJECT")
	for _, t := range threads {
		fmt.Fprintf(tw, "%s\t%s\t%s\t%s\t%s\t%s\t%s\n",
			t.Channel, t.ThreadID, t.SessionID, t.Status, t.LastSender, t.UpdatedAt, t.Subject,
		)
	}
	_ = tw.Flush()
	return 0
}
