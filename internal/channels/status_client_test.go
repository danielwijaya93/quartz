package channels

import (
	"context"
	"encoding/json"
	"net"
	"net/http"
	"path/filepath"
	"testing"
)

func TestStatusClient_UnixSocketAndNoOp(t *testing.T) {
	// Graceful no-op when socket does not exist
	missing := NewStatusClient(filepath.Join(t.TempDir(), "missing.sock"))
	if err := missing.SetStatus(context.Background(), "<m1@example.com>", "qz-running"); err != nil {
		t.Fatalf("expected nil on missing socket, got %v", err)
	}

	sockPath := filepath.Join(t.TempDir(), "status.sock")
	ln, err := net.Listen("unix", sockPath)
	if err != nil {
		t.Fatalf("listen unix: %v", err)
	}
	defer ln.Close()

	var gotPaths []string
	var gotStatus string
	srv := &http.Server{
		Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			gotPaths = append(gotPaths, r.Method+" "+r.URL.Path)
			if r.URL.Path == "/v1/status" {
				var body map[string]string
				_ = json.NewDecoder(r.Body).Decode(&body)
				gotStatus = body["status"]
			}
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"ok":true}`))
		}),
	}
	go func() { _ = srv.Serve(ln) }()
	defer srv.Close()

	client := NewStatusClient(sockPath)
	if err := client.SetStatus(context.Background(), "<m1@example.com>", "qz-running"); err != nil {
		t.Fatalf("SetStatus: %v", err)
	}
	if err := client.UpsertProgress(context.Background(), ProgressDraftPayload{
		RFCMessageID: "<m1@example.com>",
		AgentName:    "Agy",
		Status:       "qz-running",
		Steps:        []ProgressStep{{State: "active", Text: "Working..."}},
	}); err != nil {
		t.Fatalf("UpsertProgress: %v", err)
	}
	if err := client.DeleteProgress(context.Background(), "<m1@example.com>"); err != nil {
		t.Fatalf("DeleteProgress: %v", err)
	}

	if gotStatus != "qz-running" {
		t.Fatalf("expected status=qz-running, got %q", gotStatus)
	}
	if len(gotPaths) != 3 ||
		gotPaths[0] != "POST /v1/status" ||
		gotPaths[1] != "POST /v1/progress" ||
		gotPaths[2] != "DELETE /v1/progress" {
		t.Fatalf("unexpected requests: %#v", gotPaths)
	}
}
