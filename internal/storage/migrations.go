package storage

import (
	"context"
	"database/sql"
	"fmt"
	"time"
)

// Non-destructive core schema statements matching Python Quartz's v14 schema.
// All statements use IF NOT EXISTS so opening an existing Python quartz.db
// preserves every table, row, and migration record.
var schemaTableStatements = []string{
	`CREATE TABLE IF NOT EXISTS schema_migrations (
		version INTEGER PRIMARY KEY,
		name TEXT NOT NULL,
		applied_at REAL NOT NULL
	)`,
	`CREATE TABLE IF NOT EXISTS meta (
		key TEXT PRIMARY KEY,
		value TEXT NOT NULL,
		updated_at REAL NOT NULL
	)`,
	`CREATE TABLE IF NOT EXISTS sessions_index (
		session_id TEXT PRIMARY KEY,
		cwd TEXT NOT NULL,
		origin TEXT NOT NULL,
		title TEXT NOT NULL DEFAULT '',
		name TEXT NOT NULL DEFAULT '',
		has_messages INTEGER NOT NULL DEFAULT 0,
		message_count INTEGER NOT NULL DEFAULT 0,
		last_user_preview TEXT NOT NULL DEFAULT '',
		content_chars INTEGER NOT NULL DEFAULT 0,
		inode INTEGER NOT NULL DEFAULT 0,
		mtime_ns INTEGER NOT NULL DEFAULT 0,
		file_size INTEGER NOT NULL DEFAULT 0,
		updated_at REAL NOT NULL
	)`,
	`CREATE TABLE IF NOT EXISTS usage_events (
		id INTEGER PRIMARY KEY AUTOINCREMENT,
		ts REAL NOT NULL,
		session_id TEXT,
		run_id TEXT,
		provider TEXT NOT NULL DEFAULT '',
		model TEXT NOT NULL DEFAULT '',
		input_tokens INTEGER NOT NULL DEFAULT 0,
		output_tokens INTEGER NOT NULL DEFAULT 0,
		cache_read_tokens INTEGER NOT NULL DEFAULT 0,
		cache_write_tokens INTEGER NOT NULL DEFAULT 0,
		cost_usd REAL NOT NULL DEFAULT 0.0
	)`,
}

var schemaIndexStatements = []string{
	`CREATE INDEX IF NOT EXISTS idx_usage_events_ts ON usage_events (ts DESC)`,
	`CREATE INDEX IF NOT EXISTS idx_usage_events_session_cover ON usage_events (session_id, provider, model, cost_usd, input_tokens, output_tokens, cache_read_tokens)`,
	`CREATE INDEX IF NOT EXISTS idx_usage_events_ts_cover ON usage_events (ts, provider, model, cost_usd, input_tokens, output_tokens, cache_read_tokens)`,
	`CREATE INDEX IF NOT EXISTS idx_usage_events_provider_model_cover ON usage_events (provider, model, ts, cost_usd, input_tokens, output_tokens, cache_read_tokens)`,
	`CREATE INDEX IF NOT EXISTS idx_sessions_content_chars ON sessions_index (content_chars, session_id)`,
	`CREATE INDEX IF NOT EXISTS idx_sessions_has_msg_updated ON sessions_index (has_messages, updated_at DESC, session_id DESC)`,
	`CREATE INDEX IF NOT EXISTS idx_sessions_has_msg_cwd_updated ON sessions_index (has_messages, cwd, updated_at DESC, session_id DESC)`,
	`CREATE INDEX IF NOT EXISTS idx_sessions_has_msg_cwd_name_updated ON sessions_index (has_messages, cwd, name, updated_at DESC, session_id DESC)`,
}

func (q *QuartzDB) readSchemaVersion(ctx context.Context) int {
	var ver int
	err := q.db.QueryRowContext(ctx, "SELECT COALESCE(MAX(version), 0) FROM schema_migrations").Scan(&ver)
	if err != nil {
		return 0
	}
	return ver
}

func (q *QuartzDB) ensureSchema(ctx context.Context) (int, error) {
	// Fast path: if the DB is already at or newer than CurrentSchemaVersion,
	// avoid taking a write lock on every open.
	if ver := q.readSchemaVersion(ctx); ver >= CurrentSchemaVersion {
		return ver, nil
	}

	var resultVer int
	err := q.WriteTx(ctx, func(conn *sql.Conn) error {
		for _, stmt := range schemaTableStatements {
			if _, err := conn.ExecContext(ctx, stmt); err != nil {
				return fmt.Errorf("storage: ensure table: %w", err)
			}
		}

		// Ensure optional sessions_fts virtual table exists without failing if FTS5 is absent.
		_, _ = conn.ExecContext(ctx, `CREATE VIRTUAL TABLE IF NOT EXISTS sessions_fts USING fts5(
			session_id UNINDEXED,
			title,
			content,
			tokenize='unicode61'
		)`)

		// Upgrade any pre-v11 sessions_index missing newer columns non-destructively.
		existingCols, err := tableColumns(ctx, conn, "sessions_index")
		if err != nil {
			return err
		}
		for _, col := range []struct{ name, ddl string }{
			{"name", "TEXT NOT NULL DEFAULT ''"},
			{"message_count", "INTEGER NOT NULL DEFAULT 0"},
			{"last_user_preview", "TEXT NOT NULL DEFAULT ''"},
			{"content_chars", "INTEGER NOT NULL DEFAULT 0"},
			{"inode", "INTEGER NOT NULL DEFAULT 0"},
		} {
			if !existingCols[col.name] {
				if _, err := conn.ExecContext(ctx, fmt.Sprintf("ALTER TABLE sessions_index ADD COLUMN %s %s", col.name, col.ddl)); err != nil {
					return fmt.Errorf("storage: add sessions_index.%s: %w", col.name, err)
				}
			}
		}

		for _, stmt := range schemaIndexStatements {
			if _, err := conn.ExecContext(ctx, stmt); err != nil {
				return fmt.Errorf("storage: ensure index: %w", err)
			}
		}

		// Record schema version only if this is a fresh DB (no migrations yet).
		var cur int
		if err := conn.QueryRowContext(ctx, "SELECT COALESCE(MAX(version), 0) FROM schema_migrations").Scan(&cur); err != nil {
			return fmt.Errorf("storage: query schema_migrations: %w", err)
		}
		if cur == 0 {
			now := float64(time.Now().UnixNano()) / 1e9
			if _, err := conn.ExecContext(ctx,
				"INSERT OR IGNORE INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
				CurrentSchemaVersion,
				"go_initial_compatible_schema_v14",
				now,
			); err != nil {
				return fmt.Errorf("storage: insert schema_migrations: %w", err)
			}
			cur = CurrentSchemaVersion
		}
		resultVer = cur
		return nil
	})
	if err != nil {
		return 0, err
	}
	return resultVer, nil
}

func tableColumns(ctx context.Context, conn *sql.Conn, table string) (map[string]bool, error) {
	rows, err := conn.QueryContext(ctx, fmt.Sprintf("PRAGMA table_info(%s)", table))
	if err != nil {
		return nil, fmt.Errorf("storage: table_info(%s): %w", table, err)
	}
	defer func() { _ = rows.Close() }()

	cols := make(map[string]bool)
	for rows.Next() {
		var (
			cid       int
			name      string
			colType   string
			notNull   int
			dfltValue sql.NullString
			pk        int
		)
		if err := rows.Scan(&cid, &name, &colType, &notNull, &dfltValue, &pk); err != nil {
			return nil, fmt.Errorf("storage: scan table_info(%s): %w", table, err)
		}
		cols[name] = true
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	return cols, nil
}
