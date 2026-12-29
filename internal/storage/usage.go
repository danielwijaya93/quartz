package storage

import (
	"context"
	"database/sql"
	"fmt"
	"time"
)

// UsageRecord represents one LLM usage event persisted in usage_events.
type UsageRecord struct {
	SessionID        string
	RunID            string
	Provider         string
	Model            string
	InputTokens      int
	OutputTokens     int
	CacheReadTokens  int
	CacheWriteTokens int
	CostUSD          float64
	Timestamp        float64 // Unix seconds; defaults to now when <= 0
}

// UsageSummary holds aggregated token and USD cost totals.
type UsageSummary struct {
	TotalCostUSD          float64
	TotalInputTokens      int
	TotalOutputTokens     int
	TotalCacheReadTokens  int
	TotalCacheWriteTokens int
	EventCount            int
}

// RecordUsage inserts one usage event inside an explicit BEGIN IMMEDIATE transaction.
func (q *QuartzDB) RecordUsage(ctx context.Context, rec UsageRecord) error {
	ts := rec.Timestamp
	if ts <= 0 {
		ts = float64(time.Now().UnixNano()) / 1e9
	}
	var sessionID, runID sql.NullString
	if rec.SessionID != "" {
		sessionID = sql.NullString{String: rec.SessionID, Valid: true}
	}
	if rec.RunID != "" {
		runID = sql.NullString{String: rec.RunID, Valid: true}
	}
	clampInt := func(v int) int {
		if v < 0 {
			return 0
		}
		return v
	}
	cost := rec.CostUSD
	if cost < 0 {
		cost = 0
	}

	return q.WriteTx(ctx, func(conn *sql.Conn) error {
		_, err := conn.ExecContext(ctx, `
			INSERT INTO usage_events (
				ts, session_id, run_id, provider, model,
				input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd
			) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
			ts,
			sessionID,
			runID,
			rec.Provider,
			rec.Model,
			clampInt(rec.InputTokens),
			clampInt(rec.OutputTokens),
			clampInt(rec.CacheReadTokens),
			clampInt(rec.CacheWriteTokens),
			cost,
		)
		if err != nil {
			return fmt.Errorf("storage: insert usage_event: %w", err)
		}
		return nil
	})
}

// GetSessionUsageSummary returns aggregated token and cost totals for one session.
func (q *QuartzDB) GetSessionUsageSummary(ctx context.Context, sessionID string) (UsageSummary, error) {
	var s UsageSummary
	err := q.db.QueryRowContext(ctx, `
		SELECT
			COALESCE(SUM(cost_usd), 0.0),
			COALESCE(SUM(input_tokens), 0),
			COALESCE(SUM(output_tokens), 0),
			COALESCE(SUM(cache_read_tokens), 0),
			COALESCE(SUM(cache_write_tokens), 0),
			COUNT(*)
		FROM usage_events
		WHERE session_id = ?`,
		sessionID,
	).Scan(
		&s.TotalCostUSD,
		&s.TotalInputTokens,
		&s.TotalOutputTokens,
		&s.TotalCacheReadTokens,
		&s.TotalCacheWriteTokens,
		&s.EventCount,
	)
	if err != nil {
		return UsageSummary{}, fmt.Errorf("storage: query session usage summary: %w", err)
	}
	return s, nil
}
