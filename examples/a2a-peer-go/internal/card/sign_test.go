package card

import (
	"crypto/rand"
	"crypto/rsa"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"strings"
	"testing"
)

func testKeyPEM(t *testing.T) []byte {
	t.Helper()
	key, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatalf("GenerateKey: %v", err)
	}
	der, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		t.Fatalf("MarshalPKCS8PrivateKey: %v", err)
	}
	return pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: der})
}

func TestSignAttachesOneRS256Signature(t *testing.T) {
	base, err := Default("http://127.0.0.1:8200")
	if err != nil {
		t.Fatalf("Default: %v", err)
	}
	signed, err := Sign(base, testKeyPEM(t), "go-peer-1")
	if err != nil {
		t.Fatalf("Sign: %v", err)
	}
	if len(signed.Signatures) != 1 {
		t.Fatalf("signatures=%d, want 1", len(signed.Signatures))
	}

	protected := signed.Signatures[0].Protected
	rawHeader, err := base64.RawURLEncoding.DecodeString(protected)
	if err != nil {
		t.Fatalf("decode protected: %v", err)
	}
	var header map[string]string
	if err := json.Unmarshal(rawHeader, &header); err != nil {
		t.Fatalf("header json: %v", err)
	}
	if header["alg"] != "RS256" || header["kid"] != "go-peer-1" || header["typ"] != "JOSE" {
		t.Fatalf("header=%v", header)
	}
}

func TestCanonicalCardExcludesSignaturesAndIsStable(t *testing.T) {
	base, err := Default("http://127.0.0.1:8200")
	if err != nil {
		t.Fatalf("Default: %v", err)
	}
	before, err := canonicalCard(base)
	if err != nil {
		t.Fatalf("canonicalCard: %v", err)
	}
	signed, err := Sign(base, testKeyPEM(t), "go-peer-1")
	if err != nil {
		t.Fatalf("Sign: %v", err)
	}
	// Signing must not change the canonical payload (signatures are excluded).
	after, err := canonicalCard(signed)
	if err != nil {
		t.Fatalf("canonicalCard(signed): %v", err)
	}
	if string(before) != string(after) {
		t.Fatalf("canonical payload changed after signing:\n before=%s\n after =%s", before, after)
	}
	// Compact separators: a canonical encoder never emits ": " or ", ".
	got := string(before)
	if got[0] != '{' || strings.Contains(got, `": "`) || strings.Contains(got, `", "`) {
		t.Fatalf("not compact canonical JSON: %s", got)
	}
}
