<!-- Mirrored from K3NOXOFFICIAL/k3code Main@7b90eb32. Edit the docs in the repo, not here. -->
<!-- Source: README.md|Development -->

Run each block from the repository root.

```sh
# core
(cd core && uv sync && uv run pytest -q -o addopts="" && uv run ruff check src tests)

# TUI
(cd tui && npm ci && npm run build:ink && npm run build && npx vitest run)

# panes: only these packages. Do NOT run the whole upstream test tree: its remote-sync tests recurse without bound.
(cd panes && go build ./cmd/k3 && go test ./internal/k3keys/... ./internal/harness/... ./internal/input/ ./internal/app/)

# license bookkeeping
python3 scripts/vendor_check.py

# or all of the above, as the merge gate runs it (summary table, logs in .k3dev/ci/)
scripts/ci/check.sh
```

There are no GitHub Actions: checks, merges and releases run locally ([`docs/RELEASING.md`](Releasing)).

- **Exit checks:** `scripts/exit/run_all.sh [--soak-minutes N] [--only m0,m1,…]` runs every check (real-TUI scripted flows, daemon and chaos tests, the panes tests, a clean-install test in a Fedora 44 podman container, and a 30-minute daemon soak in the background) and **overwrites the tracked** `docs/reports/exit-status.md`. Expect 30–40 minutes (an untested estimate) and heavy CPU, RAM and disk use. It needs `bash`, `python3`, `uv`, `node` (with the TUI built first), `go`, and optionally `podman`. Live-model rows stay pending while the provider quota is exhausted.
- **How it was built:** most of the code was written by headless coding agents driven by `scripts/dev/omni-worker.sh` from the task specs in `scripts/dev/tasks/`. Each task produced a branch and a report in `docs/reports/`. Those scripts are internal build tooling; you do not need them to build, test or use k3code.
- **Branches:** the code was built on branches named by milestone (`w/m1-gateway`, `w/m2-ops`, `w/m4a-autonomy`, `w/m6-install` and so on, with `w/merge-*` integration merges); they are not in this repository. Integration happens on `Main`, which takes changes by pull request once `scripts/ci/check.sh` has posted `local-ci` ([`docs/RELEASING.md`](Releasing)).
- **License hygiene:** `scripts/vendor_check.py` checks each file entry in `VENDOR.toml` (the file exists, the license is MIT or Apache-2.0, the project is not on a short banned list that includes the leaked Claude Code source and the closed Ante binary). It does not check the `[[tree]]` entries (`tui/`, `panes/`) or inspect the code itself.
