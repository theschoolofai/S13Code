package card

import (
	"bytes"
	"crypto"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"fmt"
)

// Sign attaches a detached RS256 JWS to the card, byte-compatible with the
// Python verifier in s13code/core/a2a_adapter/trust.py. The signature covers the
// canonicalised card (sorted-key compact JSON with the "signatures" field
// removed), so it must be produced *after* the card's URLs are final — the live
// peer signs at startup once its base URL is known.
func Sign(c AgentCard, privatePEM []byte, kid string) (AgentCard, error) {
	key, err := parseRSAPrivateKey(privatePEM)
	if err != nil {
		return AgentCard{}, err
	}
	// Header keys are ASCII, so sorted-compact JSON matches Python's json.dumps.
	headerJSON, err := canonicalJSON(map[string]string{"alg": "RS256", "kid": kid, "typ": "JOSE"})
	if err != nil {
		return AgentCard{}, err
	}
	payloadJSON, err := canonicalCard(c)
	if err != nil {
		return AgentCard{}, err
	}
	protected := b64(headerJSON)
	payload := b64(payloadJSON)
	digest := sha256.Sum256([]byte(protected + "." + payload))
	signature, err := rsa.SignPKCS1v15(rand.Reader, key, crypto.SHA256, digest[:])
	if err != nil {
		return AgentCard{}, fmt.Errorf("sign card: %w", err)
	}
	c.Signatures = []Signature{{Protected: protected, Signature: b64(signature)}}
	return c, nil
}

func b64(data []byte) string {
	return base64.RawURLEncoding.EncodeToString(data)
}

// canonicalCard returns the signing payload: the card as canonical JSON with any
// existing signatures removed.
func canonicalCard(c AgentCard) ([]byte, error) {
	raw, err := json.Marshal(c)
	if err != nil {
		return nil, err
	}
	var generic map[string]any
	if err := json.Unmarshal(raw, &generic); err != nil {
		return nil, err
	}
	delete(generic, "signatures")
	return canonicalJSON(generic)
}

// canonicalJSON matches Python json.dumps(v, sort_keys=True, separators=(",",":"),
// ensure_ascii=False): recursively sorted object keys, no whitespace, and no HTML
// escaping. Round-tripping through a generic value makes Go sort nested map keys.
func canonicalJSON(v any) ([]byte, error) {
	raw, err := json.Marshal(v)
	if err != nil {
		return nil, err
	}
	var generic any
	if err := json.Unmarshal(raw, &generic); err != nil {
		return nil, err
	}
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(generic); err != nil {
		return nil, err
	}
	return bytes.TrimRight(buf.Bytes(), "\n"), nil
}

func parseRSAPrivateKey(pemBytes []byte) (*rsa.PrivateKey, error) {
	block, _ := pem.Decode(pemBytes)
	if block == nil {
		return nil, fmt.Errorf("no PEM block found in signing key")
	}
	if key, err := x509.ParsePKCS1PrivateKey(block.Bytes); err == nil {
		return key, nil
	}
	parsed, err := x509.ParsePKCS8PrivateKey(block.Bytes)
	if err != nil {
		return nil, fmt.Errorf("parse signing key: %w", err)
	}
	rsaKey, ok := parsed.(*rsa.PrivateKey)
	if !ok {
		return nil, fmt.Errorf("signing key is not an RSA key")
	}
	return rsaKey, nil
}
