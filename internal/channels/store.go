// Package channels implements the email channel gateway, SQLite state store,
// sender guard, markdown/prompt formatter, and channel CLI.
package channels

import (
	"database/sql"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	_ "modernc.org/sqlite"
)

const (
	outboxRetention     = 7 * 24 * time.Hour
	outboxPruneInterval = time.Hour
	inClauseBatchSize   = 500
)

const schemaSQL = `
CREATE TABLE IF NOT EXISTS threads (
    channel TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    last_message_id TEXT,
    last_sender TEXT,
    status TEXT NOT NULL DEFAULT 'idle',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (channel, thread_id)
);

CREATE TABLE IF NOT EXISTS channel_meta (
    channel TEXT PRIMARY KEY,
    initialized_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS inbound_messages (
    channel TEXT NOT NULL,
    message_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    sender TEXT NOT NULL,
    status TEXT NOT NULL,
    received_at TEXT NOT NULL,
    processed_at TEXT,
    PRIMARY KEY (channel, message_id)
);

CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    in_reply_to TEXT,
    provider_message_id TEXT,
    sent_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_outbox_window
    ON outbox (channel, thread_id, sent_at);

CREATE INDEX IF NOT EXISTS idx_threads_channel_session
    ON threads (channel, session_id);

CREATE INDEX IF NOT EXISTS idx_threads_session_updated
    ON threads (session_id, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_inbound_channel_status
    ON inbound_messages (channel, status);
`

// DefaultStorePath returns ~/.quartz/channels/state.db.
func DefaultStorePath() string {
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return filepath.Join(".quartz", "channels", "state.db")
	}
	return filepath.Join(home, ".quartz", "channels", "state.db")
}

// DefaultACPStorePath returns ~/.quartz/channels/agy-state.db.
func DefaultACPStorePath() string {
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return filepath.Join(".quartz", "channels", "agy-state.db")
	}
	return filepath.Join(home, ".quartz", "channels", "agy-state.db")
}

// ThreadRecord is the persisted mapping between a remote channel thread and a local Quartz session.
type ThreadRecord struct {
	Channel       string
	ThreadID      string
	SessionID     string
	Subject       string
	LastMessageID string
	LastSender    string
	Status        string
	CreatedAt     string
	UpdatedAt     string
}

func utcNowISO() string {
	return time.Now().UTC().Format(time.RFC3339)
}

func nullIfEmpty(s string) any {
	if s == "" {
		return nil
	}
	return s
}

func unixSeconds(t time.Time) float64 {
	return float64(t.UnixNano()) / 1e9
}

// Store is a thread-safe SQLite store backing channel gateway state.
// It uses the exact schema of ~/.quartz/channels/state.db produced by Python ChannelStore.
type Store struct {
	path            string
	db              *sql.DB
	mu              sync.Mutex
	lastOutboxPrune time.Time
}

// NewStore opens or creates the SQLite state database at dbPath (defaults to DefaultStorePath).
func NewStore(dbPath string) (*Store, error) {
	if strings.TrimSpace(dbPath) == "" {
		dbPath = DefaultStorePath()
	}
	dbPath = expandHome(dbPath)
	if err := os.MkdirAll(filepath.Dir(dbPath), 0o755); err != nil {
		return nil, fmt.Errorf("create state db dir: %w", err)
	}
	db, err := sql.Open("sqlite", dbPath)
	if err != nil {
		return nil, fmt.Errorf("open sqlite %s: %w", dbPath, err)
	}
	db.SetMaxOpenConns(1)
	db.SetMaxIdleConns(1)

	s := &Store{path: dbPath, db: db}
	if err := s.init(); err != nil {
		_ = db.Close()
		return nil, err
	}
	return s, nil
}

func expandHome(p string) string {
	if p == "~" {
		if home, err := os.UserHomeDir(); err == nil && home != "" {
			return home
		}
	}
	if strings.HasPrefix(p, "~/") {
		if home, err := os.UserHomeDir(); err == nil && home != "" {
			return filepath.Join(home, p[2:])
		}
	}
	return p
}

func (s *Store) init() error {
	s.mu.Lock()
	defer s.mu.Unlock()

	if _, err := s.db.Exec("PRAGMA busy_timeout=5000"); err != nil {
		return fmt.Errorf("set busy_timeout: %w", err)
	}
	if _, err := s.db.Exec("PRAGMA journal_mode=WAL"); err != nil {
		return fmt.Errorf("set journal_mode=WAL: %w", err)
	}
	if _, err := s.db.Exec("PRAGMA synchronous=NORMAL"); err != nil {
		return fmt.Errorf("set synchronous=NORMAL: %w", err)
	}
	if _, err := s.db.Exec(schemaSQL); err != nil {
		return fmt.Errorf("init schema: %w", err)
	}
	hasLastSender, err := s.tableHasColumnLocked("threads", "last_sender")
	if err != nil {
		return err
	}
	if !hasLastSender {
		if _, err := s.db.Exec("ALTER TABLE threads ADD COLUMN last_sender TEXT"); err != nil {
			return fmt.Errorf("add threads.last_sender: %w", err)
		}
	}
	return nil
}

func (s *Store) tableHasColumnLocked(table, col string) (bool, error) {
	rows, err := s.db.Query("PRAGMA table_info(" + table + ")")
	if err != nil {
		return false, err
	}
	defer rows.Close()
	for rows.Next() {
		var cid int
		var name, ctype string
		var notNull int
		var dflt sql.NullString
		var pk int
		if err := rows.Scan(&cid, &name, &ctype, &notNull, &dflt, &pk); err != nil {
			return false, err
		}
		if name == col {
			return true, nil
		}
	}
	return false, rows.Err()
}

// Path returns the filesystem path of the SQLite database.
func (s *Store) Path() string {
	return s.path
}

// Close closes the underlying SQLite connection.
func (s *Store) Close() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.db == nil {
		return nil
	}
	err := s.db.Close()
	s.db = nil
	return err
}

func scanThread(row interface{ Scan(dest ...any) error }) (ThreadRecord, error) {
	var rec ThreadRecord
	var lastMsg, lastSender sql.NullString
	err := row.Scan(
		&rec.Channel,
		&rec.ThreadID,
		&rec.SessionID,
		&rec.Subject,
		&lastMsg,
		&lastSender,
		&rec.Status,
		&rec.CreatedAt,
		&rec.UpdatedAt,
	)
	if err != nil {
		return ThreadRecord{}, err
	}
	rec.LastMessageID = lastMsg.String
	rec.LastSender = lastSender.String
	return rec, nil
}

// IsChannelInitialized returns true if channel has completed its initial baseline sync.
func (s *Store) IsChannelInitialized(channel string) (bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var one int
	err := s.db.QueryRow("SELECT 1 FROM channel_meta WHERE channel = ?", channel).Scan(&one)
	if errors.Is(err, sql.ErrNoRows) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	return true, nil
}

// MarkChannelInitialized records that channel has completed its initial baseline sync.
func (s *Store) MarkChannelInitialized(channel string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	_, err := s.db.Exec(
		"INSERT OR IGNORE INTO channel_meta (channel, initialized_at) VALUES (?, ?)",
		channel, utcNowISO(),
	)
	return err
}

// GetThread fetches a thread record by (channel, threadID), or (nil, nil) if not found.
func (s *Store) GetThread(channel, threadID string) (*ThreadRecord, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	rec, err := scanThread(s.db.QueryRow(`
		SELECT channel, thread_id, session_id, subject, last_message_id,
		       last_sender, status, created_at, updated_at
		FROM threads
		WHERE channel = ? AND thread_id = ?`,
		channel, threadID,
	))
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return &rec, nil
}

// GetThreadBySessionID fetches a thread record by its linked Quartz sessionID, or (nil, nil).
func (s *Store) GetThreadBySessionID(sessionID string) (*ThreadRecord, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	rec, err := scanThread(s.db.QueryRow(`
		SELECT channel, thread_id, session_id, subject, last_message_id,
		       last_sender, status, created_at, updated_at
		FROM threads
		WHERE session_id = ?
		ORDER BY updated_at DESC
		LIMIT 1`,
		sessionID,
	))
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return &rec, nil
}

// UpsertThread inserts or updates a channel thread mapping and returns the stored record.
func (s *Store) UpsertThread(channel, threadID, sessionID, subject, lastMessageID, lastSender, status string) (ThreadRecord, error) {
	if status == "" {
		status = "idle"
	}
	now := utcNowISO()
	s.mu.Lock()
	defer s.mu.Unlock()
	_, err := s.db.Exec(`
		INSERT INTO threads (
			channel, thread_id, session_id, subject, last_message_id,
			last_sender, status, created_at, updated_at
		)
		VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
		ON CONFLICT(channel, thread_id) DO UPDATE SET
			session_id = excluded.session_id,
			subject = excluded.subject,
			last_message_id = COALESCE(excluded.last_message_id, threads.last_message_id),
			last_sender = COALESCE(excluded.last_sender, threads.last_sender),
			status = excluded.status,
			updated_at = excluded.updated_at`,
		channel, threadID, sessionID, subject,
		nullIfEmpty(lastMessageID), nullIfEmpty(lastSender),
		status, now, now,
	)
	if err != nil {
		return ThreadRecord{}, err
	}
	return scanThread(s.db.QueryRow(`
		SELECT channel, thread_id, session_id, subject, last_message_id,
		       last_sender, status, created_at, updated_at
		FROM threads
		WHERE channel = ? AND thread_id = ?`,
		channel, threadID,
	))
}

// SetThreadStatus updates a thread's status and optionally its latest message ID and sender.
func (s *Store) SetThreadStatus(channel, threadID, status, lastMessageID, lastSender string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	_, err := s.db.Exec(`
		UPDATE threads
		SET status = ?,
		    last_message_id = COALESCE(?, last_message_id),
		    last_sender = COALESCE(?, last_sender),
		    updated_at = ?
		WHERE channel = ? AND thread_id = ?`,
		status, nullIfEmpty(lastMessageID), nullIfEmpty(lastSender), utcNowISO(), channel, threadID,
	)
	return err
}

// ResetStaleWorkingThreads resets threads left in 'working' status back to 'idle' on startup.
func (s *Store) ResetStaleWorkingThreads(channel string) (int64, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	res, err := s.db.Exec(`
		UPDATE threads
		SET status = 'idle', updated_at = ?
		WHERE channel = ? AND status = 'working'`,
		utcNowISO(), channel,
	)
	if err != nil {
		return 0, err
	}
	return res.RowsAffected()
}

// ListThreads returns recently updated threads, optionally filtered by channel.
func (s *Store) ListThreads(channel string, limit int) ([]ThreadRecord, error) {
	if limit <= 0 {
		limit = 50
	}
	s.mu.Lock()
	defer s.mu.Unlock()

	var (
		rows *sql.Rows
		err  error
	)
	if channel == "" {
		rows, err = s.db.Query(`
			SELECT channel, thread_id, session_id, subject, last_message_id,
			       last_sender, status, created_at, updated_at
			FROM threads
			ORDER BY updated_at DESC
			LIMIT ?`,
			limit,
		)
	} else {
		rows, err = s.db.Query(`
			SELECT channel, thread_id, session_id, subject, last_message_id,
			       last_sender, status, created_at, updated_at
			FROM threads
			WHERE channel = ?
			ORDER BY updated_at DESC
			LIMIT ?`,
			channel, limit,
		)
	}
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	var out []ThreadRecord
	for rows.Next() {
		rec, err := scanThread(rows)
		if err != nil {
			return nil, err
		}
		out = append(out, rec)
	}
	return out, rows.Err()
}

// ClaimInbound atomically claims an inbound message ID; returns true only on first insert.
func (s *Store) ClaimInbound(channel, messageID, threadID, sender, status string) (bool, error) {
	if status == "" {
		status = "queued"
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	res, err := s.db.Exec(`
		INSERT OR IGNORE INTO inbound_messages (
			channel, message_id, thread_id, sender, status, received_at
		)
		VALUES (?, ?, ?, ?, ?, ?)`,
		channel, messageID, threadID, sender, status, utcNowISO(),
	)
	if err != nil {
		return false, err
	}
	n, err := res.RowsAffected()
	return n == 1, err
}

// RecordInbound is an alias for ClaimInbound.
func (s *Store) RecordInbound(channel, messageID, threadID, sender, status string) (bool, error) {
	return s.ClaimInbound(channel, messageID, threadID, sender, status)
}

// ResetQueuedInbound deletes 'queued' inbound rows for channel so crash-interrupted messages replay.
func (s *Store) ResetQueuedInbound(channel string) (int64, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	res, err := s.db.Exec(
		"DELETE FROM inbound_messages WHERE channel = ? AND status = 'queued'",
		channel,
	)
	if err != nil {
		return 0, err
	}
	return res.RowsAffected()
}

// IsInboundKnown returns true if (channel, messageID) already exists in inbound_messages.
func (s *Store) IsInboundKnown(channel, messageID string) (bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var one int
	err := s.db.QueryRow(
		"SELECT 1 FROM inbound_messages WHERE channel = ? AND message_id = ?",
		channel, messageID,
	).Scan(&one)
	if errors.Is(err, sql.ErrNoRows) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	return true, nil
}

// FilterUnknownInbound returns the subset of messageIDs not yet recorded for channel
// using batched IN queries.
func (s *Store) FilterUnknownInbound(channel string, messageIDs []string) ([]string, error) {
	if len(messageIDs) == 0 {
		return nil, nil
	}
	known := make(map[string]struct{}, len(messageIDs))
	s.mu.Lock()
	for start := 0; start < len(messageIDs); start += inClauseBatchSize {
		end := min(start+inClauseBatchSize, len(messageIDs))
		batch := messageIDs[start:end]
		placeholders := strings.Repeat("?,", len(batch)-1) + "?"
		args := make([]any, 0, len(batch)+1)
		args = append(args, channel)
		for _, mid := range batch {
			args = append(args, mid)
		}
		rows, err := s.db.Query(
			"SELECT message_id FROM inbound_messages WHERE channel = ? AND message_id IN ("+placeholders+")",
			args...,
		)
		if err != nil {
			s.mu.Unlock()
			return nil, err
		}
		for rows.Next() {
			var mid string
			if err := rows.Scan(&mid); err != nil {
				_ = rows.Close()
				s.mu.Unlock()
				return nil, err
			}
			known[mid] = struct{}{}
		}
		if err := rows.Close(); err != nil {
			s.mu.Unlock()
			return nil, err
		}
		if err := rows.Err(); err != nil {
			s.mu.Unlock()
			return nil, err
		}
	}
	s.mu.Unlock()

	out := make([]string, 0, len(messageIDs))
	for _, mid := range messageIDs {
		if _, exists := known[mid]; !exists {
			out = append(out, mid)
		}
	}
	return out, nil
}

// UpdateInboundStatus updates the processing status of a claimed inbound message.
func (s *Store) UpdateInboundStatus(channel, messageID, status string) error {
	var processedAt any
	if status == "processed" || status == "error" {
		processedAt = utcNowISO()
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	_, err := s.db.Exec(`
		UPDATE inbound_messages
		SET status = ?,
		    processed_at = COALESCE(?, processed_at)
		WHERE channel = ? AND message_id = ?`,
		status, processedAt, channel, messageID,
	)
	return err
}

// MarkProcessed marks an inbound message as 'processed'.
func (s *Store) MarkProcessed(channel, messageID string) error {
	return s.UpdateInboundStatus(channel, messageID, "processed")
}

// PruneOldOutbox deletes outbox rows older than maxAge relative to now (defaults to 7 days / time.Now()).
func (s *Store) PruneOldOutbox(maxAge time.Duration, now time.Time) (int64, error) {
	if maxAge <= 0 {
		maxAge = outboxRetention
	}
	if now.IsZero() {
		now = time.Now()
	}
	cutoff := unixSeconds(now.Add(-maxAge))
	s.mu.Lock()
	defer s.mu.Unlock()
	res, err := s.db.Exec("DELETE FROM outbox WHERE sent_at < ?", cutoff)
	if err != nil {
		return 0, err
	}
	s.lastOutboxPrune = time.Now()
	return res.RowsAffected()
}

func (s *Store) maybePruneOutboxLocked(now time.Time) {
	if !s.lastOutboxPrune.IsZero() && time.Since(s.lastOutboxPrune) < outboxPruneInterval {
		return
	}
	cutoff := unixSeconds(now.Add(-outboxRetention))
	_, _ = s.db.Exec("DELETE FROM outbox WHERE sent_at < ?", cutoff)
	s.lastOutboxPrune = time.Now()
}

// RecordOutbound records a sent outbound reply for rate-limit accounting.
func (s *Store) RecordOutbound(channel, threadID, inReplyTo, providerMessageID string) error {
	return s.RecordOutboundAt(channel, threadID, inReplyTo, providerMessageID, time.Time{})
}

// RecordOutboundAt records a sent outbound reply at a specific timestamp (or now if zero).
func (s *Store) RecordOutboundAt(channel, threadID, inReplyTo, providerMessageID string, sentAt time.Time) error {
	autoPrune := sentAt.IsZero()
	if autoPrune {
		sentAt = time.Now()
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	_, err := s.db.Exec(`
		INSERT INTO outbox (channel, thread_id, in_reply_to, provider_message_id, sent_at)
		VALUES (?, ?, ?, ?, ?)`,
		channel, threadID, nullIfEmpty(inReplyTo), nullIfEmpty(providerMessageID), unixSeconds(sentAt),
	)
	if err != nil {
		return err
	}
	if autoPrune {
		s.maybePruneOutboxLocked(sentAt)
	}
	return nil
}

// BindOutboundThread upserts the threads row with status='idle' and logs an outbox row.
func (s *Store) BindOutboundThread(channel, threadID, sessionID, subject, recipient, messageID string) (ThreadRecord, error) {
	nowISO := utcNowISO()
	ts := unixSeconds(time.Now())
	normRecipient := strings.ToLower(strings.TrimSpace(recipient))

	s.mu.Lock()
	defer s.mu.Unlock()
	tx, err := s.db.Begin()
	if err != nil {
		return ThreadRecord{}, err
	}
	defer func() { _ = tx.Rollback() }()

	rec, err := scanThread(tx.QueryRow(`
		INSERT INTO threads (
			channel, thread_id, session_id, subject, last_message_id,
			last_sender, status, created_at, updated_at
		)
		VALUES (?, ?, ?, ?, ?, ?, 'idle', ?, ?)
		ON CONFLICT(channel, thread_id) DO UPDATE SET
			session_id = excluded.session_id,
			subject = excluded.subject,
			last_message_id = COALESCE(excluded.last_message_id, threads.last_message_id),
			last_sender = COALESCE(excluded.last_sender, threads.last_sender),
			status = 'idle',
			updated_at = excluded.updated_at
		RETURNING channel, thread_id, session_id, subject, last_message_id,
		          last_sender, status, created_at, updated_at`,
		channel, threadID, sessionID, subject,
		nullIfEmpty(messageID), nullIfEmpty(normRecipient),
		nowISO, nowISO,
	))
	if err != nil {
		return ThreadRecord{}, err
	}
	if _, err := tx.Exec(`
		INSERT INTO outbox (channel, thread_id, in_reply_to, provider_message_id, sent_at)
		VALUES (?, ?, NULL, ?, ?)`,
		channel, threadID, nullIfEmpty(messageID), ts,
	); err != nil {
		return ThreadRecord{}, err
	}
	if err := tx.Commit(); err != nil {
		return ThreadRecord{}, err
	}
	return rec, nil
}

// CountRecentOutbound counts outbound replies sent in threadID during the trailing window.
func (s *Store) CountRecentOutbound(channel, threadID string, window time.Duration, now time.Time) (int, error) {
	if window <= 0 {
		window = time.Hour
	}
	if now.IsZero() {
		now = time.Now()
	}
	cutoff := unixSeconds(now.Add(-window))
	s.mu.Lock()
	defer s.mu.Unlock()
	var cnt int
	err := s.db.QueryRow(`
		SELECT COUNT(*) FROM outbox
		WHERE channel = ? AND thread_id = ? AND sent_at >= ?`,
		channel, threadID, cutoff,
	).Scan(&cnt)
	return cnt, err
}
