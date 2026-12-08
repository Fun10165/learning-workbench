package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"mime/multipart"
	"net/http"
	"net/textproto"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"
)

const (
	defaultDeepSeekASRURL = "https://api.deepseek.com/v1/tools/asr"
	defaultASRProxyAddr   = "127.0.0.1:8080"
	maxDeepSeekAudioBytes = 7_800_000 // DeepSeek hard limit: 8 MiB
)

var (
	deepseekHeaderRe = regexp.MustCompile(`^deepseek\s*:\s*$`)
	apiKeyCmdRe      = regexp.MustCompile(`^apiKey\s*:\s*["']?!(.*?)["']?\s*$`)
)

// parseOMPDeepSeekKeyCmd reads the `!security ...` Keychain command under `deepseek:`
// from ~/.omp/agent/models.yml. Only allows macOS `security` binary.
func parseOMPDeepSeekKeyCmd(modelsYML string) []string {
	fallback := []string{"security", "find-generic-password", "-ws", "omp-deepseek"}
	raw, err := os.ReadFile(modelsYML)
	if err != nil {
		return fallback
	}
	inDeepSeek := false
	baseIndent := -1
	for _, line := range strings.Split(string(raw), "\n") {
		trimmed := strings.TrimSpace(line)
		if trimmed == "" || strings.HasPrefix(trimmed, "#") {
			continue
		}
		indent := len(line) - len(strings.TrimLeft(line, " "))
		if deepseekHeaderRe.MatchString(trimmed) {
			inDeepSeek = true
			baseIndent = indent
			continue
		}
		if inDeepSeek {
			if baseIndent >= 0 && indent <= baseIndent {
				inDeepSeek = false
				continue
			}
			m := apiKeyCmdRe.FindStringSubmatch(trimmed)
			if len(m) == 2 {
				parts := splitShellWords(strings.TrimSpace(m[1]))
				if len(parts) > 0 && (parts[0] == "security" || parts[0] == "/usr/bin/security") {
					return parts
				}
			}
		}
	}
	return fallback
}

func splitShellWords(s string) []string {
	var out []string
	var cur strings.Builder
	var quote byte
	for i := 0; i < len(s); i++ {
		ch := s[i]
		if quote != 0 {
			if ch == quote {
				quote = 0
			} else {
				cur.WriteByte(ch)
			}
			continue
		}
		switch ch {
		case '"', '\'':
			quote = ch
		case ' ', '\t':
			if cur.Len() > 0 {
				out = append(out, cur.String())
				cur.Reset()
			}
		default:
			cur.WriteByte(ch)
		}
	}
	if cur.Len() > 0 {
		out = append(out, cur.String())
	}
	return out
}

func resolveDeepSeekKey(modelsYML string) (string, error) {
	if env := strings.TrimSpace(os.Getenv("DEEPSEEK_API_KEY")); env != "" {
		return env, nil
	}
	cmdArgs := parseOMPDeepSeekKeyCmd(modelsYML)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	out, err := exec.CommandContext(ctx, cmdArgs[0], cmdArgs[1:]...).Output()
	if err != nil {
		return "", fmt.Errorf("keychain lookup failed (%s): %w", strings.Join(cmdArgs, " "), err)
	}
	key := strings.TrimSpace(string(out))
	if key == "" {
		return "", errors.New("keychain returned empty DeepSeek API key")
	}
	return key, nil
}

type keyCache struct {
	mu        sync.Mutex
	modelsYML string
	key       string
	expiresAt time.Time
}

func (k *keyCache) get() (string, error) {
	k.mu.Lock()
	defer k.mu.Unlock()
	if k.key != "" && time.Now().Before(k.expiresAt) {
		return k.key, nil
	}
	val, err := resolveDeepSeekKey(k.modelsYML)
	if err != nil {
		return "", err
	}
	k.key = val
	k.expiresAt = time.Now().Add(time.Hour)
	return k.key, nil
}

func (k *keyCache) invalidate() {
	k.mu.Lock()
	defer k.mu.Unlock()
	k.key = ""
	k.expiresAt = time.Time{}
}

func findFFmpeg() (string, error) {
	candidates := []string{}
	if p, err := exec.LookPath("ffmpeg"); err == nil {
		candidates = append(candidates, p)
	}
	home, _ := os.UserHomeDir()
	user := filepath.Base(home)
	candidates = append(candidates,
		filepath.Join("/etc/profiles/per-user", user, "bin", "ffmpeg"),
		"/opt/homebrew/bin/ffmpeg",
		"/usr/local/bin/ffmpeg",
	)
	for _, c := range candidates {
		if info, err := os.Stat(c); err == nil && !info.IsDir() {
			return c, nil
		}
	}
	return "", errors.New("ffmpeg not found")
}

// ensureDeepSeekAudio ensures payload is WAV or Ogg Opus and <= 7.8 MiB.
// When Screenpipe sends openaiCompatibleRawAudio=true (16-bit PCM WAV), happy path does zero transcoding.
func ensureDeepSeekAudio(filename string, data []byte) (string, []byte, string, error) {
	isWAV := len(data) >= 12 && string(data[0:4]) == "RIFF" && string(data[8:12]) == "WAVE"
	isOGG := len(data) >= 4 && string(data[0:4]) == "OggS"
	if (isWAV || isOGG) && len(data) <= maxDeepSeekAudioBytes {
		if isWAV {
			return "audio.wav", data, "audio/wav", nil
		}
		return "audio.ogg", data, "audio/ogg", nil
	}

	ff, err := findFFmpeg()
	if err != nil {
		return "", nil, "", err
	}
	tmpDir, err := os.MkdirTemp("", "ds-asr-conv-*")
	if err != nil {
		return "", nil, "", err
	}
	defer os.RemoveAll(tmpDir)

	base := filepath.Base(filename)
	if base == "" || base == "." || base == "/" {
		base = "input.bin"
	}
	src := filepath.Join(tmpDir, base)
	dst := filepath.Join(tmpDir, "audio.ogg")
	if err := os.WriteFile(src, data, 0o600); err != nil {
		return "", nil, "", err
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, ff,
		"-hide_banner", "-loglevel", "error", "-y",
		"-i", src,
		"-vn", "-ac", "1", "-ar", "16000",
		"-c:a", "libopus", "-b:a", "24k",
		dst,
	)
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	if err := cmd.Run(); err != nil {
		return "", nil, "", fmt.Errorf("ffmpeg transcode failed: %w (%s)", err, strings.TrimSpace(stderr.String()))
	}
	out, err := os.ReadFile(dst)
	if err != nil {
		return "", nil, "", err
	}
	if len(out) > maxDeepSeekAudioBytes {
		return "", nil, "", fmt.Errorf("transcoded audio still exceeds 8 MiB (%d bytes)", len(out))
	}
	return "audio.ogg", out, "audio/ogg", nil
}

type forwardFunc func(ctx context.Context, filename string, data []byte, contentType string) (string, error)

func makeDeepSeekForwarder(endpoint string, kc *keyCache) forwardFunc {
	httpClient := &http.Client{Timeout: 90 * time.Second}
	return func(ctx context.Context, filename string, data []byte, contentType string) (string, error) {
		key, err := kc.get()
		if err != nil {
			return "", err
		}
		var body bytes.Buffer
		mw := multipart.NewWriter(&body)
		h := make(textproto.MIMEHeader)
		h.Set("Content-Disposition", fmt.Sprintf(`form-data; name="file"; filename="%s"`, filename))
		h.Set("Content-Type", contentType)
		pw, err := mw.CreatePart(h)
		if err != nil {
			return "", err
		}
		if _, err := pw.Write(data); err != nil {
			return "", err
		}
		if err := mw.Close(); err != nil {
			return "", err
		}

		req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, &body)
		if err != nil {
			return "", err
		}
		req.Header.Set("Authorization", "Bearer "+key)
		req.Header.Set("Content-Type", mw.FormDataContentType())
		req.Header.Set("Accept", "application/json")

		resp, err := httpClient.Do(req)
		if err != nil {
			return "", err
		}
		defer resp.Body.Close()
		respBytes, err := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
		if err != nil {
			return "", err
		}
		if resp.StatusCode == http.StatusUnauthorized {
			kc.invalidate()
		}
		if resp.StatusCode < 200 || resp.StatusCode >= 300 {
			msg := string(respBytes)
			if len(msg) > 300 {
				msg = msg[:300]
			}
			return "", fmt.Errorf("deepseek ASR HTTP %d: %s", resp.StatusCode, msg)
		}
		var parsed struct {
			Text string `json:"text"`
		}
		if err := json.Unmarshal(respBytes, &parsed); err != nil {
			return "", fmt.Errorf("decode deepseek ASR JSON: %w", err)
		}
		return parsed.Text, nil
	}
}

func newASRProxyHandler(forward forwardFunc) http.Handler {
	mux := http.NewServeMux()
	writeJSON := func(w http.ResponseWriter, code int, v any) {
		b, _ := json.Marshal(v)
		w.Header().Set("Content-Type", "application/json; charset=utf-8")
		w.WriteHeader(code)
		_, _ = w.Write(b)
	}

	mux.HandleFunc("GET /health", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "backend": "deepseek-asr"})
	})
	mux.HandleFunc("GET /v1/models", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusOK, map[string]any{"data": []map[string]string{{"id": "deepseek-asr"}}})
	})

	transcribeHandler := func(w http.ResponseWriter, r *http.Request) {
		r.Body = http.MaxBytesReader(w, r.Body, 32<<20)
		if err := r.ParseMultipartForm(16 << 20); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]string{"error": "invalid multipart form"})
			return
		}
		f, hdr, err := r.FormFile("file")
		if err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]string{"error": "missing `file` field"})
			return
		}
		defer f.Close()
		raw, err := io.ReadAll(io.LimitReader(f, 32<<20))
		if err != nil || len(raw) == 0 {
			writeJSON(w, http.StatusBadRequest, map[string]string{"error": "empty audio file"})
			return
		}
		outName, outBytes, outCType, err := ensureDeepSeekAudio(hdr.Filename, raw)
		if err != nil {
			fmt.Fprintf(os.Stderr, "[asr-proxy] prepare audio error: %v\n", err)
			writeJSON(w, http.StatusBadGateway, map[string]string{"error": err.Error()})
			return
		}
		t0 := time.Now()
		text, err := forward(r.Context(), outName, outBytes, outCType)
		if err != nil {
			fmt.Fprintf(os.Stderr, "[asr-proxy] deepseek forward error: %v\n", err)
			writeJSON(w, http.StatusBadGateway, map[string]string{"error": err.Error()})
			return
		}
		fmt.Printf("[asr-proxy] 200 OK (%s, %dB) -> %d chars in %dms\n",
			outName, len(outBytes), len([]rune(text)), time.Since(t0).Milliseconds())
		writeJSON(w, http.StatusOK, map[string]string{"text": text})
	}
	mux.HandleFunc("POST /v1/audio/transcriptions", transcribeHandler)
	mux.HandleFunc("POST /audio/transcriptions", transcribeHandler)
	return mux
}

func runASRProxy(addr, endpoint, modelsYML string) error {
	kc := &keyCache{modelsYML: modelsYML}
	srv := &http.Server{
		Addr:              addr,
		Handler:           newASRProxyHandler(makeDeepSeekForwarder(endpoint, kc)),
		ReadHeaderTimeout: 10 * time.Second,
	}
	fmt.Printf("[asr-proxy] listening on http://%s/v1/audio/transcriptions -> %s\n", addr, endpoint)
	return srv.ListenAndServe()
}
