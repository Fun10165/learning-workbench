package main

import (
	"bytes"
	"context"
	"encoding/json"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestParseOMPDeepSeekKeyCmd(t *testing.T) {
	dir := t.TempDir()
	yml := filepath.Join(dir, "models.yml")
	content := `providers:
  deepseek:
    baseUrl: https://api.deepseek.com
    apiKey: "!security find-generic-password -ws omp-deepseek"
  other:
    apiKey: "!rm -rf /"
`
	if err := os.WriteFile(yml, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	got := parseOMPDeepSeekKeyCmd(yml)
	want := []string{"security", "find-generic-password", "-ws", "omp-deepseek"}
	if len(got) != len(want) {
		t.Fatalf("got %v, want %v", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("got[%d]=%q, want %q", i, got[i], want[i])
		}
	}
}

func TestASRProxyForwardsWAVDirectly(t *testing.T) {
	// Minimal valid RIFF/WAVE header bytes
	fakeWAV := append([]byte("RIFF\x24\x00\x00\x00WAVEfmt "), make([]byte, 32)...)

	var gotFilename, gotCType string
	var gotBytes []byte
	handler := newASRProxyHandler(func(ctx context.Context, fn string, data []byte, ctype string) (string, error) {
		gotFilename = fn
		gotCType = ctype
		gotBytes = data
		return "eBPF verifier checks safety", nil
	})
	srv := httptest.NewServer(handler)
	defer srv.Close()

	var body bytes.Buffer
	mw := multipart.NewWriter(&body)
	pw, err := mw.CreateFormFile("file", "chunk.wav")
	if err != nil {
		t.Fatal(err)
	}
	_, _ = pw.Write(fakeWAV)
	_ = mw.Close()

	resp, err := http.Post(srv.URL+"/v1/audio/transcriptions", mw.FormDataContentType(), &body)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status=%d, want 200", resp.StatusCode)
	}
	var out struct {
		Text string `json:"text"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		t.Fatal(err)
	}
	if out.Text != "eBPF verifier checks safety" {
		t.Fatalf("unexpected text: %q", out.Text)
	}
	if gotFilename != "audio.wav" || gotCType != "audio/wav" || !bytes.Equal(gotBytes, fakeWAV) {
		t.Fatalf("expected direct zero-reencode WAV forward, got %q %q len=%d", gotFilename, gotCType, len(gotBytes))
	}
}

func TestWatcherPointerOnlyNoFragmentationAndNoTerminalSelfTrigger(t *testing.T) {
	learnDir := t.TempDir()
	sdir := filepath.Join(learnDir, "_staging", "ebpf")
	if err := os.MkdirAll(sdir, 0o755); err != nil {
		t.Fatal(err)
	}
	t0 := time.Date(2026, 12, 7, 15, 0, 0, 0, time.UTC)
	meta := `{"slug":"ebpf","term":"eBPF","status":"staging","last_seen":"2026-12-07T14:00:00Z"}`
	if err := os.WriteFile(filepath.Join(sdir, "meta.json"), []byte(meta), 0o644); err != nil {
		t.Fatal(err)
	}

	eng := newWatcherEngine(learnDir, filepath.Join(learnDir, "state.json"))
	eng.MinDwellSeconds = 60
	eng.GraceSeconds = 20
	eng.IdleCloseSeconds = 180

	// Terminal body text alone must NOT trigger
	eng.ProcessRecords([]ScreenpipeRecord{{
		Type: "accessibility", Timestamp: t0.Format(time.RFC3339),
		AppName: "Tern", WindowName: "bright quarry", Text: "talking about eBPF in terminal",
	}}, t0.Add(5*time.Second), 15, true)
	if len(eng.State.ActiveSessions) != 0 {
		t.Fatalf("terminal body should not create session, got %d", len(eng.State.ActiveSessions))
	}

	// Watch Bilibili video for 70s, then 35s with no new frames -> must NOT fragment
	eng.ProcessRecords([]ScreenpipeRecord{{
		Type: "accessibility", Timestamp: t0.Format(time.RFC3339),
		AppName: "Safari浏览器", WindowName: "eBPF 原理", BrowserURL: "https://ebpf.io/what-is-ebpf/",
		Text: "eBPF intro",
	}}, t0.Add(5*time.Second), 15, true)

	eng.ProcessRecords([]ScreenpipeRecord{{
		Type: "accessibility", Timestamp: t0.Add(70 * time.Second).Format(time.RFC3339),
		AppName: "Safari浏览器", WindowName: "eBPF 原理", BrowserURL: "https://ebpf.io/what-is-ebpf/",
		Text: "eBPF maps",
	}}, t0.Add(72*time.Second), 15, true)

	if ev := eng.ProcessRecords(nil, t0.Add(105*time.Second), 15, true); len(ev) != 0 {
		t.Fatalf("static pause without app switch must not split video, got %d events", len(ev))
	}

	// Switch to Finder -> fires ONCE with pointer only
	ev := eng.ProcessRecords([]ScreenpipeRecord{{
		Type: "accessibility", Timestamp: t0.Add(115 * time.Second).Format(time.RFC3339),
		AppName: "Finder", WindowName: "Downloads",
	}}, t0.Add(120*time.Second), 15, true)
	if len(ev) != 1 {
		t.Fatalf("expected 1 breakpoint event, got %d", len(ev))
	}
	refs := readScreenpipeRefs(sdir, 10)
	if len(refs) != 1 || refs[0].Slug != "ebpf" || refs[0].DwellSeconds < 70 {
		t.Fatalf("unexpected refs: %+v", refs)
	}
}

func TestSearchAllPaginatesWithoutTruncation(t *testing.T) {
	calls := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		off := r.URL.Query().Get("offset")
		if off == "0" {
			_, _ = w.Write([]byte(`{"data":[{"type":"audio","content":{"timestamp":"2026-12-07T15:00:01Z","transcription":"part 1"}},{"type":"audio","content":{"timestamp":"2026-12-07T15:00:02Z","transcription":"part 2"}}]}`))
			return
		}
		_, _ = w.Write([]byte(`{"data":[{"type":"audio","content":{"timestamp":"2026-12-07T15:00:03Z","transcription":"part 3"}}]}`))
	}))
	defer srv.Close()

	cli := &ScreenpipeClient{BaseURL: srv.URL, HTTP: srv.Client()}
	t0 := time.Date(2026, 12, 7, 15, 0, 0, 0, time.UTC)
	rows, err := cli.SearchAll(context.Background(), t0, t0.Add(time.Minute), "audio", "", "", 2, 10)
	if err != nil {
		t.Fatal(err)
	}
	if calls != 2 || len(rows) != 3 {
		t.Fatalf("expected 2 pages and 3 rows, got calls=%d rows=%d", calls, len(rows))
	}
}

func TestSessionLeaseLifecycle(t *testing.T) {
	dir := t.TempDir()
	t0 := time.Date(2026, 12, 8, 10, 0, 0, 0, time.UTC)

	if readSessionLease(dir).IsActiveAt(t0) {
		t.Fatalf("expected fresh dir lease to be inactive")
	}

	l1, err := activateLease(dir, "ebpf", "learn_capture", 45*time.Minute, t0)
	if err != nil {
		t.Fatal(err)
	}
	if !l1.IsActiveAt(t0.Add(10 * time.Minute)) {
		t.Fatalf("expected lease active at +10m")
	}
	// Extending with a shorter TTL must NOT shorten existing later expiry.
	l2, err := activateLease(dir, "ebpf", "active_study", 10*time.Minute, t0.Add(5*time.Minute))
	if err != nil {
		t.Fatal(err)
	}
	if l2.ExpiresAt != l1.ExpiresAt {
		t.Fatalf("expected expiry preserved (%s), got %s", l1.ExpiresAt, l2.ExpiresAt)
	}
	// After 46m, lease must expire.
	if readSessionLease(dir).IsActiveAt(t0.Add(46 * time.Minute)) {
		t.Fatalf("expected lease expired at +46m")
	}
	// Explicit deactivate stops immediately.
	if err := deactivateLease(dir); err != nil {
		t.Fatal(err)
	}
	if readSessionLease(dir).IsActiveAt(t0) {
		t.Fatalf("expected lease inactive after deactivate")
	}
}
