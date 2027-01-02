package ops

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"io"
	"net"
	"net/url"
	"os"
	"strings"
	"time"

	"github.com/danielwijaya93/quartz/internal/channels"
	"github.com/danielwijaya93/quartz/internal/jmap"
	"github.com/danielwijaya93/quartz/internal/mailboxproxy"

	_ "modernc.org/sqlite"
)

// ChannelDoctorOptions configures ChannelDoctor.
type ChannelDoctorOptions struct {
	Transport    string
	Inbox        string
	JMAPURL      string
	JMAPUsername string
	Password     string
	PasswordFile string
	ProxySocket  string
	StateDB      string
	VerifyTLS    bool
	Timeout      time.Duration
}

// ChannelDoctor checks state.db readability & thread count, mailbox-proxy socket
// or JMAP URL session discovery, and Stalwart/JMAP TCP reachability.
// It prints a [PASS]/[WARN]/[FAIL] report to out and returns 0 if no check failed.
func ChannelDoctor(ctx context.Context, opts ChannelDoctorOptions, out io.Writer) int {
	if ctx == nil {
		ctx = context.Background()
	}
	timeout := opts.Timeout
	if timeout <= 0 {
		timeout = 5 * time.Second
	}
	stateDB := strings.TrimSpace(opts.StateDB)
	if stateDB == "" {
		stateDB = channels.DefaultStorePath()
	}
	proxySocket := strings.TrimSpace(opts.ProxySocket)
	if proxySocket == "" {
		proxySocket = strings.TrimSpace(os.Getenv("QUARTZ_MAILBOX_PROXY_SOCKET"))
	}
	jmapURL := strings.TrimSpace(opts.JMAPURL)
	if jmapURL == "" {
		jmapURL = strings.TrimSpace(os.Getenv("QUARTZ_JMAP_URL"))
	}
	inbox := strings.TrimSpace(opts.Inbox)
	if inbox == "" {
		inbox = strings.TrimSpace(os.Getenv("QUARTZ_CHANNEL_INBOX"))
	}
	username := strings.TrimSpace(opts.JMAPUsername)
	if username == "" {
		username = strings.TrimSpace(os.Getenv("QUARTZ_JMAP_USERNAME"))
	}
	if username == "" {
		username = inbox
	}

	transport := strings.ToLower(strings.TrimSpace(opts.Transport))
	if transport == "" {
		transport = strings.ToLower(strings.TrimSpace(os.Getenv("QUARTZ_CHANNEL_TRANSPORT")))
	}
	if transport == "" {
		switch {
		case proxySocket != "":
			transport = "mailbox-proxy"
		case jmapURL != "":
			transport = "jmap"
		default:
			transport = "jmap"
		}
	}

	headerParts := []string{"transport=" + transport}
	if inbox != "" {
		headerParts = append(headerParts, "inbox="+inbox)
	}
	if jmapURL != "" && transport == "jmap" {
		headerParts = append(headerParts, "server="+sanitizeURL(jmapURL))
	}
	if proxySocket != "" && transport == "mailbox-proxy" {
		headerParts = append(headerParts, "proxy_socket="+proxySocket)
	}
	report := Report{
		Title: fmt.Sprintf("Quartz channel doctor (%s)", strings.Join(headerParts, ", ")),
	}

	// 1. Check state.db readability & thread count (read-only).
	checkStateDB(&report, stateDB)

	// 2. Check configured transport.
	switch transport {
	case "mailbox-proxy":
		checkMailboxProxy(ctx, &report, proxySocket, inbox, timeout)
	case "jmap":
		checkJMAPTransport(ctx, &report, jmapURL, username, inbox, opts.Password, opts.PasswordFile, opts.VerifyTLS, timeout)
	default:
		report.Add("config", StatusFail,
			fmt.Sprintf("unsupported transport %q", transport),
			"Use --transport jmap or --transport mailbox-proxy.")
	}

	report.FormatTo(out)
	if report.OK() {
		return 0
	}
	return 1
}

func checkStateDB(report *Report, dbPath string) {
	info, err := os.Stat(dbPath)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			report.Add("state_db", StatusWarn,
				fmt.Sprintf("state database not found at %s", dbPath),
				"Start the channel gateway once to initialize state.db, or pass --state-db.")
			return
		}
		report.Add("state_db", StatusFail,
			fmt.Sprintf("cannot stat %s: %v", dbPath, err),
			"Check file permissions on the state database and its parent directory.")
		return
	}
	if info.IsDir() {
		report.Add("state_db", StatusFail,
			fmt.Sprintf("%s is a directory, expected SQLite file", dbPath),
			"Pass a valid SQLite file path to --state-db.")
		return
	}

	dsn := dbPath
	if !strings.HasPrefix(dsn, "file:") {
		parts := strings.Split(dbPath, "/")
		for i, p := range parts {
			parts[i] = url.PathEscape(p)
		}
		dsn = "file:" + strings.Join(parts, "/") + "?_pragma=busy_timeout(2000)&_pragma=query_only(ON)&mode=ro"
	}
	db, err := sql.Open("sqlite", dsn)
	if err != nil {
		report.Add("state_db", StatusFail,
			fmt.Sprintf("cannot open %s: %v", dbPath, err),
			"Verify the file is a readable SQLite database.")
		return
	}
	defer db.Close()

	var count int
	if err := db.QueryRow("SELECT COUNT(*) FROM threads").Scan(&count); err != nil {
		report.Add("state_db", StatusFail,
			fmt.Sprintf("readable check failed for %s: %v", dbPath, err),
			"Ensure the database schema is initialized by `quartz channel`.")
		return
	}
	report.Add("state_db", StatusPass,
		fmt.Sprintf("%s readable (%d thread(s))", dbPath, count),
		"")
}

func checkMailboxProxy(ctx context.Context, report *Report, socketPath, inbox string, timeout time.Duration) {
	if socketPath == "" {
		report.Add("proxy_socket", StatusFail,
			"mailbox proxy socket is not configured",
			"Pass --proxy-socket or set QUARTZ_MAILBOX_PROXY_SOCKET.")
		return
	}
	info, err := os.Stat(socketPath)
	if err != nil {
		report.Add("proxy_socket", StatusFail,
			fmt.Sprintf("cannot stat proxy socket %s: %v", socketPath, err),
			"Start the mailbox proxy service and verify --proxy-socket matches its ListenStream path.")
		return
	}
	if info.Mode()&os.ModeSocket == 0 {
		report.Add("proxy_socket", StatusFail,
			fmt.Sprintf("%s is not a Unix socket", socketPath),
			"Point --proxy-socket at the running quartz-proxy Unix socket.")
		return
	}

	callCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	client := mailboxproxy.NewClient(socketPath, "email", inbox)
	defer client.Close()

	session, err := client.DiscoverSession(callCtx)
	if err != nil {
		report.Add("mailbox_proxy", StatusFail,
			fmt.Sprintf("DiscoverSession failed on %s: %v", socketPath, err),
			"Check mailbox proxy logs (journalctl -u quartz-proxy-*).")
		return
	}
	detail := fmt.Sprintf("session ok on %s", socketPath)
	if session != nil && session.AccountID != "" {
		detail = fmt.Sprintf("session ok (account_id=%s) on %s", session.AccountID, socketPath)
	}
	report.Add("mailbox_proxy", StatusPass, detail, "")
}

func checkJMAPTransport(
	ctx context.Context,
	report *Report,
	rawURL, username, inbox, password, passwordFile string,
	verifyTLS bool,
	timeout time.Duration,
) {
	if rawURL == "" {
		report.Add("jmap_url", StatusFail,
			"JMAP server URL is not configured",
			"Pass --jmap-url (or set QUARTZ_JMAP_URL), or use --proxy-socket.")
		return
	}
	parsed, err := url.Parse(rawURL)
	if err != nil || (parsed.Scheme != "http" && parsed.Scheme != "https") || parsed.Hostname() == "" {
		report.Add("jmap_url", StatusFail,
			fmt.Sprintf("invalid JMAP URL %q", sanitizeURL(rawURL)),
			"Use an http:// or https:// URL for --jmap-url.")
		return
	}
	if parsed.User != nil {
		report.Add("jmap_url", StatusWarn,
			fmt.Sprintf("JMAP URL %s contains embedded credentials", sanitizeURL(rawURL)),
			"Remove user:pass from --jmap-url and use --jmap-username with --password-file.")
	}

	host := parsed.Hostname()
	port := parsed.Port()
	if port == "" {
		if parsed.Scheme == "https" {
			port = "443"
		} else {
			port = "80"
		}
	}
	addr := net.JoinHostPort(host, port)

	// Stalwart / JMAP server TCP reachability.
	dialer := net.Dialer{Timeout: min(timeout, 3*time.Second)}
	conn, err := dialer.DialContext(ctx, "tcp", addr)
	if err != nil {
		report.Add("stalwart_reachability", StatusFail,
			fmt.Sprintf("cannot reach %s: %v", addr, err),
			"Ensure Stalwart / JMAP server is running and reachable on this host/port.")
		return
	}
	_ = conn.Close()
	report.Add("stalwart_reachability", StatusPass,
		fmt.Sprintf("reachable at %s", addr),
		"")

	pw, err := jmap.LoadPassword(password, passwordFile)
	if err != nil {
		report.Add("jmap_session", StatusWarn,
			fmt.Sprintf("skipping authenticated session discovery: %v", err),
			"Provide --password-file or QUARTZ_JMAP_PASSWORD to verify JMAP authentication.")
		return
	}

	callCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	client := jmap.New(jmap.Config{
		ServerURL:          rawURL,
		Username:           username,
		Password:           pw,
		SelfAddress:        inbox,
		VerifyTLS:          verifyTLS,
		InsecureSkipVerify: !verifyTLS,
	})
	defer client.Close()
	session, err := client.DiscoverSession(callCtx)
	if err != nil {
		report.Add("jmap_session", StatusFail,
			fmt.Sprintf("DiscoverSession failed against %s: %v", sanitizeURL(rawURL), err),
			"Verify --jmap-username, password, and server JMAP endpoint.")
		return
	}
	summary := fmt.Sprintf("session ok at %s", sanitizeURL(rawURL))
	if session != nil && session.AccountID != "" {
		summary = fmt.Sprintf("session ok (account_id=%s) at %s", session.AccountID, sanitizeURL(rawURL))
	}
	report.Add("jmap_session", StatusPass, summary, "")
}

func sanitizeURL(raw string) string {
	u, err := url.Parse(strings.TrimSpace(raw))
	if err != nil {
		return raw
	}
	u.User = nil
	return u.String()
}
