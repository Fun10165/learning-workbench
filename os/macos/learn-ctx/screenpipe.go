package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
)

const defaultScreenpipeURL = "http://127.0.0.1:3030"

var secretPatterns = []*regexp.Regexp{
	regexp.MustCompile(`\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{16,}\b`),
	regexp.MustCompile(`\bsk-[A-Za-z0-9_-]{20,}\b`),
	regexp.MustCompile(`(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}\b`),
	regexp.MustCompile(`\bAIza[0-9A-Za-z\-_]{20,}\b`),
}

func redactSecrets(s string) string {
	out := s
	for _, re := range secretPatterns {
		out = re.ReplaceAllString(out, "[REDACTED]")
	}
	return out
}

func normalizeSpaces(s string) string {
	return strings.Join(strings.Fields(s), " ")
}

type ScreenpipeRecord struct {
	Type       string `json:"type"`
	Timestamp  string `json:"timestamp"`
	AppName    string `json:"app_name"`
	WindowName string `json:"window_name"`
	BrowserURL string `json:"browser_url"`
	Text       string `json:"text"`
}

type ScreenpipeHealth struct {
	Status              string `json:"status"`
	FrameStatus         string `json:"frame_status"`
	AudioStatus         string `json:"audio_status"`
	VisionReason        string `json:"vision_reason"`
	LastFrameTimestamp  string `json:"last_frame_timestamp"`
	LastAudioTimestamp  string `json:"last_audio_timestamp"`
	Message             string `json:"message"`
	VerboseInstructions string `json:"verbose_instructions"`
}

type ScreenpipeClient struct {
	BaseURL string
	APIKey  string
	HTTP    *http.Client
}

func resolveScreenpipeToken(spBin string) string {
	if v := strings.TrimSpace(os.Getenv("SCREENPIPE_LOCAL_API_KEY")); v != "" {
		return v
	}
	if v := strings.TrimSpace(os.Getenv("SCREENPIPE_API_KEY")); v != "" {
		return v
	}
	bin := spBin
	if bin == "" {
		home, _ := os.UserHomeDir()
		bin = filepath.Join(home, ".local", "bin", "screenpipe")
	}
	if _, err := os.Stat(bin); err != nil {
		if p, err2 := exec.LookPath("screenpipe"); err2 == nil {
			bin = p
		} else {
			return ""
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	out, err := exec.CommandContext(ctx, bin, "auth", "token").Output()
	if err != nil {
		return ""
	}
	lines := strings.Split(strings.TrimSpace(string(out)), "\n")
	for i := len(lines) - 1; i >= 0; i-- {
		if t := strings.TrimSpace(lines[i]); t != "" {
			return t
		}
	}
	return ""
}

func newScreenpipeClient(baseURL string) *ScreenpipeClient {
	if baseURL == "" {
		if env := strings.TrimSpace(os.Getenv("SCREENPIPE_LOCAL_API_URL")); env != "" {
			baseURL = env
		} else {
			baseURL = defaultScreenpipeURL
		}
	}
	return &ScreenpipeClient{
		BaseURL: strings.TrimRight(baseURL, "/"),
		APIKey:  resolveScreenpipeToken(""),
		HTTP:    &http.Client{Timeout: 8 * time.Second},
	}
}

func (c *ScreenpipeClient) setHeaders(req *http.Request, auth bool) {
	req.Header.Set("X-Screenpipe-Client", "api")
	req.Header.Set("X-Screenpipe-Agent", "unknown")
	req.Header.Set("Accept", "application/json")
	if auth && c.APIKey != "" {
		req.Header.Set("Authorization", "Bearer "+c.APIKey)
	}
}

func (c *ScreenpipeClient) Health(ctx context.Context) ScreenpipeHealth {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.BaseURL+"/health", nil)
	if err != nil {
		return ScreenpipeHealth{Status: "error", Message: err.Error()}
	}
	c.setHeaders(req, false)
	resp, err := c.HTTP.Do(req)
	if err != nil {
		hint := readScreenpipeStartupHint()
		return ScreenpipeHealth{Status: "unreachable", Message: err.Error(), VerboseInstructions: hint}
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(io.LimitReader(resp.Body, 2<<20))
	var h ScreenpipeHealth
	if err := json.Unmarshal(body, &h); err != nil {
		return ScreenpipeHealth{Status: "error", Message: fmt.Sprintf("HTTP %d", resp.StatusCode)}
	}
	return h
}

func readScreenpipeStartupHint() string {
	home, err := os.UserHomeDir()
	if err != nil {
		return ""
	}
	raw, err := os.ReadFile(filepath.Join(home, ".screenpipe", "health-startup.json"))
	if err != nil {
		return ""
	}
	var st struct {
		LastFailedStart struct {
			Reason string `json:"reason"`
			Detail string `json:"detail"`
		} `json:"last_failed_start"`
	}
	if err := json.Unmarshal(raw, &st); err != nil || st.LastFailedStart.Reason == "" {
		return ""
	}
	return fmt.Sprintf("last_failed_start=%s: %s", st.LastFailedStart.Reason, st.LastFailedStart.Detail)
}

func (c *ScreenpipeClient) SearchPage(
	ctx context.Context,
	startTime, endTime time.Time,
	contentType, appName, windowName string,
	limit, offset int,
) ([]ScreenpipeRecord, error) {
	if limit <= 0 {
		limit = 20
	}
	if limit > 50 {
		limit = 50
	}
	q := url.Values{}
	q.Set("start_time", startTime.UTC().Format(time.RFC3339))
	if !endTime.IsZero() {
		q.Set("end_time", endTime.UTC().Format(time.RFC3339))
	}
	q.Set("content_type", contentType)
	q.Set("limit", strconv.Itoa(limit))
	q.Set("offset", strconv.Itoa(max(0, offset)))
	if appName != "" {
		q.Set("app_name", appName)
	}
	if windowName != "" {
		q.Set("window_name", windowName)
	}

	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.BaseURL+"/search?"+q.Encode(), nil)
	if err != nil {
		return nil, err
	}
	c.setHeaders(req, true)
	resp, err := c.HTTP.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, 8<<20))
	if err != nil {
		return nil, err
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, fmt.Errorf("screenpipe /search HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(body)))
	}

	var payload struct {
		Data []map[string]any `json:"data"`
	}
	if err := json.Unmarshal(body, &payload); err != nil {
		return nil, err
	}
	out := make([]ScreenpipeRecord, 0, len(payload.Data))
	for _, row := range payload.Data {
		if rec, ok := normalizeScreenpipeRow(row); ok {
			out = append(out, rec)
		}
	}
	return out, nil
}

// SearchAll paginates cleanly until Screenpipe returns a partial/empty page (zero silent truncation).
func (c *ScreenpipeClient) SearchAll(
	ctx context.Context,
	startTime, endTime time.Time,
	contentType, appName, windowName string,
	pageSize, maxPages int,
) ([]ScreenpipeRecord, error) {
	if pageSize <= 0 {
		pageSize = 20
	}
	if maxPages <= 0 {
		maxPages = 50
	}
	var all []ScreenpipeRecord
	offset := 0
	for range maxPages {
		page, err := c.SearchPage(ctx, startTime, endTime, contentType, appName, windowName, pageSize, offset)
		if err != nil {
			return all, err
		}
		if len(page) == 0 {
			break
		}
		all = append(all, page...)
		if len(page) < pageSize {
			break
		}
		offset += len(page)
	}
	sort.Slice(all, func(i, j int) bool { return all[i].Timestamp < all[j].Timestamp })
	return all, nil
}

func stringField(m map[string]any, keys ...string) string {
	for _, k := range keys {
		if v, ok := m[k]; ok && v != nil {
			if s, ok := v.(string); ok && s != "" {
				return s
			}
		}
	}
	return ""
}

func normalizeScreenpipeRow(raw map[string]any) (ScreenpipeRecord, bool) {
	typ := strings.ToLower(stringField(raw, "type"))
	if typ == "" {
		typ = "ocr"
	}
	var rec ScreenpipeRecord
	rec.Type = typ
	if content, ok := raw["content"].(map[string]any); ok {
		rec.AppName = strings.TrimSpace(stringField(content, "app_name"))
		rec.WindowName = strings.TrimSpace(stringField(content, "window_name"))
		rec.BrowserURL = strings.TrimSpace(stringField(content, "browser_url", "url"))
		rec.Text = redactSecrets(normalizeSpaces(stringField(content, "text", "transcription")))
		rec.Timestamp = stringField(content, "timestamp")
		if rec.Timestamp == "" {
			rec.Timestamp = stringField(raw, "timestamp")
		}
	} else {
		rec.AppName = strings.TrimSpace(stringField(raw, "content.app_name", "app_name"))
		rec.WindowName = strings.TrimSpace(stringField(raw, "content.window_name", "window_name"))
		rec.BrowserURL = strings.TrimSpace(stringField(raw, "content.browser_url", "browser_url"))
		rec.Text = redactSecrets(normalizeSpaces(stringField(raw, "content.text", "content.transcription", "text")))
		rec.Timestamp = stringField(raw, "content.timestamp", "timestamp")
	}
	if rec.AppName == "" && rec.WindowName == "" && rec.BrowserURL == "" && rec.Text == "" {
		return rec, false
	}
	return rec, true
}
