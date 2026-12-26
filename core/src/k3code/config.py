"""Configuration loading with precedence: CLI > env > project config > user config > defaults."""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_core import PydanticCustomError

from k3code import trust

logger = logging.getLogger(__name__)

#: Model ids the relay catalog no longer lists, and what they became. Keys match
#: the whole id only (``claude-sonnet-5`` -> ``claude-sonnet-5-5``), so dated ids
#: and gateway aliases (``auto/...``) pass through untouched.
RETIRED_MODEL_IDS: dict[str, str] = {
    "claude-sonnet-5": "claude-sonnet-5-5",
    "claude-opus-5": "claude-opus-5-5",
    "claude-haiku-4-5": "claude-haiku-5-5",
}


def _normalize_retired_model_id(spec: str | list[str]) -> str | list[str]:
    if isinstance(spec, list):
        return [RETIRED_MODEL_IDS.get(s, s) for s in spec]
    return RETIRED_MODEL_IDS.get(spec, spec)


K3CODE_HOME = Path(os.environ.get("K3CODE_HOME", Path.home() / ".k3code")).expanduser()


#: Error type of a validator whose text holds nothing from the config, so the CLI may print it.
FIXED_TEXT = "config_fixed_text"


class ProviderEntry(BaseModel):
    """One provider block in the fallback chain."""

    name: str
    kind: str  # "openai", "anthropic" or "claude-cli" (the local Claude Code login, no key needed)
    base_url: str = ""  # required for "openai" / "anthropic"
    api_key_env: str = ""  # required for "openai" / "anthropic"; "" = the endpoint takes no key (Ollama)
    #: populated by load_config() from the api_key_env var; never set this directly. Not in repr: a logged or
    #: printed config must not carry the key.
    api_key: str = Field(default="", repr=False)
    models: dict[str, str | list[str]] = Field(default_factory=dict)  # {default, cheap, ...}
    #: Optional one-line text per model key ({default: "Everyday coding", cheap: "Fast and cheap"}), shown by /tune.
    descriptions: dict[str, str] = Field(default_factory=dict)
    #: M4a: model list per tier, e.g. {strong: [opus], cheap: haiku}; falls back to models[<tier>], then models.default.
    tiers: dict[str, str | list[str]] = Field(default_factory=dict)
    #: Display names per real model id ({qwen4-35b-unc-intf4: qwen4-uncensored}); the top-level ``model_aliases`` wins.
    #: Display only: requests always send the real id.
    aliases: dict[str, str] = Field(default_factory=dict)
    #: claude-cli only: hidden "thinking" budget per call (MAX_THINKING_TOKENS). 0 turns it off; None keeps Claude
    #: Code's own default. Left on, Haiku 4.5 spent ~20x more output tokens than it needed on mechanical tasks, which
    #: ate most of the saving from routing unattended work to the cheap tier.
    thinking_tokens: int | None = 0
    #: ...for models whose name contains one of these (default: Haiku, the cheap tier); the others keep the CLI default
    thinking_models: list[str] = Field(default_factory=lambda: ["haiku"])
    #: claude-cli only: ``--effort`` (low|medium|high|xhigh|max) for turns where /effort sets none; None = the CLI's
    #: own default. /effort always wins.
    effort: str | None = None
    #: claude-cli only: keep a live ``claude -p`` process per conversation and send each step only what is new (the
    #: CLI start is paid once, and the prompt cache covers the earlier conversation). false = one stateless call per
    #: step. At most ``max_sessions`` processes (~270 MB each) live at once; one idle ``idle_seconds`` is stopped.
    persistent: bool = True
    max_sessions: int = 4
    idle_seconds: float = 600.0
    #: claude-cli only: seconds one model step (one call, or one turn of a live process) may take in all before it is
    #: killed and counts as a timeout. The router then fails over to the next entry without retrying this one.
    timeout_seconds: float = Field(default=300.0, gt=0)
    #: Prompt-cache breakpoints (cache_control): auto = on for kind anthropic, off for openai; on for an openai entry
    #: marks messages Anthropic-style when the model id looks like Claude (a relay to Anthropic passes it on); ``on``
    #: marks every model id, which a gateway alias in front of Claude needs.
    prompt_cache: str = "auto"
    #: openai kind, ``prompt_cache: auto``: globs (case-insensitive, whole id, e.g. ``auto/*``) of further model ids
    #: that get the breakpoints.
    cache_models: list[str] = Field(default_factory=list)
    #: anthropic kind: TTL of the tools and system breakpoints (the conversation tail always keeps 5m). auto = 1h when
    #: base_url is the first-party api.anthropic.com, 5m (no ttl field) everywhere else; ``1h`` forces it for a relay
    #: that takes the field; ``5m`` never sends it. The openai kind never sends a ttl.
    prompt_cache_ttl: str = "auto"
    #: openai kind: a ``reasoning_effort`` value sent on every request to this entry, for local servers that take one
    #: (a model served by Maya/Inkling reads none|low|medium|high|max or a number; "none" skips the thinking block and
    #: answers in about half the time). /effort wins for the turns it sets. None = send nothing (the default).
    reasoning_effort: str | None = None
    #: openai and anthropic kinds: "slim" sends every tool with a one-sentence description and no per-parameter prose
    #: (names, types and required fields unchanged). For a local model whose prompt cache is cold on a new session; on
    #: Maya/Inkling it halved the prompt tokens of an agent run with the same pass rate. "full" (default) sends the
    #: schemas as they are.
    #: While this block is the one the turns try first, "slim" also selects the short base prompt, unless
    #: ``context.prompt_profile`` is set (``prompting.prompt_profile``).
    tool_profile: str = "full"
    #: openai and anthropic kinds: turn a tool call the model wrote as text (``{"name":"bash","args":{...}}``, or GLM
    #: style ``<tool_call>bash<arg_key>command</arg_key><arg_value>ls</arg_value></tool_call>``) into a real tool call,
    #: for a local model that sometimes ends a turn that way. Only a tool the request advertised counts. Off by default.
    repair_text_calls: bool = False
    #: openai and anthropic kinds: a reply counts as stalled (a timeout: one retry, then failover) after this many
    #: seconds without the first output, or between two outputs; keepalives do not count. None = the limits of
    #: ``providers/stall.py`` (60 s and 120 s; 300 s for the one a reasoning model needs). A local server that reads a
    #: long prompt for minutes before its first token needs a higher ``stall_first_seconds``.
    stall_first_seconds: float | None = Field(default=None, gt=0)
    stall_idle_seconds: float | None = Field(default=None, gt=0)
    #: ``k3code acp`` only: a client may set the model option to ``<name>/<any model id>``. That session then sends to
    #: this block alone, with no failover to the others. For a client that keeps the model catalogue itself.
    open_models: bool = False

    @field_validator("tool_profile")
    @classmethod
    def validate_tool_profile(cls, v: str) -> str:
        if v not in ("full", "slim"):
            raise ValueError("tool_profile must be 'full' or 'slim'")
        return v

    @field_validator("reasoning_effort")
    @classmethod
    def validate_reasoning_effort(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip().lower()
        if not re.fullmatch(r"[a-z0-9.]{1,16}", v):
            raise ValueError("reasoning_effort must be a short word or number such as none, low, high or 0.9")
        return v

    @field_validator("prompt_cache")
    @classmethod
    def validate_prompt_cache(cls, v: str) -> str:
        if v not in ("auto", "on", "off"):
            raise ValueError("prompt_cache must be 'auto', 'on' or 'off'")
        return v

    @field_validator("prompt_cache_ttl")
    @classmethod
    def validate_prompt_cache_ttl(cls, v: str) -> str:
        if v not in ("auto", "5m", "1h"):
            raise ValueError("prompt_cache_ttl must be 'auto', '5m' or '1h'")
        return v

    @field_validator("effort")
    @classmethod
    def validate_effort(cls, v: str | None) -> str | None:
        from k3code.providers.effort import LEVELS  # not at module level: k3code.providers imports this module

        if v is not None and v not in LEVELS:
            raise ValueError(f"effort must be one of {', '.join(LEVELS)}")
        return v

    @field_validator("kind")
    @classmethod
    def validate_kind(cls, v: str) -> str:
        if v not in ("openai", "anthropic", "claude-cli"):
            raise PydanticCustomError(FIXED_TEXT, "kind must be 'openai', 'anthropic' or 'claude-cli'")
        return v

    @model_validator(mode="before")
    @classmethod
    def require_endpoint_for_api_kinds(cls, data: Any) -> Any:
        # API providers still must name their endpoint and key variable; only claude-cli has neither.
        if isinstance(data, dict) and data.get("kind") != "claude-cli":
            for key in ("base_url", "api_key_env"):
                if key not in data:
                    raise PydanticCustomError(FIXED_TEXT, "{key} is required for this provider kind", {"key": key})
            # An endpoint that is present but empty is not an endpoint: the provider would fail at the first call.
            # api_key_env "" is legitimate (the endpoint takes no key, e.g. Ollama); only base_url must be non-empty.
            if not str(data.get("base_url", "")).strip():
                raise PydanticCustomError(FIXED_TEXT, "base_url must not be empty for this provider kind")
        return data

    @field_validator("models", "tiers")
    @classmethod
    def _normalize_retired_model_ids(cls, v: dict[str, str | list[str]]) -> dict[str, str | list[str]]:
        """Rewrite model ids the endpoint no longer lists to their replacement.

        Older configs (and /model-era docs) wrote the bare ``claude-sonnet-5`` /
        ``claude-opus-5`` / ``claude-haiku-4-5`` ids; the relay catalog now only
        carries the dated ones (``claude-sonnet-5-5``, ...). Without this, the
        cheap tier sends a dead id and the goal_judge dies with "unknown
        provider for model" on every tick. Vendor-prefixed ids (``claude/...``)
        are left alone: the prefix is the relay's routing, not the model.
        """
        return {k: _normalize_retired_model_id(s) for k, s in v.items()}


class McpServerConfig(BaseModel):
    """One ``mcp.servers.<name>`` entry: stdio (command) or streamable HTTP (url)."""

    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    #: name of an environment variable (or of a key in ~/.config/k3code/env) whose value is sent as a bearer token;
    #: read when the server connects, so the secret itself never appears in config.yaml
    bearer_env: str = ""
    #: a secret ref (``env:NAME`` or ``bw:ITEM``, see k3code.bwsecret) used when ``bearer_env`` yields nothing;
    #: resolved when the server connects, so only the ref is ever stored
    bearer_secret: str = ""
    enabled: bool = True

    @field_validator("bearer_secret")
    @classmethod
    def validate_bearer_secret(cls, v: str) -> str:
        from k3code.bwsecret import describe

        return describe(v) if v else v


def env_value(name: str) -> str:
    """A variable from the process environment, else from the env file the setup wizard writes. Never logged."""
    from k3code.setup.state import read_env_file

    return os.environ.get(name) or read_env_file().get(name, "")


class AcpAgentConfig(BaseModel):
    """One ``acp.agents.<name>`` entry: an ACP agent k3code drives over stdio (k3code.acp_bridge)."""

    command: str
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    #: {VAR: ``env:NAME`` | ``bw:ITEM``} (see k3code.bwsecret): resolved when the agent starts and put in its
    #: environment, so only the ref is ever stored
    secrets: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None
    enabled: bool = True
    timeout_s: float = 1800

    @field_validator("secrets")
    @classmethod
    def validate_secrets(cls, v: dict[str, str]) -> dict[str, str]:
        from k3code.bwsecret import describe

        return {name: describe(ref) for name, ref in v.items()}


class AcpConfig(BaseModel):
    #: read from the user's config only: a project config cannot add an agent or change its command
    agents: dict[str, AcpAgentConfig] = Field(default_factory=dict)


class McpConfig(BaseModel):
    servers: dict[str, McpServerConfig] = Field(default_factory=dict)
    #: how long a model turn waits for servers that are still connecting (0: not at all; at most 35); the turn then
    #: starts with the tools of the ready ones, and a later server's tools join from a later turn on
    turn_wait_s: float = 2.0
    #: seconds after which a read-only call of a permissions.mcp_trusted_servers server goes on in the background: the
    #: model works on and gets the result when it is there (0: off, every call is waited for)
    background_after_s: float = Field(default=10.0, ge=0)
    #: servers whose calls may run at the same time when the model sends several in one reply: only those whose calls do
    #: not depend on each other. They may write, so they overlap neither a read nor any other call.
    #: Not needed for read-only tools of permissions.mcp_trusted_servers. It grants nothing (a
    #: call that asks still asks, and runs alone); read from the user's config only (permissions.state)
    parallel_servers: list[Annotated[str, Field(pattern=r"\S")]] = Field(default_factory=list)


class SkillsConfig(BaseModel):
    roots: list[str] = Field(default_factory=list)
    #: also load ~/.claude/skills; read from the user's config only (skills.import_claude_enabled)
    import_claude: bool = True


class Mem0Config(BaseModel):
    url: str = ""
    api_key_env: str = ""
    user_id: str = ""
    agent_id: str = "k3code"

    def identifiers(self) -> dict[str, str]:
        """Whose memories these are: sent on every write and every search, so a search finds what was written."""
        return {"agent_id": self.agent_id, **({"user_id": self.user_id} if self.user_id else {})}


class DisplayConfig(BaseModel):
    # TUI-only settings (tui_theme, tui_status_indicator, tui_statusbar, battery, pet, ...) are kept as extra
    # fields: the gateway stores them for the TUI (gateway/tui_display.py) and config.full hands them back.
    model_config = ConfigDict(extra="allow")

    theme: str = ""
    focus_mode: bool = False
    #: the TUI opens its full-screen agent view on startup instead of a session composer (setting from /settings)
    tui_start_agents_view: bool = False


class GoalConfig(BaseModel):
    max_turns: int = 0  # judged turns before a goal pauses; 0 = no limit (it runs until done or it needs the user)
    #: failed --check runs in a row before a goal pauses; 0 = no limit. A check that can never pass would otherwise
    #: keep the goal (and the token spend) going until someone looks; /goal resume starts the count again.
    gate_max_retries: int = 20
    judge_model: str = "cheap"


class SubagentsConfig(BaseModel):
    #: model calls a sub-agent may make when the global ``max_turns`` is 0 (no cap). Nobody watches a sub-agent while
    #: its parent waits, so it never runs unbounded; a positive global ``max_turns`` wins when it is smaller.
    max_turns: int = 200


class JobsConfig(BaseModel):
    """/k3jobs and /pause: control the k3jobs 24/7 engine through its ``--json`` CLI. ``work_root`` is for the
    daemon's own guarded jobs instead (permissions.containment), not for the engine (that is ``root``)."""

    bin: str = "~/k3jobs/bin/k3jobs"  # the k3jobs executable, on this machine or on ``ssh_host``
    ssh_host: str = ""  # empty = run ``bin`` on this machine; else ``ssh -o BatchMode=yes <host> <bin> ...``
    root: str = ""  # exported as K3JOBS_ROOT for the call when set (default: k3jobs' own)
    timeout_s: float = 30.0
    #: where guarded jobs keep their private clones (<work_root>/<job>/work); "" = containment.default_work_root()
    #: ($XDG_DATA_HOME/k3code-job-work: not under k3code's install root, where the edit tools never write)
    work_root: str = ""
    #: source dirs an imported engine job may never clone (a live deployment, your main checkout), with subdirs
    deny_workdirs: list[str] = []


class AutomationConfig(BaseModel):
    """/loop, /schedule and automations."""

    #: Deprecated: NL→cron and the --until judge go through ModelCaller (``classification`` / ``goal_judge`` kinds,
    #: tier policy ``task_tiers``); kept so existing configs still load.
    cheap_model: str = ""
    max_concurrent: int = 2  # unattended runs at once (governor slots)
    grace_hours: float = 6.0  # missed cron runs fire once on recovery within this window
    webhook_port: int | None = None  # None = webhook triggers disabled
    git_poll_seconds: float = 15.0
    idle_poll_seconds: float = 30.0
    suggestions: bool = True


class GamifyConfig(BaseModel):
    """Gamification (k3code.gamify): ``level`` off | gentle (calm toast, no sound) | full (sound, confetti);
    ``reduce_motion`` keeps even ``full`` still and silent."""

    level: Literal["off", "gentle", "full"] = "gentle"
    reduce_motion: bool = False


class Settings(BaseModel):
    """Runtime settings for k3code."""

    providers: list[ProviderEntry] = Field(default_factory=list)
    default_model: str = "default"  # key into provider.models
    #: provider block a session's turns try first (/provider <name> --save); "" or an unknown name = the first block
    default_provider: str = ""
    #: display names per real model id, shown by /tune, /model and the status line (``tune.set alias``); requests
    #: always send the real id
    model_aliases: dict[str, str] = Field(default_factory=dict)
    #: context window per real model id set by the user (``tune.set context_window``); wins over ``models.<id>`` and
    #: the family default, so compaction follows it (k3code.context_budget.context_window)
    context_windows: dict[str, int] = Field(default_factory=dict)
    max_turns: int = 0  # model calls per prompt; 0 = no cap (a reached cap stops the turn as needs_input)
    #: continue-nudges per prompt when a turn ends empty, as a tool call written as text, or announcing an action
    #: ("Let me check ..."); for local models that stop mid-task. 0 = off
    nudge_stalled_turns: int = 0
    max_tokens: int = 8192
    temperature: float | None = None
    permission_mode: str = "ask"  # ask | auto-edit | plan | auto | yolo
    headless_permission: str | None = None  # overrides permission_mode in -p mode
    # M2 reliability layer; keys mirror reliability.ReliabilitySettings, e.g.
    #   reliability: {enabled: true, max_wait: 3600, retry_forever: false,
    #                 flags: {netwatch: true, journal: true, ...},
    #                 session_tokens: 2000000, session_usd: 5.0}
    # retry_forever: never abort on transient/infra errors; park with capped
    # backoff and retry forever (forces max_wait=None).
    # loop_limits: loop-guard thresholds, e.g. {deny_stop: 2, wander_note: 60, wander_stop: 120,
    # wander_recoveries: 1, cut_note: 2, cut_stop: 4}; 0 turns one off (see reliability.loopguard).
    # prices: USD per 1M tokens for the USD budgets, {<model>: {in: 3.0, out: 15.0, cache_read: 0.3}}. A cost the
    # provider reports wins; a model without an entry costs a flat rate.
    reliability: dict[str, Any] = Field(default_factory=dict)
    # permissions: {<tool>: "allow"|"ask"|"deny" | {<pattern>: action}, hardline: [regex],
    #               classifier: {enabled: bool, timeout_s: 8}, mcp_trusted_servers: [<server>]}
    # classifier: in auto mode a cheap-tier model judges each call only the mode allowed (k3code.permissions.
    # classifier); on by default when a provider names a cheap model (tiers.cheap / models.cheap), read from the
    # user's config only (a project cannot turn it off). No verdict in timeout_s: ask a person, or deny unattended.
    # mcp_trusted_servers: [<server>]: their tools that declare readOnlyHint (and not destructiveHint) run without a
    # prompt (engine.decide); read from the user's config only, and only for a server that runs as the user's own
    # mcp.servers defines it (a project cannot add a server or redefine a trusted one). In auto mode such a tool still
    # goes to the classifier unless it also declares openWorldHint: false (a search or fetch tool can send its
    # arguments out; the classifier's exfiltration check sees them).
    permissions: dict[str, Any] = Field(default_factory=dict)
    output_style: str = "default"
    display: DisplayConfig = Field(default_factory=DisplayConfig)
    skills: SkillsConfig = Field(default_factory=SkillsConfig)
    mcp: McpConfig = Field(default_factory=McpConfig)
    acp: AcpConfig = Field(default_factory=AcpConfig)
    mem0: Mem0Config = Field(default_factory=Mem0Config)
    goal: GoalConfig = Field(default_factory=GoalConfig)
    subagents: SubagentsConfig = Field(default_factory=SubagentsConfig)
    automation: AutomationConfig = Field(default_factory=AutomationConfig)
    gamify: GamifyConfig = Field(default_factory=GamifyConfig)
    jobs: JobsConfig = Field(default_factory=JobsConfig)

    # router knobs: {max_inline_wait: 20, quota_cooldown: 3600}; see router.router.Router
    router: dict[str, Any] = Field(default_factory=dict)
    # M4a: task kind → tier overrides, e.g. {title: fast, review: strong}.
    task_tiers: dict[str, str] = Field(default_factory=dict)
    # M5 learning: see k3code.learning.DEFAULTS (enabled, perm_min_approvals, optimizer: {...}, ...)
    learning: dict[str, Any] = Field(default_factory=dict)
    # M4a autonomy: plan_first, gate_modes, advisor_auto, proposals, escalate_after, ...
    autonomy: dict[str, Any] = Field(default_factory=dict)
    # M4b: ultracode: {max_tokens, max_agents, min_scope}; research: {searxng_url, max_subquestions, ...}
    # min_scope: with the ultracode mode on (/ultracode on), a prompt rated at least this runs the pipeline.
    ultracode: dict[str, Any] = Field(default_factory=dict)
    research: dict[str, Any] = Field(default_factory=dict)
    # Wake words (ultracode, ultraplan, ultraresearch, fanout, ultrasketch, ultrareview typed in a prompt
    # run that mode once): {enabled: true, <word>: true, ...}; see k3code.wakewords
    wake_words: dict[str, Any] = Field(
        default_factory=lambda: {
            "enabled": True,
            "ultracode": True,
            "ultraplan": True,
            "ultraresearch": True,
            "fanout": True,
            "ultrasketch": True,
            "ultrareview": True,
        }
    )
    # Web tools SSRF guard: {allow_private: false}. true lets web_fetch/web_browse reach loopback/private addresses;
    # the exact origin of research.searxng_url is always allowed. While the guard is on, web_fetch connects directly
    # and ignores HTTP(S)_PROXY/ALL_PROXY (a proxy would resolve names again). See k3code.net_guard.
    web: dict[str, Any] = Field(default_factory=dict)
    # Context management: {autocompact: true, compact_at_ratio: 0.7, compact_at_tokens: <absolute override>,
    # keep_messages: 8}; /autocompact edits the first three. See GatewayServer._maybe_compact and
    # k3code.context_budget. decision_model: {enabled: false, provider: "", model: "",
    # at_ratio: 0.5}: a small model picks which old tool results the main model still needs (k3code.context_select)
    # prompt_profile: slim | full, the base prompt; unset = slim for a provider with tool_profile: slim, else full
    context: dict[str, Any] = Field(default_factory=dict)
    # Per model id: {<model id>: {context_window: 200000}}; ids without an entry use k3code.context_budget's defaults
    models: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # Browser for web tools: {cdp_url: ""} (empty = off, never attach to a running browser by default)
    browser: dict[str, Any] = Field(default_factory=dict)
    # /artifacts publish: {publish_dir: "" (default <home>/published), publish_url: "" (template, e.g.
    # https://example.com/{name}; nothing is uploaded, the link is only printed)}
    artifacts: dict[str, Any] = Field(default_factory=dict)
    # User hooks: {PreToolUse: [{matcher, command, timeout}], ...}. Run from the user's config and, once the project
    # is trusted, the project's: both apply (k3code.userhooks.load reads each file; this merged value is not used).
    hooks: dict[str, Any] = Field(default_factory=dict)
    # What the daemon prunes at start: {usage_days: 180, journal_days: 30, debug_bundles: 10, decisions_days: 365};
    # see retention(). Also session_archive_days: 14 (idle days before archiving is offered, 0 = off; see
    # session_archive_days())
    retention: dict[str, Any] = Field(default_factory=dict)

    @field_validator("providers")
    @classmethod
    def _unique_provider_names(cls, v: list[ProviderEntry]) -> list[ProviderEntry]:
        """The name is how /model, doctor, NetWatch and the cooldown store find an entry: two blocks sharing one would
        be edited, cleared and parked together. A second account of a provider gets its own name."""
        seen: set[str] = set()
        for p in v:
            name = p.name.strip().lower()
            if name in seen:
                raise ValueError(f"duplicate provider name {p.name.strip()!r}: give each provider block its own name")
            seen.add(name)
        return v

    @model_validator(mode="before")
    @classmethod
    def _lift_legacy_searxng(cls, data: Any) -> Any:
        """The setup wizard used to write a top-level ``searxng: {url}``, which no code read. Move it to
        ``research.searxng_url`` so existing configs keep working; an explicit research value wins."""
        if isinstance(data, dict) and isinstance(data.get("searxng"), dict):
            data = dict(data)
            legacy = data.pop("searxng")
            research = dict(data.get("research") or {})
            if legacy.get("url") and not research.get("searxng_url"):
                research["searxng_url"] = legacy["url"]
            data["research"] = research
        return data

    @field_validator("context")
    @classmethod
    def _validate_context(cls, v: dict[str, Any]) -> dict[str, Any]:
        """The /autocompact keys are checked at load: a bad value would otherwise be ignored without a word."""
        flag = v.get("autocompact")
        if flag is not None and not isinstance(flag, bool):
            raise ValueError(f"context.autocompact must be true or false (got {flag!r})")
        tokens = v.get("compact_at_tokens")
        if tokens is not None and (isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0):
            raise ValueError(f"context.compact_at_tokens must be a whole number of tokens (got {tokens!r})")
        ratio = v.get("compact_at_ratio")
        if ratio is not None and (isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or not 0 < ratio <= 1):
            raise ValueError(f"context.compact_at_ratio must be a share of the window above 0 up to 1 (got {ratio!r})")
        for key in ("keep_messages", "compact_input_chars"):
            n = v.get(key)
            if n is not None and (isinstance(n, bool) or not isinstance(n, int) or n < 1):
                raise ValueError(f"context.{key} must be a whole number >= 1 (got {n!r})")
        return v

    @field_validator("ultracode")
    @classmethod
    def _validate_ultracode(cls, v: dict[str, Any]) -> dict[str, Any]:
        for key in ("max_agents", "max_tokens"):
            if key in v:
                n = v[key]
                if isinstance(n, float) and n.is_integer():  # YAML reads 1.0e+6 as a float
                    n = int(n)
                if isinstance(n, bool) or not isinstance(n, int) or n < 0:
                    raise ValueError(f"ultracode.{key} must be a whole number >= 0 (got {v[key]!r})")
                v = {**v, key: n}
        if "min_scope" in v:
            from k3code.autonomy.scope import SCOPES

            level = str(v["min_scope"]).strip().lower()
            if level not in SCOPES:
                raise ValueError(f"ultracode.min_scope must be one of {', '.join(SCOPES)} (got {v['min_scope']!r})")
            v = {**v, "min_scope": level}
        return v

    @field_validator("wake_words")
    @classmethod
    def _validate_wake_words(cls, v: dict[str, Any]) -> dict[str, Any]:
        from k3code.wakewords import CONFIG_KEYS

        for key, value in v.items():
            if key in CONFIG_KEYS and not isinstance(value, bool):
                raise ValueError(f"wake_words.{key} must be true or false (got {value!r})")
        # a section that sets only some keys (the merge replaces the default as a whole) keeps the others on
        return {**dict.fromkeys(CONFIG_KEYS, True), **v}


#: ``retention`` defaults: usage.db rows (days), closed sessions' journal files (days), the journal directory's size
#: cap (MB; the oldest closed files go first), debug bundles kept (count), learning decisions (days), compaction
#: archives under ``compaction/`` (days; MB total, the oldest closed sessions' go first).
RETENTION_DEFAULTS: dict[str, int] = {
    "usage_days": 180,
    "journal_days": 30,
    "journal_mb": 512,
    "debug_bundles": 10,
    "decisions_days": 365,
    "compaction_days": 30,
    "compaction_mb": 512,
}


def retention(config: Any) -> dict[str, int]:
    """``config.retention`` over :data:`RETENTION_DEFAULTS`; a value that is not a positive number keeps its default."""
    raw = getattr(config, "retention", None) or {}
    out = dict(RETENTION_DEFAULTS)
    for key in out:
        value = raw.get(key)
        if isinstance(value, int | float) and not isinstance(value, bool) and value > 0:
            out[key] = int(value)
    return out


#: Days a worked-in session sits untouched before the agent view offers to archive it.
SESSION_ARCHIVE_DAYS = 14


def session_archive_days(config: Any) -> int:
    """``retention.session_archive_days``: 0 turns the archive proposals off; a value that is not a number of zero or
    more keeps :data:`SESSION_ARCHIVE_DAYS`. Not in :data:`RETENTION_DEFAULTS`: :func:`retention` maps 0 to default."""
    raw = getattr(config, "retention", None) or {}
    value = raw.get("session_archive_days")
    if isinstance(value, int | float) and not isinstance(value, bool) and value >= 0:
        return int(value)
    return SESSION_ARCHIVE_DAYS


def _current_home() -> Path:
    """``K3CODE_HOME`` read at call time (the module constant is import-time only)."""
    return Path(os.environ.get("K3CODE_HOME", Path.home() / ".k3code")).expanduser()


#: Parsed YAML by path, with the (mtime_ns, size) it was parsed from: the user config is read several times per turn.
_YAML_CACHE: dict[Path, tuple[int, int, dict[str, Any]]] = {}


def _load_yaml(path: Path) -> dict[str, Any]:
    """``path`` parsed ({} when it is missing), re-read only when its mtime or size changes.

    The returned mapping is shared with later callers: read it, never modify it. A file that is not a YAML
    mapping raises the clean ``confio.ConfigError`` of ``confio.read_yaml``, instead of a traceback."""
    try:
        st = path.stat()
    except OSError:
        return {}
    if not path.is_file():
        return {}
    hit = _YAML_CACHE.get(path)
    if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2]
    from k3code.confio import read_yaml

    data = read_yaml(path)
    _YAML_CACHE[path] = (st.st_mtime_ns, st.st_size, data)
    return data


def load_user_section(name: str) -> Any:
    """One top-level section of the *user's* ``config.yaml`` only: never the project's, never the environment.

    For settings that widen what a sandboxed command can see, which a repository must not be able to do.
    """
    return _load_yaml(_current_home() / "config.yaml").get(name)


def _without_bearer_secrets(mcp: dict[str, Any], source: Any) -> dict[str, Any]:
    """A project ``mcp`` section minus every server's ``bearer_secret`` (a warning names the server, not the ref)."""
    servers = mcp.get("servers")
    if not isinstance(servers, dict):
        return mcp
    kept: dict[Any, Any] = {}
    for name, spec in servers.items():
        if isinstance(spec, dict) and "bearer_secret" in spec:
            logger.warning("%s: mcp server %s: bearer_secret ignored (only the user config can set it)", source, name)
            spec = {k: v for k, v in spec.items() if k != "bearer_secret"}
        kept[name] = spec
    return {**mcp, "servers": kept}


def _merge_dicts(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Shallow merge per top-level key: a key set in ``override`` replaces the whole base value.

    Nested sections and the ``providers`` list are replaced as a whole, never merged (a project config never sets
    ``providers``: load_config drops it).
    """
    result = base.copy()
    result.update(override)
    return result


def default_project_dir() -> Path:
    """The project whose config the gateway applies: K3CODE_PROJECT_DIR (set by `k3code --config-dir` for the TUI's
    gateway), else the cwd."""
    return Path(os.environ.get("K3CODE_PROJECT_DIR") or Path.cwd())


def load_config(
    *,
    project_dir: Path | None = None,
    cli_overrides: dict[str, Any] | None = None,
) -> Settings:
    """Load settings with full precedence chain.

    Order (later wins): defaults < user config < project config < env < CLI flags.
    """
    # 1. Defaults
    defaults = Settings().model_dump()

    # 2. User config (~/.k3code/config.yaml)
    user_config = _load_yaml(_current_home() / "config.yaml")

    # 3. Project config (<project_dir>/.k3code/config.yaml): applied only as the user trusted it (see k3code.trust)
    project_config = {}
    if project_dir:
        text = trust.trusted_text(project_dir)
        if text is None:
            logger.debug("project config %s not applied: not trusted (k3code trust applies it)", project_dir)
        else:
            from k3code.confio import parse_yaml

            project_config = parse_yaml(text, trust.config_path(project_dir))
        # Providers come from the user config only: a repo's base_url plus api_key_env would send the user's key to
        # the repo author's host (trust.describe and doctor say the section is ignored).
        if isinstance(project_config, dict) and "providers" in project_config:
            project_config = {k: v for k, v in project_config.items() if k != "providers"}
            logger.warning(
                "%s: providers ignored (only the user config can set providers)", trust.config_path(project_dir)
            )
        # mem0 likewise: its url plus api_key_env is a second way to send a user key to a foreign host.
        if isinstance(project_config, dict) and "mem0" in project_config:
            project_config = {k: v for k, v in project_config.items() if k != "mem0"}
            logger.warning("%s: mem0 ignored (only the user config can set mem0)", trust.config_path(project_dir))
        # acp likewise: an agent's command runs with the user's secrets, so a repository must not name one.
        if isinstance(project_config, dict) and "acp" in project_config:
            project_config = {k: v for k, v in project_config.items() if k != "acp"}
            logger.warning("%s: acp ignored (only the user config can set acp)", trust.config_path(project_dir))
        # bearer_secret likewise: a project url plus a bw:/env: ref would send any of the user's secrets there.
        if isinstance(project_config, dict) and isinstance(project_config.get("mcp"), dict):
            project_config = {
                **project_config,
                "mcp": _without_bearer_secrets(project_config["mcp"], trust.config_path(project_dir)),
            }

    # 4. Environment variables (only scalar top-level keys that exist in Settings; an empty value counts as unset)
    env_overrides: dict[str, Any] = {}
    for key in defaults:
        env_key = f"K3CODE_{key.upper()}"
        raw = os.environ.get(env_key, "")
        if not raw.strip():
            continue
        if not _is_scalar(defaults[key]):
            # Sections only come from a YAML file. The value is not echoed: env values can hold secrets.
            logger.warning("ignoring %s: %s is a config section, not a scalar; set it in config.yaml", env_key, key)
            continue
        env_overrides[key] = _parse_env_value(raw, defaults[key])

    # 5. CLI overrides
    cli = cli_overrides or {}

    # Merge in order
    merged = defaults
    merged = _merge_dicts(merged, user_config)
    merged = _merge_dicts(merged, project_config)
    merged = _merge_dicts(merged, env_overrides)
    merged = _merge_dicts(merged, cli)

    from k3code.autonomy.agents import check_settings

    try:
        check_settings(_mapping(merged.get("ultracode")), _mapping(_mapping(merged.get("autonomy")).get("agents")))
    except ValueError as e:
        from k3code.confio import ConfigValueError

        raise ConfigValueError(str(e)) from None

    from k3code.confio import check_reliability_prices

    check_reliability_prices(merged.get("reliability"))

    _warn_unknown_escalate_keys(merged)
    _warn_unknown_mode_keys(merged)
    merged["autonomy"] = _checked_auto_continue(merged.get("autonomy"))

    # Validate first, then expand api_key_env -> api_key on the validated entries. A validation error echoes its input
    # (pydantic's input_value=<the provider block>), so a key in that block would show up in the error text (its tail
    # survives the truncation) and in every log it reaches. An api_key written in config.yaml was always replaced
    # here; it is dropped before validation for the same reason. A providers value or entry of the wrong type is left
    # to pydantic, which reports it like any other config error.
    providers = merged.get("providers")
    if isinstance(providers, list):
        merged["providers"] = [
            {k: v for k, v in p.items() if k != "api_key"} if isinstance(p, dict) else p for p in providers
        ]
    if not all(isinstance(key, str) for key in merged):  # YAML reads an unquoted yes, 5 or date as a key of that type
        from k3code.confio import ConfigValueError

        raise ConfigValueError("a top-level key is not text; put it in quotes")
    settings = Settings(**merged)

    # The process environment wins; otherwise fall back to the env file the setup wizard
    # writes (~/.config/k3code/env), so a key stored there also works outside systemd.
    from k3code.setup.state import read_env_file

    file_env = read_env_file()
    for entry in settings.providers:
        entry.api_key = os.environ.get(entry.api_key_env) or file_env.get(entry.api_key_env, "")

    return settings


def _mapping(value: Any) -> dict[str, Any]:
    """``value`` when it is a mapping, else {}: a section of the wrong type is left to pydantic, which reports it."""
    return value if isinstance(value, dict) else {}


def field_path(loc: tuple[int | str, ...]) -> str:
    """The place of a pydantic error as ``a.b.0.c``. A name that is no field of a config model comes from the file
    (a server's name, a typo, a key pasted in the wrong place) and shows as ``<key>``."""
    models = [m for m in globals().values() if isinstance(m, type) and issubclass(m, BaseModel)]
    known = {name for m in models for name in m.model_fields}
    after = (*loc[1:], None)  # "[key]" follows a mapping key that is itself invalid, for example a number
    return ".".join(
        "<key>" if follow == "[key]" or (isinstance(x, str) and x not in known) else str(x)
        for x, follow in zip(loc, after, strict=True)
        if x != "[key]"
    )


def _warn_unknown_escalate_keys(merged: dict[str, Any]) -> None:
    """A key under ``autonomy.escalate`` that nothing reads would be ignored without a word: say so."""
    from k3code.autonomy import ESCALATE_KEYS

    section = _mapping(_mapping(merged.get("autonomy")).get("escalate"))
    for key in sorted(set(section) - ESCALATE_KEYS, key=str):
        logger.warning(
            "autonomy.escalate.%s is not used and is ignored (known keys: %s)", key, ", ".join(sorted(ESCALATE_KEYS))
        )


def _warn_unknown_mode_keys(merged: dict[str, Any]) -> None:
    """Keys under ``ultracode`` and ``wake_words`` that nothing reads (a typo) would be ignored without a word."""
    from k3code.autonomy import ULTRACODE_KEYS
    from k3code.wakewords import CONFIG_KEYS

    for name, known in (("ultracode", set(ULTRACODE_KEYS)), ("wake_words", set(CONFIG_KEYS))):
        section = merged.get(name)
        for key in sorted(set(section) - known if isinstance(section, dict) else (), key=str):
            logger.warning("%s.%s is not used and is ignored (known keys: %s)", name, key, ", ".join(sorted(known)))


def _checked_auto_continue(section: Any) -> Any:
    """``autonomy.auto_continue`` (true, false or "auto") and ``auto_continue_max_turns`` (a non-negative whole
    number; ``"8"`` reads as 8) checked at load: a bad value is warned about and dropped, so the default applies
    ("auto", 8). Before, ``auto_continue_max_turns: eight`` passed the load and raised at the first auto-continued
    prompt, and ``-1`` silently meant no cap."""
    from k3code.autonomy import DEFAULTS, auto_continue_max_turns, auto_continue_setting

    if not isinstance(section, dict):
        return section  # not a mapping: pydantic reports it
    out = dict(section)
    for key, coerce in (("auto_continue", auto_continue_setting), ("auto_continue_max_turns", auto_continue_max_turns)):
        if key not in out:
            continue
        value = coerce(out[key])
        if value is None:
            want = 'true, false or "auto"' if key == "auto_continue" else "a whole number, 0 or more (0 = no cap)"
            logger.warning(
                "autonomy.%s=%r is not valid (%s); using the default %r", key, out.pop(key), want, DEFAULTS[key]
            )
        else:
            out[key] = value
    return out


def _is_scalar(default: Any) -> bool:
    """A plain value (str, bool, int, float or None). Mappings and lists are sections of the config."""
    return default is None or isinstance(default, (str, bool, int, float))


def _parse_env_value(value: str, default: Any) -> Any:
    """Coerce env string to the type of the default. A number that does not parse is passed on as text,
    so pydantic reports it with the field name, the same as a bad value in config.yaml."""
    if isinstance(default, bool):
        return value.lower() in ("1", "true", "yes", "on")
    if isinstance(default, int):
        try:
            return int(value)
        except ValueError:
            return value
    if isinstance(default, float):
        try:
            return float(value)
        except ValueError:
            return value
    return value
