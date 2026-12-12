<!-- Mirrored from K3NOXOFFICIAL/k3code Main@2baa00f5. Edit the docs in the repo, not here. -->
<!-- Source: README.md|Credits and licenses -->

k3code is released under the [MIT License](https://github.com/K3NOXOFFICIAL/k3code/blob/Main/LICENSE). It stands on open-source work. Every vendored or ported file or tree is listed in [`VENDOR.toml`](https://github.com/K3NOXOFFICIAL/k3code/blob/Main/VENDOR.toml); [`NOTICE`](https://github.com/K3NOXOFFICIAL/k3code/blob/Main/NOTICE) and [`LICENSES/`](https://github.com/K3NOXOFFICIAL/k3code/tree/Main/LICENSES) carry the notices and license texts.

| Project | License | What is used |
|---|---|---|
| [Hermes Agent](https://github.com/NousResearch/hermes-agent) (Nous Research) | MIT | The terminal UI (`tui/`, derived); copied or adapted retry, error-classification, cooldown and fuzzy-edit code; and the designs behind goals, loops, cron, suggestions, sub-agent worktrees, fan-out, permission-rule mining, background review and the skills curator |
| [TUIOS](https://github.com/Gaurav-Gosain/tuios) | MIT | The multi-window terminal in `panes/` |
| [opencode](https://github.com/anomalyco/opencode) | MIT | The permission rules, wildcard matching and command-arity design (Python ports) |
| [OpenAI Codex](https://github.com/openai/codex) | Apache-2.0 | The code review rubric (adapted) |
| [Atomic Agents](https://github.com/Eigenwise/atomic-agents) | MIT | The deep-research flow behind `/ultraresearch` (adapted) |

Studied for design but not copied: openclaw, pi, and Ante's public protocol documentation. No proprietary or leaked code is used.
