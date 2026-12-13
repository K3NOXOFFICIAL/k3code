<!-- Mirrored from K3NOXOFFICIAL/k3code Main@7b90eb32. Edit the docs in the repo, not here. -->
<!-- Source: README.md|Configuration -->

State lives in `~/.k3code/` (override with `K3CODE_HOME`): `config.yaml`, session and usage databases, the journal, memory, learned preferences, logs. Secrets live only in `~/.config/k3code/env` (mode 0600) or your environment. A project can add `.k3code/config.yaml`, read from the directory k3code was started in (or `--config-dir`). It applies only after you trust that exact file: an interactive start shows what it changes and asks once, and asks again when the file changes. Headless and piped runs ignore an untrusted file. `k3code trust [PATH]` grants trust and `k3code trust --revoke` takes it back. The same answer covers the project's `.k3code/agents`, `.k3code/skills`, `.k3code/output-styles`, `.claude/skills` and `.agents/skills`: they load only in a trusted project, and a change to any of them asks again. A project agent can add an agent but never replace a built-in or user agent of the same name. A project config cannot set `providers` (it would choose where your keys are sent); they are ignored with a warning in the trust summary and `k3code doctor`. The project's memory always loads, fenced as project instructions from the repository: `K3CODE.md`, `AGENTS.md` and `CLAUDE.md` (all that exist, identical ones once) in every directory from the repository root down to the working directory, nearest last, after `.k3code/rules/*.md`. A line `@path` imports a file (relative to the importing file, at most 5 deep, never from outside the repository; the user's `USER.md` may import from your home directory; an import over 1 MB or not text is replaced by a note, and no file is read past what the caps below keep). Each file is capped at 20,000 characters and all of them together at 40,000. When they do not all fit, your `USER.md` is kept first, then the files nearest the working directory, then those further up: the repository root's text is cut or left out, not the rules of the directory you work in.

Precedence per top-level key: command-line flag > environment (`K3CODE_<KEY>`, scalar keys only, for example `K3CODE_PERMISSION_MODE`) > project config > user config > defaults. Nested sections are replaced as a whole, not merged. `providers` comes from the user config only. Change settings with `/config`, `/update-config` or `k3code setup --step <name>`; edits are backed up and `/config rollback` restores the last one.

```yaml
default_model: default              # the model key new sessions start on (/tune --global and Enter in the popup write it)
providers:                          # the fallback chain, in order (add as many as you like)
  - name: gateway
    kind: openai                    # openai-compatible, or: anthropic
    base_url: https://your-gateway.example/v1
    api_key_env: GATEWAY_API_KEY    # the NAME of an environment variable (or a key in ~/.config/k3code/env);
                                    #   "" for a server that takes no key (Ollama): no key header is sent
    models:
      default: [model-a, model-b]   # tried in order before moving to the next provider
      strong: model-strong          # planning, review, advisor
      cheap: model-cheap            # background, loops, cron, titles, compaction
    descriptions:                   # optional: one line per model key, shown in the /tune popup
      default: Everyday coding
      strong: Planning and review
      cheap: Fast and cheap
  - name: direct
    kind: anthropic
    base_url: https://api.anthropic.com
    api_key_env: ANTHROPIC_API_KEY
    models: {default: claude-sonnet-5-5}

permission_mode: default            # default | accept-edits | plan | auto | yolo
autonomy:
  plan_first: true
  advisor_on_plan: true             # strong-tier critique of an approved plan, for a large/huge or high-risk one only
  advisor_on_goal: true             # strong-tier review before a /goal is declared done
  proposals: true                   # one proposer pass after a finished task (none on the plan)
  advisor_compact_chars: 24000      # transcript size past which /advisor ask, goal review and planner get the old
                                    #   part summarized on the cheap tier instead of verbatim (the advisor tool gets
                                    #   the whole conversation while it fits 60% of the advisor model's window)
  escalate_main: true               # a turn that stalls on the main tier continues on the strong tier (default)
  auto_continue: auto               # auto (default): in auto/yolo mode a prompt runs as an implicit goal until the
                                    #   judge says done; true/false force it on/off in every mode
  auto_continue_max_turns: 8        # judged turns per implicit goal (0 = no cap)
  fanout: {max_parallel: 4, max_tokens: 1000000, max_agents: 0}  # max_agents 0 = 4 per subtask, at most 16
ultracode:
  min_scope: small                  # with the ultracode mode on: a prompt rated at least this runs the pipeline
                                    #   (trivial | small | medium | large | huge); also max_tokens and max_agents
wake_words:
  enabled: true                     # false switches every wake word off
  # ultraplan: false                # or just one: ultracode | ultraplan | ultraresearch (all default to true)
mcp:
  servers:
    search: {url: "https://example.org/mcp"}
```

`descriptions` is optional on each provider; for a model key that several providers define, the first non-empty description is shown. `prompt_cache_ttl` (per provider: `auto`, `5m` or `1h`) sets the prompt-cache lifetime of the tools and system prompt on an `anthropic` entry: `auto` uses 1 hour when `base_url` is `api.anthropic.com` and 5 minutes elsewhere, the conversation tail always keeps 5 minutes, and a request without tools (titles, summaries) sets no cache breakpoint; `k3code doctor` shows the policy per provider. `ultracode.min_scope` must be one of the five scope names, and an unknown key under `ultracode` or `wake_words` is ignored with a warning. See [Ultracode mode](Using-k3code#ultracode-mode) and [Wake words](Using-k3code#wake-words).

`reasoning_effort` (openai kind) sends that value as `reasoning_effort` on every request to the entry, for a local server that reads one (a model on Maya/Inkling takes `none`, `low`, `medium`, `high`, `max` or a number such as `0.9`; `none` skips the thinking block and answers in about half the time). `/effort` still wins for the turns it sets. Omit it to send nothing.

`tool_profile: slim` (openai kind) sends every tool with a one-sentence description and no per-parameter prose (tool and parameter names, types and required fields stay), and `context: {prompt_profile: slim}` in the config selects a short base prompt. Together they are meant for a local model such as Maya/Inkling: on a 90-task agent run they cut the prompt tokens by 60% and, with `reasoning_effort: none`, the wall time by 41% with the same pass rate.

Two more options for a local model that ends a turn too early (both off by default). `repair_text_calls: true` (openai kind, on the provider entry) turns a tool call the model wrote as text, either `{"name":"bash","args":{...}}` or `<tool_call>bash<arg_key>command</arg_key><arg_value>ls</arg_value></tool_call>`, into a real tool call; only a tool the request advertised counts. `nudge_stalled_turns: N` (top level of the config) answers a turn that ends empty, as a text call or announcing an action ("Let me check ...") with a "continue" message, at most N times per prompt. On Maya/Inkling in real k3code backlog tasks, about half of the runs ended in one of these ways.

Which effort to use: on 48 real maintenance edits (lint findings in one file, each change checked by ruff and the module's tests) a local Inkling model with `reasoning_effort: none` passed 31 of 32 in a median of about 20 s (the 32nd, re-run after a fault in the checking sandbox was fixed, also passed), and with default thinking 11 of 16 in about 4 to 5 times the wall time; the misses were empty final messages and 600 s time-outs after long thinking. On a hard localisation task over 24 files, thinking helped (27 of 30 against 23 of 30). So: `none` for edits, `/effort high` for a hard search. These are small samples on one model.

A starting config for a local Inkling-class model, with all of the above (adapt `base_url` and the key):

```yaml
providers:
  - name: local
    kind: openai
    base_url: http://127.0.0.1:18000/v1
    api_key_env: LOCAL_KEY
    reasoning_effort: none        # /effort high for a hard search
    tool_profile: slim
    repair_text_calls: true
    models: {default: inkling, strong: inkling, cheap: inkling}
context: {prompt_profile: slim}
nudge_stalled_turns: 3
hooks:
  PreToolUse:                     # send the model to read/grep/glob/edit instead of shell file access
    - matcher: "bash"
      command: "python3 /path/to/k3code/docs/examples/hooks/prefer-dedicated-tools.py"
      timeout: 10
```

The hook is [docs/examples/hooks/prefer-dedicated-tools.py](https://github.com/K3NOXOFFICIAL/k3code/blob/Main/docs/examples/hooks/prefer-dedicated-tools.py). In a test on real maintenance edits, this model made almost every call through `bash` and never called `edit`; with the hook (the refusal names the tool to use instead) it used `read`, `grep`, `glob` and `edit` for about a third to half of its calls and kept passing. A plain `deny` rule for `cat`/`sed` made it stop instead, so keep the message.

## Hooks

Hooks run your own commands on agent events, with Claude Code's contract, so existing hook scripts work:

```yaml
hooks:
  PreToolUse:                       # also PostToolUse, UserPromptSubmit, SessionStart, Stop
    - {matcher: "bash|edit", command: "~/bin/check-tool.sh", timeout: 30}   # matcher: tool-name regex
```

The command gets the event as JSON on stdin (`session_id`, `cwd`, `hook_event_name`, `tool_name`, `tool_input`, `tool_response` for PostToolUse, `prompt` for UserPromptSubmit). Exit 0 lets the action go on, and its stdout may be JSON `{"decision": "block"|"approve", "reason", "additionalContext"}`. Exit 2 blocks the action, and stderr is the reason the model sees. Any other exit status, or a run longer than `timeout` (default 60 s), is logged and blocks nothing. PreToolUse runs before the permission prompt: it can block a call or answer the prompt with `approve`, but it can never turn a deny (a hardline rule, a deny rule) into an allow. A Stop hook cannot extend a turn. Hooks run as you, outside the sandbox, with the same scrubbed environment as other child processes plus `CLAUDE_PROJECT_DIR`. Hooks in your user config always run; hooks in a project's `.k3code/config.yaml` run only once you trust the project, and the trust prompt lists each one.

Other Claude Code files k3code reads: `CLAUDE.md` (see above), skills in `~/.claude/skills` (set `skills: {import_claude: false}` in your user config to skip them) and, in a trusted project, `.claude/skills` and `.agents/skills`. A trusted project's `.mcp.json` servers show in `/mcp` as available; none starts until you run `/mcp enable <name>` (`/mcp disable <name>` stops it). That choice is stored under `~/.k3code/projects/`, not in the repository, and a changed server definition has to be enabled again. `env` and `headers` values are used as written (no `${VAR}` expansion), and `sse` servers are skipped.

Tip: keep at least one chain entry that does not go through a self-hosted gateway, so a gateway outage still has a fallback. (`k3code doctor` only warns when every entry looks like an OmniRoute gateway: its name contains `omniroute`, or it uses port 20128. It cannot recognise other gateways.)
