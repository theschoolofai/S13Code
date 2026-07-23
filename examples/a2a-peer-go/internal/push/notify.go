// Package push delivers A2A status webhooks with HMAC signing and idempotency.
package push

import (
	"bytes"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"time"
)

// DeliveryLedger records idempotent push attempts.
type DeliveryLedger interface {
	Delivery(eventID string) (delivered bool, attempts int)
	RecordDelivery(eventID, taskID string, delivered bool, attempts int, errMsg string)
}

// Notifier posts task status updates to a callback URL.
type Notifier struct {
	HTTP       *http.Client
	Secret     string
	Attempts   int
	Backoff    time.Duration
	Ledger     DeliveryLedger
}

// Notify posts once per (task, state, timestamp) event id; retries on failure; no-ops if already delivered.
func (n *Notifier) Notify(callbackURL, callbackToken, taskID string, wire map[string]any) error {
	if callbackURL == "" || n == nil || n.HTTP == nil || n.Ledger == nil {
		return nil
	}
	attemptsMax := n.Attempts
	if attemptsMax <= 0 {
		attemptsMax = 3
	}
	backoff := n.Backoff
	status, _ := wire["status"].(map[string]any)
	state, _ := status["state"].(string)
	updated, _ := status["timestamp"].(string)
	eventID := hashEvent(taskID, state, updated)

	delivered, attempts := n.Ledger.Delivery(eventID)
	if delivered {
		return nil
	}

	event := map[string]any{
		"jsonrpc": "2.0",
		"method":  "tasks/statusUpdate",
		"params":  wire,
	}
	payload, err := json.Marshal(event)
	if err != nil {
		return err
	}

	var lastErr error
	for number := attempts + 1; number <= attemptsMax; number++ {
		req, err := http.NewRequest(http.MethodPost, callbackURL, bytes.NewReader(payload))
		if err != nil {
			return err
		}
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Idempotency-Key", eventID)
		req.Header.Set("A2A-Task-ID", taskID)
		if callbackToken != "" {
			req.Header.Set("Authorization", "Bearer "+callbackToken)
		}
		if n.Secret != "" {
			mac := hmac.New(sha256.New, []byte(n.Secret))
			_, _ = mac.Write(payload)
			req.Header.Set("A2A-Signature", "sha256="+hex.EncodeToString(mac.Sum(nil)))
		}
		resp, err := n.HTTP.Do(req)
		if err == nil && resp.StatusCode >= 200 && resp.StatusCode < 300 {
			_, _ = io.Copy(io.Discard, resp.Body)
			_ = resp.Body.Close()
			n.Ledger.RecordDelivery(eventID, taskID, true, number, "")
			return nil
		}
		if err == nil {
			body, _ := io.ReadAll(io.LimitReader(resp.Body, 512))
			_ = resp.Body.Close()
			lastErr = fmt.Errorf("push status %d: %s", resp.StatusCode, string(body))
		} else {
			lastErr = err
		}
		n.Ledger.RecordDelivery(eventID, taskID, false, number, lastErr.Error())
		if number < attemptsMax && backoff > 0 {
			time.Sleep(backoff * time.Duration(1<<(number-1)))
		}
	}
	return lastErr
}

func hashEvent(taskID, state, updated string) string {
	sum := sha256.Sum256([]byte(taskID + ":" + state + ":" + updated))
	return hex.EncodeToString(sum[:])
}
