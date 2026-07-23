// Package tasks is an A2A task store with optional SQLite durability (Step 5).
package tasks

import (
	"database/sql"
	"encoding/json"
	"fmt"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"

	_ "modernc.org/sqlite"
)

// State is an A2A task status.state value.
type State string

const (
	StateSubmitted State = "submitted"
	StateWorking   State = "working"
	StateCompleted State = "completed"
	StateFailed    State = "failed"
	StateCanceled  State = "canceled"
)

// Terminal reports whether the state can no longer change.
func (s State) Terminal() bool {
	return s == StateCompleted || s == StateFailed || s == StateCanceled
}

// Artifact is a completion (or error) payload.
type Artifact struct {
	ArtifactID string           `json:"artifactId"`
	Parts      []map[string]any `json:"parts"`
}

// Task is one durable A2A task snapshot.
type Task struct {
	ID            string     `json:"id"`
	ContextID     string     `json:"contextId"`
	Text          string     `json:"text"`
	State         State      `json:"state"`
	UpdatedAt     time.Time  `json:"updatedAt"`
	Artifacts     []Artifact `json:"artifacts,omitempty"`
	CallbackURL   string     `json:"callbackUrl,omitempty"`
	CallbackToken string     `json:"callbackToken,omitempty"`
}

// Wire returns the JSON-RPC task object.
func (t Task) Wire() map[string]any {
	out := map[string]any{
		"kind":      "task",
		"id":        t.ID,
		"contextId": t.ContextID,
		"status": map[string]any{
			"state":     string(t.State),
			"timestamp": t.UpdatedAt.UTC().Format(time.RFC3339Nano),
		},
	}
	if len(t.Artifacts) > 0 {
		artifacts := make([]map[string]any, 0, len(t.Artifacts))
		for _, artifact := range t.Artifacts {
			artifacts = append(artifacts, map[string]any{
				"artifactId": artifact.ArtifactID,
				"parts":      artifact.Parts,
			})
		}
		out["artifacts"] = artifacts
	}
	return out
}

type deliveryRow struct {
	TaskID    string `json:"taskId"`
	Delivered bool   `json:"delivered"`
	Attempts  int    `json:"attempts"`
	LastError string `json:"lastError,omitempty"`
}

// Store is a mutex-protected task map + push delivery ledger, optionally SQLite-backed.
type Store struct {
	mu         sync.Mutex
	tasks      map[string]*Task
	deliveries map[string]deliveryRow
	db         *sql.DB
	path       string
}

// NewStore creates an in-memory-only store.
func NewStore() *Store {
	return &Store{
		tasks:      map[string]*Task{},
		deliveries: map[string]deliveryRow{},
	}
}

// Open returns an in-memory store when path is empty, otherwise SQLite-backed.
func Open(path string) (*Store, error) {
	if strings.TrimSpace(path) == "" {
		return NewStore(), nil
	}
	db, err := sql.Open("sqlite", path)
	if err != nil {
		return nil, err
	}
	if _, err := db.Exec(`pragma journal_mode=WAL`); err != nil {
		_ = db.Close()
		return nil, err
	}
	if _, err := db.Exec(`
create table if not exists a2a_tasks(id text primary key, payload text not null);
create table if not exists a2a_push_delivery(
  event_id text primary key, task_id text not null, delivered integer not null default 0,
  attempts integer not null default 0, last_error text);
`); err != nil {
		_ = db.Close()
		return nil, err
	}
	store := &Store{
		tasks:      map[string]*Task{},
		deliveries: map[string]deliveryRow{},
		db:         db,
		path:       path,
	}
	if err := store.load(); err != nil {
		_ = db.Close()
		return nil, err
	}
	return store, nil
}

// Close closes the SQLite handle when present.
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

func (s *Store) load() error {
	rows, err := s.db.Query(`select id, payload from a2a_tasks`)
	if err != nil {
		return err
	}
	defer rows.Close()
	for rows.Next() {
		var id, payload string
		if err := rows.Scan(&id, &payload); err != nil {
			return err
		}
		var task Task
		if err := json.Unmarshal([]byte(payload), &task); err != nil {
			return fmt.Errorf("decode task %s: %w", id, err)
		}
		copied := task
		s.tasks[id] = &copied
	}
	if err := rows.Err(); err != nil {
		return err
	}
	drows, err := s.db.Query(`select event_id, task_id, delivered, attempts, coalesce(last_error,'') from a2a_push_delivery`)
	if err != nil {
		return err
	}
	defer drows.Close()
	for drows.Next() {
		var eventID, taskID, lastErr string
		var delivered, attempts int
		if err := drows.Scan(&eventID, &taskID, &delivered, &attempts, &lastErr); err != nil {
			return err
		}
		s.deliveries[eventID] = deliveryRow{
			TaskID: taskID, Delivered: delivered != 0, Attempts: attempts, LastError: lastErr,
		}
	}
	return drows.Err()
}

func (s *Store) persistTaskLocked(task *Task) error {
	if s.db == nil {
		return nil
	}
	raw, err := json.Marshal(task)
	if err != nil {
		return err
	}
	_, err = s.db.Exec(`insert or replace into a2a_tasks(id, payload) values(?, ?)`, task.ID, string(raw))
	return err
}

func (s *Store) persistDeliveryLocked(eventID string, row deliveryRow) error {
	if s.db == nil {
		return nil
	}
	delivered := 0
	if row.Delivered {
		delivered = 1
	}
	_, err := s.db.Exec(
		`insert or replace into a2a_push_delivery(event_id, task_id, delivered, attempts, last_error) values(?,?,?,?,?)`,
		eventID, row.TaskID, delivered, row.Attempts, row.LastError,
	)
	return err
}

// Delivery returns whether an event was already delivered and prior attempt count.
func (s *Store) Delivery(eventID string) (delivered bool, attempts int) {
	s.mu.Lock()
	defer s.mu.Unlock()
	row, ok := s.deliveries[eventID]
	if !ok {
		return false, 0
	}
	return row.Delivered, row.Attempts
}

// RecordDelivery upserts a push delivery ledger row.
func (s *Store) RecordDelivery(eventID, taskID string, delivered bool, attempts int, errMsg string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	row := deliveryRow{TaskID: taskID, Delivered: delivered, Attempts: attempts, LastError: errMsg}
	s.deliveries[eventID] = row
	_ = s.persistDeliveryLocked(eventID, row)
}

// Put inserts or replaces a task.
func (s *Store) Put(task *Task) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.tasks[task.ID] = task
	_ = s.persistTaskLocked(task)
}

// Get returns a copy of the task, or false if missing.
func (s *Store) Get(id string) (Task, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	task, ok := s.tasks[id]
	if !ok {
		return Task{}, false
	}
	return *task, true
}

// ListNonTerminal returns copies of tasks that are not terminal (for restart resume).
func (s *Store) ListNonTerminal() []Task {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := make([]Task, 0)
	for _, task := range s.tasks {
		if !task.State.Terminal() {
			out = append(out, *task)
		}
	}
	return out
}

// Update applies fn under the lock.
func (s *Store) Update(id string, fn func(*Task) error) (Task, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	task, ok := s.tasks[id]
	if !ok {
		return Task{}, fmt.Errorf("Task not found: %s", id)
	}
	if err := fn(task); err != nil {
		return Task{}, err
	}
	_ = s.persistTaskLocked(task)
	return *task, nil
}

// CompleteIfActive sets completed+artifact only when the task is still non-terminal.
func (s *Store) CompleteIfActive(id, text string) (Task, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	task, ok := s.tasks[id]
	if !ok || task.State.Terminal() {
		if ok {
			return *task, false
		}
		return Task{}, false
	}
	task.State = StateCompleted
	task.UpdatedAt = time.Now().UTC()
	task.Artifacts = []Artifact{{
		ArtifactID: "result-" + id,
		Parts:      []map[string]any{{"kind": "text", "text": text}},
	}}
	_ = s.persistTaskLocked(task)
	return *task, true
}

var slowDelay = regexp.MustCompile(`(?i)\bslow(?:\s+|:)(\d+)\s*ms\b`)

// IsSlow reports whether the prompt should run asynchronously.
func IsSlow(text string) bool {
	return strings.Contains(strings.ToLower(text), "slow")
}

// SlowDelay parses `slow 200ms` / `slow:200ms`; default 200ms when unspecified.
func SlowDelay(text string) time.Duration {
	if match := slowDelay.FindStringSubmatch(text); len(match) == 2 {
		ms, err := strconv.Atoi(match[1])
		if err == nil && ms >= 0 {
			return time.Duration(ms) * time.Millisecond
		}
	}
	return 200 * time.Millisecond
}

// EchoResult builds the echo artifact text.
func EchoResult(text string) string {
	return "done: " + text
}
