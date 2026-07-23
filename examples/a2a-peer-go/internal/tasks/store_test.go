package tasks

import (
	"path/filepath"
	"testing"
	"time"
)

func TestSlowDelayParsing(t *testing.T) {
	if got := SlowDelay("slow 350ms please"); got != 350*time.Millisecond {
		t.Fatalf("got %v", got)
	}
	if got := SlowDelay("slow:100ms"); got != 100*time.Millisecond {
		t.Fatalf("got %v", got)
	}
	if got := SlowDelay("slow work"); got != 200*time.Millisecond {
		t.Fatalf("default got %v", got)
	}
}

func TestCompleteIfActiveIgnoresCanceled(t *testing.T) {
	store := NewStore()
	task := &Task{ID: "t1", ContextID: "c1", Text: "slow", State: StateCanceled, UpdatedAt: time.Now().UTC()}
	store.Put(task)
	if _, ok := store.CompleteIfActive("t1", "late"); ok {
		t.Fatal("expected late complete to be rejected")
	}
	got, _ := store.Get("t1")
	if got.State != StateCanceled {
		t.Fatalf("state=%s", got.State)
	}
}

func TestSQLiteSurvivesReopen(t *testing.T) {
	path := filepath.Join(t.TempDir(), "tasks.sqlite")
	first, err := Open(path)
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	task := &Task{
		ID: "t-durable", ContextID: "c1", Text: "slow 500ms durable",
		State: StateWorking, UpdatedAt: time.Now().UTC(),
		CallbackURL: "http://callback.test/a2a", CallbackToken: "tok",
	}
	first.Put(task)
	first.RecordDelivery("evt-1", "t-durable", true, 2, "")
	if err := first.Close(); err != nil {
		t.Fatalf("Close: %v", err)
	}

	second, err := Open(path)
	if err != nil {
		t.Fatalf("reopen: %v", err)
	}
	defer second.Close()
	got, ok := second.Get("t-durable")
	if !ok {
		t.Fatal("missing task after reopen")
	}
	if got.State != StateWorking || got.Text != "slow 500ms durable" || got.CallbackToken != "tok" {
		t.Fatalf("got=%+v", got)
	}
	delivered, attempts := second.Delivery("evt-1")
	if !delivered || attempts != 2 {
		t.Fatalf("delivery delivered=%v attempts=%d", delivered, attempts)
	}
	nonTerminal := second.ListNonTerminal()
	if len(nonTerminal) != 1 || nonTerminal[0].ID != "t-durable" {
		t.Fatalf("nonTerminal=%v", nonTerminal)
	}
}
