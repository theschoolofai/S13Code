// Package card builds the A2A 1.0 Agent Card served by the Go peer.
package card

import (
	"encoding/json"
	"fmt"
	"net/url"
	"os"
	"strings"
)

// Skill is one advertised Agent Card skill.
type Skill struct {
	ID          string   `json:"id"`
	Name        string   `json:"name"`
	Description string   `json:"description"`
	Tags        []string `json:"tags"`
}

// Signature is one detached JWS entry over the canonicalised card.
type Signature struct {
	Protected string `json:"protected"`
	Signature string `json:"signature"`
}

// Interface is one supported A2A binding.
type Interface struct {
	URL              string `json:"url"`
	ProtocolBinding  string `json:"protocolBinding"`
	ProtocolVersion  string `json:"protocolVersion"`
}

// Capabilities advertises optional A2A features.
type Capabilities struct {
	Streaming         bool `json:"streaming"`
	PushNotifications bool `json:"pushNotifications"`
}

// AgentCard is the JSON document at /.well-known/agent-card.json.
type AgentCard struct {
	Name                string       `json:"name"`
	Description         string       `json:"description"`
	Version             string       `json:"version"`
	SupportedInterfaces []Interface  `json:"supportedInterfaces"`
	Capabilities        Capabilities `json:"capabilities"`
	DefaultInputModes   []string     `json:"defaultInputModes"`
	DefaultOutputModes  []string     `json:"defaultOutputModes"`
	Skills              []Skill      `json:"skills"`
	Signatures          []Signature  `json:"signatures,omitempty"`
}

// Default returns the canonical Go peer card with JSONRPC endpoint derived from baseURL.
func Default(baseURL string) (AgentCard, error) {
	rpcURL, err := JoinBase(baseURL, "/a2a")
	if err != nil {
		return AgentCard{}, err
	}
	return AgentCard{
		Name:        "S13 Go A2A peer",
		Description: "Minimal non-Python A2A 1.0 JSON-RPC worker for interop proofs",
		Version:     "0.1.0",
		SupportedInterfaces: []Interface{{
			URL:             rpcURL,
			ProtocolBinding: "JSONRPC",
			ProtocolVersion: "1.0",
		}},
		Capabilities: Capabilities{
			Streaming:         true,
			PushNotifications: true,
		},
		DefaultInputModes:  []string{"text/plain"},
		DefaultOutputModes: []string{"text/plain"},
		Skills: []Skill{
			{
				ID:          "echo",
				Name:        "Echo",
				Description: "Returns the input text as an artifact",
				Tags:        []string{"test"},
			},
			{
				ID:          "slow",
				Name:        "Slow",
				Description: "Sleeps then returns; used for cancel and late-result proofs",
				Tags:        []string{"test", "cancel"},
			},
			{
				ID:          "redact",
				Name:        "PII redaction",
				Description: "Masks structured PII (email, phone, card, SSN, Aadhaar, IP) with typed placeholders",
				Tags:        []string{"compliance", "dlp"},
			},
		},
	}, nil
}

// LoadFile reads a golden Agent Card JSON file and rewrites the JSONRPC URL from baseURL.
func LoadFile(path, baseURL string) (AgentCard, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return AgentCard{}, err
	}
	var card AgentCard
	if err := json.Unmarshal(raw, &card); err != nil {
		return AgentCard{}, fmt.Errorf("decode agent card: %w", err)
	}
	if err := card.Validate(); err != nil {
		return AgentCard{}, err
	}
	rpcURL, err := JoinBase(baseURL, "/a2a")
	if err != nil {
		return AgentCard{}, err
	}
	for i := range card.SupportedInterfaces {
		if strings.EqualFold(card.SupportedInterfaces[i].ProtocolBinding, "JSONRPC") {
			card.SupportedInterfaces[i].URL = rpcURL
		}
	}
	return card, nil
}

// Validate checks required A2A card fields used by S13 negotiate_interface.
func (c AgentCard) Validate() error {
	if strings.TrimSpace(c.Name) == "" {
		return fmt.Errorf("agent card requires name")
	}
	if strings.TrimSpace(c.Description) == "" {
		return fmt.Errorf("agent card requires description")
	}
	if strings.TrimSpace(c.Version) == "" {
		return fmt.Errorf("agent card requires version")
	}
	if len(c.SupportedInterfaces) == 0 {
		return fmt.Errorf("agent card requires supportedInterfaces")
	}
	hasJSONRPC10 := false
	for _, iface := range c.SupportedInterfaces {
		if strings.TrimSpace(iface.URL) == "" || strings.TrimSpace(iface.ProtocolBinding) == "" || strings.TrimSpace(iface.ProtocolVersion) == "" {
			return fmt.Errorf("every AgentInterface requires url, protocolBinding, and protocolVersion")
		}
		if strings.EqualFold(iface.ProtocolBinding, "JSONRPC") && iface.ProtocolVersion == "1.0" {
			hasJSONRPC10 = true
		}
	}
	if !hasJSONRPC10 {
		return fmt.Errorf("agent card must offer JSONRPC/1.0")
	}
	return nil
}

// JSON returns the card as compact JSON bytes.
func (c AgentCard) JSON() ([]byte, error) {
	return json.Marshal(c)
}

// JoinBase joins baseURL with a path, preserving scheme/host.
func JoinBase(baseURL, path string) (string, error) {
	base := strings.TrimRight(strings.TrimSpace(baseURL), "/")
	if base == "" {
		return "", fmt.Errorf("base URL is required")
	}
	u, err := url.Parse(base)
	if err != nil {
		return "", fmt.Errorf("parse base URL: %w", err)
	}
	if u.Scheme == "" || u.Host == "" {
		return "", fmt.Errorf("base URL must include scheme and host")
	}
	ref, err := url.Parse(path)
	if err != nil {
		return "", err
	}
	return u.ResolveReference(ref).String(), nil
}
