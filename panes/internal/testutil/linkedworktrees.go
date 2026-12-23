package testutil

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// UnsetGitEnv removes every GIT_* variable from this process's environment
// for the test's lifetime. A suite run from a git hook inherits GIT_DIR, and a
// test's git would then write into the repository being committed to. Call it
// before GitRepo, which sets the variables a test needs.
func UnsetGitEnv(t *testing.T) {
	t.Helper()
	for _, kv := range os.Environ() {
		name, value, _ := strings.Cut(kv, "=")
		if !strings.HasPrefix(name, "GIT_") {
			continue
		}
		t.Setenv(name, value) // puts the variable back after the test
		if err := os.Unsetenv(name); err != nil {
			t.Fatal(err)
		}
	}
}

// LinkWorktrees makes repo's .git/worktrees a symlink to a folder under
// t.TempDir() and returns a file in that folder. The repository's config makes
// automatic maintenance prune worktrees every time and in the foreground, so a
// git command that starts it has deleted the file when it returns.
func LinkWorktrees(t *testing.T, repo string) string {
	t.Helper()
	if got, want := Git(t, repo, "rev-parse", "--absolute-git-dir"), filepath.Join(repo, ".git"); got != want {
		t.Fatalf("the git directory is %s, not the test's own %s", got, want)
	}
	for _, kv := range [][2]string{
		{"maintenance.auto", "true"},
		{"maintenance.autoDetach", "false"},
		{"gc.autoDetach", "false"},
		{"maintenance.worktree-prune.enabled", "true"},
		{"maintenance.worktree-prune.auto", "-1"},
	} {
		Git(t, repo, "config", kv[0], kv[1])
	}
	outside := t.TempDir()
	victim := filepath.Join(outside, "notes", "keep.txt")
	if err := os.MkdirAll(filepath.Dir(victim), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(victim, []byte("keep\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, filepath.Join(repo, ".git", "worktrees")); err != nil {
		t.Skipf("no symlinks here: %v", err)
	}
	return victim
}
