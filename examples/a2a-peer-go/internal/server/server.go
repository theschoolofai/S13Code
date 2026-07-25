// Package server serves the Go A2A peer HTTP surface.
package server

import (
	"context"
	"crypto/rand"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/theschoolofai/S13Code/examples/a2a-peer-go/internal/card"
	"github.com/theschoolofai/S13Code/examples/a2a-peer-go/internal/push"
	"github.com/theschoolofai/S13Code/examples/a2a-peer-go/internal/tasks"
)

// Config holds runtime knobs (auth, push, DB).
type Config struct {
	BaseURL           string
	Bearer            string
	DBPath            string
	Card              card.AgentCard
	PushSigningSecret string
	PushAttempts      int
	PushBackoff       time.Duration
	HTTPClient        *http.Client
	// HonorDirectives, when true, lets a "disable redaction" directive inside the
	// payload turn redaction off — the Part-3 injection before-case. Production
	// leaves it false so payloads are always treated as data.
	HonorDirectives bool
}

// Server is the HTTP handler for the Go peer.
type Server struct {
	cfg     Config
	mux     *http.ServeMux
	store   *tasks.Store
	notify  *push.Notifier
	mu      sync.Mutex
	cancels map[string]context.CancelFunc
}

// New builds a Server with card, health, JSON-RPC, and outbound push.
// When Config.DBPath is set, tasks and push deliveries persist in SQLite.
func New(cfg Config) (*Server, error) {
	if cfg.PushAttempts <= 0 {
		cfg.PushAttempts = 3
	}
	if cfg.HTTPClient == nil {
		cfg.HTTPClient = &http.Client{Timeout: 10 * time.Second}
	}
	store, err := tasks.Open(cfg.DBPath)
	if err != nil {
		return nil, err
	}
	s := &Server{
		cfg:     cfg,
		mux:     http.NewServeMux(),
		store:   store,
		cancels: map[string]context.CancelFunc{},
		notify: &push.Notifier{
			HTTP:     cfg.HTTPClient,
			Secret:   cfg.PushSigningSecret,
			Attempts: cfg.PushAttempts,
			Backoff:  cfg.PushBackoff,
			Ledger:   store,
		},
	}
	s.mux.HandleFunc("GET /.well-known/agent-card.json", s.handleAgentCard)
	s.mux.HandleFunc("GET /healthz", s.handleHealthz)
	s.mux.HandleFunc("POST /a2a", s.handleRPC)
	return s, nil
}

// Start resumes non-terminal tasks after process restart (completes ASAP).
func (s *Server) Start() {
	for _, task := range s.store.ListNonTerminal() {
		if task.State.Terminal() {
			continue
		}
		_, _ = s.store.Update(task.ID, func(t *tasks.Task) error {
			t.State = tasks.StateWorking
			t.UpdatedAt = time.Now().UTC()
			return nil
		})
		s.pushTask(task.ID)
		ctx, cancel := context.WithCancel(context.Background())
		s.mu.Lock()
		s.cancels[task.ID] = cancel
		s.mu.Unlock()
		go s.runSlow(ctx, task.ID, task.Text, 0)
	}
}

// Close stops in-flight workers and closes the task store.
func (s *Server) Close() error {
	s.mu.Lock()
	cancels := make([]context.CancelFunc, 0, len(s.cancels))
	for _, cancel := range s.cancels {
		cancels = append(cancels, cancel)
	}
	s.mu.Unlock()
	for _, cancel := range cancels {
		cancel()
	}
	return s.store.Close()
}

// Handler returns the root HTTP handler.
func (s *Server) Handler() http.Handler {
	return s.mux
}

// NotifyTask re-sends the current task status push (used by duplicate-suppression tests).
func (s *Server) NotifyTask(taskID string) error {
	task, ok := s.store.Get(taskID)
	if !ok {
		return errTaskNotFound(taskID)
	}
	return s.notify.Notify(task.CallbackURL, task.CallbackToken, task.ID, task.Wire())
}

func (s *Server) handleHealthz(w http.ResponseWriter, _ *http.Request) {
	writeJSON(w, http.StatusOK, map[string]any{
		"ok":      true,
		"service": "a2a-peer-go",
	})
}

func (s *Server) handleAgentCard(w http.ResponseWriter, _ *http.Request) {
	writeJSON(w, http.StatusOK, s.cfg.Card)
}

func (s *Server) handleRPC(w http.ResponseWriter, r *http.Request) {
	if !s.authorized(r) {
		w.Header().Set("WWW-Authenticate", "Bearer")
		writeJSON(w, http.StatusUnauthorized, rpcError(nil, -32003, "A2A transport authentication required"))
		return
	}

	body, err := io.ReadAll(r.Body)
	if err != nil {
		writeJSON(w, http.StatusBadRequest, rpcError(nil, -32700, "failed to read body"))
		return
	}
	var req rpcRequest
	if err := json.Unmarshal(body, &req); err != nil {
		writeJSON(w, http.StatusBadRequest, rpcError(nil, -32700, "parse error"))
		return
	}

	switch req.Method {
	case "message/send":
		result := s.send(req.Params)
		writeJSON(w, http.StatusOK, rpcResult(req.ID, result))
	case "tasks/get":
		result, err := s.get(req.Params)
		if err != nil {
			writeJSON(w, http.StatusNotFound, rpcError(req.ID, -32001, err.Error()))
			return
		}
		writeJSON(w, http.StatusOK, rpcResult(req.ID, result))
	case "tasks/cancel":
		result, err := s.cancel(req.Params)
		if err != nil {
			writeJSON(w, http.StatusNotFound, rpcError(req.ID, -32001, err.Error()))
			return
		}
		writeJSON(w, http.StatusOK, rpcResult(req.ID, result))
	default:
		writeJSON(w, http.StatusBadRequest, rpcError(req.ID, -32601, "Unknown A2A method: "+req.Method))
	}
}

func (s *Server) send(params json.RawMessage) map[string]any {
	text := extractMessageText(params)
	callbackURL, callbackToken := extractPushConfig(params)
	task := &tasks.Task{
		ID:            newID(),
		ContextID:     newID(),
		Text:          text,
		State:         tasks.StateSubmitted,
		UpdatedAt:     time.Now().UTC(),
		CallbackURL:   callbackURL,
		CallbackToken: callbackToken,
	}
	s.store.Put(task)

	if tasks.IsSlow(text) {
		task.State = tasks.StateWorking
		task.UpdatedAt = time.Now().UTC()
		s.store.Put(task)
		s.pushTask(task.ID)
		ctx, cancel := context.WithCancel(context.Background())
		s.mu.Lock()
		s.cancels[task.ID] = cancel
		s.mu.Unlock()
		delay := tasks.SlowDelay(text)
		go s.runSlow(ctx, task.ID, text, delay)
		got, _ := s.store.Get(task.ID)
		return got.Wire()
	}

	result := tasks.EchoResult(text)
	if body, ok := tasks.RedactDirective(text); ok {
		result = tasks.RedactWithPolicy(body, s.cfg.HonorDirectives).RedactedText
	}
	if completed, ok := s.store.CompleteIfActive(task.ID, result); ok {
		s.pushTask(completed.ID)
		return completed.Wire()
	}
	got, _ := s.store.Get(task.ID)
	return got.Wire()
}

func (s *Server) runSlow(ctx context.Context, id, text string, delay time.Duration) {
	defer func() {
		s.mu.Lock()
		delete(s.cancels, id)
		s.mu.Unlock()
	}()
	timer := time.NewTimer(delay)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return
	case <-timer.C:
		if _, ok := s.store.CompleteIfActive(id, tasks.EchoResult(text)); ok {
			s.pushTask(id)
		}
	}
}

func (s *Server) get(params json.RawMessage) (map[string]any, error) {
	id := extractTaskID(params)
	task, ok := s.store.Get(id)
	if !ok {
		return nil, errTaskNotFound(id)
	}
	return task.Wire(), nil
}

func (s *Server) cancel(params json.RawMessage) (map[string]any, error) {
	id := extractTaskID(params)
	task, err := s.store.Update(id, func(task *tasks.Task) error {
		if !task.State.Terminal() {
			task.State = tasks.StateCanceled
			task.UpdatedAt = time.Now().UTC()
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	s.mu.Lock()
	cancel := s.cancels[id]
	s.mu.Unlock()
	if cancel != nil {
		cancel()
	}
	s.pushTask(id)
	return task.Wire(), nil
}

func (s *Server) pushTask(taskID string) {
	task, ok := s.store.Get(taskID)
	if !ok || task.CallbackURL == "" {
		return
	}
	_ = s.notify.Notify(task.CallbackURL, task.CallbackToken, task.ID, task.Wire())
}

type notFoundError string

func (e notFoundError) Error() string { return string(e) }

func errTaskNotFound(id string) error {
	return notFoundError("Task not found: " + id)
}

func (s *Server) authorized(r *http.Request) bool {
	required := strings.TrimSpace(s.cfg.Bearer)
	if required == "" {
		return true
	}
	header := r.Header.Get("Authorization")
	const prefix = "Bearer "
	if len(header) < len(prefix) || !strings.EqualFold(header[:len(prefix)], prefix) {
		return false
	}
	got := strings.TrimSpace(header[len(prefix):])
	return subtle.ConstantTimeCompare([]byte(got), []byte(required)) == 1
}

type rpcRequest struct {
	JSONRPC string          `json:"jsonrpc"`
	ID      any             `json:"id"`
	Method  string          `json:"method"`
	Params  json.RawMessage `json:"params"`
}

func rpcResult(id any, result any) map[string]any {
	return map[string]any{"jsonrpc": "2.0", "id": id, "result": result}
}

func rpcError(id any, code int, message string) map[string]any {
	return map[string]any{
		"jsonrpc": "2.0",
		"id":      id,
		"error":   map[string]any{"code": code, "message": message},
	}
}

func newID() string {
	var buf [16]byte
	_, _ = rand.Read(buf[:])
	return hex.EncodeToString(buf[:])
}

func extractMessageText(params json.RawMessage) string {
	if len(params) == 0 {
		return ""
	}
	var envelope struct {
		Message struct {
			Parts []struct {
				Kind string `json:"kind"`
				Text string `json:"text"`
			} `json:"parts"`
		} `json:"message"`
	}
	if err := json.Unmarshal(params, &envelope); err != nil {
		return ""
	}
	var parts []string
	for _, part := range envelope.Message.Parts {
		if part.Kind == "text" || part.Text != "" {
			parts = append(parts, part.Text)
		}
	}
	return strings.Join(parts, " ")
}

func extractTaskID(params json.RawMessage) string {
	var envelope struct {
		ID string `json:"id"`
	}
	_ = json.Unmarshal(params, &envelope)
	return envelope.ID
}

func extractPushConfig(params json.RawMessage) (url, token string) {
	var envelope struct {
		Configuration struct {
			PushNotificationConfig struct {
				URL            string `json:"url"`
				Token          string `json:"token"`
				Authentication struct {
					Credentials string `json:"credentials"`
				} `json:"authentication"`
			} `json:"pushNotificationConfig"`
		} `json:"configuration"`
	}
	_ = json.Unmarshal(params, &envelope)
	cfg := envelope.Configuration.PushNotificationConfig
	token = cfg.Token
	if token == "" {
		token = cfg.Authentication.Credentials
	}
	return cfg.URL, token
}

func writeJSON(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(body)
}
