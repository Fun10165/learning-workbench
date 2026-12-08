package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"time"
)

var (
	terminalAppSubstrings = []string{"tern", "terminal", "iterm", "kitty", "ghostty", "alacritty", "wezterm", "warp"}
	selfLogMarkers        = []string{"learn-watch", "learn-ctx", "learn-screenpipe", "screenpipe_audio::", "screenpipe_screen::", "screenpipe_engine::", "[watcher]"}
	asciiWordRe           = regexp.MustCompile(`^[A-Za-z0-9_+#.-]+$`)
	cjkRe                 = regexp.MustCompile(`[\p{Han}]`)
)

type StagedTopic struct {
	Slug       string `json:"slug"`
	Term       string `json:"term"`
	Status     string `json:"status"`
	LastSeen   string `json:"last_seen"`
	StagingDir string `json:"staging_dir"`
}

type ActiveSession struct {
	Slug         string  `json:"slug"`
	Term         string  `json:"term"`
	StagingDir   string  `json:"staging_dir"`
	ResourceKey  string  `json:"resource_key"`
	AppName      string  `json:"app_name"`
	WindowName   string  `json:"window_name"`
	BrowserURL   string  `json:"browser_url"`
	FirstSeen    string  `json:"first_seen"`
	LastSeen     string  `json:"last_seen"`
	DwellSeconds float64 `json:"dwell_seconds"`
}

type ScreenpipeRef struct {
	TS           string `json:"ts"`
	Slug         string `json:"slug"`
	Term         string `json:"term"`
	StartTime    string `json:"start_time"`
	EndTime      string `json:"end_time"`
	DwellSeconds int    `json:"dwell_seconds"`
	AppName      string `json:"app_name"`
	WindowName   string `json:"window_name"`
	BrowserURL   string `json:"browser_url"`
	ResourceKey  string `json:"resource_key"`
}

type WatcherState struct {
	ActiveSessions    map[string]*ActiveSession `json:"active_sessions"`
	NotifiedKeys      map[string]string         `json:"notified_keys"`
	NotifyTimestamps  []string                  `json:"notify_timestamps"`
	LastForegroundKey string                    `json:"last_foreground_key"`
}

type TriggerEvent struct {
	SessionID string        `json:"session_id"`
	Ref       ScreenpipeRef `json:"ref"`
	Notified  bool          `json:"notified"`
	Skipped   bool          `json:"skipped_cooldown"`
}

func isSelfNoise(windowName, text string) bool {
	wl := strings.ToLower(windowName)
	if strings.Contains(wl, "quicklearn") || strings.Contains(wl, "quick learn") {
		return true
	}
	tl := strings.ToLower(text)
	for _, m := range selfLogMarkers {
		if strings.Contains(tl, m) {
			return true
		}
	}
	return false
}

func isTerminalApp(appName string) bool {
	al := strings.ToLower(appName)
	for _, tok := range terminalAppSubstrings {
		if strings.Contains(al, tok) {
			return true
		}
	}
	return false
}

func matchTermInText(term, slug, text string) bool {
	if text == "" {
		return false
	}
	hay := strings.ToLower(text)
	cands := []string{}
	seen := map[string]bool{}
	for _, raw := range []string{term, strings.ReplaceAll(slug, "-", " ")} {
		v := normalizeSpaces(raw)
		vl := strings.ToLower(v)
		if len([]rune(vl)) >= 2 && !seen[vl] {
			seen[vl] = true
			cands = append(cands, vl)
		}
	}
	for _, c := range cands {
		if cjkRe.MatchString(c) {
			if strings.Contains(hay, c) {
				return true
			}
		} else if asciiWordRe.MatchString(c) {
			if containsASCIIWord(hay, c) {
				return true
			}
		} else if len(c) >= 3 && strings.Contains(hay, c) {
			return true
		}
	}
	return false
}

func isASCIIWordByte(b byte) bool {
	return (b >= 'a' && b <= 'z') || (b >= '0' && b <= '9') || b == '_'
}

func containsASCIIWord(hay, needle string) bool {
	start := 0
	for {
		idx := strings.Index(hay[start:], needle)
		if idx < 0 {
			return false
		}
		abs := start + idx
		leftOK := abs == 0 || !isASCIIWordByte(hay[abs-1])
		end := abs + len(needle)
		rightOK := end == len(hay) || !isASCIIWordByte(hay[end])
		if leftOK && rightOK {
			return true
		}
		start = abs + 1
	}
}

func makeResourceKey(appName, windowName, browserURL string) string {
	if browserURL != "" {
		if u, err := url.Parse(strings.TrimSpace(browserURL)); err == nil {
			base := strings.TrimRight(u.Host+u.Path, "/")
			if base != "" {
				if len(base) > 160 {
					base = base[:160]
				}
				return base
			}
		}
	}
	a := strings.ToLower(normalizeSpaces(appName))
	if a == "" {
		a = "unknown"
	}
	w := normalizeSpaces(windowName)
	if w == "" {
		w = "untitled"
	}
	if len([]rune(w)) > 120 {
		w = string([]rune(w)[:120])
	}
	return a + "::" + w
}

func parseTS(s string) (time.Time, bool) {
	if s == "" {
		return time.Time{}, false
	}
	for _, layout := range []string{time.RFC3339Nano, time.RFC3339} {
		if t, err := time.Parse(layout, strings.TrimSpace(s)); err == nil {
			return t.UTC(), true
		}
	}
	return time.Time{}, false
}

func loadActiveTopics(learnDir string, now time.Time, windowDays int, onlySlugs map[string]bool) []StagedTopic {
	stagingRoot := filepath.Join(learnDir, "_staging")
	entries, err := os.ReadDir(stagingRoot)
	if err != nil {
		return nil
	}
	cutoff := now.Add(-time.Duration(windowDays) * 24 * time.Hour)
	var out []StagedTopic
	for _, ent := range entries {
		if !ent.IsDir() {
			continue
		}
		sdir := filepath.Join(stagingRoot, ent.Name())
		raw, err := os.ReadFile(filepath.Join(sdir, "meta.json"))
		if err != nil {
			continue
		}
		var meta struct {
			Slug     string `json:"slug"`
			Term     string `json:"term"`
			Status   string `json:"status"`
			LastSeen string `json:"last_seen"`
		}
		if err := json.Unmarshal(raw, &meta); err != nil {
			continue
		}
		if meta.Slug == "" {
			meta.Slug = ent.Name()
		}
		if meta.Term == "" {
			meta.Term = meta.Slug
		}
		if len(onlySlugs) > 0 {
			if !onlySlugs[meta.Slug] {
				continue
			}
		} else {
			if meta.Status != "" && meta.Status != "staging" && meta.Status != "promoted" {
				continue
			}
			if ls, ok := parseTS(meta.LastSeen); ok && ls.Before(cutoff) {
				continue
			}
		}
		out = append(out, StagedTopic{
			Slug:       meta.Slug,
			Term:       meta.Term,
			Status:     meta.Status,
			LastSeen:   meta.LastSeen,
			StagingDir: sdir,
		})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].LastSeen > out[j].LastSeen })
	return out
}

type WatcherEngine struct {
	LearnDir          string
	StateFile         string
	MinDwellSeconds   float64
	GraceSeconds      float64
	IdleCloseSeconds  float64
	CooldownMinutes   int
	MaxPerHour        int
	TopicWindowDays   int
	OnlySlugs         map[string]bool
	NotifyFn          func(ref ScreenpipeRef) bool
	State             WatcherState
}

func newWatcherEngine(learnDir, stateFile string) *WatcherEngine {
	e := &WatcherEngine{
		LearnDir:         learnDir,
		StateFile:        stateFile,
		MinDwellSeconds:  45,
		GraceSeconds:     15,
		IdleCloseSeconds: 180,
		CooldownMinutes:  60,
		MaxPerHour:       3,
		TopicWindowDays:  14,
	}
	e.loadState()
	return e
}

func (e *WatcherEngine) loadState() {
	e.State = WatcherState{
		ActiveSessions: map[string]*ActiveSession{},
		NotifiedKeys:   map[string]string{},
	}
	raw, err := os.ReadFile(e.StateFile)
	if err != nil {
		return
	}
	_ = json.Unmarshal(raw, &e.State)
	if e.State.ActiveSessions == nil {
		e.State.ActiveSessions = map[string]*ActiveSession{}
	}
	if e.State.NotifiedKeys == nil {
		e.State.NotifiedKeys = map[string]string{}
	}
}

func (e *WatcherEngine) saveState() error {
	if err := os.MkdirAll(filepath.Dir(e.StateFile), 0o755); err != nil {
		return err
	}
	b, err := json.MarshalIndent(e.State, "", "  ")
	if err != nil {
		return err
	}
	part := e.StateFile + ".part"
	if err := os.WriteFile(part, b, 0o600); err != nil {
		return err
	}
	return os.Rename(part, e.StateFile)
}

func (e *WatcherEngine) canNotify(sessionID string, now time.Time) bool {
	if prev, ok := e.State.NotifiedKeys[sessionID]; ok {
		if pt, ok2 := parseTS(prev); ok2 && now.Sub(pt) < time.Duration(e.CooldownMinutes)*time.Minute {
			return false
		}
	}
	hourAgo := now.Add(-time.Hour)
	var kept []string
	for _, ts := range e.State.NotifyTimestamps {
		if t, ok := parseTS(ts); ok && !t.Before(hourAgo) {
			kept = append(kept, ts)
		}
	}
	e.State.NotifyTimestamps = kept
	return len(kept) < e.MaxPerHour
}

func (e *WatcherEngine) ProcessRecords(records []ScreenpipeRecord, now time.Time, pollInterval float64, dryRunNotify bool) []TriggerEvent {
	topics := loadActiveTopics(e.LearnDir, now, e.TopicWindowDays, e.OnlySlugs)
	if len(topics) == 0 {
		return nil
	}

	var visual []ScreenpipeRecord
	for _, r := range records {
		if r.Type == "audio" || isSelfNoise(r.WindowName, r.Text) {
			continue
		}
		visual = append(visual, r)
	}
	sort.Slice(visual, func(i, j int) bool { return visual[i].Timestamp < visual[j].Timestamp })

	if len(visual) > 0 {
		newest := visual[len(visual)-1]
		e.State.LastForegroundKey = makeResourceKey(newest.AppName, newest.WindowName, newest.BrowserURL)
	}

	seenThisTick := map[string]bool{}
	for _, rec := range visual {
		recTime, ok := parseTS(rec.Timestamp)
		if !ok {
			recTime = now
		}
		titleURL := strings.TrimSpace(rec.WindowName + " " + rec.BrowserURL)
		combined := strings.TrimSpace(titleURL + " " + rec.Text)

		var matched *StagedTopic
		for i := range topics {
			if matchTermInText(topics[i].Term, topics[i].Slug, titleURL) {
				matched = &topics[i]
				break
			}
		}
		if matched == nil && !isTerminalApp(rec.AppName) {
			for i := range topics {
				if matchTermInText(topics[i].Term, topics[i].Slug, combined) {
					matched = &topics[i]
					break
				}
			}
		}
		if matched == nil {
			continue
		}

		resKey := makeResourceKey(rec.AppName, rec.WindowName, rec.BrowserURL)
		sid := matched.Slug + "::" + resKey
		seenThisTick[sid] = true

		sess := e.State.ActiveSessions[sid]
		if sess == nil {
			sess = &ActiveSession{
				Slug:         matched.Slug,
				Term:         matched.Term,
				StagingDir:   matched.StagingDir,
				ResourceKey:  resKey,
				AppName:      rec.AppName,
				WindowName:   rec.WindowName,
				BrowserURL:   rec.BrowserURL,
				FirstSeen:    recTime.Format(time.RFC3339),
				LastSeen:     recTime.Format(time.RFC3339),
				DwellSeconds: pollInterval,
			}
			e.State.ActiveSessions[sid] = sess
		} else {
			if prev, ok := parseTS(sess.LastSeen); ok {
				delta := recTime.Sub(prev).Seconds()
				maxGap := max(180.0, pollInterval*6)
				if delta > 0 && delta <= maxGap {
					sess.DwellSeconds += delta
				} else if delta > 0 {
					sess.DwellSeconds += pollInterval
				}
			}
			if recTime.Format(time.RFC3339) > sess.LastSeen {
				sess.LastSeen = recTime.Format(time.RFC3339)
			}
			if rec.BrowserURL != "" && sess.BrowserURL == "" {
				sess.BrowserURL = rec.BrowserURL
			}
			if rec.WindowName != "" {
				sess.WindowName = rec.WindowName
			}
		}
	}

	var triggered []TriggerEvent
	var toDelete []string
	lastFG := e.State.LastForegroundKey

	for sid, sess := range e.State.ActiveSessions {
		lastTime, ok := parseTS(sess.LastSeen)
		if !ok {
			lastTime = now
		}
		away := now.Sub(lastTime).Seconds()
		switched := lastFG != "" && lastFG != sess.ResourceKey

		if away >= 300 && sess.DwellSeconds < e.MinDwellSeconds {
			toDelete = append(toDelete, sid)
			continue
		}
		if seenThisTick[sid] && !switched {
			continue
		}

		isBreakpoint := (switched && away >= e.GraceSeconds) || (away >= e.IdleCloseSeconds)
		if sess.DwellSeconds >= e.MinDwellSeconds && isBreakpoint {
			ref := appendScreenpipeRef(sess, now)
			ev := TriggerEvent{SessionID: sid, Ref: ref}
			if e.canNotify(sid, now) {
				if !dryRunNotify {
					if e.NotifyFn != nil {
						ev.Notified = e.NotifyFn(ref)
					} else {
						ev.Notified = sendHandoffNotification(ref)
					}
				}
				nowISO := now.UTC().Format(time.RFC3339)
				e.State.NotifiedKeys[sid] = nowISO
				e.State.NotifyTimestamps = append(e.State.NotifyTimestamps, nowISO)
			} else {
				ev.Skipped = true
			}
			triggered = append(triggered, ev)
			toDelete = append(toDelete, sid)
		}
	}
	for _, sid := range toDelete {
		delete(e.State.ActiveSessions, sid)
	}
	_ = e.saveState()
	return triggered
}

func appendScreenpipeRef(sess *ActiveSession, now time.Time) ScreenpipeRef {
	_ = os.MkdirAll(sess.StagingDir, 0o755)
	ref := ScreenpipeRef{
		TS:           now.UTC().Format(time.RFC3339),
		Slug:         sess.Slug,
		Term:         sess.Term,
		StartTime:    sess.FirstSeen,
		EndTime:      sess.LastSeen,
		DwellSeconds: int(sess.DwellSeconds + 0.5),
		AppName:      sess.AppName,
		WindowName:   sess.WindowName,
		BrowserURL:   sess.BrowserURL,
		ResourceKey:  sess.ResourceKey,
	}
	if b, err := json.Marshal(ref); err == nil {
		f, err := os.OpenFile(filepath.Join(sess.StagingDir, "screenpipe-refs.jsonl"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)
		if err == nil {
			_, _ = f.Write(append(b, '\n'))
			_ = f.Close()
		}
	}
	title := ref.WindowName
	if title == "" {
		title = ref.BrowserURL
	}
	if title == "" {
		title = ref.AppName
	}
	steering := map[string]string{
		"ts":   ref.TS,
		"kind": "screenpipe_ref",
		"text": fmt.Sprintf("外部浏览《%s》（%ds，Screenpipe 时间窗 %s..%s）", truncateRunes(title, 80), ref.DwellSeconds, ref.StartTime, ref.EndTime),
	}
	if b, err := json.Marshal(steering); err == nil {
		f, err := os.OpenFile(filepath.Join(sess.StagingDir, "steering.jsonl"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)
		if err == nil {
			_, _ = f.Write(append(b, '\n'))
			_ = f.Close()
		}
	}
	return ref
}

func readScreenpipeRefs(stagingDir string, limit int) []ScreenpipeRef {
	raw, err := os.ReadFile(filepath.Join(stagingDir, "screenpipe-refs.jsonl"))
	if err != nil {
		return nil
	}
	var out []ScreenpipeRef
	for _, ln := range strings.Split(string(raw), "\n") {
		ln = strings.TrimSpace(ln)
		if ln == "" {
			continue
		}
		var r ScreenpipeRef
		if err := json.Unmarshal([]byte(ln), &r); err == nil {
			out = append(out, r)
		}
	}
	if limit > 0 && len(out) > limit {
		return out[len(out)-limit:]
	}
	return out
}

func truncateRunes(s string, maxLen int) string {
	rs := []rune(s)
	if len(rs) <= maxLen {
		return s
	}
	return string(rs[:maxLen])
}

func sendHandoffNotification(ref ScreenpipeRef) bool {
	home, _ := os.UserHomeDir()
	handoffBin := filepath.Join(home, ".local", "bin", "learn-handoff")
	notifier := "/opt/homebrew/bin/terminal-notifier"
	if p, err := exec.LookPath("terminal-notifier"); err == nil {
		notifier = p
	}
	dur := fmt.Sprintf("%d 秒", ref.DwellSeconds)
	if ref.DwellSeconds >= 60 {
		dur = fmt.Sprintf("%d 分钟", max(1, (ref.DwellSeconds+30)/60))
	}
	title := fmt.Sprintf("学习上下文已关联 · %s", ref.Term)
	sub := truncateRunes(ref.WindowName, 60)
	if sub == "" {
		sub = ref.Slug
	}
	msg := fmt.Sprintf("刚看了 %s · 点击承接（归档 / 15秒衔接 / 进重线）", dur)

	if _, err := os.Stat(notifier); err == nil {
		ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
		defer cancel()
		cmd := exec.CommandContext(ctx, notifier,
			"-title", title,
			"-subtitle", sub,
			"-message", msg,
			"-group", "dual-track-handoff-"+ref.Slug,
			"-execute", fmt.Sprintf(`"%s" "%s"`, handoffBin, ref.Slug),
		)
		if err := cmd.Run(); err == nil {
			return true
		}
	}

	esc := func(s string) string {
		s = strings.ReplaceAll(s, `\`, `\\`)
		return strings.ReplaceAll(s, `"`, `\"`)
	}
	osa := fmt.Sprintf(`display notification "%s" with title "%s" subtitle "%s"`,
		esc(fmt.Sprintf("刚看了 %s · 运行 learn-handoff %s 承接", dur, ref.Slug)), esc(title), esc(sub))
	ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
	defer cancel()
	return exec.CommandContext(ctx, "osascript", "-e", osa).Run() == nil
}

// LiveQueryResult is returned by `learn-ctx query <slug> --json` for on-demand handoff/heavy reads.
type LiveQueryResult struct {
	Slug          string          `json:"slug"`
	Refs          []ScreenpipeRef `json:"refs"`
	Latest        *ScreenpipeRef  `json:"latest,omitempty"`
	Audio         []string        `json:"audio"`
	Accessibility []string        `json:"accessibility"`
	OCR           []string        `json:"ocr"`
}

func dedupOrdered(items []string) []string {
	var kept []string
	seen := map[string]bool{}
	for _, raw := range items {
		t := normalizeSpaces(raw)
		if t == "" {
			continue
		}
		low := strings.ToLower(t)
		if seen[low] {
			continue
		}
		if len(kept) > 0 {
			prevLow := strings.ToLower(kept[len(kept)-1])
			if len(t) <= len(kept[len(kept)-1]) && strings.Contains(prevLow, low) {
				continue
			}
			if len(kept[len(kept)-1]) < len(t) && strings.Contains(low, prevLow) {
				kept[len(kept)-1] = t
				seen[low] = true
				continue
			}
		}
		kept = append(kept, t)
		seen[low] = true
	}
	return kept
}

func queryLiveContext(ctx context.Context, client *ScreenpipeClient, stagingDir, slug string) LiveQueryResult {
	refs := readScreenpipeRefs(stagingDir, 5)
	res := LiveQueryResult{Slug: slug, Refs: refs}
	if len(refs) == 0 {
		return res
	}
	latest := refs[len(refs)-1]
	res.Latest = &latest
	startTime, ok1 := parseTS(latest.StartTime)
	endTime, ok2 := parseTS(latest.EndTime)
	if !ok1 || !ok2 {
		return res
	}

	fetchVisual := func(ctype string) []string {
		rows, err := client.SearchAll(ctx,
			startTime.Add(-5*time.Second),
			endTime.Add(5*time.Second),
			ctype, latest.AppName, latest.WindowName, 20, 40)
		if err != nil {
			return nil
		}
		var texts []string
		for _, r := range rows {
			if isSelfNoise(r.WindowName, r.Text) {
				continue
			}
			if latest.ResourceKey != "" {
				if makeResourceKey(r.AppName, r.WindowName, r.BrowserURL) != latest.ResourceKey {
					continue
				}
			}
			if r.Text != "" {
				texts = append(texts, r.Text)
			}
		}
		return dedupOrdered(texts)
	}

	res.Accessibility = fetchVisual("accessibility")
	res.OCR = fetchVisual("ocr")

	if audioRows, err := client.SearchAll(ctx,
		startTime.Add(-15*time.Second),
		endTime.Add(20*time.Second),
		"audio", "", "", 20, 40); err == nil {
		var texts []string
		for _, r := range audioRows {
			if r.Text != "" {
				texts = append(texts, r.Text)
			}
		}
		res.Audio = dedupOrdered(texts)
	}
	return res
}
