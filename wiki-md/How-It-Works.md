<!-- Mirrored from K3NOXOFFICIAL/k3code Main@2baa00f5. Edit the docs in the repo, not here. -->
<!-- Source: README.md|How it works -->

```
┌────────────┐   JSON-RPC (stdio / unix socket)   ┌──────────────────────────────────────────┐
│  k3code    │ ◄────────────────────────────────► │  core  (Python, package k3code)          │
│  TUI (Ink) │                                    │  gateway · agent loop · tools            │
└────────────┘                                    │  router (provider chain, tiers)          │
┌────────────┐   agent states, Inbox approvals    │  reliability (netwatch, retry, journal)  │
│  k3 panes  │ ◄────────────────────────────────► │  autonomy · sub-agents · automation      │
│  (Go)      │                                    │  learning · permissions · setup          │
└────────────┘                                    └───────────────┬──────────────────────────┘
                                                                  │ HTTPS
                                         provider 1 → provider 2 → provider 3 …   (+ MCP servers)
```

| Directory | What it is |
|---|---|
| [`core/`](https://github.com/K3NOXOFFICIAL/k3code/tree/Main/core) | The Python core (`k3code`): gateway, agent loop, tools, router, reliability, autonomy, automation, learning, setup. A `uv` project. |
| [`tui/`](https://github.com/K3NOXOFFICIAL/k3code/tree/Main/tui) | The terminal UI (TypeScript, Ink): a modified fork of the Hermes Agent TUI. |
| [`panes/`](https://github.com/K3NOXOFFICIAL/k3code/tree/Main/panes) | `k3`, the multi-window terminal: a TUIOS fork (Go) plus the `internal/k3keys` keymap. |
| [`install/`](https://github.com/K3NOXOFFICIAL/k3code/tree/Main/install) | `install.sh`, `uninstall.sh` (Linux, macOS, WSL), `install.ps1`, `uninstall.ps1` (Windows, via WSL), the systemd unit, a sample answers file. |
| [`scripts/`](https://github.com/K3NOXOFFICIAL/k3code/tree/Main/scripts) | `dev/` (build-worker driver and task specs), `chaos/` (failure-injection tests), `exit/` (exit-criteria runner), vendor and upstream-sync tools. |
| [`docs/`](https://github.com/K3NOXOFFICIAL/k3code/tree/Main/docs) | [`PLAN.md`](https://github.com/K3NOXOFFICIAL/k3code/blob/Main/docs/PLAN.md) (roadmap), [`tui-contract.md`](TUI-Gateway-Contract) (core ↔ TUI protocol), `reports/` (one report per milestone and merge). |
| [`VENDOR.toml`](https://github.com/K3NOXOFFICIAL/k3code/blob/Main/VENDOR.toml) | Ledger of every file or tree taken from another project: origin, commit, license, whether modified. |

The core and the TUI talk the Hermes TUI gateway protocol (newline-delimited JSON-RPC 2.0), extended with a few k3code events such as `proposal.show`, `plan.show` and `scope.verdict`. The router, permissions engine, reliability layer, autonomy and learning modules are mostly k3code's own code. The error classifier, cooldown store and retry helpers are adapted from Hermes Agent, the permission rules, wildcard matcher and command-arity table are Python ports of opencode, and several other designs are re-implemented from upstream projects (see [`VENDOR.toml`](https://github.com/K3NOXOFFICIAL/k3code/blob/Main/VENDOR.toml) and [Credits](Credits-And-Licenses)).
