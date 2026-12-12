<!-- Mirrored from K3NOXOFFICIAL/k3code Main@2baa00f5. Edit the docs in the repo, not here. -->
<!-- Source: CONTRIBUTING.md -->

# Contributing to k3code
Thank you for looking at k3code. It is an alpha project run by a small team, so please open an issue before you start on anything large. This file explains how to build, test and submit a change.

## Setup

k3code has three parts. You only need the toolchain for the part you change.

```sh
# core: Python 3.12+ with uv
cd core && uv sync
uv run pytest -q
uv run ruff check src tests
uv run python scripts/eval_score.py   # offline evals: pass rate and steps per scripted task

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

A missing tool (uv, Node, Go, gitleaks, shellcheck) fails its area with a line on how to install it. Maintainers merge pull requests with `scripts/ci/merge-pr.sh <number>`: it merges `Main` into the PR in a temporary worktree, runs the check, and only then pushes, sets the `local-ci` status that branch protection requires and merges. The check is scoped for a small pull request (only the areas its files touch, each one complete) and full for a big or risky one: more than 40 files or 1500 changed lines, a title that starts with `feat` or says "feature", more than one merge commit over `Main`, or a change to `VENDOR.toml`, `install/`, `scripts/ci/` or a lockfile. To force the full check, add the label `full-ci` to the pull request or run `merge-pr.sh --full <number>`. Releases are made with `scripts/release/release.sh`. Both are described in [`docs/RELEASING.md`](Releasing).

## Before you open a pull request

- `scripts/ci/check.sh` must pass; paste its summary table into the pull request.
- A behaviour change needs a test. A bug fix needs a test that fails without the fix.
- Security-sensitive code (permissions, the hardline list, the sandbox, the daemon socket, redaction, bundle import and export, the updater) needs a test and a line in `CHANGELOG.md`.
- Do not commit secrets, not even in tests. Use obviously fake values, and build them at run time when they would match a secret pattern. The secret scan fails on new matches.

## The TUI is a frozen fork

`tui/` (and `tui/shared/`) is a heavily modified fork of the Hermes Agent terminal UI. It is not synced with upstream. Do not copy upstream files over it or merge upstream into it.

To take an upstream fix, apply the change by hand to the matching file under `tui/`, following the steps in [`docs/UPSTREAM.md`](Upstream-Policy). Name the upstream commit in your commit message. Leave the base commit recorded in `VENDOR.toml` unchanged.

`panes/` is a TUIOS fork with its own merge procedure, also in `docs/UPSTREAM.md`.

## Licensing

k3code is MIT licensed. Accept only permissive licenses (MIT or Apache-2.0) for code and dependencies you add. If you copy or adapt a file from another project, add it to [`VENDOR.toml`](https://github.com/K3NOXOFFICIAL/k3code/blob/Main/VENDOR.toml), keep its notice, and add the notice to [`NOTICE`](https://github.com/K3NOXOFFICIAL/k3code/blob/Main/NOTICE) and [`LICENSES/`](https://github.com/K3NOXOFFICIAL/k3code/tree/Main/LICENSES). Never add proprietary or leaked code, or closed binaries.

## Commit messages

Start the subject with the area the change touches, then a colon and a short summary, for example `core: keep the hardline list in config`. Use the imperative or the past tense, and keep the subject under about 72 characters. Put the reason for the change in the body. Older commits do not all follow this form, so match the area prefix and keep the style consistent within your branch.

Keep commits focused. A commit that mixes a refactor with a behaviour change is hard to review.

## Design documents

- [`docs/PLAN.md`](https://github.com/K3NOXOFFICIAL/k3code/blob/Main/docs/PLAN.md): the design plan and the milestones (M0 to M6).
- [`docs/tui-contract.md`](TUI-Gateway-Contract): the protocol between the core and the TUI.
- [`docs/UPSTREAM.md`](Upstream-Policy): how vendored code is tracked and how upstream changes are taken in.
- [`docs/reports/`](https://github.com/K3NOXOFFICIAL/k3code/tree/Main/docs/reports): one report per milestone or merge, and the exit-status table.
- [`panes/docs/`](https://github.com/K3NOXOFFICIAL/k3code/tree/Main/panes/docs): documentation for the `k3` multi-window terminal.

If your change alters a design decision, update the relevant document in the same pull request.

## Reporting bugs and security issues

Bugs go in the issue tracker. Security problems must not: follow [`SECURITY.md`](Security-Policy).
