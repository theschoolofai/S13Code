package card

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestDefaultCardRoundTripAndJSONRPC10(t *testing.T) {
	card, err := Default("http://127.0.0.1:8200")
	if err != nil {
		t.Fatalf("Default: %v", err)
	}
	if err := card.Validate(); err != nil {
		t.Fatalf("Validate: %v", err)
	}
	raw, err := card.JSON()
	if err != nil {
		t.Fatalf("JSON: %v", err)
	}
	var decoded AgentCard
	if err := json.Unmarshal(raw, &decoded); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	if decoded.Name != "S13 Go A2A peer" {
		t.Fatalf("name=%q", decoded.Name)
	}
	if len(decoded.SupportedInterfaces) != 1 {
		t.Fatalf("interfaces=%d", len(decoded.SupportedInterfaces))
	}
	iface := decoded.SupportedInterfaces[0]
	if iface.ProtocolBinding != "JSONRPC" || iface.ProtocolVersion != "1.0" {
		t.Fatalf("binding=%s/%s", iface.ProtocolBinding, iface.ProtocolVersion)
	}
	if iface.URL != "http://127.0.0.1:8200/a2a" {
		t.Fatalf("url=%q", iface.URL)
	}
}

func TestLoadGoldenFileRewritesRPCURL(t *testing.T) {
	path := filepath.Join("..", "..", "testdata", "agent-card.json")
	if _, err := os.Stat(path); err != nil {
		t.Fatalf("golden card missing: %v", err)
	}
	card, err := LoadFile(path, "http://127.0.0.1:9300")
	if err != nil {
		t.Fatalf("LoadFile: %v", err)
	}
	if err := card.Validate(); err != nil {
		t.Fatalf("Validate: %v", err)
	}
	if card.SupportedInterfaces[0].URL != "http://127.0.0.1:9300/a2a" {
		t.Fatalf("url=%q", card.SupportedInterfaces[0].URL)
	}
}

func TestValidateRejectsMissingJSONRPC10(t *testing.T) {
	card := AgentCard{
		Name:        "x",
		Description: "y",
		Version:     "1",
		SupportedInterfaces: []Interface{{
			URL:             "http://example/a2a",
			ProtocolBinding: "GRPC",
			ProtocolVersion: "1.0",
		}},
	}
	if err := card.Validate(); err == nil {
		t.Fatal("expected error for missing JSONRPC/1.0")
	}
}
