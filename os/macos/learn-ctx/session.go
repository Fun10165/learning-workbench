package main

import (
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

const (
	defaultSessionTTL   = 45 * time.Minute
	autoExtendTTL       = 30 * time.Minute
	screenpipeAgentName = "com.screenpipe.agent"
)

type SessionLease struct {
	Active    bool   `json:"active"`
	Slug      string `json:"slug,omitempty"`
	Reason    string `json:"reason,omitempty"`
	StartedAt string `json:"started_at,omitempty"`
	ExpiresAt string `json:"expires_at,omitempty"`
}

func leaseFilePath(learnDir string) string {
	return filepath.Join(learnDir, "_context_watcher", "lease.json")
}

func readSessionLease(learnDir string) SessionLease {
	raw, err := os.ReadFile(leaseFilePath(learnDir))
	if err != nil {
		return SessionLease{}
	}
	var l SessionLease
	if err := json.Unmarshal(raw, &l); err != nil {
		return SessionLease{}
	}
	return l
}

func writeSessionLease(learnDir string, l SessionLease) error {
	p := leaseFilePath(learnDir)
	if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
		return err
	}
	b, err := json.MarshalIndent(l, "", "  ")
	if err != nil {
		return err
	}
	tmp := p + ".tmp"
	if err := os.WriteFile(tmp, b, 0o644); err != nil {
		return err
	}
	return os.Rename(tmp, p)
}

func (l SessionLease) IsActiveAt(now time.Time) bool {
	if !l.Active || strings.TrimSpace(l.ExpiresAt) == "" {
		return false
	}
	exp, err := time.Parse(time.RFC3339, l.ExpiresAt)
	if err != nil {
		return false
	}
	return now.Before(exp)
}

func (l SessionLease) Remaining(now time.Time) time.Duration {
	if !l.Active || strings.TrimSpace(l.ExpiresAt) == "" {
		return 0
	}
	exp, err := time.Parse(time.RFC3339, l.ExpiresAt)
	if err != nil {
		return 0
	}
	rem := exp.Sub(now)
	if rem < 0 {
		return 0
	}
	return rem
}

// activateLease starts or extends a learning recording lease without shortening an existing later expiry.
func activateLease(learnDir, slug, reason string, ttl time.Duration, now time.Time) (SessionLease, error) {
	if ttl <= 0 {
		ttl = defaultSessionTTL
	}
	cur := readSessionLease(learnDir)
	newExp := now.Add(ttl)
	if cur.IsActiveAt(now) {
		if curExp, err := time.Parse(time.RFC3339, cur.ExpiresAt); err == nil && curExp.After(newExp) {
			newExp = curExp
		}
		if slug != "" {
			cur.Slug = slug
		}
		if reason != "" {
			cur.Reason = reason
		}
		cur.ExpiresAt = newExp.UTC().Format(time.RFC3339)
		return cur, writeSessionLease(learnDir, cur)
	}
	next := SessionLease{
		Active:    true,
		Slug:      slug,
		Reason:    reason,
		StartedAt: now.UTC().Format(time.RFC3339),
		ExpiresAt: newExp.UTC().Format(time.RFC3339),
	}
	return next, writeSessionLease(learnDir, next)
}

func deactivateLease(learnDir string) error {
	return writeSessionLease(learnDir, SessionLease{Active: false})
}

func screenpipePlistPath() string {
	home, _ := os.UserHomeDir()
	return filepath.Join(home, "Library", "LaunchAgents", screenpipeAgentName+".plist")
}

func isLaunchAgentRunning(label string) bool {
	uid := os.Getuid()
	out, err := exec.Command("launchctl", "print", fmt.Sprintf("gui/%d/%s", uid, label)).CombinedOutput()
	if err != nil {
		return false
	}
	return strings.Contains(string(out), "state = running")
}

func startScreenpipeAgent() error {
	uid := os.Getuid()
	target := fmt.Sprintf("gui/%d/%s", uid, screenpipeAgentName)
	if isLaunchAgentRunning(screenpipeAgentName) {
		return nil
	}
	plist := screenpipePlistPath()
	if _, err := os.Stat(plist); err != nil {
		return fmt.Errorf("missing screenpipe plist: %s", plist)
	}
	// Ensure loaded (ignore error if already bootstrapped).
	_ = exec.Command("launchctl", "bootstrap", fmt.Sprintf("gui/%d", uid), plist).Run()
	if isLaunchAgentRunning(screenpipeAgentName) {
		return nil
	}
	out, err := exec.Command("launchctl", "kickstart", target).CombinedOutput()
	if err != nil && !isLaunchAgentRunning(screenpipeAgentName) {
		return fmt.Errorf("launchctl kickstart %s failed: %w (%s)", target, err, strings.TrimSpace(string(out)))
	}
	return nil
}

func stopScreenpipeAgent() {
	uid := os.Getuid()
	_ = exec.Command("launchctl", "bootout", fmt.Sprintf("gui/%d/%s", uid, screenpipeAgentName)).Run()
}
