package main

import (
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
)

const testKey = "k3y-for-tests-only-0123456789abcdefghijklmnopq"

func TestParseBase(t *testing.T) {
	good := map[string]string{
		"https://beamos.example.com":      "https://beamos.example.com",
		"https://beamos.example.com/":     "https://beamos.example.com",
		"https://beamos.example.com:8443": "https://beamos.example.com:8443",
	}
	for in, want := range good {
		got, err := ParseBase(in)
		if err != nil || got != want {
			t.Errorf("ParseBase(%q) = %q, %v; want %q", in, got, err, want)
		}
	}
	bad := []string{
		"",
		"beamos.example.com",
		"http://beamos.example.com",
		"HTTP://beamos.example.com",
		"ftp://beamos.example.com",
		"https://",
		"https://:443",
		"https://user:pw@beamos.example.com",
		"https://beamos.example.com/api",
		"https://beamos.example.com?x=1",
		"https://beamos.example.com?",
		"https://beamos.example.com#frag",
		"https:beamos.example.com",
		"https://beamos.example.com:",
		"https://beamos.example.com:0",
		"https://beamos.example.com:99999",
	}
	for _, in := range bad {
		if got, err := ParseBase(in); err == nil {
			t.Errorf("ParseBase(%q) = %q, want an error", in, got)
		}
	}
}

func TestNewClientRejectsCleartext(t *testing.T) {
	var hits atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { hits.Add(1) }))
	defer srv.Close()
	if _, err := NewClient(srv.URL, testKey); err == nil {
		t.Fatal("NewClient accepted an http base")
	}
	if hits.Load() != 0 {
		t.Fatal("the cleartext server was contacted")
	}
}

func TestRunRejectsBadBaseBeforeReadingKey(t *testing.T) {
	keyFile := filepath.Join(t.TempDir(), "missing.key") // reading it would fail with a different error
	t.Setenv("BEAMOS_API_KEY_FILE", keyFile)
	for _, base := range []string{"", "http://beamos.example.com"} {
		t.Setenv("BEAMOS_API_BASE", base)
		err := run([]string{"tvs"})
		if err == nil || !strings.Contains(err.Error(), "BEAMOS_API_BASE") {
			t.Errorf("base %q: got %v, want a BEAMOS_API_BASE error", base, err)
		}
	}
}

func TestRedirectIsNotFollowed(t *testing.T) {
	var leaked atomic.Int32
	target := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		leaked.Add(1)
	}))
	defer target.Close()
	origin := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, target.URL+r.URL.Path, http.StatusTemporaryRedirect)
	}))
	defer origin.Close()

	c, err := newClient(origin.URL, testKey, origin.Client())
	if err != nil {
		t.Fatal(err)
	}
	_, err = c.ListTVs()
	var apiErr *APIError
	if !errors.As(err, &apiErr) || apiErr.Status != http.StatusTemporaryRedirect {
		t.Fatalf("got %v, want an APIError with status 307", err)
	}
	if leaked.Load() != 0 {
		t.Fatal("the redirect target received a request")
	}
	if strings.Contains(err.Error(), testKey) {
		t.Fatal("the error text contains the key")
	}
}

func TestSendsKeyToHTTPSOrigin(t *testing.T) {
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+testKey || r.URL.Path != "/api/v1/tvs" {
			http.Error(w, `{"error":{"code":"unauthorized","message":"Send a valid API key."}}`, http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.Write([]byte(`{"tvs":[{"id":"living-room","name":"Living Room"}]}`))
	}))
	defer srv.Close()

	c, err := newClient(srv.URL+"/", testKey, srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	tvs, err := c.ListTVs()
	if err != nil {
		t.Fatal(err)
	}
	if len(tvs) != 1 || tvs[0].ID != "living-room" {
		t.Fatalf("got %+v", tvs)
	}
}

func TestMain(m *testing.M) {
	os.Unsetenv("BEAMOS_API_BASE")
	os.Exit(m.Run())
}
