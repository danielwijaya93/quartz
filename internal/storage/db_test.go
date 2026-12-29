package storage

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
)

func TestDefaultDBPathHonorsEnv(t *testing.T) {
	custom := filepath.Join(t.TempDir(), "custom.db")
	t.Setenv("QUARTZ_DB_PATH", custom)

	got, err := DefaultDBPath()
	if err != nil {
		t.Fatalf("DefaultDBPath: %v", err)
	}
	if got != custom {
		t.Fatalf("DefaultDBPath() = %q, want %q", got, custom)
	}
}

func TestOpenWALPragmasAndPermissions(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "quartz-sub")
	dbPath := filepath.Join(dir, "quartz.db")

	db, err := Open(dbPath)
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	defer func() { _ = db.Close() }()

	if db.SchemaVersion() != CurrentSchemaVersion {
		t.Fatalf("SchemaVersion = %d, want %d", db.SchemaVersion(), CurrentSchemaVersion)
	}

	var journalMode string
	if err := db.DB().QueryRow("PRAGMA journal_mode").Scan(&journalMode); err != nil {
		t.Fatalf("PRAGMA journal_mode: %v", err)
	}
	if strings.ToLower(journalMode) != "wal" {
		t.Fatalf("journal_mode = %q, want wal", journalMode)
	}

	var busyTimeout int
	if err := db.DB().QueryRow("PRAGMA busy_timeout").Scan(&busyTimeout); err != nil {
		t.Fatalf("PRAGMA busy_timeout: %v", err)
	}
	if busyTimeout != DefaultBusyTimeoutMS {
		t.Fatalf("busy_timeout = %d, want %d", busyTimeout, DefaultBusyTimeoutMS)
	}

	var fk int
	if err := db.DB().QueryRow("PRAGMA foreign_keys").Scan(&fk); err != nil {
		t.Fatalf("PRAGMA foreign_keys: %v", err)
	}
	if fk != 1 {
		t.Fatalf("foreign_keys = %d, want 1", fk)
	}

	dirInfo, err := os.Stat(dir)
	if err != nil {
		t.Fatalf("stat dir: %v", err)
	}
	if perm := dirInfo.Mode().Perm(); perm != 0o700 {
		t.Fatalf("dir perm = %o, want 700", perm)
	}

	fileInfo, err := os.Stat(dbPath)
	if err != nil {
		t.Fatalf("stat db: %v", err)
	}
	if perm := fileInfo.Mode().Perm(); perm != 0o600 {
		t.Fatalf("db perm = %o, want 600", perm)
	}

	if err := db.HealthCheck(context.Background()); err != nil {
		t.Fatalf("HealthCheck: %v", err)
	}
}

func TestNonDestructivePythonSchemaCompatibility(t *testing.T) {
	dbPath := filepath.Join(t.TempDir(), "quartz.db")

	// Seed a DB resembling an existing Python Quartz database.
	seed, err := sql.Open("sqlite", "file:"+filepath.ToSlash(dbPath))
	if err != nil {
		t.Fatalf("seed open: %v", err)
	}
	stmts := []string{
		`CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at REAL NOT NULL)`,
		`INSERT INTO schema_migrations VALUES (14, 'invalidate_session_index_for_origin_backfill_v14', 1700000000.0)`,
		`CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL)`,
		`INSERT INTO meta VALUES ('theme', 'dark', 1700000000.0)`,
		`CREATE TABLE sessions_index (
			session_id TEXT PRIMARY KEY, cwd TEXT NOT NULL, origin TEXT NOT NULL,
			title TEXT NOT NULL DEFAULT '', name TEXT NOT NULL DEFAULT '',
			has_messages INTEGER NOT NULL DEFAULT 0, message_count INTEGER NOT NULL DEFAULT 0,
			last_user_preview TEXT NOT NULL DEFAULT '', content_chars INTEGER NOT NULL DEFAULT 0,
			inode INTEGER NOT NULL DEFAULT 0, mtime_ns INTEGER NOT NULL DEFAULT 0,
			file_size INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL
		)`,
		`INSERT INTO sessions_index (session_id, cwd, origin, title, updated_at) VALUES ('s-py', '/tmp', 'cli', 'Existing Python Session', 1700000000.0)`,
		`CREATE TABLE usage_events (
			id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, session_id TEXT, run_id TEXT,
			provider TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '',
			input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
			cache_read_tokens INTEGER NOT NULL DEFAULT 0, cache_write_tokens INTEGER NOT NULL DEFAULT 0,
			cost_usd REAL NOT NULL DEFAULT 0.0
		)`,
		`INSERT INTO usage_events (ts, session_id, provider, model, input_tokens, output_tokens, cost_usd)
		 VALUES (1700000000.0, 's-py', 'openai', 'gpt-5', 100, 20, 0.01)`,
	}
	for _, s := range stmts {
		if _, err := seed.Exec(s); err != nil {
			_ = seed.Close()
			t.Fatalf("seed exec %q: %v", s, err)
		}
	}
	_ = seed.Close()

	db, err := Open(dbPath)
	if err != nil {
		t.Fatalf("Open existing python db: %v", err)
	}
	defer func() { _ = db.Close() }()

	if db.SchemaVersion() != 14 {
		t.Fatalf("SchemaVersion = %d, want 14", db.SchemaVersion())
	}

	var theme string
	if err := db.DB().QueryRow("SELECT value FROM meta WHERE key = 'theme'").Scan(&theme); err != nil {
		t.Fatalf("read meta: %v", err)
	}
	if theme != "dark" {
		t.Fatalf("meta theme = %q, want dark", theme)
	}

	var title string
	if err := db.DB().QueryRow("SELECT title FROM sessions_index WHERE session_id = 's-py'").Scan(&title); err != nil {
		t.Fatalf("read sessions_index: %v", err)
	}
	if title != "Existing Python Session" {
		t.Fatalf("title = %q, want Existing Python Session", title)
	}

	summary, err := db.GetSessionUsageSummary(context.Background(), "s-py")
	if err != nil {
		t.Fatalf("GetSessionUsageSummary: %v", err)
	}
	if summary.EventCount != 1 || summary.TotalInputTokens != 100 || summary.TotalOutputTokens != 20 {
		t.Fatalf("unexpected summary: %+v", summary)
	}
}

func TestWriteTxRollbackOnError(t *testing.T) {
	db, err := Open(filepath.Join(t.TempDir(), "quartz.db"))
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	defer func() { _ = db.Close() }()

	sentinel := errors.New("boom")
	err = db.WriteTx(context.Background(), func(conn *sql.Conn) error {
		if _, err := conn.ExecContext(context.Background(),
			"INSERT INTO meta (key, value, updated_at) VALUES ('k1', 'v1', 1.0)"); err != nil {
			return err
		}
		return sentinel
	})
	if !errors.Is(err, sentinel) {
		t.Fatalf("err = %v, want sentinel", err)
	}

	var count int
	if err := db.DB().QueryRow("SELECT COUNT(*) FROM meta WHERE key = 'k1'").Scan(&count); err != nil {
		t.Fatalf("count meta: %v", err)
	}
	if count != 0 {
		t.Fatalf("count = %d, want 0 after rollback", count)
	}
}

func TestWALConcurrentReadWrite(t *testing.T) {
	db, err := Open(filepath.Join(t.TempDir(), "quartz.db"))
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	defer func() { _ = db.Close() }()

	ctx := context.Background()
	const writers = 4
	const writesPerWriter = 15
	const readers = 4

	var wg sync.WaitGroup
	errCh := make(chan error, writers+readers)

	for w := 0; w < writers; w++ {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			for i := 0; i < writesPerWriter; i++ {
				if err := db.RecordUsage(ctx, UsageRecord{
					SessionID:    fmt.Sprintf("sess-%d", id),
					Provider:     "mock",
					Model:        "mock-1",
					InputTokens:  10,
					OutputTokens: 5,
					CostUSD:      0.001,
				}); err != nil {
					errCh <- err
					return
				}
			}
		}(w)
	}

	for r := 0; r < readers; r++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := 0; i < writesPerWriter*2; i++ {
				var count int
				if err := db.DB().QueryRowContext(ctx, "SELECT COUNT(*) FROM usage_events").Scan(&count); err != nil {
					errCh <- err
					return
				}
			}
		}()
	}

	wg.Wait()
	close(errCh)
	for err := range errCh {
		t.Fatalf("concurrent error: %v", err)
	}

	var total int
	if err := db.DB().QueryRowContext(ctx, "SELECT COUNT(*) FROM usage_events").Scan(&total); err != nil {
		t.Fatalf("final count: %v", err)
	}
	want := writers * writesPerWriter
	if total != want {
		t.Fatalf("total usage_events = %d, want %d", total, want)
	}
}
