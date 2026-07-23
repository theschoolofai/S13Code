package push

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"
)

type memLedger struct {
	mu   sync.Mutex
	rows map[string]struct {
		delivered bool
		attempts  int
	}
}

func (m *memLedger) Delivery(eventID string) (bool, int) {
	m.mu.Lock()
	defer m.mu.Unlock()
	row, ok := m.rows[eventID]
	if !ok {
		return false, 0
	}
	return row.delivered, row.attempts
}

func (m *memLedger) RecordDelivery(eventID, _ string, delivered bool, attempts int, _ string) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.rows == nil {
		m.rows = map[string]struct {
			delivered bool
			attempts  int
		}{}
	}
	m.rows[eventID] = struct {
		delivered bool
		attempts  int
	}{delivered: delivered, attempts: attempts}
}

func TestNotifyRetriesThenSuppressesDuplicate(t *testing.T) {
	var (
		mu    sync.Mutex
		calls []struct {
			body   []byte
			header http.Header
		}
	)
	failuresLeft := 2
	receiver := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		mu.Lock()
		calls = append(calls, struct {
			body   []byte
			header http.Header
		}{body: append([]byte(nil), body...), header: r.Header.Clone()})
		left := failuresLeft
		if failuresLeft > 0 {
			failuresLeft--
		}
		mu.Unlock()
		if left > 0 {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		w.WriteHeader(http.StatusNoContent)
	}))
	defer receiver.Close()

	ledger := &memLedger{}
	n := &Notifier{
		HTTP:     receiver.Client(),
		Secret:   "webhook-secret",
		Attempts: 4,
		Backoff:  0,
		Ledger:   ledger,
	}
	wire := map[string]any{
		"kind": "task",
		"id":   "task-1",
		"status": map[string]any{
			"state":     "completed",
			"timestamp": "2026-01-01T00:00:00Z",
		},
	}
	if err := n.Notify(receiver.URL, "receiver-token", "task-1", wire); err != nil {
		t.Fatalf("notify: %v", err)
	}
	mu.Lock()
	count := len(calls)
	mu.Unlock()
	if count != 3 {
		t.Fatalf("want 3 calls (2 fail + 1 ok), got %d", count)
	}
	last := calls[len(calls)-1]
	if last.header.Get("Authorization") != "Bearer receiver-token" {
		t.Fatalf("auth=%q", last.header.Get("Authorization"))
	}
	mac := hmac.New(sha256.New, []byte("webhook-secret"))
	_, _ = mac.Write(last.body)
	wantSig := "sha256=" + hex.EncodeToString(mac.Sum(nil))
	if last.header.Get("A2A-Signature") != wantSig {
		t.Fatalf("sig=%q want %q", last.header.Get("A2A-Signature"), wantSig)
	}
	keys := map[string]struct{}{}
	for _, call := range calls {
		keys[call.header.Get("Idempotency-Key")] = struct{}{}
	}
	if len(keys) != 1 {
		t.Fatalf("idempotency keys=%v", keys)
	}

	if err := n.Notify(receiver.URL, "receiver-token", "task-1", wire); err != nil {
		t.Fatalf("renotify: %v", err)
	}
	mu.Lock()
	after := len(calls)
	mu.Unlock()
	if after != 3 {
		t.Fatalf("duplicate push leaked: calls=%d", after)
	}

	var event map[string]any
	if err := json.Unmarshal(last.body, &event); err != nil {
		t.Fatalf("body json: %v", err)
	}
	if event["method"] != "tasks/statusUpdate" {
		t.Fatalf("method=%v", event["method"])
	}
}

func TestNotifyNoopWithoutCallback(t *testing.T) {
	n := &Notifier{HTTP: http.DefaultClient, Ledger: &memLedger{}, Attempts: 1, Backoff: time.Millisecond}
	if err := n.Notify("", "", "t", map[string]any{}); err != nil {
		t.Fatalf("err=%v", err)
	}
}
