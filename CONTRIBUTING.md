# Contributing to k3code

Thank you for looking at k3code. It is an alpha project run by a small team, so please open an issue before you start on anything large. This file explains how to build, test and submit a change.

## Setup

k3code has three parts. You only need the toolchain for the part you change.

```sh
# core: Python 3.12+ with uv
cd core && uv sync
uv run pytest -q   # without bubblewrap the sandbox tests are skipped (with the reason); scripts/ci/check.sh needs it
uv run ruff check src tests
uv run python scripts/eval_score.py   # offline evals: pass rate and steps per scripted task
uv run python ../scripts/dev/bench_turn.py --table   # harness overhead per turn (fake provider, no network); --latency-ms N adds model delay

# TUI: Node 22+
cd tui && npm ci
npm run build:ink && npm run build
npx vitest run                    # tui/.ci-test-excludes is empty, so CI runs every test

# panes (the k3 multi-window terminal): Go, only the packages we depend on
cd panes && go build ./cmd/k3
go test ./internal/k3keys/... ./internal/harness/... ./internal/input/ ./internal/app/ ./cmd/k3/
```

Do not run `go test ./...` in `panes/`. Its upstream remote-sync tests recurse without bound.

License bookkeeping is checked with `python3 scripts/vendor_check.py`.

## Local CI

There are no GitHub Actions. The checks run on your machine with `scripts/ci/check.sh`, which runs every area CI used to run: `core` (`uv run ruff check . ../scripts`, `uv run ruff format --check . ../scripts`, `uv run pytest -q` in `core/`, run in parallel with pytest-xdist plus a serial lane for tests marked `serial`, so `core/scripts` and the top-level `scripts/` are linted too), `tui`, `panes`, `vendor`, `secrets` (gitleaks) and `shell` (shellcheck). It prints a summary table and keeps the logs in `.k3dev/ci/`.

```sh
scripts/ci/check.sh              # the full check: run it before you push to Main or open a PR for review
scripts/ci/check.sh --changed    # only the areas your branch touches: use it while iterating
scripts/ci/check.sh --quick      # lint and format only
scripts/dev/install-hooks.sh     # once per clone: pre-commit (staged files) and pre-push (--quick; full for Main and tags)
```

Verification: run `scripts/ci/check.sh` (full) before pushing to Main; `--changed` while iterating.

A change to `install/`, `core/src/k3code/update.py` or `core/src/k3code/service.py` also needs `scripts/ci/platforms.sh` (podman or docker; `pwsh` for the Windows target): it installs, updates, rolls back and uninstalls on clean Ubuntu (24.04 and 22.04), Debian, Fedora and Alpine containers and through `install.ps1` against a WSL stand-in. A change to `install/k3launch.cs` or the launcher part of `install.ps1` also needs `scripts/ci/windows-launcher.ps1`, run on Windows (`powershell -ExecutionPolicy Bypass -File scripts\ci\windows-launcher.ps1`): it builds `k3code.exe` against a `wsl.exe` stand-in and checks that every argument arrives unchanged and nothing in one runs as a command.

A missing tool (uv, Node, Go, gitleaks, shellcheck) fails its area with a line on how to install it. Maintainers merge pull requests with `scripts/ci/merge-pr.sh <number>`: it merges `Main` into the PR in a temporary worktree, runs the check, and only then pushes, sets the `local-ci` status that branch protection requires and merges. The check is scoped for a small pull request (only the areas its files touch, each one complete) and full for a big or risky one: more than 40 files or 1500 changed lines, a title that starts with `feat` or says "feature", more than one merge commit over `Main`, or a change to `VENDOR.toml`, `install/`, `scripts/ci/` or a lockfile. To force the full check, add the label `full-ci` to the pull request or run `merge-pr.sh --full <number>`. Releases are made with `scripts/release/release.sh`. Both are described in [`docs/RELEASING.md`](docs/RELEASING.md).

## Before you open a pull request

- `scripts/ci/check.sh` must pass; paste its summary table into the pull request.
- A behaviour change needs a test. A bug fix needs a test that fails without the fix.
- Security-sensitive code (permissions, the hardline list, the sandbox, the daemon socket, redaction, bundle import and export, the updater) needs a test and a line in `CHANGELOG.md`. `scripts/ci/check.sh` (core area) fails a branch that changes `core/src/k3code/permissions/`, `commands/permissions_cmd.py`, `reliability/sandbox.py`, `daemon.py`, `redact.py`, `bundle.py` or `update.py` without an added line in `CHANGELOG.md`, and its message says what to add. A change nobody can see (a refactor, a rename) needs no line: put a line that starts with `Changelog: none - <why>` in the body of one of its commits. Tests and docs need neither.
- Do not commit secrets, not even in tests. Use obviously fake values, and build them at run time when they would match a secret pattern. The secret scan fails on new matches.

## Pull requests from a fork

`merge-pr.sh` refuses a pull request from a fork. A maintainer reviews it at one commit and notes its SHA. The review of that SHA is the barrier: the check runs the branch's scripts with the maintainer's credentials, so only a reviewed commit may reach this repository, and a push to the fork after the review must not. The maintainer fetches the branch, checks that the fetched commit is the reviewed one, and only then pushes it to a branch in this repository, opens a pull request from that branch and runs `scripts/ci/merge-pr.sh <number>` on the new one:

```sh
SHA=<the reviewed commit>
git fetch <fork-url> <branch>
[ "$(git rev-parse FETCH_HEAD)" = "$SHA" ] || { echo "the fork moved since the review"; exit 1; }
git push origin "$SHA":refs/heads/<new-branch>
```

If the check fails, the branch changed after the review: review the new commits and start again with their SHA. The new pull request names the original in its description, and the commits keep their authors.

## The TUI is a frozen fork

`tui/` (and `tui/shared/`) is a heavily modified fork of the Hermes Agent terminal UI. It is not synced with upstream. Do not copy upstream files over it or merge upstream into it.

To take an upstream fix, apply the change by hand to the matching file under `tui/`, following the steps in [`docs/UPSTREAM.md`](docs/UPSTREAM.md). Name the upstream commit in your commit message. Leave the base commit recorded in `VENDOR.toml` unchanged.

`panes/` is a TUIOS fork with its own merge procedure, also in `docs/UPSTREAM.md`.

## Licensing

k3code is MIT licensed. Accept only permissive licenses (MIT or Apache-2.0) for code and dependencies you add. If you copy or adapt a file from another project, add it to [`VENDOR.toml`](VENDOR.toml), keep its notice, and add the notice to [`NOTICE`](NOTICE) and [`LICENSES/`](LICENSES). Never add proprietary or leaked code, or closed binaries.

## Commit messages

Start the subject with the area the change touches, then a colon and a short summary, for example `core: keep the hardline list in config`. Use the imperative or the past tense, and keep the subject under about 72 characters. Put the reason for the change in the body. Older commits do not all follow this form, so match the area prefix and keep the style consistent within your branch.

Keep commits focused. A commit that mixes a refactor with a behaviour change is hard to review.

## Design documents

- [`docs/PLAN.md`](docs/PLAN.md): the design plan and the milestones (M0 to M6).
- [`docs/tui-contract.md`](docs/tui-contract.md): the protocol between the core and the TUI.
- [`docs/UPSTREAM.md`](docs/UPSTREAM.md): how vendored code is tracked and how upstream changes are taken in.
- [`docs/reports/`](docs/reports): one report per milestone or merge, and the exit-status table.
- [`panes/docs/`](panes/docs): documentation for the `k3` multi-window terminal.

If your change alters a design decision, update the relevant document in the same pull request.

## Reporting bugs and security issues

Bugs go in the issue tracker. Security problems must not: follow [`SECURITY.md`](SECURITY.md).
