// Command goclient is a small example CLI for the Beamos project API.
//
// Environment:
//
//	BEAMOS_API_BASE      controller origin, required, https only (e.g. https://beamos.example.com)
//	BEAMOS_API_KEY_FILE  path to a file holding this project's API key (required)
//
// Usage:
//
//	goclient tvs
//	goclient cast <tvId> <url>
//	goclient status <castId>
//	goclient pause <castId>
//	goclient resume <castId>
//	goclient stop <castId>
//
// The key is read from the file and sent only in the Authorization header, only to the
// configured https origin: the base is checked before the key is read, and redirects are
// never followed.
// Neither the key nor the source url is ever printed.
package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"time"
)

// Tv is one entry of GET /api/v1/tvs.
type Tv struct {
	ID   string `json:"id"`
	Name string `json:"name"`
}

// ErrorDetail is the error object inside an error response and Cast.error.
type ErrorDetail struct {
	Code    string `json:"code"`
	Message string `json:"message"`
}

// Cast is the cast view returned by every cast route.
type Cast struct {
	CastID     string       `json:"castId"`
	TvID       string       `json:"tvId"`
	Phase      string       `json:"phase"`
	Error      *ErrorDetail `json:"error"`
	StartedAt  time.Time    `json:"startedAt"`
	PausedAt   *time.Time   `json:"pausedAt"`
	WaitedSecs *int         `json:"waitedSeconds"`
}

// CastRequest is the body of POST /api/v1/casts.
type CastRequest struct {
	TvID string `json:"tvId"`
	URL  string `json:"url"`
}

// APIError is a non-2xx response. Status is the HTTP status, Code the API error code.
type APIError struct {
	Status  int
	Code    string
	Message string
}

func (e *APIError) Error() string {
	if e.Code == "" {
		return fmt.Sprintf("HTTP %d: %s", e.Status, e.Message)
	}
	return fmt.Sprintf("HTTP %d %s: %s", e.Status, e.Code, e.Message)
}

// Client calls the project API. It has one method per route.
type Client struct {
	base string
	key  string
	http *http.Client
}

// ParseBase checks that base is an https origin (scheme and host only) and returns it
// without a trailing slash. Anything else is rejected before a key is ever sent.
func ParseBase(base string) (string, error) {
	u, err := url.Parse(base)
	if err != nil || u.Scheme != "https" || u.Host == "" || u.Hostname() == "" || u.Opaque != "" ||
		u.User != nil || (u.Path != "" && u.Path != "/") || u.RawQuery != "" || u.ForceQuery ||
		u.Fragment != "" || strings.Contains(base, "#") {
		return "", errors.New("BEAMOS_API_BASE must be an https origin such as https://beamos.example.com, with no path, query or credentials")
	}
	if port := u.Port(); strings.HasSuffix(u.Host, ":") || port != "" && !validPort(port) {
		return "", errors.New("BEAMOS_API_BASE has an invalid port")
	}
	return "https://" + u.Host, nil
}

func validPort(p string) bool {
	n, err := strconv.Atoi(p)
	return err == nil && n >= 1 && n <= 65535
}

// NewClient returns a client for the https origin base.
func NewClient(base, key string) (*Client, error) {
	return newClient(base, key, &http.Client{Timeout: 15 * time.Second})
}

func newClient(base, key string, hc *http.Client) (*Client, error) {
	origin, err := ParseBase(base)
	if err != nil {
		return nil, err
	}
	c := *hc
	// Never follow a redirect: it could carry the Authorization header somewhere else.
	c.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	return &Client{base: origin, key: key, http: &c}, nil
}

func (c *Client) do(method, path string, in, out any) error {
	var body io.Reader
	if in != nil {
		b, err := json.Marshal(in)
		if err != nil {
			return err
		}
		body = bytes.NewReader(b)
	}
	req, err := http.NewRequest(method, c.base+path, body)
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+c.key)
	req.Header.Set("Accept", "application/json")
	if in != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := c.http.Do(req)
	if err != nil {
		return fmt.Errorf("request failed: %w", err)
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return fmt.Errorf("read response: %w", err)
	}
	if resp.StatusCode < 200 || resp.StatusCode > 299 {
		apiErr := &APIError{Status: resp.StatusCode, Message: http.StatusText(resp.StatusCode)}
		var env struct {
			Error ErrorDetail `json:"error"`
		}
		if json.Unmarshal(data, &env) == nil && env.Error.Code != "" {
			apiErr.Code = env.Error.Code
			apiErr.Message = env.Error.Message
		}
		return apiErr
	}
	if out == nil {
		return nil
	}
	return json.Unmarshal(data, out)
}

// ListTVs calls GET /api/v1/tvs.
func (c *Client) ListTVs() ([]Tv, error) {
	var out struct {
		TVs []Tv `json:"tvs"`
	}
	err := c.do(http.MethodGet, "/api/v1/tvs", nil, &out)
	return out.TVs, err
}

// StartCast calls POST /api/v1/casts (202).
func (c *Client) StartCast(tvID, url string) (Cast, error) {
	var out struct {
		Cast Cast `json:"cast"`
	}
	err := c.do(http.MethodPost, "/api/v1/casts", CastRequest{TvID: tvID, URL: url}, &out)
	return out.Cast, err
}

// GetCast calls GET /api/v1/casts/{castId}.
func (c *Client) GetCast(castID string) (Cast, error) {
	return c.castCall(http.MethodGet, castID, "")
}

// StopCast calls DELETE /api/v1/casts/{castId}.
func (c *Client) StopCast(castID string) (Cast, error) {
	return c.castCall(http.MethodDelete, castID, "")
}

// PauseCast calls POST /api/v1/casts/{castId}/pause.
func (c *Client) PauseCast(castID string) (Cast, error) {
	return c.castCall(http.MethodPost, castID, "/pause")
}

// ResumeCast calls POST /api/v1/casts/{castId}/resume (202).
func (c *Client) ResumeCast(castID string) (Cast, error) {
	return c.castCall(http.MethodPost, castID, "/resume")
}

func (c *Client) castCall(method, castID, suffix string) (Cast, error) {
	var out struct {
		Cast Cast `json:"cast"`
	}
	err := c.do(method, "/api/v1/casts/"+castID+suffix, nil, &out)
	return out.Cast, err
}

func isTerminal(phase string) bool {
	switch phase {
	case "playing", "failed", "cancelled", "ended", "paused":
		return true
	}
	return false
}

// watchCast polls a cast every 2 s for up to 120 s, printing each phase change.
func watchCast(c *Client, castID string, last string) (Cast, error) {
	deadline := time.Now().Add(120 * time.Second)
	for {
		time.Sleep(2 * time.Second)
		cast, err := c.GetCast(castID)
		if err != nil {
			return cast, err
		}
		if cast.Phase != last {
			fmt.Println("phase:", cast.Phase)
			last = cast.Phase
		}
		if isTerminal(cast.Phase) {
			return cast, nil
		}
		if time.Now().After(deadline) {
			return cast, errors.New("timed out after 120 s waiting for a terminal phase")
		}
	}
}

func readKey() (string, error) {
	path := os.Getenv("BEAMOS_API_KEY_FILE")
	if path == "" {
		return "", errors.New("set BEAMOS_API_KEY_FILE to the path of your key file")
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return "", fmt.Errorf("read key file: %w", err)
	}
	key := strings.TrimSpace(string(data))
	if key == "" {
		return "", errors.New("key file is empty")
	}
	return key, nil
}

func printCast(cast Cast) {
	fmt.Printf("castId: %s\ntvId: %s\nphase: %s\n", cast.CastID, cast.TvID, cast.Phase)
	if cast.Error != nil {
		fmt.Printf("error: %s (%s)\n", cast.Error.Code, cast.Error.Message)
	}
	if cast.WaitedSecs != nil {
		fmt.Printf("waitedSeconds: %d\n", *cast.WaitedSecs)
	}
}

func run(args []string) error {
	if len(args) == 0 {
		return errors.New("usage: goclient tvs | cast <tvId> <url> | status|pause|resume|stop <castId>")
	}
	base, err := ParseBase(os.Getenv("BEAMOS_API_BASE"))
	if err != nil {
		return err // checked before the key is read, so a bad base never receives it
	}
	key, err := readKey()
	if err != nil {
		return err
	}
	c, err := NewClient(base, key)
	if err != nil {
		return err
	}

	switch args[0] {
	case "tvs":
		if len(args) != 1 {
			return errors.New("usage: goclient tvs")
		}
		tvs, err := c.ListTVs()
		if err != nil {
			return err
		}
		for _, tv := range tvs {
			fmt.Printf("%s\t%s\n", tv.ID, tv.Name)
		}
		return nil

	case "cast":
		if len(args) != 3 {
			return errors.New("usage: goclient cast <tvId> <url>")
		}
		cast, err := c.StartCast(args[1], args[2])
		if err != nil {
			return err
		}
		fmt.Println("castId:", cast.CastID)
		fmt.Println("phase:", cast.Phase)
		cast, err = watchCast(c, cast.CastID, cast.Phase)
		if err != nil {
			return err
		}
		printCast(cast)
		if cast.Phase == "failed" {
			return errors.New("cast failed")
		}
		return nil

	case "status", "pause", "resume", "stop":
		if len(args) != 2 {
			return fmt.Errorf("usage: goclient %s <castId>", args[0])
		}
		var cast Cast
		switch args[0] {
		case "status":
			cast, err = c.GetCast(args[1])
		case "pause":
			cast, err = c.PauseCast(args[1])
		case "resume":
			cast, err = c.ResumeCast(args[1])
		case "stop":
			cast, err = c.StopCast(args[1])
		}
		if err != nil {
			return err
		}
		printCast(cast)
		return nil
	}
	return fmt.Errorf("unknown command %q", args[0])
}

func main() {
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, "error:", err)
		os.Exit(1)
	}
}
