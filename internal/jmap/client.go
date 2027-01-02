package jmap

import (
	"bufio"
	"bytes"
	"container/list"
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"math"
	"math/rand/v2"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"
)

var safeIDCharsRe = regexp.MustCompile(`[^A-Za-z0-9_-]`)

func isRetryableStatus(code int) bool {
	switch code {
	case http.StatusTooManyRequests,
		http.StatusInternalServerError,
		http.StatusBadGateway,
		http.StatusServiceUnavailable,
		http.StatusGatewayTimeout:
		return true
	default:
		return false
	}
}

func isRedirectStatus(code int) bool {
	switch code {
	case http.StatusMovedPermanently,
		http.StatusFound,
		http.StatusSeeOther,
		http.StatusTemporaryRedirect,
		http.StatusPermanentRedirect:
		return true
	default:
		return false
	}
}

// LoadPassword resolves the JMAP password from explicit argument, password file,
// or QUARTZ_JMAP_PASSWORD environment variable.
func LoadPassword(password, passwordFile string) (string, error) {
	if s := strings.TrimSpace(password); s != "" {
		return s, nil
	}
	keyPath := passwordFile
	if keyPath == "" {
		keyPath = DefaultPasswordFile()
	}
	if info, err := os.Stat(keyPath); err == nil && info.Mode().IsRegular() {
		if mode := info.Mode().Perm(); mode&0o077 != 0 {
			log.Printf("WARNING: JMAP password file %s has overly permissive mode %o; run: chmod 600 %s", keyPath, mode, keyPath)
		}
		data, err := os.ReadFile(keyPath)
		if err != nil {
			return "", fmt.Errorf("read password file %s: %w", keyPath, err)
		}
		if val := strings.TrimSpace(string(data)); val != "" {
			return val, nil
		}
	}
	if envVal := strings.TrimSpace(os.Getenv("QUARTZ_JMAP_PASSWORD")); envVal != "" {
		return envVal, nil
	}
	return "", fmt.Errorf("JMAP password not found; provide --password-file (default %s, recommended chmod 600) or QUARTZ_JMAP_PASSWORD", DefaultPasswordFile())
}

type lruThreadMeta struct {
	order   *list.List
	entries map[string]*list.Element
	max     int
}

type lruEntry struct {
	key  string
	meta threadMeta
}

func newLRUThreadMeta(max int) *lruThreadMeta {
	return &lruThreadMeta{
		order:   list.New(),
		entries: make(map[string]*list.Element),
		max:     max,
	}
}

func (l *lruThreadMeta) get(key string) (threadMeta, bool) {
	el, ok := l.entries[key]
	if !ok {
		return threadMeta{}, false
	}
	l.order.MoveToFront(el)
	return el.Value.(*lruEntry).meta, true
}

func (l *lruThreadMeta) put(key string, meta threadMeta) {
	if key == "" {
		return
	}
	if el, ok := l.entries[key]; ok {
		el.Value.(*lruEntry).meta = meta
		l.order.MoveToFront(el)
		return
	}
	el := l.order.PushFront(&lruEntry{key: key, meta: meta})
	l.entries[key] = el
	for l.order.Len() > l.max {
		back := l.order.Back()
		if back == nil {
			break
		}
		l.order.Remove(back)
		delete(l.entries, back.Value.(*lruEntry).key)
	}
}

type lruStringSet struct {
	order   *list.List
	entries map[string]*list.Element
	max     int
}

func newLRUStringSet(max int) *lruStringSet {
	return &lruStringSet{
		order:   list.New(),
		entries: make(map[string]*list.Element),
		max:     max,
	}
}

func (s *lruStringSet) has(key string) bool {
	_, ok := s.entries[key]
	return ok
}

func (s *lruStringSet) add(key string) {
	if key == "" {
		return
	}
	if el, ok := s.entries[key]; ok {
		s.order.MoveToFront(el)
		return
	}
	el := s.order.PushFront(key)
	s.entries[key] = el
	for s.order.Len() > s.max {
		back := s.order.Back()
		if back == nil {
			break
		}
		s.order.Remove(back)
		delete(s.entries, back.Value.(string))
	}
}

// Client implements a JMAP (RFC 8620 / RFC 8621) transport adapter.
type Client struct {
	cfg        Config
	httpClient *http.Client
	sseClient  *http.Client

	mu               sync.Mutex
	session          *Session
	lastEmailState   *string
	threadMeta       *lruThreadMeta
	recentSentIDs    *lruStringSet
	isKnown          func(string) bool
	filterUnknown    func([]string) []string
	closed           bool
	sseConnectedOnce bool
	sseHealthy       bool
	activeSSECancel  context.CancelFunc

	closeOnce sync.Once
	closeCh   chan struct{}
}

// New creates a new JMAP Client with defaults applied.
func New(cfg Config) *Client {
	if cfg.Channel == "" {
		cfg.Channel = "email"
	}
	if cfg.MaxAttachmentBytes <= 0 {
		cfg.MaxAttachmentBytes = DefaultMaxAttachmentBytes
	}
	if cfg.MaxInboundAttachmentBytes <= 0 {
		cfg.MaxInboundAttachmentBytes = DefaultMaxAttachmentBytes
	}
	if cfg.ReconnectBase <= 0 {
		cfg.ReconnectBase = 1 * time.Second
	}
	if cfg.ReconnectMax <= 0 {
		cfg.ReconnectMax = 60 * time.Second
	}
	if cfg.SendRetryAttempts <= 0 {
		cfg.SendRetryAttempts = 3
	}
	if cfg.SendRetryBase <= 0 {
		cfg.SendRetryBase = 500 * time.Millisecond
	}
	if cfg.SSEPingSeconds <= 0 {
		cfg.SSEPingSeconds = 30
	}
	if cfg.CatchupPageSize <= 0 {
		cfg.CatchupPageSize = 50
	}
	// Fail-safe TLS verification: verify certificates unless InsecureSkipVerify is explicitly set.
	// Clone http.DefaultTransport to preserve HTTP/2, ProxyFromEnvironment, dial/TLS/expect-continue
	// timeouts, and keepalive settings.
	var baseTransport *http.Transport
	if dt, ok := http.DefaultTransport.(*http.Transport); ok {
		baseTransport = dt.Clone()
	} else {
		baseTransport = &http.Transport{}
	}
	if baseTransport.TLSClientConfig == nil {
		baseTransport.TLSClientConfig = &tls.Config{InsecureSkipVerify: cfg.InsecureSkipVerify}
	} else {
		baseTransport.TLSClientConfig.InsecureSkipVerify = cfg.InsecureSkipVerify
	}
	baseTransport.MaxIdleConnsPerHost = 32
	noRedirect := func(_ *http.Request, _ []*http.Request) error {
		return http.ErrUseLastResponse
	}
	var hc *http.Client
	var sc *http.Client
	if cfg.HTTPClient != nil {
		// Copy client so we always control CheckRedirect.
		cCopy := *cfg.HTTPClient
		cCopy.CheckRedirect = noRedirect
		hc = &cCopy
		scCopy := *cfg.HTTPClient
		scCopy.Timeout = 0 // SSE uses context deadlines per read
		scCopy.CheckRedirect = noRedirect
		sc = &scCopy
	} else {
		hc = &http.Client{
			Timeout:       30 * time.Second,
			Transport:     baseTransport,
			CheckRedirect: noRedirect,
		}
		sc = &http.Client{
			Timeout:       0,
			Transport:     baseTransport,
			CheckRedirect: noRedirect,
		}
	}
	return &Client{
		cfg:           cfg,
		httpClient:    hc,
		sseClient:     sc,
		threadMeta:    newLRUThreadMeta(maxThreadMetaCache),
		recentSentIDs: newLRUStringSet(maxRecentSentIDs),
		closeCh:       make(chan struct{}),
	}
}

// Name returns the channel name (default "email").
func (c *Client) Name() string {
	return c.cfg.Channel
}

// SelfAddress returns the normalized email address of this adapter.
func (c *Client) SelfAddress() string {
	if c.cfg.SelfAddress != "" {
		return ExtractEmailAddress(c.cfg.SelfAddress)
	}
	c.mu.Lock()
	sess := c.session
	c.mu.Unlock()
	if sess != nil && sess.IdentityEmail != nil && *sess.IdentityEmail != "" {
		return ExtractEmailAddress(*sess.IdentityEmail)
	}
	return ExtractEmailAddress(c.cfg.Username)
}

// Session returns the currently cached JMAP session, if any.
func (c *Client) Session() *Session {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.session
}

// SetKnownCheck registers a predicate returning true for already-processed message IDs.
func (c *Client) SetKnownCheck(fn func(string) bool) {
	c.mu.Lock()
	c.isKnown = fn
	c.mu.Unlock()
}

// SetUnknownFilter registers a batched filter returning the subset of IDs not yet known.
func (c *Client) SetUnknownFilter(fn func([]string) []string) {
	c.mu.Lock()
	c.filterUnknown = fn
	c.mu.Unlock()
}

func (c *Client) filterHooks() (func(string) bool, func([]string) []string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.isKnown, c.filterUnknown
}

func (c *Client) recordSentID(emailID string) {
	if emailID == "" {
		return
	}
	c.mu.Lock()
	c.recentSentIDs.add(emailID)
	c.mu.Unlock()
}

func (c *Client) cacheThreadMeta(emailID string, raw map[string]any) {
	if emailID == "" {
		return
	}
	meta := extractThreadMeta(raw)
	c.mu.Lock()
	c.threadMeta.put(emailID, meta)
	c.mu.Unlock()
}

func (c *Client) applyAuth(req *http.Request, strip bool) {
	if strip {
		return
	}
	if c.cfg.BearerToken != "" {
		req.Header.Set("Authorization", "Bearer "+c.cfg.BearerToken)
	} else if c.cfg.Username != "" || c.cfg.Password != "" {
		req.SetBasicAuth(c.cfg.Username, c.cfg.Password)
	}
}

func (c *Client) retryDelay(attempt int) time.Duration {
	base := float64(c.cfg.SendRetryBase) * math.Pow(2, float64(attempt))
	jitter := 0.75 + rand.Float64()*0.5
	return time.Duration(base * jitter)
}

func (c *Client) invalidateSessionIfNeeded(statusCode int) {
	if statusCode == http.StatusUnauthorized || statusCode == http.StatusNotFound {
		c.mu.Lock()
		c.session = nil
		c.mu.Unlock()
	}
}

func (c *Client) sleepCtx(ctx context.Context, d time.Duration) bool {
	if c.isClosed() {
		return true
	}
	timer := time.NewTimer(d)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return true
	case <-c.closeCh:
		return true
	case <-timer.C:
		return false
	}
}

func (c *Client) isClosed() bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.closed
}

func (c *Client) requestOnceFollowingRedirects(
	ctx context.Context,
	method string,
	rawURL string,
	body []byte,
	extraHeaders map[string]string,
) (*http.Response, string, error) {
	originURL := rawURL
	currentURL := rawURL
	stripAuth := false

	for i := 0; i <= maxRedirects; i++ {
		var reader io.Reader
		if body != nil {
			reader = bytes.NewReader(body)
		}
		req, err := http.NewRequestWithContext(ctx, method, currentURL, reader)
		if err != nil {
			return nil, "", err
		}
		for k, v := range extraHeaders {
			req.Header.Set(k, v)
		}
		c.applyAuth(req, stripAuth)
		resp, err := c.httpClient.Do(req)
		if err != nil {
			return nil, "", err
		}
		if isRedirectStatus(resp.StatusCode) {
			loc := strings.TrimSpace(resp.Header.Get("Location"))
			if loc != "" {
				io.Copy(io.Discard, resp.Body)
				resp.Body.Close()
				nextURL, err := resolveRedirectURL(currentURL, loc)
				if err != nil {
					return nil, "", err
				}
				stripAuth = stripAuth || !isSameOrigin(originURL, nextURL)
				currentURL = nextURL
				continue
			}
		}
		return resp, currentURL, nil
	}
	return nil, "", fmt.Errorf("too many redirects (%d) requesting %s", maxRedirects, rawURL)
}

func (c *Client) doWithRetryDecode(
	ctx context.Context,
	method string,
	rawURL string,
	body []byte,
	extraHeaders map[string]string,
	followSafeRedirects bool,
	attempts int,
	consume func(io.Reader) error,
) (string, error) {
	attempts = max(1, attempts)
	lastAttempt := attempts - 1
	for attempt := 0; attempt < attempts; attempt++ {
		var (
			resp     *http.Response
			finalURL string
			err      error
		)
		if followSafeRedirects {
			resp, finalURL, err = c.requestOnceFollowingRedirects(ctx, method, rawURL, body, extraHeaders)
		} else {
			var reader io.Reader
			if body != nil {
				reader = bytes.NewReader(body)
			}
			var req *http.Request
			req, err = http.NewRequestWithContext(ctx, method, rawURL, reader)
			if err == nil {
				for k, v := range extraHeaders {
					req.Header.Set(k, v)
				}
				c.applyAuth(req, false)
				resp, err = c.httpClient.Do(req)
				finalURL = rawURL
			}
		}
		if err != nil {
			if ctx.Err() != nil {
				return "", ctx.Err()
			}
			if attempt >= lastAttempt {
				return "", err
			}
			if c.sleepCtx(ctx, c.retryDelay(attempt)) {
				return "", ctx.Err()
			}
			continue
		}
		if isRetryableStatus(resp.StatusCode) && attempt < lastAttempt {
			_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 64*1024))
			_ = resp.Body.Close()
			if c.sleepCtx(ctx, c.retryDelay(attempt)) {
				return "", ctx.Err()
			}
			continue
		}
		c.invalidateSessionIfNeeded(resp.StatusCode)
		if resp.StatusCode < 200 || resp.StatusCode >= 300 {
			_ = resp.Body.Close()
			return "", fmt.Errorf("JMAP %s %s returned HTTP %d", method, rawURL, resp.StatusCode)
		}
		consumeErr := consume(resp.Body)
		_ = resp.Body.Close()
		if consumeErr != nil {
			return "", consumeErr
		}
		return finalURL, nil
	}
	return "", errors.New("unreachable retry loop termination")
}

func (c *Client) doWithRetry(
	ctx context.Context,
	method string,
	rawURL string,
	body []byte,
	extraHeaders map[string]string,
	followSafeRedirects bool,
) ([]byte, string, error) {
	var respBody []byte
	finalURL, err := c.doWithRetryDecode(ctx, method, rawURL, body, extraHeaders, followSafeRedirects, c.cfg.SendRetryAttempts, func(r io.Reader) error {
		b, err := io.ReadAll(io.LimitReader(r, maxResponseBodyBytes+1))
		if len(b) > maxResponseBodyBytes {
			return fmt.Errorf("JMAP %s %s response exceeded %d bytes", method, rawURL, maxResponseBodyBytes)
		}
		if err != nil {
			return err
		}
		respBody = b
		return nil
	})
	if err != nil {
		return nil, "", err
	}
	return respBody, finalURL, nil
}

func (c *Client) doJSONWithAttempts(
	ctx context.Context,
	method string,
	rawURL string,
	body []byte,
	extraHeaders map[string]string,
	followSafeRedirects bool,
	attempts int,
	invalidMsg string,
) (map[string]any, string, error) {
	var out map[string]any
	finalURL, err := c.doWithRetryDecode(ctx, method, rawURL, body, extraHeaders, followSafeRedirects, attempts, func(r io.Reader) error {
		lr := &io.LimitedReader{R: r, N: maxResponseBodyBytes + 1}
		if err := json.NewDecoder(lr).Decode(&out); err != nil {
			if lr.N <= 0 {
				return fmt.Errorf("JMAP %s %s response exceeded %d bytes", method, rawURL, maxResponseBodyBytes)
			}
			return fmt.Errorf("%s: %w", invalidMsg, err)
		}
		if lr.N <= 0 {
			return fmt.Errorf("JMAP %s %s response exceeded %d bytes", method, rawURL, maxResponseBodyBytes)
		}
		return nil
	})
	if err != nil {
		return nil, "", err
	}
	return out, finalURL, nil
}

func (c *Client) jmapCallWithAttempts(ctx context.Context, session *Session, methodCalls []any, using []string, attempts int) (map[string]any, error) {
	if len(using) == 0 {
		using = []string{CoreCapability, MailCapability}
	}
	payload := map[string]any{
		"using":       using,
		"methodCalls": methodCalls,
	}
	body, err := json.Marshal(payload)
	if err != nil {
		return nil, err
	}
	out, _, err := c.doJSONWithAttempts(ctx, http.MethodPost, session.APIURL, body, map[string]string{
		"Content-Type": "application/json",
	}, false, attempts, "invalid JMAP JSON response")
	return out, err
}

func (c *Client) jmapCallOnce(ctx context.Context, session *Session, methodCalls []any, using []string) (map[string]any, error) {
	return c.jmapCallWithAttempts(ctx, session, methodCalls, using, 1)
}

func (c *Client) jmapCall(ctx context.Context, session *Session, methodCalls []any, using []string) (map[string]any, error) {
	return c.jmapCallWithAttempts(ctx, session, methodCalls, using, c.cfg.SendRetryAttempts)
}

// DiscoverSession discovers the JMAP session, mailbox role IDs, and sender identity.
func (c *Client) DiscoverSession(ctx context.Context) (*Session, error) {
	sessionURL, err := resolveSessionURL(c.cfg.ServerURL)
	if err != nil {
		return nil, err
	}
	data, finalSessionURL, err := c.doJSONWithAttempts(ctx, http.MethodGet, sessionURL, nil, nil, true, c.cfg.SendRetryAttempts, "invalid JMAP session payload")
	if err != nil {
		return nil, err
	}
	primaryAccounts, ok := data["primaryAccounts"].(map[string]any)
	if !ok {
		return nil, errors.New("JMAP session missing primaryAccounts")
	}
	accountID := strings.TrimSpace(asString(primaryAccounts[MailCapability]))
	if accountID == "" {
		return nil, fmt.Errorf("JMAP session missing primary account for %s", MailCapability)
	}
	apiURL := resolveSessionFieldURL(finalSessionURL, data["apiUrl"])
	if apiURL == "" {
		return nil, errors.New("JMAP session missing apiUrl")
	}
	uploadURL := resolveSessionFieldURL(finalSessionURL, data["uploadUrl"])
	downloadURL := resolveSessionFieldURL(finalSessionURL, data["downloadUrl"])
	eventSourceURL := resolveSessionFieldURL(finalSessionURL, data["eventSourceUrl"])

	var caps []string
	if rawCaps, ok := data["capabilities"].(map[string]any); ok {
		caps = make([]string, 0, len(rawCaps))
		for k := range rawCaps {
			caps = append(caps, k)
		}
		slices.Sort(caps)
	}

	prelim := &Session{
		AccountID:      accountID,
		APIURL:         apiURL,
		UploadURL:      uploadURL,
		DownloadURL:    downloadURL,
		EventSourceURL: eventSourceURL,
		Capabilities:   caps,
	}
	bootstrap, err := c.jmapCall(ctx, prelim, []any{
		[]any{"Mailbox/get", map[string]any{"accountId": accountID, "properties": []string{"id", "name", "role"}}, "mb"},
		[]any{"Identity/get", map[string]any{"accountId": accountID, "properties": []string{"id", "email", "name"}}, "id"},
	}, []string{CoreCapability, MailCapability, SubmissionCapability})
	if err != nil {
		return nil, err
	}

	mbName, mbBody, err := findMethodResponse(bootstrap, "mb")
	if err != nil {
		return nil, err
	}
	if mbName == "error" {
		return nil, fmt.Errorf("Mailbox/get failed: %v", mbBody)
	}
	mailboxesByRole, junkIDs := extractMailboxes(mbBody["list"])
	if junkIDs == nil {
		junkIDs = []string{}
	}

	var identityID, identityEmail *string
	idName, idBody, err := findMethodResponse(bootstrap, "id")
	if err != nil {
		return nil, err
	}
	if idName == "error" {
		log.Printf("WARNING: Identity/get failed (%v); outbound sending will require a valid identity", idBody)
	} else {
		preferred := c.cfg.SelfAddress
		if preferred == "" {
			preferred = c.cfg.Username
		}
		identityID, identityEmail = chooseIdentity(idBody["list"], preferred)
	}

	session := &Session{
		AccountID:       accountID,
		APIURL:          apiURL,
		UploadURL:       uploadURL,
		DownloadURL:     downloadURL,
		EventSourceURL:  eventSourceURL,
		Capabilities:    caps,
		MailboxesByRole: mailboxesByRole,
		JunkMailboxIDs:  junkIDs,
		IdentityID:      identityID,
		IdentityEmail:   identityEmail,
	}
	c.mu.Lock()
	c.session = session
	c.mu.Unlock()
	return session, nil
}

func (c *Client) ensureSession(ctx context.Context) (*Session, error) {
	c.mu.Lock()
	sess := c.session
	c.mu.Unlock()
	if sess != nil {
		return sess, nil
	}
	return c.DiscoverSession(ctx)
}

func (c *Client) filterUnknownIDs(emailIDs []string) []string {
	if len(emailIDs) == 0 {
		return nil
	}
	c.mu.Lock()
	candidates := make([]string, 0, len(emailIDs))
	for _, mid := range emailIDs {
		if !c.recentSentIDs.has(mid) {
			candidates = append(candidates, mid)
		}
	}
	isKnown := c.isKnown
	filterUnknown := c.filterUnknown
	c.mu.Unlock()

	if len(candidates) == 0 {
		return nil
	}
	if filterUnknown != nil {
		return filterUnknown(candidates)
	}
	if isKnown == nil {
		return candidates
	}
	out := make([]string, 0, len(candidates))
	for _, mid := range candidates {
		if !isKnown(mid) {
			out = append(out, mid)
		}
	}
	return out
}

func (c *Client) captureEmailStateIfUnset(ctx context.Context, session *Session) {
	c.mu.Lock()
	alreadySet := c.lastEmailState != nil
	c.mu.Unlock()
	if alreadySet {
		return
	}
	resp, err := c.jmapCall(ctx, session, []any{
		[]any{"Email/get", map[string]any{"accountId": session.AccountID, "ids": []string{}, "properties": []string{"id"}}, "st"},
	}, nil)
	if err != nil {
		return
	}
	name, body, err := findMethodResponse(resp, "st")
	if err != nil || name == "error" {
		return
	}
	if state := asString(body["state"]); state != "" {
		c.mu.Lock()
		c.lastEmailState = &state
		c.mu.Unlock()
	}
}

func (c *Client) fetchEmailsByIDs(ctx context.Context, session *Session, emailIDs []string) ([]map[string]any, error) {
	if len(emailIDs) == 0 {
		return nil, nil
	}
	var collected []map[string]any
	for start := 0; start < len(emailIDs); start += emailGetChunkSize {
		end := min(start+emailGetChunkSize, len(emailIDs))
		chunk := emailIDs[start:end]
		resp, err := c.jmapCall(ctx, session, []any{
			[]any{
				"Email/get",
				map[string]any{
					"accountId":           session.AccountID,
					"ids":                 chunk,
					"properties":          emailGetProperties,
					"fetchTextBodyValues": true,
					"fetchHTMLBodyValues": true,
					"maxBodyValueBytes":   DefaultMaxBodyValueBytes,
				},
				"get",
			},
		}, nil)
		if err != nil {
			return nil, err
		}
		name, body, err := findMethodResponse(resp, "get")
		if err != nil {
			return nil, err
		}
		if name == "error" {
			return nil, fmt.Errorf("Email/get failed: %v", body)
		}
		if state := asString(body["state"]); state != "" {
			st := state
			c.mu.Lock()
			c.lastEmailState = &st
			c.mu.Unlock()
		}
		rawList, ok := body["list"].([]any)
		if !ok {
			continue
		}
		for _, entry := range rawList {
			item, ok := entry.(map[string]any)
			if !ok {
				continue
			}
			c.cacheThreadMeta(asString(item["id"]), item)
			collected = append(collected, item)
		}
	}
	return collected, nil
}

func (c *Client) queryUnseenInboxIDs(ctx context.Context, session *Session, inboxID string, position, limit int) ([]string, *int, error) {
	resp, err := c.jmapCall(ctx, session, []any{
		[]any{
			"Email/query",
			map[string]any{
				"accountId":      session.AccountID,
				"filter":         map[string]any{"inMailbox": inboxID, "notKeyword": "$seen"},
				"sort":           []any{map[string]any{"property": "receivedAt", "isAscending": false}},
				"position":       position,
				"limit":          limit,
				"calculateTotal": true,
			},
			"q",
		},
	}, nil)
	if err != nil {
		return nil, nil, err
	}
	name, body, err := findMethodResponse(resp, "q")
	if err != nil {
		return nil, nil, err
	}
	if name == "error" {
		return nil, nil, fmt.Errorf("Email/query failed: %v", body)
	}
	var ids []string
	if rawIDs, ok := body["ids"].([]any); ok {
		for _, entry := range rawIDs {
			if s, ok := entry.(string); ok && s != "" {
				ids = append(ids, s)
			}
		}
	}
	var total *int
	if f, ok := body["total"].(float64); ok {
		t := int(f)
		total = &t
	}
	return ids, total, nil
}

func (c *Client) queryAllUnknownUnseenInboxIDs(ctx context.Context, session *Session, inboxID string) ([]string, error) {
	var candidateIDs []string
	seenIDs := make(map[string]bool)
	pageSize := max(1, c.cfg.CatchupPageSize)
	for pageIdx := 0; pageIdx < MaxCatchupPages; pageIdx++ {
		position := pageIdx * pageSize
		pageIDs, total, err := c.queryUnseenInboxIDs(ctx, session, inboxID, position, pageSize)
		if err != nil {
			return nil, err
		}
		var unseen []string
		for _, mid := range pageIDs {
			if !seenIDs[mid] {
				unseen = append(unseen, mid)
				seenIDs[mid] = true
			}
		}
		deduped := dedupeStrings(unseen)
		unknownIDs := c.filterUnknownIDs(deduped)
		candidateIDs = append(candidateIDs, unknownIDs...)
		if len(pageIDs) < pageSize {
			break
		}
		if total != nil && position+len(pageIDs) >= *total {
			break
		}
	}
	return candidateIDs, nil
}

func (c *Client) dispatchEmails(ctx context.Context, session *Session, rawEmails []map[string]any, onMessage MessageHandler) (int, error) {
	if len(rawEmails) == 0 {
		return 0, nil
	}
	ordered := slices.Clone(rawEmails)
	slices.SortStableFunc(ordered, func(a, b map[string]any) int {
		return strings.Compare(emailSortKey(a), emailSortKey(b))
	})
	junkSet := make(map[string]bool, len(session.JunkMailboxIDs))
	for _, id := range session.JunkMailboxIDs {
		junkSet[id] = true
	}
	count := 0
	for _, item := range ordered {
		msg := ParseEmail(item, c.Name(), junkSet)
		if err := onMessage(ctx, msg); err != nil {
			return count, err
		}
		count++
	}
	return count, nil
}

// CatchUp queries unseen inbox messages (newest-first, paginated) and dispatches oldest-first.
func (c *Client) CatchUp(ctx context.Context, onMessage MessageHandler) (int, error) {
	session, err := c.ensureSession(ctx)
	if err != nil {
		return 0, err
	}
	inboxID := session.MailboxesByRole["inbox"]
	if inboxID == "" {
		log.Printf("WARNING: JMAP account %s has no mailbox with role 'inbox'", session.AccountID)
		return 0, nil
	}
	candidateIDs, err := c.queryAllUnknownUnseenInboxIDs(ctx, session, inboxID)
	if err != nil {
		return 0, err
	}
	if len(candidateIDs) == 0 {
		c.captureEmailStateIfUnset(ctx, session)
		return 0, nil
	}
	rawEmails, err := c.fetchEmailsByIDs(ctx, session, candidateIDs)
	if err != nil {
		return 0, err
	}
	return c.dispatchEmails(ctx, session, rawEmails, onMessage)
}

func isUnseenInboxEmail(raw map[string]any, inboxID string) bool {
	mbIDs, ok := raw["mailboxIds"].(map[string]any)
	if !ok || !truthy(mbIDs[inboxID]) {
		return false
	}
	if kw, ok := raw["keywords"].(map[string]any); ok && truthy(kw["$seen"]) {
		return false
	}
	return true
}

func (c *Client) isSelfSentHeader(raw map[string]any) bool {
	sender, _ := extractFirstAddress(raw["from"])
	selfAddr := c.SelfAddress()
	return selfAddr != "" && sender != "" && sender == selfAddr
}

func collectPipelinedHeaders(resp map[string]any, target map[string]map[string]any) {
	for _, cid := range []string{"hdr_c", "hdr_u"} {
		name, body, ok := findOptionalMethodResponse(resp, cid)
		if !ok || name == "error" {
			continue
		}
		rawList, ok := body["list"].([]any)
		if !ok {
			continue
		}
		for _, entry := range rawList {
			if item, ok := entry.(map[string]any); ok {
				if id := asString(item["id"]); id != "" {
					target[id] = item
				}
			}
		}
	}
}

func (c *Client) fetchChangesSince(ctx context.Context, session *Session, sinceState, inboxID string) ([]map[string]any, string, bool, error) {
	cursor := sinceState
	var collectedIDs []string
	pipelinedHeaders := make(map[string]map[string]any)
	latestState := ""

	for i := 0; i < maxChangesPages; i++ {
		resp, err := c.jmapCall(ctx, session, []any{
			[]any{"Email/changes", map[string]any{"accountId": session.AccountID, "sinceState": cursor, "maxChanges": 50}, "ch"},
			[]any{
				"Email/get",
				map[string]any{
					"accountId":  session.AccountID,
					"#ids":       map[string]any{"resultOf": "ch", "name": "Email/changes", "path": "/created"},
					"properties": lightweightHeaderProperties,
				},
				"hdr_c",
			},
			[]any{
				"Email/get",
				map[string]any{
					"accountId":  session.AccountID,
					"#ids":       map[string]any{"resultOf": "ch", "name": "Email/changes", "path": "/updated"},
					"properties": lightweightHeaderProperties,
				},
				"hdr_u",
			},
		}, nil)
		if err != nil {
			return nil, "", false, err
		}
		name, body, err := findMethodResponse(resp, "ch")
		if err != nil {
			return nil, "", false, err
		}
		if name == "error" {
			return nil, "", false, nil
		}
		newState := asString(body["newState"])
		if newState != "" {
			latestState = newState
		}
		for _, key := range []string{"created", "updated"} {
			if list, ok := body[key].([]any); ok {
				for _, entry := range list {
					if s, ok := entry.(string); ok && s != "" {
						collectedIDs = append(collectedIDs, s)
					}
				}
			}
		}
		collectPipelinedHeaders(resp, pipelinedHeaders)
		if !truthy(body["hasMoreChanges"]) || newState == "" || newState == cursor {
			break
		}
		cursor = newState
	}

	unknownIDs := c.filterUnknownIDs(dedupeStrings(collectedIDs))
	if len(unknownIDs) == 0 {
		return nil, latestState, true, nil
	}
	if len(pipelinedHeaders) > 0 {
		filtered := make([]string, 0, len(unknownIDs))
		for _, mid := range unknownIDs {
			hdr, hasHdr := pipelinedHeaders[mid]
			if !hasHdr || (isUnseenInboxEmail(hdr, inboxID) && !c.isSelfSentHeader(hdr)) {
				filtered = append(filtered, mid)
			}
		}
		unknownIDs = filtered
		if len(unknownIDs) == 0 {
			return nil, latestState, true, nil
		}
	}
	emails, err := c.fetchEmailsByIDs(ctx, session, unknownIDs)
	if err != nil {
		return nil, "", false, err
	}
	var out []map[string]any
	for _, item := range emails {
		if isUnseenInboxEmail(item, inboxID) {
			out = append(out, item)
		}
	}
	return out, latestState, true, nil
}

func (c *Client) handleStateChange(ctx context.Context, session *Session, eventData map[string]any, onMessage MessageHandler) error {
	changed, ok := eventData["changed"].(map[string]any)
	if !ok {
		return nil
	}
	acctChanges, ok := changed[session.AccountID].(map[string]any)
	if !ok {
		return nil
	}
	rawNewState, hasEmail := acctChanges["Email"]
	if !hasEmail {
		return nil
	}
	newState := asString(rawNewState)
	if newState == "" {
		newState = fmt.Sprintf("%v", rawNewState)
	}

	c.mu.Lock()
	lastStatePtr := c.lastEmailState
	c.mu.Unlock()
	if lastStatePtr != nil && newState == *lastStatePtr {
		return nil
	}

	inboxID := session.MailboxesByRole["inbox"]
	if inboxID == "" {
		st := newState
		c.mu.Lock()
		c.lastEmailState = &st
		c.mu.Unlock()
		return nil
	}

	if lastStatePtr != nil {
		changedEmails, reportedState, ok, err := c.fetchChangesSince(ctx, session, *lastStatePtr, inboxID)
		if err != nil {
			return err
		}
		if ok {
			st := reportedState
			if st == "" {
				st = newState
			}
			c.mu.Lock()
			c.lastEmailState = &st
			c.mu.Unlock()
			_, err = c.dispatchEmails(ctx, session, changedEmails, onMessage)
			return err
		}
	}

	unknownIDs, err := c.queryAllUnknownUnseenInboxIDs(ctx, session, inboxID)
	if err != nil {
		return err
	}
	emails, err := c.fetchEmailsByIDs(ctx, session, unknownIDs)
	if err != nil {
		return err
	}
	c.mu.Lock()
	if (c.lastEmailState == nil && lastStatePtr == nil) || (c.lastEmailState != nil && lastStatePtr != nil && *c.lastEmailState == *lastStatePtr) {
		st := newState
		c.lastEmailState = &st
	}
	c.mu.Unlock()
	_, err = c.dispatchEmails(ctx, session, emails, onMessage)
	return err
}

func (c *Client) consumeSSEStream(ctx context.Context, session *Session, onMessage MessageHandler) error {
	sseURL := buildEventSourceURL(session.EventSourceURL, c.cfg.SSEPingSeconds)
	sseCtx, cancel := context.WithCancel(ctx)
	c.mu.Lock()
	c.activeSSECancel = cancel
	c.mu.Unlock()
	defer func() {
		cancel()
		c.mu.Lock()
		c.activeSSECancel = nil
		c.mu.Unlock()
	}()

	req, err := http.NewRequestWithContext(sseCtx, http.MethodGet, sseURL, nil)
	if err != nil {
		return err
	}
	req.Header.Set("Accept", "text/event-stream")
	c.applyAuth(req, false)

	resp, err := c.sseClient.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	c.invalidateSessionIfNeeded(resp.StatusCode)
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return fmt.Errorf("JMAP SSE GET %s returned HTTP %d", sseURL, resp.StatusCode)
	}
	c.mu.Lock()
	c.sseConnectedOnce = true
	c.mu.Unlock()

	type sseLine struct {
		text string
		err  error
		ok   bool
	}
	lineCh := make(chan sseLine, 16)
	scanDone := make(chan struct{})
	go func() {
		defer close(lineCh)
		scanner := bufio.NewScanner(resp.Body)
		scanner.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
		for scanner.Scan() {
			select {
			case lineCh <- sseLine{text: scanner.Text(), ok: true}:
			case <-scanDone:
				return
			}
		}
		select {
		case lineCh <- sseLine{err: scanner.Err(), ok: false}:
		case <-scanDone:
		}
	}()
	defer close(scanDone)

	eventName := ""
	var dataLines []string

	dispatchEvent := func() error {
		ev := eventName
		data := strings.Join(dataLines, "\n")
		eventName = ""
		dataLines = dataLines[:0]
		if ev != "state" || data == "" {
			return nil
		}
		var payload map[string]any
		if err := json.Unmarshal([]byte(data), &payload); err != nil {
			return nil
		}
		return c.handleStateChange(ctx, session, payload, onMessage)
	}

	idleTimeout := time.Duration(2*max(1, c.cfg.SSEPingSeconds)) * time.Second
	idleTimer := time.NewTimer(idleTimeout)
	defer idleTimer.Stop()

	for {
		var msg sseLine
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-idleTimer.C:
			return fmt.Errorf("JMAP SSE idle timeout after %s", idleTimeout)
		case m, open := <-lineCh:
			if !open {
				goto sseDone
			}
			msg = m
		}
		if !idleTimer.Stop() {
			select {
			case <-idleTimer.C:
			default:
			}
		}
		idleTimer.Reset(idleTimeout)

		if !msg.ok {
			if msg.err != nil {
				return msg.err
			}
			break
		}
		if c.isClosed() || ctx.Err() != nil {
			return ctx.Err()
		}
		c.mu.Lock()
		c.sseHealthy = true
		c.mu.Unlock()
		line := strings.TrimSuffix(msg.text, "\r")
		if line == "" {
			// Pause idleTimer while processing a state-change batch so large
			// fetches or slow onMessage handlers never trigger reconnect storms.
			if !idleTimer.Stop() {
				select {
				case <-idleTimer.C:
				default:
				}
			}
			err := dispatchEvent()
			idleTimer.Reset(idleTimeout)
			if err != nil {
				return err
			}
			continue
		}
		if strings.HasPrefix(line, ":") {
			continue
		}
		field, val, found := strings.Cut(line, ":")
		if !found {
			field = line
			val = ""
		} else if strings.HasPrefix(val, " ") {
			val = val[1:]
		}
		switch field {
		case "event":
			eventName = val
		case "data":
			dataLines = append(dataLines, val)
		}
	}
sseDone:
	if len(dataLines) > 0 {
		return dispatchEvent()
	}
	return nil
}

// Start listens to JMAP SSE state changes and reconnects with backoff until ctx is cancelled or Close is called.
func (c *Client) Start(ctx context.Context, onMessage MessageHandler) error {
	backoff := c.cfg.ReconnectBase
	c.mu.Lock()
	c.sseConnectedOnce = false
	c.mu.Unlock()

	for !c.isClosed() && ctx.Err() == nil {
		c.mu.Lock()
		c.sseHealthy = false
		c.mu.Unlock()

		session, err := c.ensureSession(ctx)
		if err == nil && session.EventSourceURL == "" {
			err = errors.New("JMAP session missing eventSourceUrl")
		}
		if err == nil {
			c.mu.Lock()
			reconnecting := c.sseConnectedOnce
			lastStatePtr := c.lastEmailState
			c.mu.Unlock()
			if reconnecting {
				inboxID := session.MailboxesByRole["inbox"]
				if lastStatePtr != nil && *lastStatePtr != "" && inboxID != "" {
					changedEmails, reportedState, ok, ferr := c.fetchChangesSince(ctx, session, *lastStatePtr, inboxID)
					if ferr != nil {
						err = ferr
					} else if ok {
						if reportedState != "" {
							st := reportedState
							c.mu.Lock()
							c.lastEmailState = &st
							c.mu.Unlock()
						}
						_, err = c.dispatchEmails(ctx, session, changedEmails, onMessage)
					} else {
						_, err = c.CatchUp(ctx, onMessage)
					}
				} else {
					_, err = c.CatchUp(ctx, onMessage)
				}
			}
		}
		if err == nil {
			err = c.consumeSSEStream(ctx, session, onMessage)
		}

		if c.isClosed() || ctx.Err() != nil {
			return ctx.Err()
		}
		c.mu.Lock()
		healthy := c.sseHealthy
		c.mu.Unlock()
		if healthy {
			backoff = c.cfg.ReconnectBase
		}
		if err != nil {
			log.Printf("JMAP SSE disconnected (%v); reconnecting in %s", err, backoff)
		}
		jitter := 0.75 + rand.Float64()*0.5
		delay := time.Duration(float64(backoff) * jitter)
		if c.sleepCtx(ctx, delay) {
			return ctx.Err()
		}
		backoff = min(backoff*2, c.cfg.ReconnectMax)
	}
	return ctx.Err()
}

func (c *Client) doUploadFileWithRetry(
	ctx context.Context,
	uploadURL string,
	path string,
	size int64,
	firstFile *os.File,
	contentType string,
) ([]byte, error) {
	attempts := max(1, c.cfg.SendRetryAttempts)
	lastAttempt := attempts - 1
	for attempt := 0; attempt < attempts; attempt++ {
		var body io.Reader = http.NoBody
		var getBody func() (io.ReadCloser, error)
		if size > 0 {
			var f *os.File
			if attempt == 0 && firstFile != nil {
				f = firstFile
				firstFile = nil
			} else {
				var openErr error
				f, openErr = os.Open(path)
				if openErr != nil {
					if firstFile != nil {
						_ = firstFile.Close()
						firstFile = nil
					}
					return nil, openErr
				}
			}
			body = f
			getBody = func() (io.ReadCloser, error) {
				return os.Open(path)
			}
		} else if firstFile != nil {
			_ = firstFile.Close()
			firstFile = nil
		}

		req, err := http.NewRequestWithContext(ctx, http.MethodPost, uploadURL, body)
		if err != nil {
			if rc, ok := body.(io.Closer); ok && body != http.NoBody {
				_ = rc.Close()
			}
			if firstFile != nil {
				_ = firstFile.Close()
				firstFile = nil
			}
			return nil, err
		}
		req.ContentLength = size
		if getBody != nil {
			req.GetBody = getBody
		}
		req.Header.Set("Content-Type", contentType)
		c.applyAuth(req, false)

		resp, err := c.httpClient.Do(req)
		if err != nil {
			if ctx.Err() != nil {
				return nil, ctx.Err()
			}
			if attempt >= lastAttempt {
				return nil, err
			}
			if c.sleepCtx(ctx, c.retryDelay(attempt)) {
				return nil, ctx.Err()
			}
			continue
		}
		if isRetryableStatus(resp.StatusCode) && attempt < lastAttempt {
			_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 64*1024))
			_ = resp.Body.Close()
			if c.sleepCtx(ctx, c.retryDelay(attempt)) {
				return nil, ctx.Err()
			}
			continue
		}
		c.invalidateSessionIfNeeded(resp.StatusCode)
		if resp.StatusCode < 200 || resp.StatusCode >= 300 {
			_ = resp.Body.Close()
			return nil, fmt.Errorf("JMAP POST %s returned HTTP %d", uploadURL, resp.StatusCode)
		}
		b, readErr := io.ReadAll(io.LimitReader(resp.Body, maxResponseBodyBytes+1))
		_ = resp.Body.Close()
		if len(b) > maxResponseBodyBytes {
			return nil, fmt.Errorf("JMAP POST %s response exceeded %d bytes", uploadURL, maxResponseBodyBytes)
		}
		if readErr != nil {
			return nil, readErr
		}
		return b, nil
	}
	return nil, errors.New("unreachable upload retry loop termination")
}

func (c *Client) uploadAttachment(ctx context.Context, session *Session, att OutboundAttachment) (map[string]string, string, error) {
	if session.UploadURL == "" {
		return nil, "", errors.New("JMAP session missing uploadUrl")
	}
	safeName := SanitizeFilename(att.Filename)
	f, err := os.Open(att.Path)
	if err != nil {
		return nil, fmt.Sprintf("[Note: Skipped missing attachment '%s'.]", safeName), nil
	}
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() {
		_ = f.Close()
		return nil, fmt.Sprintf("[Note: Skipped missing attachment '%s'.]", safeName), nil
	}
	size := info.Size()
	if size > c.cfg.MaxAttachmentBytes {
		_ = f.Close()
		limitMB := float64(c.cfg.MaxAttachmentBytes) / (1024 * 1024)
		return nil, fmt.Sprintf("[Note: Skipped attachment '%s' (exceeds %.0f MB limit).]", safeName, limitMB), nil
	}
	contentType := att.ContentType
	if contentType == "" {
		contentType = "application/octet-stream"
	}
	uploadURL := expandURLTemplate(session.UploadURL, map[string]string{
		"accountId": url.PathEscape(session.AccountID),
	})
	respBody, err := c.doUploadFileWithRetry(ctx, uploadURL, att.Path, size, f, contentType)
	if err != nil {
		return nil, "", err
	}
	var body map[string]any
	if err := json.Unmarshal(respBody, &body); err != nil {
		return nil, "", err
	}
	blobID := asString(body["blobId"])
	if blobID == "" {
		return nil, "", fmt.Errorf("JMAP blob upload failed for %q: missing blobId", safeName)
	}
	respType := asString(body["type"])
	if respType == "" {
		respType = contentType
	}
	return map[string]string{
		"blobId":      blobID,
		"type":        respType,
		"name":        safeName,
		"disposition": "attachment",
	}, "", nil
}

func (c *Client) resolveParentMeta(ctx context.Context, session *Session, inReplyTo *string) (*threadMeta, error) {
	if inReplyTo == nil || *inReplyTo == "" {
		return nil, nil
	}
	if strings.Contains(*inReplyTo, "@") || strings.Contains(*inReplyTo, "<") {
		return nil, nil
	}
	c.mu.Lock()
	cached, ok := c.threadMeta.get(*inReplyTo)
	c.mu.Unlock()
	if ok {
		return &cached, nil
	}
	resp, err := c.jmapCall(ctx, session, []any{
		[]any{
			"Email/get",
			map[string]any{
				"accountId":  session.AccountID,
				"ids":        []string{*inReplyTo},
				"properties": parentGetProperties,
			},
			"parent",
		},
	}, nil)
	if err != nil {
		return nil, err
	}
	name, body, err := findMethodResponse(resp, "parent")
	if err != nil || name == "error" {
		return nil, nil
	}
	rawList, ok := body["list"].([]any)
	if !ok || len(rawList) == 0 {
		return nil, nil
	}
	first, ok := rawList[0].(map[string]any)
	if !ok {
		return nil, nil
	}
	meta := extractThreadMeta(first)
	c.mu.Lock()
	c.threadMeta.put(*inReplyTo, meta)
	c.mu.Unlock()
	return &meta, nil
}

func (c *Client) destroyOrphanDraft(ctx context.Context, session *Session, draftID string) {
	_, _ = c.jmapCallOnce(ctx, session, []any{
		[]any{"Email/set", map[string]any{"accountId": session.AccountID, "destroy": []string{draftID}}, "cleanup"},
	}, nil)
}

func (c *Client) submitEmail(
	ctx context.Context,
	session *Session,
	recipient string,
	subject string,
	text string,
	htmlBody *string,
	attachments []OutboundAttachment,
	inReplyTo *string,
	parent *threadMeta,
) (*string, *string, error) {
	if session.IdentityID == nil || *session.IdentityID == "" {
		return nil, nil, errors.New("cannot send JMAP email: no sender Identity resolved")
	}
	draftsID := session.MailboxesByRole["drafts"]
	sentID := session.MailboxesByRole["sent"]
	initialMailboxID := draftsID
	if initialMailboxID == "" {
		initialMailboxID = sentID
	}
	if initialMailboxID == "" {
		return nil, nil, errors.New("cannot send JMAP email: neither 'drafts' nor 'sent' mailbox found")
	}
	fromAddr := ExtractEmailAddress(c.SelfAddress())
	toAddr := ExtractEmailAddress(recipient)
	if toAddr == "" {
		return nil, nil, errors.New("cannot send JMAP email without a recipient email address")
	}

	var uploadedAtts []map[string]string
	var skippedNotes []string
	for _, att := range attachments {
		ref, note, err := c.uploadAttachment(ctx, session, att)
		if err != nil {
			return nil, nil, err
		}
		if note != "" {
			skippedNotes = append(skippedNotes, note)
		}
		if ref != nil {
			uploadedAtts = append(uploadedAtts, ref)
		}
	}

	text, htmlBody = applySkippedNotes(text, htmlBody, skippedNotes, len(uploadedAtts) > 0)

	bodyValues := map[string]any{
		"text": map[string]string{"value": text},
	}
	emailObj := map[string]any{
		"mailboxIds": map[string]bool{initialMailboxID: true},
		"keywords":   map[string]bool{"$draft": true, "$seen": true},
		"from":       []map[string]string{{"email": fromAddr}},
		"to":         []map[string]string{{"email": toAddr}},
		"subject":    subject,
		"textBody":   []map[string]string{{"partId": "text", "type": "text/plain"}},
		"bodyValues": bodyValues,
	}
	inReplyIDs, refsIDs := buildThreadingHeaders(inReplyTo, parent)
	if len(inReplyIDs) > 0 {
		emailObj["inReplyTo"] = inReplyIDs
	}
	if len(refsIDs) > 0 {
		emailObj["references"] = refsIDs
	}
	if htmlBody != nil {
		emailObj["htmlBody"] = []map[string]string{{"partId": "html", "type": "text/html"}}
		bodyValues["html"] = map[string]string{"value": *htmlBody}
	}
	if len(uploadedAtts) > 0 {
		emailObj["attachments"] = uploadedAtts
	}

	successPatch := map[string]any{
		"keywords/$draft": nil,
		"keywords/$seen":  true,
	}
	if sentID != "" {
		successPatch["mailboxIds"] = map[string]bool{sentID: true}
	}

	resp, err := c.jmapCallOnce(ctx, session, []any{
		[]any{"Email/set", map[string]any{"accountId": session.AccountID, "create": map[string]any{"draft": emailObj}}, "0"},
		[]any{
			"EmailSubmission/set",
			map[string]any{
				"accountId":            session.AccountID,
				"create":               map[string]any{"sub": map[string]string{"identityId": *session.IdentityID, "emailId": "#draft"}},
				"onSuccessUpdateEmail": map[string]any{"#sub": successPatch},
			},
			"1",
		},
	}, []string{CoreCapability, MailCapability, SubmissionCapability})
	if err != nil {
		return nil, nil, err
	}

	emailName, emailRes, err := findMethodResponse(resp, "0")
	if err != nil {
		return nil, nil, err
	}
	if emailName == "error" || truthy(emailRes["notCreated"]) {
		return nil, nil, fmt.Errorf("JMAP Email/set failed: %v", emailRes)
	}
	var createdID, createdTID *string
	if created, ok := emailRes["created"].(map[string]any); ok {
		if draft, ok := created["draft"].(map[string]any); ok {
			if id := asString(draft["id"]); id != "" {
				createdID = &id
			}
			if tid := asString(draft["threadId"]); tid != "" {
				createdTID = &tid
			}
		}
	}

	subName, subRes, err := findMethodResponse(resp, "1")
	if err != nil {
		return nil, nil, err
	}
	if subName == "error" || truthy(subRes["notCreated"]) {
		if createdID != nil {
			c.destroyOrphanDraft(ctx, session, *createdID)
		}
		return nil, nil, fmt.Errorf("JMAP EmailSubmission/set failed: %v", subRes)
	}
	// A submission response that creates nothing, or that explicitly reports
	// the message was not sent, must not be recorded as a successful send:
	// the gateway would otherwise mark the inbound handled and never retry,
	// while the recipient never receives the reply. Servers that omit
	// sendStatus (e.g. Stalwart, test doubles) and async "sending" submissions
	// are accepted.
	createdMap, _ := subRes["created"].(map[string]any)
	createdSub, _ := createdMap["sub"].(map[string]any)
	if createdSub == nil {
		if createdID != nil {
			c.destroyOrphanDraft(ctx, session, *createdID)
		}
		return nil, nil, fmt.Errorf("JMAP EmailSubmission/set returned no created submission: %v", subRes)
	}
	if status, _ := createdSub["sendStatus"].(string); status == "rejected" || status == "notSent" || status == "partiallySent" {
		if createdID != nil {
			c.destroyOrphanDraft(ctx, session, *createdID)
		}
		return nil, nil, fmt.Errorf("JMAP submission not sent (sendStatus=%s): %v", status, subRes)
	}
	if createdID != nil {
		c.recordSentID(*createdID)
	}
	return createdID, createdTID, nil
}

func (c *Client) fetchEmailThreadID(ctx context.Context, session *Session, emailID string) string {
	resp, err := c.jmapCall(ctx, session, []any{
		[]any{"Email/get", map[string]any{"accountId": session.AccountID, "ids": []string{emailID}, "properties": []string{"threadId"}}, "tid"},
	}, nil)
	if err != nil {
		return ""
	}
	name, body, err := findMethodResponse(resp, "tid")
	if err != nil || name == "error" {
		return ""
	}
	if rawList, ok := body["list"].([]any); ok && len(rawList) > 0 {
		if first, ok := rawList[0].(map[string]any); ok {
			return asString(first["threadId"])
		}
	}
	return ""
}

// SendReply uploads attachments and sends a reply via Email/set + EmailSubmission/set.
func (c *Client) SendReply(ctx context.Context, reply OutboundReply) (*string, error) {
	session, err := c.ensureSession(ctx)
	if err != nil {
		return nil, err
	}
	parent, err := c.resolveParentMeta(ctx, session, reply.InReplyTo)
	if err != nil {
		return nil, err
	}
	recipient := ""
	if reply.Recipient != nil {
		recipient = strings.TrimSpace(*reply.Recipient)
	}
	if recipient == "" && parent != nil {
		recipient = parent.replyAddress
	}
	if recipient == "" {
		return nil, errors.New("cannot send JMAP reply without a recipient email address")
	}
	subject := formatReplySubject(reply.Subject, parent, reply.InReplyTo != nil && *reply.InReplyTo != "")
	createdID, _, err := c.submitEmail(ctx, session, recipient, subject, reply.Text, reply.HTML, reply.Attachments, reply.InReplyTo, parent)
	return createdID, err
}

// SendNewThread uploads attachments and sends a new email thread without reply headers.
func (c *Client) SendNewThread(ctx context.Context, msg OutboundMessage) (OutboundSent, error) {
	recipient := strings.TrimSpace(msg.Recipient)
	if recipient == "" {
		return OutboundSent{}, errors.New("cannot send JMAP message without a recipient email address")
	}
	session, err := c.ensureSession(ctx)
	if err != nil {
		return OutboundSent{}, err
	}
	subject := strings.TrimSpace(msg.Subject)
	if subject == "" {
		subject = "Quartz update"
	}
	createdID, threadIDPtr, err := c.submitEmail(ctx, session, recipient, subject, msg.Text, msg.HTML, msg.Attachments, nil, nil)
	if err != nil {
		return OutboundSent{}, err
	}
	threadID := ""
	if threadIDPtr != nil {
		threadID = *threadIDPtr
	}
	if threadID == "" && createdID != nil {
		threadID = c.fetchEmailThreadID(ctx, session, *createdID)
		if threadID == "" {
			threadID = *createdID
		}
	}
	if threadID == "" {
		return OutboundSent{}, errors.New("JMAP Email/set did not return a created email id or threadId")
	}
	return OutboundSent{ThreadID: threadID, MessageID: createdID}, nil
}

// SetKeywords patches JMAP keywords on messageID (true to add, nil to remove).
func (c *Client) SetKeywords(ctx context.Context, messageID string, keywords map[string]*bool) error {
	if messageID == "" || len(keywords) == 0 {
		return nil
	}
	patch := make(map[string]any, len(keywords))
	for kw, val := range keywords {
		if val == nil {
			patch["keywords/"+kw] = nil
		} else {
			patch["keywords/"+kw] = *val
		}
	}
	session, err := c.ensureSession(ctx)
	if err != nil {
		return err
	}
	resp, err := c.jmapCall(ctx, session, []any{
		[]any{
			"Email/set",
			map[string]any{
				"accountId": session.AccountID,
				"update":    map[string]any{messageID: patch},
			},
			"kw",
		},
	}, nil)
	if err != nil {
		return err
	}
	name, res, err := findMethodResponse(resp, "kw")
	if err != nil {
		return err
	}
	if name == "error" {
		return fmt.Errorf("JMAP Email/set keywords failed for %s: %v", messageID, res)
	}
	if truthy(res["notUpdated"]) {
		return fmt.Errorf("JMAP Email/set keywords notUpdated for %s: %v", messageID, res["notUpdated"])
	}
	return nil
}

// MarkProcessed best-effort sets the $seen keyword on the remote JMAP message.
func (c *Client) MarkProcessed(ctx context.Context, msg InboundMessage) error {
	t := true
	return c.SetKeywords(ctx, msg.MessageID, map[string]*bool{"$seen": &t})
}

func publishTempFileUnique(tmpPath, destDir, safeName, attachmentID string) (string, error) {
	if err := os.MkdirAll(destDir, 0o755); err != nil {
		return "", err
	}
	resolvedDir, err := filepath.EvalSymlinks(destDir)
	if err != nil {
		resolvedDir, err = filepath.Abs(destDir)
		if err != nil {
			return "", err
		}
	}
	ext := filepath.Ext(safeName)
	stem := strings.TrimSuffix(safeName, ext)
	shortID := safeIDCharsRe.ReplaceAllString(attachmentID, "")
	if len(shortID) > 12 {
		shortID = shortID[:12]
	}
	candidates := []string{safeName}
	if shortID != "" {
		candidates = append(candidates, stem+"_"+shortID+ext)
	}

	tryLink := func(name string) (string, bool, error) {
		candidate := filepath.Join(resolvedDir, name)
		if filepath.Dir(candidate) != resolvedDir {
			return "", false, fmt.Errorf("refusing to write attachment outside %s: %q", destDir, safeName)
		}
		err := os.Link(tmpPath, candidate)
		if err == nil {
			return candidate, true, nil
		}
		if os.IsExist(err) {
			return "", false, nil
		}
		return "", false, err
	}

	for _, name := range candidates {
		pub, ok, err := tryLink(name)
		if err != nil {
			return "", err
		}
		if ok {
			_ = os.Remove(tmpPath)
			return pub, nil
		}
	}
	for n := 1; ; n++ {
		pub, ok, err := tryLink(fmt.Sprintf("%s_%d%s", stem, n, ext))
		if err != nil {
			return "", err
		}
		if ok {
			_ = os.Remove(tmpPath)
			return pub, nil
		}
	}
}

func (c *Client) streamBoundedToTempfile(resp *http.Response, destDir, label string) (string, error) {
	if clStr := strings.TrimSpace(resp.Header.Get("Content-Length")); clStr != "" {
		if cl, err := strconv.ParseInt(clStr, 10, 64); err == nil && cl > c.cfg.MaxInboundAttachmentBytes {
			log.Printf("Skipping oversized inbound attachment %s (Content-Length %d exceeds %d bytes)", label, cl, c.cfg.MaxInboundAttachmentBytes)
			return "", nil
		}
	}
	if err := os.MkdirAll(destDir, 0o755); err != nil {
		return "", err
	}
	tmp, err := os.CreateTemp(destDir, ".jmap_dl_*")
	if err != nil {
		return "", err
	}
	tmpPath := tmp.Name()
	cleanup := func() {
		_ = tmp.Close()
		_ = os.Remove(tmpPath)
	}
	if err := tmp.Chmod(0o600); err != nil {
		cleanup()
		return "", err
	}
	limit := c.cfg.MaxInboundAttachmentBytes
	n, err := io.Copy(tmp, io.LimitReader(resp.Body, limit+1))
	if err != nil {
		cleanup()
		return "", err
	}
	if n > limit {
		log.Printf("Skipping oversized inbound attachment %s (exceeds %d bytes)", label, limit)
		cleanup()
		return "", nil
	}
	if err := tmp.Close(); err != nil {
		_ = os.Remove(tmpPath)
		return "", err
	}
	return tmpPath, nil
}

// DownloadAttachment downloads a JMAP blob attachment into destDir with size and path safety checks.
func (c *Client) DownloadAttachment(ctx context.Context, _ InboundMessage, att InboundAttachment, destDir string) (string, error) {
	safeName := SanitizeFilename(att.Filename)
	if att.Size != nil && *att.Size > c.cfg.MaxInboundAttachmentBytes {
		log.Printf("Skipping oversized inbound attachment %s (%d bytes exceeds %d bytes)", safeName, *att.Size, c.cfg.MaxInboundAttachmentBytes)
		return "", nil
	}
	session, err := c.ensureSession(ctx)
	if err != nil {
		return "", err
	}
	if session.DownloadURL == "" {
		return "", errors.New("JMAP session missing downloadUrl")
	}
	ct := att.ContentType
	if ct == "" {
		ct = "application/octet-stream"
	}
	typeVal := ct
	if !strings.Contains(session.DownloadURL, "{?type}") && !strings.Contains(session.DownloadURL, "{&type}") {
		typeVal = url.PathEscape(ct)
	}
	dlURL := expandURLTemplate(session.DownloadURL, map[string]string{
		"accountId": url.PathEscape(session.AccountID),
		"blobId":    url.PathEscape(att.AttachmentID),
		"name":      url.PathEscape(safeName),
		"type":      typeVal,
	})

	originURL := dlURL
	currentURL := dlURL
	stripAuth := false
	var tmpPath string
	completed := false
	for i := 0; i <= maxRedirects; i++ {
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, currentURL, nil)
		if err != nil {
			return "", err
		}
		c.applyAuth(req, stripAuth)
		resp, err := c.httpClient.Do(req)
		if err != nil {
			return "", err
		}
		if isRedirectStatus(resp.StatusCode) {
			loc := strings.TrimSpace(resp.Header.Get("Location"))
			if loc != "" {
				_, _ = io.Copy(io.Discard, resp.Body)
				_ = resp.Body.Close()
				nextURL, err := resolveRedirectURL(currentURL, loc)
				if err != nil {
					return "", err
				}
				stripAuth = stripAuth || !isSameOrigin(originURL, nextURL)
				currentURL = nextURL
				continue
			}
		}
		c.invalidateSessionIfNeeded(resp.StatusCode)
		if resp.StatusCode < 200 || resp.StatusCode >= 300 {
			_ = resp.Body.Close()
			return "", fmt.Errorf("download %s returned HTTP %d", safeName, resp.StatusCode)
		}
		tmpPath, err = c.streamBoundedToTempfile(resp, destDir, safeName)
		_ = resp.Body.Close()
		if err != nil {
			return "", err
		}
		completed = true
		break
	}
	if !completed {
		return "", fmt.Errorf("download %s exceeded maximum redirects (%d)", safeName, maxRedirects)
	}
	if tmpPath == "" {
		return "", nil
	}
	pub, err := publishTempFileUnique(tmpPath, destDir, safeName, att.AttachmentID)
	if err != nil {
		_ = os.Remove(tmpPath)
		return "", err
	}
	return pub, nil
}

// Close stops SSE listening and releases resources.
func (c *Client) Close() error {
	c.mu.Lock()
	c.closed = true
	cancel := c.activeSSECancel
	c.mu.Unlock()
	c.closeOnce.Do(func() { close(c.closeCh) })
	if cancel != nil {
		cancel()
	}
	c.httpClient.CloseIdleConnections()
	c.sseClient.CloseIdleConnections()
	return nil
}
