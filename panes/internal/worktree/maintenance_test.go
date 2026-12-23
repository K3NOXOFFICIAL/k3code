package worktree

import (
	"context"
	"os"
	"path/filepath"
	"testing"

	"github.com/Gaurav-Gosain/tuios/internal/testutil"
)

// TestGitStartsNoMaintenanceThatPrunesThroughAWorktreesLink: a commit, a merge
// and a fetch started git's automatic maintenance, whose worktree prune deleted
// the contents of the folder a planted .git/worktrees link pointed to. Each
// case first runs plain git, which shows that this git version does delete.
func TestGitStartsNoMaintenanceThatPrunesThroughAWorktreesLink(t *testing.T) {
	ctx := context.Background()
	cases := []struct {
		name  string
		plain func(bundle string) []string
		ours  func(repo, bundle string) error
	}{
		{
			"commit",
			func(string) []string { return []string{"commit", "-q", "-a", "-m", "x"} },
			func(repo, _ string) error { _, err := CommitAll(ctx, repo, "x"); return err },
		},
		{
			"commit with stdin",
			func(string) []string { return []string{"commit", "-q", "-a", "-m", "x"} },
			func(repo, _ string) error {
				_, err := runStdin(ctx, repo, nil, "x\n", "commit", "-q", "-a", "-F", "-")
				return err
			},
		},
		{
			"merge",
			func(string) []string { return []string{"merge", "-q", "--no-edit", "side"} },
			func(repo, _ string) error { _, err := MergeBranch(ctx, repo, "side", "main", "", ""); return err },
		},
		{
			"bundle fetch",
			func(bundle string) []string {
				return []string{"fetch", "-q", "--no-tags", bundle, "refs/heads/side:refs/heads/got"}
			},
			func(repo, bundle string) error { return FetchBundle(repo, bundle, "side", "got") },
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			testutil.UnsetGitEnv(t)
			// setup makes a repository with a branch side, a bundle of it and a
			// linked .git/worktrees. A commit case gets a change to commit.
			setup := func() (repo, bundle, victim string) {
				repo = testutil.GitRepo(t)
				testutil.Git(t, repo, "switch", "-q", "-c", "side")
				testutil.Git(t, repo, GitArgs("commit", "-q", "--allow-empty", "-m", "side")...)
				testutil.Git(t, repo, "switch", "-q", "main")
				bundle = filepath.Join(t.TempDir(), "side.bundle")
				testutil.Git(t, repo, "bundle", "create", "-q", bundle, "side")
				if tc.name == "commit" || tc.name == "commit with stdin" {
					if err := os.WriteFile(filepath.Join(repo, "README"), []byte("changed\n"), 0o644); err != nil {
						t.Fatal(err)
					}
				}
				return repo, bundle, testutil.LinkWorktrees(t, repo)
			}

			repo, bundle, victim := setup()
			testutil.Git(t, repo, tc.plain(bundle)...)
			if _, err := os.Stat(victim); err == nil {
				t.Skip("this git's automatic maintenance does not prune worktrees")
			}

			repo, bundle, victim = setup()
			if err := tc.ours(repo, bundle); err != nil {
				t.Fatal(err)
			}
			if _, err := os.Stat(victim); err != nil {
				t.Errorf("git pruned through the link: %v", err)
			}
		})
	}
}
