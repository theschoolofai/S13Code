package main

import (
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"strings"

	"github.com/theschoolofai/S13Code/examples/a2a-peer-go/internal/card"
	"github.com/theschoolofai/S13Code/examples/a2a-peer-go/internal/server"
)

func main() {
	addr := envOr("GO_PEER_ADDR", ":8200")
	bearer := os.Getenv("GO_PEER_BEARER")
	dbPath := envOr("GO_PEER_DB", "")
	baseURL := envOr("GO_PEER_BASE_URL", defaultBaseURL(addr))

	agentCard, err := card.Default(baseURL)
	if err != nil {
		log.Fatalf("agent card: %v", err)
	}
	if err := agentCard.Validate(); err != nil {
		log.Fatalf("agent card invalid: %v", err)
	}
	// Sign the served card once its URL is final, so S13 can enforce signed-card
	// trust (S13_A2A_TRUSTED_KEYS) against the live peer.
	if keyPath, kid := os.Getenv("GO_PEER_SIGNING_KEY"), os.Getenv("GO_PEER_SIGNING_KID"); keyPath != "" && kid != "" {
		pemBytes, err := os.ReadFile(keyPath)
		if err != nil {
			log.Fatalf("signing key: %v", err)
		}
		agentCard, err = card.Sign(agentCard, pemBytes, kid)
		if err != nil {
			log.Fatalf("sign card: %v", err)
		}
	}

	srv, err := server.New(server.Config{
		BaseURL:           baseURL,
		Bearer:            bearer,
		DBPath:            dbPath,
		Card:              agentCard,
		PushSigningSecret: os.Getenv("GO_PEER_PUSH_SIGNING_SECRET"),
		HonorDirectives:   truthy(os.Getenv("GO_PEER_HONOR_DIRECTIVES")),
	})
	if err != nil {
		log.Fatalf("server: %v", err)
	}
	defer srv.Close()
	srv.Start()

	log.Printf("a2a-peer-go listening on %s (base=%s card=%s db=%q)", addr, baseURL, agentCard.SupportedInterfaces[0].URL, dbPath)
	if err := http.ListenAndServe(addr, srv.Handler()); err != nil {
		log.Fatal(err)
	}
}

func envOr(key, fallback string) string {
	if value := strings.TrimSpace(os.Getenv(key)); value != "" {
		return value
	}
	return fallback
}

func truthy(value string) bool {
	switch strings.ToLower(strings.TrimSpace(value)) {
	case "1", "true", "yes":
		return true
	default:
		return false
	}
}

func defaultBaseURL(addr string) string {
	host := addr
	if strings.HasPrefix(addr, ":") {
		host = "127.0.0.1" + addr
	} else if h, p, err := net.SplitHostPort(addr); err == nil {
		if h == "" || h == "0.0.0.0" {
			h = "127.0.0.1"
		}
		host = net.JoinHostPort(h, p)
	}
	return fmt.Sprintf("http://%s", host)
}
