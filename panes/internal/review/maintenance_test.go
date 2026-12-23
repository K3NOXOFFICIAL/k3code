package review

import (
	"context"
	"os"
	"path/filepath"
	"testing"

	"github.com/Gaurav-Gosain/tuios/internal/testutil"
)

// TestReviewStartsNoMaintenanceThatPrunesThroughAWorktreesLink: in a partial
// clone a diff fetches the old file contents it lacks, and that fetch started
// the automatic maintenance that deletes files through a linked
// .git/worktrees. Plain git runs first, which shows that this git does delete.
func TestReviewStartsNoMaintenanceThatPrunesThroughAWorktreesLink(t *testing.T) {
	ctx := context.Background()
	cases := []struct {
		name string
		ours func(repo string) error
	}{
		{"git", func(repo string) error { _, err := git(ctx, repo, nil, "diff", "HEAD~1", "HEAD"); return err }},
		{"streamUnified", func(repo string) error {
			_, err := streamUnified(ctx, repo, []string{"diff", "HEAD~1", "HEAD"}, []File{{Path: "README"}}, Limits{})
			return err
		}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			testutil.UnsetGitEnv(t)
			origin := testutil.GitRepo(t)
			if err := os.WriteFile(filepath.Join(origin, "README"), []byte("changed\n"), 0o644); err != nil {
				t.Fatal(err)
			}
			testutil.Git(t, origin, "commit", "-q", "-a", "-m", "second")
			testutil.Git(t, origin, "config", "uploadpack.allowFilter", "true")
			setup := func() (repo, victim string) {
				parent, err := filepath.EvalSymlinks(t.TempDir())
				if err != nil {
					t.Fatal(err)
				}
				repo = filepath.Join(parent, "partial")
				testutil.Git(t, parent, "clone", "-q", "--filter=blob:none", "file://"+filepath.ToSlash(origin), repo)
				return repo, testutil.LinkWorktrees(t, repo)
			}

			repo, victim := setup()
			testutil.Git(t, repo, "diff", "HEAD~1", "HEAD")
			if _, err := os.Stat(victim); err == nil {
				t.Skip("this git's automatic maintenance does not prune worktrees here")
			}

			repo, victim = setup()
			if err := tc.ours(repo); err != nil {
				t.Fatal(err)
			}
			if _, err := os.Stat(victim); err != nil {
				t.Errorf("git pruned through the link: %v", err)
			}
		})
	}
}
