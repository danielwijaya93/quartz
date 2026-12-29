// Package storage provides a pure-Go SQLite WAL database engine compatible
// with existing Python Quartz operational state databases (~/.quartz/quartz.db).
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

	_ "modernc.org/sqlite"
)

const (
	// DefaultBusyTimeoutMS matches Python Quartz's DEFAULT_BUSY_TIMEOUT_MS.
	DefaultBusyTimeoutMS = 5000

	// CurrentSchemaVersion matches Python Quartz's CURRENT_SCHEMA_VERSION.
	CurrentSchemaVersion = 14
)

var (
	// ErrClosed is returned when an operation is attempted on a closed QuartzDB.
	ErrClosed = errors.New("storage: database is closed")
)

// Options configures how a QuartzDB instance is opened.
type Options struct {
	// BusyTimeoutMS sets SQLite's busy_timeout PRAGMA in milliseconds.
	// Values <= 0 default to DefaultBusyTimeoutMS; minimum effective value is 100.
	BusyTimeoutMS int
	// SkipMigrations skips creating tables/indexes when true (useful for read-only inspection).
	SkipMigrations bool
}

// QuartzDB wraps a pure-Go SQLite WAL connection pool with explicit
// BEGIN IMMEDIATE write transactions and non-destructive schema compatibility.
type QuartzDB struct {
	path          string
	busyTimeoutMS int
	db            *sql.DB

	mu            sync.Mutex // guards closed
	writeMu       sync.Mutex // serializes in-process BEGIN IMMEDIATE transactions
	closed        bool
	schemaVersion int
}

// DefaultDBPath returns the path to Quartz's SQLite database, honoring QUARTZ_DB_PATH.
func DefaultDBPath() (string, error) {
	if override := strings.TrimSpace(os.Getenv("QUARTZ_DB_PATH")); override != "" {
		return expandPath(override)
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return "", fmt.Errorf("storage: resolve home dir: %w", err)
	}
	return filepath.Abs(filepath.Join(home, ".quartz", "quartz.db"))
}

func expandPath(p string) (string, error) {
	if p == "~" || strings.HasPrefix(p, "~/") {
		home, err := os.UserHomeDir()
		if err != nil {
			return "", fmt.Errorf("storage: resolve home dir: %w", err)
		}
		if p == "~" {
			p = home
		} else {
			p = filepath.Join(home, p[2:])
		}
	}
	return filepath.Abs(p)
}

func chmodBestEffort(path string, mode os.FileMode) {
	_ = os.Chmod(path, mode)
}

// Open opens or creates a QuartzDB at path (or DefaultDBPath when path is empty)
// using default options.
func Open(path string) (*QuartzDB, error) {
	return OpenWithOptions(path, Options{})
}

// OpenWithOptions opens or creates a QuartzDB at path (or DefaultDBPath when
// path is empty) with explicit options.
func OpenWithOptions(path string, opts Options) (*QuartzDB, error) {
	var err error
	if strings.TrimSpace(path) == "" {
		path, err = DefaultDBPath()
		if err != nil {
			return nil, err
		}
	} else {
		path, err = expandPath(path)
		if err != nil {
			return nil, err
		}
	}

	busyTimeout := opts.BusyTimeoutMS
	if busyTimeout <= 0 {
		busyTimeout = DefaultBusyTimeoutMS
	}
	if busyTimeout < 100 {
		busyTimeout = 100
	}

	parent := filepath.Dir(path)
	if err := os.MkdirAll(parent, 0o700); err != nil {
		return nil, fmt.Errorf("storage: create database directory %s: %w", parent, err)
	}
	chmodBestEffort(parent, 0o700)

	dsn := fmt.Sprintf(
		"file:%s?_pragma=busy_timeout(%d)&_pragma=journal_mode(WAL)&_pragma=synchronous(NORMAL)&_pragma=foreign_keys(ON)&_pragma=temp_store(MEMORY)",
		filepath.ToSlash(path),
		busyTimeout,
	)
	sqlDB, err := sql.Open("sqlite", dsn)
	if err != nil {
		return nil, fmt.Errorf("storage: open sqlite database %s: %w", path, err)
	}

	// Ensure initial connection is live and pragmas are applied.
	ctx := context.Background()
	if err := sqlDB.PingContext(ctx); err != nil {
		_ = sqlDB.Close()
		return nil, fmt.Errorf("storage: ping sqlite database %s: %w", path, err)
	}

	q := &QuartzDB{
		path:          path,
		busyTimeoutMS: busyTimeout,
		db:            sqlDB,
	}

	// Apply explicit pragmas on a connection in case driver DSN params were ignored.
	if err := q.applyPragmas(ctx); err != nil {
		_ = sqlDB.Close()
		return nil, err
	}

	q.applyFilePermissions()

	if !opts.SkipMigrations {
		ver, err := q.ensureSchema(ctx)
		if err != nil {
			_ = sqlDB.Close()
			return nil, err
		}
		q.schemaVersion = ver
	} else {
		q.schemaVersion = q.readSchemaVersion(ctx)
	}

	q.applyFilePermissions()
	return q, nil
}

func (q *QuartzDB) applyPragmas(ctx context.Context) error {
	pragmas := []string{
		fmt.Sprintf("PRAGMA busy_timeout = %d", q.busyTimeoutMS),
		"PRAGMA journal_mode = WAL",
		"PRAGMA synchronous = NORMAL",
		"PRAGMA foreign_keys = ON",
		"PRAGMA temp_store = MEMORY",
	}
	for _, stmt := range pragmas {
		if _, err := q.db.ExecContext(ctx, stmt); err != nil {
			return fmt.Errorf("storage: %s: %w", stmt, err)
		}
	}
	return nil
}

func (q *QuartzDB) applyFilePermissions() {
	if _, err := os.Stat(q.path); err == nil {
		chmodBestEffort(q.path, 0o600)
	}
	for _, suffix := range []string{"-wal", "-shm"} {
		sidecar := q.path + suffix
		if _, err := os.Stat(sidecar); err == nil {
			chmodBestEffort(sidecar, 0o600)
		}
	}
}

// Path returns the resolved absolute path of the SQLite database file.
func (q *QuartzDB) Path() string {
	return q.path
}

// DB returns the underlying *sql.DB handle for read/query operations.
func (q *QuartzDB) DB() *sql.DB {
	return q.db
}

// SchemaVersion returns the highest schema version recorded in schema_migrations.
func (q *QuartzDB) SchemaVersion() int {
	q.mu.Lock()
	defer q.mu.Unlock()
	return q.schemaVersion
}

// Closed reports whether Close has been called.
func (q *QuartzDB) Closed() bool {
	q.mu.Lock()
	defer q.mu.Unlock()
	return q.closed
}

// WriteTx executes fn inside an explicit BEGIN IMMEDIATE transaction.
// In-process writes are serialized with writeMu to prevent intra-process
// SQLITE_BUSY upgrades; cross-process writers rely on busy_timeout.
func (q *QuartzDB) WriteTx(ctx context.Context, fn func(conn *sql.Conn) error) error {
	q.mu.Lock()
	if q.closed {
		q.mu.Unlock()
		return ErrClosed
	}
	q.mu.Unlock()

	q.writeMu.Lock()
	defer q.writeMu.Unlock()

	conn, err := q.db.Conn(ctx)
	if err != nil {
		return fmt.Errorf("storage: acquire write connection: %w", err)
	}
	defer func() { _ = conn.Close() }()

	if _, err := conn.ExecContext(ctx, "BEGIN IMMEDIATE"); err != nil {
		return fmt.Errorf("storage: BEGIN IMMEDIATE: %w", err)
	}

	committed := false
	defer func() {
		if !committed {
			_, _ = conn.ExecContext(context.Background(), "ROLLBACK")
		}
	}()

	if err := fn(conn); err != nil {
		return err
	}

	if _, err := conn.ExecContext(ctx, "COMMIT"); err != nil {
		return fmt.Errorf("storage: COMMIT: %w", err)
	}
	committed = true
	return nil
}

// HealthCheck verifies the database responds to a quick read query.
func (q *QuartzDB) HealthCheck(ctx context.Context) error {
	q.mu.Lock()
	if q.closed {
		q.mu.Unlock()
		return ErrClosed
	}
	q.mu.Unlock()

	var one int
	if err := q.db.QueryRowContext(ctx, "SELECT 1").Scan(&one); err != nil {
		return fmt.Errorf("storage: health check: %w", err)
	}
	if one != 1 {
		return fmt.Errorf("storage: health check returned %d", one)
	}
	return nil
}

// WALCheckpoint runs PRAGMA wal_checkpoint(mode) and returns
// (busy, logFrames, checkpointedFrames).
func (q *QuartzDB) WALCheckpoint(ctx context.Context, mode string) (busy, logFrames, checkpointed int, err error) {
	if mode == "" {
		mode = "PASSIVE"
	}
	switch strings.ToUpper(mode) {
	case "PASSIVE", "FULL", "RESTART", "TRUNCATE":
		mode = strings.ToUpper(mode)
	default:
		return 0, 0, 0, fmt.Errorf("storage: invalid checkpoint mode %q", mode)
	}
	err = q.db.QueryRowContext(ctx, "PRAGMA wal_checkpoint("+mode+")").Scan(&busy, &logFrames, &checkpointed)
	if err != nil {
		return 0, 0, 0, fmt.Errorf("storage: wal_checkpoint(%s): %w", mode, err)
	}
	return busy, logFrames, checkpointed, nil
}

// Close performs a best-effort PASSIVE WAL checkpoint and closes the database pool.
func (q *QuartzDB) Close() error {
	q.mu.Lock()
	if q.closed {
		q.mu.Unlock()
		return nil
	}
	q.closed = true
	q.mu.Unlock()

	_, _, _, _ = q.WALCheckpoint(context.Background(), "PASSIVE")
	return q.db.Close()
}
