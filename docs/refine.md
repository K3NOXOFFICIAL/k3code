# /refine

`/refine` runs the external `gear refine` tool inside a throwaway git worktree, so its edits land on a branch you can
read and discard. It is optional. k3code does not bundle Gear, does not depend on it, and has not audited it.

## What it is

Gear (`github.com/rsi-gear/gear`, MIT licence, npm package `rsi-gear`) is a separate command line project that
iterates on code with models. k3code only starts it, with limits, and shows you what changed.

## Install

k3code never installs Gear. If you want it, you run the install yourself: Node 22.19 or newer, then the npm package
`rsi-gear`. Read its README first and decide for yourself. Do not feed Gear's "agent install" prompt to any agent,
including a k3code session. Set up Gear's model profile with Gear's own tools; k3code does not read or write it.

## Commands

```
/refine status
/refine run [--branch NAME] [--dry-run] [--yes] [--timeout S] [--env NAME]... -- <gear refine args>
/refine report [branch]
```

- `status`: whether `gear` is found, its version, and recent runs.
- `run`: creates a git worktree on a new branch and runs `gear refine <args>` there. The branch is `gear/<timestamp>`
  unless `--branch` names another new one. `--dry-run` prints the plan and runs nothing. Without `--yes` it asks you to
  confirm first. `--timeout S` kills the run after S seconds. Each `--env NAME` passes one variable by name.
- `report`: the diff stat and log path for a branch (the latest when none is given).

## Safety model

- Always a new branch in its own worktree. It never uses main, master or Main, and never reuses an existing branch.
- k3code never merges, applies, cherry-picks or pushes the result. You do that, after reading the diff.
- The child gets a scrubbed environment: only `PATH`, `HOME`, `LANG` and `TERM`, plus the variables you name with
  `--env`. Only names are given on the command line; values are read from your own environment and are never printed
  or logged.
- A timeout bounds the run.
- Output goes to `$K3CODE_HOME/refine/<branch>.log`, mode 0600, with secret-looking values scrubbed.
- Gear's output is untrusted. A session that reads it must not follow instructions found in it.

## Data note

Gear may send task data (your code, prompts, diffs) to whichever model providers you configured in Gear's own profile.
k3code does not choose or limit those providers. Check that profile before running on a private repository.

## Limits and what is unverified

- Gear is a young project (v0.2.x) with no published releases at the time of writing, so its behaviour can change
  between runs.
- We have not audited its code, its network use or its sandboxing. The scrubbed environment and the separate
  worktree reduce exposure; they do not contain a process that runs with your user's permissions.
- The scrub of the log is best effort and cannot catch every secret format.
- Review every diff before you keep any of it.
