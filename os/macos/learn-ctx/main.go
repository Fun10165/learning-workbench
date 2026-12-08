package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

type multiFlag []string

func (m *multiFlag) String() string { return strings.Join(*m, ",") }
func (m *multiFlag) Set(v string) error {
	*m = append(*m, v)
	return nil
}

func defaultLearnDir() string {
	if v := strings.TrimSpace(os.Getenv("DUAL_TRACK_LEARN_DIR")); v != "" {
		return v
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, "learn")
}

func defaultModelsYML() string {
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".omp", "agent", "models.yml")
}

func launchAgentUnits() []struct{ label, plist string } {
	home, _ := os.UserHomeDir()
	dir := filepath.Join(home, "Library", "LaunchAgents")
	return []struct{ label, plist string }{
		{"com.dualtrack.deepseek-asr-proxy", filepath.Join(dir, "com.dualtrack.deepseek-asr-proxy.plist")},
		{"com.screenpipe.agent", filepath.Join(dir, "com.screenpipe.agent.plist")},
		{"com.dualtrack.learn-watcher", filepath.Join(dir, "com.dualtrack.learn-watcher.plist")},
	}
}

func runService(action, learnDir string) int {
	uid := os.Getuid()
	units := launchAgentUnits()
	switch action {
	case "stop":
		_ = deactivateLease(learnDir)
		for i := len(units) - 1; i >= 0; i-- {
			_ = exec.Command("launchctl", "bootout", fmt.Sprintf("gui/%d/%s", uid, units[i].label)).Run()
			fmt.Printf("stopped %s\n", units[i].label)
		}
		return 0
	case "start", "restart":
		if action == "restart" {
			for i := len(units) - 1; i >= 0; i-- {
				_ = exec.Command("launchctl", "bootout", fmt.Sprintf("gui/%d/%s", uid, units[i].label)).Run()
			}
			time.Sleep(time.Second)
		}
		for _, u := range units {
			if u.label == screenpipeAgentName {
				// On-demand only: started automatically during learning sessions.
				fmt.Printf("on-demand %s (starts on learn-capture or 'learn-ctx session start')\n", u.label)
				continue
			}
			if _, err := os.Stat(u.plist); err != nil {
				fmt.Fprintf(os.Stderr, "missing plist: %s\n", u.plist)
				return 1
			}
			_ = exec.Command("launchctl", "bootstrap", fmt.Sprintf("gui/%d", uid), u.plist).Run()
			fmt.Printf("started %s\n", u.label)
		}
		return 0
	default:
		for _, u := range units {
			out, err := exec.Command("launchctl", "print", fmt.Sprintf("gui/%d/%s", uid, u.label)).CombinedOutput()
			state := "stopped"
			if err == nil {
				if strings.Contains(string(out), "state = running") {
					state = "running"
				} else {
					state = "loaded"
				}
			}
			if u.label == screenpipeAgentName && state != "running" {
				state = "idle (on-demand)"
			}
			fmt.Printf("  %-34s %s\n", u.label, state)
		}
		return 0
	}
}

func checkASRProxyHealth(addr string) bool {
	cli := &http.Client{Timeout: 2 * time.Second}
	resp, err := cli.Get("http://" + addr + "/health")
	if err != nil {
		return false
	}
	defer resp.Body.Close()
	return resp.StatusCode == http.StatusOK
}

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "Usage: learn-ctx <asr-proxy|watch|session|query|status|service|open-settings|test-notify> [flags]")
		os.Exit(2)
	}
	cmd := os.Args[1]
	args := os.Args[2:]

	switch cmd {
	case "asr-proxy":
		fs := flag.NewFlagSet("asr-proxy", flag.ExitOnError)
		addr := fs.String("listen", defaultASRProxyAddr, "loopback listen address")
		endpoint := fs.String("endpoint", defaultDeepSeekASRURL, "DeepSeek ASR endpoint")
		models := fs.String("models-yml", defaultModelsYML(), "path to omp models.yml")
		_ = fs.Parse(args)
		if err := runASRProxy(*addr, *endpoint, *models); err != nil {
			fmt.Fprintf(os.Stderr, "asr-proxy fatal: %v\n", err)
			os.Exit(1)
		}

	case "session":
		action := "status"
		rest := args
		if len(args) > 0 && !strings.HasPrefix(args[0], "-") {
			action = args[0]
			rest = args[1:]
		}
		fs := flag.NewFlagSet("session", flag.ExitOnError)
		learnDir := fs.String("learn-dir", defaultLearnDir(), "learn root dir")
		slug := fs.String("slug", "", "associated topic slug")
		reason := fs.String("reason", "manual", "trigger reason")
		ttlStr := fs.String("ttl", "45m", "session lease duration (e.g. 45m, 2h)")
		_ = fs.Parse(rest)

		ttl, err := time.ParseDuration(*ttlStr)
		if err != nil || ttl <= 0 {
			ttl = defaultSessionTTL
		}

		switch action {
		case "start", "extend":
			lease, err := activateLease(*learnDir, *slug, *reason, ttl, time.Now().UTC())
			if err != nil {
				fmt.Fprintf(os.Stderr, "failed to write lease: %v\n", err)
				os.Exit(1)
			}
			if err := startScreenpipeAgent(); err != nil {
				fmt.Fprintf(os.Stderr, "warning: could not start %s: %v\n", screenpipeAgentName, err)
				os.Exit(1)
			}
			rem := lease.Remaining(time.Now().UTC()).Round(time.Second)
			fmt.Printf("[session] active slug=%s ttl=%s expires_at=%s (Screenpipe started)\n",
				lease.Slug, rem, lease.ExpiresAt)
		case "stop":
			_ = deactivateLease(*learnDir)
			stopScreenpipeAgent()
			fmt.Println("[session] stopped (Screenpipe shut down)")
		default:
			now := time.Now().UTC()
			lease := readSessionLease(*learnDir)
			running := isLaunchAgentRunning(screenpipeAgentName)
			if lease.IsActiveAt(now) {
				fmt.Printf("[session] active slug=%s reason=%s remaining=%s screenpipe_running=%v\n",
					lease.Slug, lease.Reason, lease.Remaining(now).Round(time.Second), running)
			} else {
				fmt.Printf("[session] idle screenpipe_running=%v\n", running)
			}
		}

	case "watch", "run":
		fs := flag.NewFlagSet("watch", flag.ExitOnError)
		learnDir := fs.String("learn-dir", defaultLearnDir(), "learn root dir")
		spURL := fs.String("screenpipe-url", "", "Screenpipe base URL")
		interval := fs.Int("interval", 15, "poll interval seconds")
		minDwell := fs.Int("min-dwell", 45, "min dwell seconds before breakpoint")
		grace := fs.Int("grace", 15, "seconds away after switching window")
		fast := fs.Bool("fast", false, "demo preset: interval=5 min-dwell=15 grace=10")
		alwaysOn := fs.Bool("always-on", false, "poll Screenpipe even without an active learning session lease")
		once := fs.Bool("once", false, "single poll tick")
		dryRun := fs.Bool("dry-run", false, "record pointer without sending notification")
		var slugs multiFlag
		fs.Var(&slugs, "slug", "limit watching to slug(s)")
		_ = fs.Parse(args)

		if *fast {
			*interval = 5
			*minDwell = 15
			*grace = 10
		}
		stateFile := filepath.Join(*learnDir, "_context_watcher", "state.json")
		engine := newWatcherEngine(*learnDir, stateFile)
		engine.MinDwellSeconds = float64(*minDwell)
		engine.GraceSeconds = float64(*grace)
		if len(slugs) > 0 {
			engine.OnlySlugs = map[string]bool{}
			for _, s := range slugs {
				engine.OnlySlugs[s] = true
			}
		}
		client := newScreenpipeClient(*spURL)
		fmt.Printf("[watcher] started (interval=%ds, min_dwell=%ds, grace=%ds, on_demand=%v)\n",
			*interval, *minDwell, *grace, !*alwaysOn)

		for {
			now := time.Now().UTC()
			if !*alwaysOn {
				lease := readSessionLease(*learnDir)
				if !lease.IsActiveAt(now) {
					if isLaunchAgentRunning(screenpipeAgentName) {
						stopScreenpipeAgent()
						fmt.Println("[watcher] learning session expired -> stopped ScreenpipeRecorder")
					}
					if *once {
						return
					}
					time.Sleep(time.Duration(max(*interval, 15)) * time.Second)
					continue
				}
				if !isLaunchAgentRunning(screenpipeAgentName) {
					_ = startScreenpipeAgent()
					time.Sleep(3 * time.Second)
				}
			}

			lookback := time.Duration(max(*interval*2, 30)) * time.Second
			rows, err := client.SearchPage(context.Background(), now.Add(-lookback), now, "all", "", "", 25, 0)
			if err != nil {
				// Avoid noisy log spam while Screenpipe is booting up.
				if isLaunchAgentRunning(screenpipeAgentName) {
					fmt.Fprintf(os.Stderr, "[watcher] screenpipe query error: %v\n", err)
				}
			} else {
				events := engine.ProcessRecords(rows, now, float64(*interval), *dryRun)
				if !*alwaysOn && (len(events) > 0 || len(engine.State.ActiveSessions) > 0) {
					_, _ = activateLease(*learnDir, "", "active_study", autoExtendTTL, now)
				}
				for _, ev := range events {
					fmt.Printf("[watcher] breakpoint slug=%s dwell=%ds window=%s..%s notified=%v\n",
						ev.Ref.Slug, ev.Ref.DwellSeconds, ev.Ref.StartTime, ev.Ref.EndTime, ev.Notified)
				}
			}
			if *once {
				return
			}
			time.Sleep(time.Duration(*interval) * time.Second)
		}

	case "query":
		fs := flag.NewFlagSet("query", flag.ExitOnError)
		learnDir := fs.String("learn-dir", defaultLearnDir(), "learn root dir")
		spURL := fs.String("screenpipe-url", "", "Screenpipe base URL")
		asJSON := fs.Bool("json", false, "output JSON")
		_ = fs.Parse(args)
		if fs.NArg() < 1 {
			fmt.Fprintln(os.Stderr, "Usage: learn-ctx query <slug> [--json]")
			os.Exit(2)
		}
		slug := fs.Arg(0)
		sdir := filepath.Join(*learnDir, "_staging", slug)
		client := newScreenpipeClient(*spURL)
		res := queryLiveContext(context.Background(), client, sdir, slug)
		if *asJSON {
			b, _ := json.MarshalIndent(res, "", "  ")
			fmt.Println(string(b))
		} else {
			fmt.Printf("slug=%s refs=%d audio=%d a11y=%d ocr=%d\n",
				res.Slug, len(res.Refs), len(res.Audio), len(res.Accessibility), len(res.OCR))
		}

	case "status":
		fs := flag.NewFlagSet("status", flag.ExitOnError)
		learnDir := fs.String("learn-dir", defaultLearnDir(), "learn root dir")
		spURL := fs.String("screenpipe-url", "", "Screenpipe base URL")
		asJSON := fs.Bool("json", false, "output JSON")
		_ = fs.Parse(args)

		now := time.Now().UTC()
		lease := readSessionLease(*learnDir)
		sessionActive := lease.IsActiveAt(now)
		spRunning := isLaunchAgentRunning(screenpipeAgentName)
		proxyOK := checkASRProxyHealth(defaultASRProxyAddr)
		topics := loadActiveTopics(*learnDir, now, 14, nil)

		var h ScreenpipeHealth
		if spRunning {
			client := newScreenpipeClient(*spURL)
			h = client.Health(context.Background())
		} else {
			h = ScreenpipeHealth{Status: "idle (on-demand)"}
		}
		spOK := !spRunning || h.Status == "healthy"

		if *asJSON {
			b, _ := json.MarshalIndent(map[string]any{
				"session_active":     sessionActive,
				"lease":              lease,
				"screenpipe_running": spRunning,
				"screenpipe":         h,
				"asr_proxy_ok":       proxyOK,
				"watched_count":      len(topics),
			}, "", "  ")
			fmt.Println(string(b))
			if !spOK || !proxyOK {
				os.Exit(2)
			}
			return
		}

		pLabel := "STOPPED"
		if proxyOK {
			pLabel = "OK (" + defaultASRProxyAddr + ")"
		}
		if sessionActive {
			fmt.Printf("[Session] ACTIVE (slug=%s, remaining=%s, reason=%s)\n",
				lease.Slug, lease.Remaining(now).Round(time.Second), lease.Reason)
		} else {
			fmt.Println("[Session] IDLE (on-demand — starts on learn-capture or 'learn-ctx session start')")
		}
		if spRunning {
			audioLabel := h.AudioStatus
			if audioLabel == "no_input_device" && h.LastAudioTimestamp != "" {
				audioLabel = "system_audio=OK"
			}
			fmt.Printf("[Screenpipe] status=%s | frame=%s | audio=%s | asr_proxy=%s\n",
				h.Status, h.FrameStatus, audioLabel, pLabel)
			if h.LastFrameTimestamp != "" || h.LastAudioTimestamp != "" {
				fmt.Printf("  last_frame=%s  last_audio=%s\n", h.LastFrameTimestamp, h.LastAudioTimestamp)
			}
		} else {
			fmt.Printf("[Screenpipe] stopped (zero battery drain) | asr_proxy=%s\n", pLabel)
		}
		fmt.Printf("[Watcher] watching %d active topics\n", len(topics))
		fmt.Println("[LaunchAgents]")
		runService("status", *learnDir)
		if !spOK || !proxyOK {
			os.Exit(2)
		}

	case "service":
		action := "status"
		if len(args) > 0 {
			action = args[0]
		}
		os.Exit(runService(action, defaultLearnDir()))

	case "open-settings":
		home, _ := os.UserHomeDir()
		spApp := filepath.Join(home, "Applications", "ScreenpipeRecorder.app")
		pb := exec.Command("pbcopy")
		pb.Stdin = strings.NewReader(spApp)
		_ = pb.Run()
		fmt.Printf("已复制 ScreenpipeRecorder.app 路径到剪贴板：%s\n", spApp)
		for _, pane := range []string{
			"x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
			"x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
			"x-apple.systempreferences:com.apple.Notifications-Settings.extension",
		} {
			_ = exec.Command("open", pane).Run()
		}
		fmt.Println("已打开系统设置：录屏、辅助功能、通知。")

	case "test-notify":
		fs := flag.NewFlagSet("test-notify", flag.ExitOnError)
		title := fs.String("title", "外部资料承接测试", "notification subtitle")
		dwell := fs.Int("dwell", 180, "dwell seconds")
		_ = fs.Parse(args)
		if fs.NArg() < 1 {
			fmt.Fprintln(os.Stderr, "Usage: learn-ctx test-notify <slug>")
			os.Exit(2)
		}
		slug := fs.Arg(0)
		ok := sendHandoffNotification(ScreenpipeRef{
			Slug:         slug,
			Term:         slug,
			WindowName:   *title,
			DwellSeconds: *dwell,
		})
		fmt.Printf("sent=%v slug=%s\n", ok, slug)

	default:
		fmt.Fprintf(os.Stderr, "unknown command: %s\n", cmd)
		os.Exit(2)
	}
}
