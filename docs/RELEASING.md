# Checks, merges and releases without GitHub Actions

k3code's checks, merges and releases use no GitHub-hosted runners. Each runs on a maintainer's machine with three
scripts, so they cost no CI minutes (the optional [runner workflow](#the-runner-workflow-and-auto-merge) runs
`check.sh` on the owner's self-hosted runner):

| Script | Replaces | What it does |
| --- | --- | --- |
| `scripts/ci/check.sh` | `ci.yml`, `gitleaks.yml` | the full local check; `--post` sets the commit status `local-ci` |
| `scripts/ci/merge-pr.sh N` | waiting for the checks, then pressing merge | merges `Main` into the PR, runs the scoped or full check, pushes, posts `local-ci`, merges |
| `scripts/release/release.sh VER` | `release.yml` | checks, builds the assets, publishes the GitHub release (GitHub creates the tag) |

`installer.yml` (macOS and Windows runners) is replaced, as far as Linux can, by `scripts/ci/platforms.sh`; see
[macOS and Windows](#macos-and-windows).

## One-time repository settings (owner)

1. **Branch protection on `Main`:** under Settings → Branches (or Rules), replace the required checks `core`, `tui`,
   `panes`, `vendor_check` and `scan` with one required status check named **`local-ci`**. Keep "require a pull
   request" if you want it; "require branches to be up to date" works with `merge-pr.sh`, which merges `Main` in
   before it checks.
2. **Actions:** Settings → Actions → General → "Disable actions". The checks, merges and releases do not need them,
   unless you use the [runner workflow](#the-runner-workflow-and-auto-merge): it needs Actions on, with local actions
   only. With Actions on, `claude.yml` and `claude-code-review.yml` (hosted runners, remote actions) fail at startup
   while only local actions are allowed, and GitHub's own CodeQL runs use hosted runners.
3. Each maintainer runs `scripts/dev/install-hooks.sh` once per clone (it sets `core.hooksPath` in that clone only).

## The local check

```sh
scripts/ci/check.sh              # full: every area, as CI ran it
scripts/ci/check.sh --quick      # lint, format and the fast checks (the pre-push hook runs this)
scripts/ci/check.sh --changed    # only the areas this branch and your uncommitted changes touch
scripts/ci/check.sh --only core --only shell
scripts/ci/check.sh --plan       # print the commands, run nothing
scripts/ci/check.sh --post       # full run, then set local-ci on HEAD (clean tree, HEAD pushed)
```

Areas: `core` (ruff check, ruff format --check, pytest; needs uv and bubblewrap), `tui` (npm ci, build, typecheck,
eslint, prettier, vitest minus `tui/.ci-test-excludes`; needs Node 22+), `panes` (go build, go vet and go test on the
packages k3 uses, never `go test ./...`; needs Go and a C compiler for `-race`), `vendor` (`scripts/vendor_check.py`;
the full check also builds the wheel and checks that it ships `LICENSE`, `NOTICE` and `LICENSES/`), `secrets`
(gitleaks on the commits over `origin/Main` and on uncommitted changes), `shell` (shellcheck, `sh -n` / `bash -n`). A missing tool fails its area with an install hint. The run is niced (`nice -n 10`); logs and a summary
table go to `.k3dev/ci/<time>/`.

`npm ci` runs only when `tui/package-lock.json` changed since the last install (a hash in
`tui/node_modules/.k3ci-lock`); delete `tui/node_modules` to force a clean install.

`--post` refuses a partial run, a dirty tree and a commit that is on no `origin` branch: the status always describes a
commit everyone can fetch, checked from exactly that tree. A failed run posts `local-ci=failure`.

## Hooks

`scripts/dev/install-hooks.sh` points git at `.githooks/`:

- `pre-commit` checks the staged files only: `ruff format --check` for Python, `prettier --check` for `tui/` (when
  `tui/node_modules` exists) and `gitleaks protect --staged` (when gitleaks is installed). A few seconds.
- `pre-push` runs `check.sh --quick` for a branch push and the **full** check for a push to `refs/heads/Main` or of any
  tag. Deleting a remote branch runs nothing.

`K3CODE_SKIP_HOOKS=1 git push …` skips a hook and says so loudly. Use it only when you ran the check yourself.
`scripts/dev/install-hooks.sh --uninstall` removes the setting.

## Merging a pull request

```sh
scripts/ci/merge-pr.sh --dry-run 42   # everything except push, status and merge
scripts/ci/merge-pr.sh 42
scripts/ci/merge-pr.sh --full 42      # the full check whatever the PR touches
```

The PR must be open, based on `Main`, and its branch must be in this repository (a fork's branch cannot be pushed
to). The script fetches, decides between a scoped and the full check, creates a worktree in
`.k3dev/merge-pr/42-<time>/wt` at the PR head, merges `origin/Main` into it (`--no-ff`), and runs that check of the
merged tree.

**Scoped or full.** A scoped check runs only the areas the PR's files touch (`git diff origin/Main...<head>`, mapped to
areas as `check.sh --changed` does; `secrets` always runs), each area complete with its builds and test suites, never
`--quick`. The full check runs every area. It is full when any of these holds, and the first output line says which:

- `--full`, or the PR has the label **`full-ci`**
- the PR title starts with `feat` or contains "feature"
- more than 40 changed files or more than 1500 changed lines (`K3CODE_CI_FULL_FILES`, `K3CODE_CI_FULL_LINES`)
- more than one merge commit over `Main` (an integration branch; one merge of `Main` into the branch is normal)
- a change to `VENDOR.toml`, `install/`, `scripts/ci/` or a lockfile (`uv.lock`, `package-lock.json`, `go.mod`,
  `go.sum`)

The decision is printed before the check runs (`--dry-run` included), and the `local-ci` description names it:
`scoped: secrets,core,tui passed on …` or `full: local check passed on …`.

When the check passes it pushes the merge commit to the PR branch
(a fast-forward; never forced), sets `local-ci=success` on it, marks a draft PR ready and runs
`gh pr merge 42 --merge --match-head-commit <sha>`, so GitHub merges exactly the commit that was checked. On a
conflict or a failed check it stops and prints the log folder; nothing is pushed. The worktree is removed in every
case; the logs stay in `.k3dev/merge-pr/42-<time>/ci/`.

## The runner workflow and auto-merge

`.github/workflows/local-ci.yml` runs `scripts/ci/check.sh --post` on the owner's self-hosted runner (labels
`self-hosted`, `Linux`, `X64`) when the owner opens, pushes to, reopens or marks ready a pull request whose branch is in
this repository. Each run makes a fresh clone of all branches in the runner's temp folder (hooks off), checks out the
PR head, checks that it is on an `origin` branch, runs the full check and removes the clone, also after a failure or a
cancel. `check.sh` posts `local-ci=success` or `failure` on the head with the job's token (`statuses: write`); nothing
else is posted. A newer push cancels the run of the older head. The job is called `check.sh --post`, not `local-ci`:
a skipped job of that name would satisfy the required check.

**Turn it on:**

1. Bring the runner online as a user with the tools on `PATH`: uv, Node 22+ with npm, Go, cargo with clippy and
   rustfmt, gitleaks, shellcheck, bubblewrap, gh, a C compiler and Python 3.12+. The workflow adds `~/.local/bin`,
   `~/.cargo/bin` and the newest Node and Go that `install/install.sh` puts under `~/.local/share/k3code/`.
2. Under Settings → Actions → General, set "Approval for running fork pull request workflows from contributors" to
   **"Require approval for all external contributors"** (GitHub's default asks only first-time contributors). This is
   what stops a fork PR from adding its own workflow with `runs-on: self-hosted`; the guards in `local-ci.yml` do not
   cover other workflow files. Also set "Workflow permissions" to "Read repository contents and packages
   permissions" and untick "Allow GitHub Actions to create and approve pull requests". These two are hygiene only: a
   workflow file can ask for more permissions itself.
3. Set the repository variable `LOCAL_CI_RUNNER_ENABLED` to `true` (Settings → Secrets and variables → Actions →
   Variables). GitHub compares it without case, so `True` and `TRUE` also turn it on. Until then every run is skipped
   and posts nothing.

**Turn it off:** set the variable to `false` (any value other than `true` in any case) or delete it; the next run is
skipped. Cancel a run that is already queued or running (or stop the runner).

**Auto-merge:** open the PR and press "Enable auto-merge" (or `gh pr merge N --auto --merge`). When the run posts
`local-ci=success` on the head, GitHub merges. A failed check posts `failure` and the PR waits for a new push. A run
that dies before the end (timeout after 60 minutes, a missing `origin/Main`, an offline runner) posts nothing and the
PR stays pending; push again, re-run the job, or use `merge-pr.sh`. Unlike `merge-pr.sh`, the run checks the head
as it is and does not merge `Main` into it first. Only a PR that the owner opened and pushed gets a run: Dependabot PRs
and pushes by anyone else are skipped, post nothing and stay pending; use `merge-pr.sh`, or redo the change in a PR
you open yourself.

**Security model.** A pushed branch of the owner becomes code execution on the runner host: the check runs the
branch's tests and build scripts, and on a `pull_request` event GitHub runs the workflow file of the branch itself, so
a branch can change or drop the guards in it. The guards (the variable, a branch in this repository, the owner as
author and actor) stop honest runs that should not happen; they are not a lock. What keeps others out is that only the
owner can push, and the setting that fork PR workflows from outside collaborators need approval: never approve a fork
run on this repository. Anyone who gets write access, or a token with push rights that leaks, can run code on the
runner. So run the runner as a dedicated unprivileged user with no access to personal files or secrets, or in a
container or VM, ideally ephemeral (`--ephemeral`, one job per runner). Keep the variable off while the runner is not
isolated. The hard off switch is stopping or removing the runner.

`local-ci=success` from the runner only means that the code under test and its dependencies chose to report success.
The job's token is in the environment of everything `check.sh` starts, including install and build code of
dependencies (npm lifecycle scripts, `build.rs`, Python builds). Such code can post `local-ci=success` on the head
before the check ends, so auto-merge fires at once, and it can post any status on any other commit of the repository
while the job runs. Posting from a later step would not stop it: the check's processes run as the same user and can
change later steps through `$GITHUB_ENV`, `$GITHUB_PATH` or the `gh` on `PATH`. So look at a PR that changes a
lockfile (`core/uv.lock`, a `package-lock.json`, a `go.sum`, `rust/Cargo.lock`) before you enable auto-merge on it.

State also persists between runs. The fresh clone resets only the checkout and its `.git`. The tools on `PATH`
(`~/.local/bin`, `~/.cargo/bin`, the Node and Go under `~/.local/share/k3code/`), the package and build caches (npm,
uv, Go, cargo) and the `/tmp/k3ci-*` folder of a cancelled or timed-out run stay. One bad run can replace `gitleaks`
or `gh`, or poison a cache, for every later run. Only an ephemeral runner or VM resets them.

## Releasing

1. Set the version in `VERSION` (the core wheel reads it from there). In `CHANGELOG.md` rename `## Unreleased` to
   `## [X.Y.Z] - <date>` and put a fresh, empty `## Unreleased` above it, so the release notes (the `## [X.Y.Z]` section
   alone) hold everything since the last release. Merge that to `Main`.
2. On an up-to-date, clean `Main`: `scripts/release/release.sh --dry-run X.Y.Z`, then `scripts/release/release.sh X.Y.Z`.

`release.sh` refuses unless `Main` is checked out, the tree is clean, `HEAD` is `origin/Main`, `X.Y.Z` equals `VERSION`,
`CHANGELOG.md` has the heading and nothing is left under `## Unreleased` (blank lines and `###` subheadings do not
count) and the tag does not exist. Then it runs `check.sh --post`, runs the personal-data scan
of `scripts/release/build_release.sh` on the source export (the export itself is not published; GitHub attaches
source archives to every release), builds the assets into `.k3dev/release/X.Y.Z/assets/`, creates the release as a
**draft** (`gh release create --draft --target <sha>`, the CHANGELOG section as notes), checks that the draft holds
every asset and publishes it (`gh release edit --draft=false`). A version with a `-` (`1.0.0-rc.1`) is published as a
prerelease.

The script never pushes the tag. A draft has no tag; GitHub creates `vX.Y.Z` (a lightweight tag at the commit that was
checked) when the draft is published. So `install.sh`, which installs the newest `v*` tag, and `k3code update` see
nothing of a release until it is complete, and a failed run leaves no tag that blocks the next one.

`--dry-run` reports every failed precondition instead of stopping, still runs the full check (add `--no-check` to skip
it), builds everything and prints what it would publish. `release.sh --list-assets X.Y.Z` prints the asset names.

### When a release fails

Nothing is published and no tag exists until the last step, so fix the cause (network, `gh auth status`, a failed check)
and **run the same command again**. A draft release `vX.Y.Z` left behind by the failed run is deleted and created anew
(the assets are rebuilt as well); a draft never has a tag, so nothing else needs cleaning up. The only case the script
cannot undo is a publish that GitHub carried out while `gh` reported an error: the rerun then stops at "tag vX.Y.Z
already exists". Check `gh release view vX.Y.Z`; if it shows the release published with all assets, it is done.

### Assets and how `k3code update` uses them

| Asset | Built with | Used by the updater |
| --- | --- | --- |
| `k3code-<pep440>-py3-none-any.whl` | `uv build --wheel` in `core/`; `core/hatch_build.py` adds `LICENSE`, `NOTICE` and `LICENSES/` under `k3code/`, and the release stops if they are missing | the one `*.whl`, installed into a fresh venv |
| `k3code-X.Y.Z-requirements.txt` | `uv export --locked --no-dev --no-emit-project` (hashed) | `*-requirements.txt`: the locked dependencies, for an updater that installs with `--require-hashes` (an older one downloads and ignores it) |
| `k3code-tui-X.Y.Z.tar.gz` | `npm ci`, `build:ink`, `build`, `tar` of `tui/dist` with `LICENSE`, `NOTICE`, `LICENSES/` and `THIRD_PARTY_NOTICES.txt` (the production packages of `tui/package-lock.json`: name, version, license and license file) | `k3code-tui-*.tar.gz`, unpacked into the version's `tui/` |
| `k3-linux-amd64`, `k3-linux-arm64`, `k3-darwin-amd64`, `k3-darwin-arm64` | `CGO_ENABLED=0 GOOS=… GOARCH=… go build -trimpath -ldflags "-s -w" ./cmd/k3` | `k3-<platform>-<arch>`, copied to the version's `bin/k3` |
| `THIRD_PARTY_NOTICES.txt` | `scripts/release/third_party_notices.py`: `NOTICE` and `LICENSES/`, the TUI's npm packages, and the Go modules (`go list -deps -json=Module ./cmd/k3` for each platform) and Go runtime linked into the `k3` binaries, each with its license text | verified and downloaded, not installed: it is the notice for the binaries |
| `SHA256SUMS` | `sha256sum` of every other asset | each asset it lists is verified before anything is installed |

`k3code update` (`core/src/k3code/update.py`) downloads every asset of the newest release on its channel, verifies
them against `SHA256SUMS` and picks the files by these names. `core/tests/test_local_ci.py` feeds the names
`release.sh --list-assets` prints through `update.install_release`, so a rename on either side fails the tests.

## macOS and Windows

The macOS and Windows installer jobs ran on GitHub's paid runners. `scripts/ci/platforms.sh` covers what can run on a
Linux machine with podman or docker:

```sh
scripts/ci/platforms.sh                     # ubuntu, ubuntu2204, debian, fedora, alpine and wsl; core only
scripts/ci/platforms.sh fedora ubuntu2204   # only these targets (about a minute each once the images are pulled)
scripts/ci/platforms.sh --full ubuntu2204   # also builds the TUI and the k3 binary (two to three minutes)
```

Each target installs a clone of `HEAD` as a normal user in a clean container, commits on top, runs `k3code update`,
checks that the version switched and that a second update is a no-op, rolls back and uninstalls; the result line names
each step with its time, or the step that failed. `ubuntu` is the distribution `wsl --install` sets up. `ubuntu2204`
is a bare 22.04 with only git and curl added (the run fails if Go, unzip or python3 came along): it has no Go new
enough for `panes/go.mod`, so `--full ubuntu2204` checks that the installer fetches its own. `fedora` (44) prepares
with dnf. `debian` runs the installer under dash and `alpine` under BusyBox on musl. `wsl`
runs `install.ps1` and `uninstall.ps1` with PowerShell 7 (`pwsh`) against a `wsl.exe` stand-in that behaves like the
WSL Windows 10 ships with (no `--cd`) and runs each command in an Ubuntu container, on a checkout that belongs to
another user, as a clone made by Windows git can when WSL sees it; it updates with `k3code update --from-source`.
Run it before a release and after a change to `install/`, `update.py` or `service.py`.

Still manual:

- **macOS:** run `cd core && uv run pytest -q tests/test_installer.py`, then `sh install/install.sh` and
  `k3code update` on a Mac before a release that changes `install/`.
- **Windows:** `pwsh` is not Windows PowerShell 5.1, and the stand-in is not WSL. Before a release that changes
  `install/*.ps1`, run `install.ps1 -Help`, an install and `k3code update` from PowerShell 5.1 on a Windows machine.
