"""System prompt composer: base prompt + output style + memory + skills index + deferred MCP names."""

from __future__ import annotations

import functools
import hashlib
import json
import re
import time
from collections.abc import Callable, Collection
from pathlib import Path
from typing import Any

from k3code import outputstyle
from k3code.extratools import mcp_prompt
from k3code.memory import memory_limit, memory_prompt
from k3code.skills import PROMPT_LIMIT, skills_prompt

_BASE_PATH = Path(__file__).parent / "prompts" / "system.md"
_SLIM_PATH = Path(__file__).parent / "prompts" / "system_slim.md"


def prompt_profile(config: Any, provider: str = "") -> str:
    """Which base prompt to send: "slim" = the short one for a local model, else "full".

    ``context.prompt_profile`` decides when it is set. Otherwise it follows the ``tool_profile`` of the block the turns
    try first: ``provider`` (the gateway passes its ``active_provider``), else the first block in config order (what
    ``-p``, the REPL and ACP start with); a block that skips the main tier (``tiers: {main: []}``) is passed over."""
    from k3code.routing.tiers import first_main_block

    explicit = (getattr(config, "context", None) or {}).get("prompt_profile")
    if explicit is not None:
        return "slim" if str(explicit).lower() == "slim" else "full"
    return "slim" if getattr(first_main_block(config, provider), "tool_profile", "full") == "slim" else "full"


_PROMPT_CACHE: dict[Path, tuple[int, int, str]] = {}


def _read_prompt(path: Path) -> str:
    """The prompt file's text, re-read only when its mtime or size changes (it is asked for on every turn)."""
    st = path.stat()
    hit = _PROMPT_CACHE.get(path)
    if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2]
    text = path.read_text(encoding="utf-8")
    _PROMPT_CACHE[path] = (st.st_mtime_ns, st.st_size, text)
    return text


def base_prompt(profile: str = "full") -> str:
    path = _SLIM_PATH if profile == "slim" and _SLIM_PATH.is_file() else _BASE_PATH
    if path.is_file():
        return _read_prompt(path)
    return "You are a helpful coding assistant."


def session_base_prompt(config: Any, provider: str, frozen: dict[str, Any]) -> str:
    """A session's base prompt, kept in its snapshot ``frozen``: the text changes under a running session only when
    the profile does (another /provider pick, an edited config), which starts a new cache prefix anyway."""
    profile = prompt_profile(config, provider)
    return str(_frozen(frozen, "base", [profile], lambda: base_prompt(profile)))


def session_agent_types(frozen: dict[str, Any] | None, cwd: str | Path, names: Callable[[], list[str]]) -> list[str]:
    """The agent types the ``task`` tool's schema names, kept in a session's snapshot ``frozen``: the tools array is
    part of the cached prefix, and the agent files on disk may change under a running session."""
    return list(_frozen(frozen, "agents", [str(Path(cwd).resolve())], names))


def effective_style(config: Any, session_meta: dict[str, Any] | None) -> str:
    return str((session_meta or {}).get("output_style") or getattr(config, "output_style", "") or "default")


def _shown(path: Path) -> str:
    """``path`` as the prompt shows it, quoted: ``~/…`` under the home directory (shorter, and what a person reads),
    else absolute; the file tools expand ``~``, so the model can pass either form back.

    A directory name is not trusted text (an unpacked archive or a cloned repo chooses it) and the system prompt
    outranks tool output, so a name that could end the quote or start a line of its own (a backtick, a newline or
    another control character) is shown JSON-escaped in double quotes instead of between backticks."""
    home = Path.home().resolve()
    if path == home:
        text = "~"
    elif path.is_relative_to(home):
        text = f"~/{path.relative_to(home).as_posix()}"
    else:
        text = path.as_posix()
    if "`" in text or any(ord(c) < 32 or 0x7F <= ord(c) < 0xA0 or c in "\u2028\u2029" for c in text):
        return json.dumps(text)
    return f"`{text}`"


def scope_prompt(cwd: str | Path, add_dirs: list[str] | None = None) -> str:
    """The "Session scope" section: which directory this session works in and what else it may touch.

    Without it the model is never told where it is: it learns its working directory only from tool output, searches
    ``~`` or ``/`` to orient itself and reads unrelated files outside the project, each of which asks (or is refused in
    auto mode). Built only from the cwd, the session's /add-dir directories and the location of ``.git``, so it stays
    the same for the whole session and costs the prompt cache nothing; it never reads a project file."""
    from k3code.memory import project_root

    where = Path(cwd).resolve()
    home = Path.home().resolve()
    extra = [_shown(Path(d).expanduser().resolve()) for d in add_dirs or [] if str(d).strip()]
    head = ["## Session scope", ""]
    if home.is_relative_to(where):  # $HOME itself, or / or /home above it
        kind = "your home directory" if where == home else "a directory that contains your home directory"
        lines = [*head, f"- Working directory: {_shown(where)}: {kind}, not a project."]
        if extra:
            lines.append("- Added with /add-dir: " + ", ".join(extra))
        lines += [
            "",
            "This session did not start inside a project. Work only on the paths the task names; never search, list "
            "or read the home directory recursively to find context. If the task is about a project it does not "
            "locate, ask which one (the user can start k3code inside it, or /add-dir it).",
        ]
        return "\n".join(lines)
    root = project_root(where)
    shown = _shown(where)
    lines = [*head, f"- Working directory: {shown}: this session's project; relative paths and commands start here."]
    if not (root / ".git").exists():
        lines.append("- Not inside a git repository.")
    elif root != where:
        lines.append(
            f"- Git repository root: {_shown(root)} (above the working directory: files outside the working "
            "directory are outside this session's scope)."
        )
    if extra:
        lines.append("- Also in scope (added with /add-dir): " + ", ".join(extra))
    lines += [
        "",
        "Search and read inside these directories only. Start from what the task names (a file, symbol or error text) "
        "and search from the working directory, never from `~` or `/`. If the task needs something outside them, say "
        "what and where instead of looking around for it: the user can /add-dir it.",
    ]
    return "\n".join(lines)


def prompt_sections(
    base: str,
    *,
    cwd: str | Path,
    config: Any,
    session_meta: dict[str, Any] | None = None,
    mcp: Any = None,
    skills: bool = True,
    advisor: bool = True,
    attended: bool = True,
    session_id: str | None = None,
    frozen: dict[str, Any] | None = None,
    model_key: str = "",
    provider: str = "",
) -> list[tuple[str, str]]:
    """The prompt as ``(name, text)`` sections in the order they are sent.

    ``model_key`` and ``provider`` are the session's model and /provider pick: with the advisor on ``auto`` they decide
    whether the advisor note is in the prompt (it is not when the advisor would be the main model itself).

    With ``session_id``, the settings are the session's own (``optimizer.session_settings``): a session in the
    treatment arm of a concurrent config experiment gets its memory and skills limits.

    ``frozen`` is a session's snapshot (``LiveSession.prompt_frozen``) of what changes under a session without the
    user asking: the custom style text, the skills index, the MCP section and the learned tail. Each is kept in a slot
    of its own with the inputs it was taken for; a slot that is empty or was taken for other inputs is filled now, and
    a loop that does not show a section leaves its slot alone."""
    from k3code.learning.optimizer import session_settings

    config = session_settings(config, session_id)
    # The prompt is sent as one prefix that provider caches match from the top, so the sections that change rarely
    # come first and the learned ones (USER.md's auto section is rewritten by the distiller) come last: a rewrite
    # then invalidates only its own tail. Nothing here may depend on the time, a counter or the turn.
    parts = [("base", base.rstrip())]
    name, where = effective_style(config, session_meta), str(Path(cwd).resolve())
    # a custom style is a file the user may edit mid-session: its text is the session's snapshot (a preset is fixed)
    custom = _frozen(frozen, "style", [name, where], lambda: outputstyle.custom_text(name, cwd))
    style = custom if custom is not None else outputstyle.preset_text(name, attended=attended)
    if style:
        parts.append(("style", style))
    from k3code.autonomy import advisor as _advisor

    if advisor and _advisor.effective_advisor(
        config, session_meta, model_key or config.default_model, provider
    ):  # the tool exists
        parts.append(("advisor", _advisor.PROMPT_NOTE))
    ctx = getattr(config, "context", None) or {}  # M1: prompt-size knobs the optimizer may tune (defaults unchanged)
    roots, limit = list(config.skills.roots), int(ctx.get("skill_prompt_limit", PROMPT_LIMIT))
    # ``skills=False`` for a loop that has no ``skill`` tool to load them with; the ranking above the cap reads the
    # clock once, when the snapshot is taken
    if skills and (
        index := _frozen(
            frozen, "skills", [where, roots, limit], lambda: skills_prompt(cwd, roots, limit=limit, now=time.time())
        )
    ):
        parts.append(("skills", index))
    # the tools of the servers connected when the snapshot was taken: a server that connects later is found through
    # ``mcp_tool_search`` and named here after the next refresh
    if mcp is not None and (m := _frozen(frozen, "mcp", [], lambda: mcp_prompt(mcp))):
        parts.append(("mcp", m))
    # where the session works: project-specific like everything after it, and fixed for the session (an /add-dir
    # changes it, rarely), so it sits ahead of the facts and learned sections
    parts.append(("scope", scope_prompt(cwd, (session_meta or {}).get("add_dirs"))))
    return parts + frozen_learned_sections(frozen, cwd=cwd, config=config, session_id=session_id)


def learned_sections(cwd: str | Path, config: Any, session_id: str | None = None) -> list[tuple[str, str]]:
    """The prompt's tail: what learning and the user's memory files put in it (stack facts, memory files, learned
    notes, gotchas, the optimizer overlay), read from disk now. ``config`` is the session's own settings."""
    parts: list[tuple[str, str]] = []
    from k3code.learning.projectprep import facts_prompt

    if facts := facts_prompt(cwd):  # the stored stack scan; with or without a memory file, changes on re-scan only
        parts.append(("facts", facts))
    from k3code.learning import learning_cfg

    # learning.enabled: false keeps what learning wrote on its own (learned notes, optimizer overlays) out of the
    # prompt too, not only stops new learning; lines a person accepted (gotcha cards, USER.md) stay
    learned = bool(learning_cfg(config)["enabled"])
    if mem := memory_prompt(cwd, limit=memory_limit(config), learned=learned):  # /memory reports the same cap
        parts.append(("memory", mem))
    from k3code.learning.gotchas import gotchas_prompt, user_gotchas_prompt
    from k3code.learning.optimizer import overlay_prompt

    if gotchas := gotchas_prompt(cwd):  # accepted project gotchas; changes only when one is accepted
        parts.append(("gotchas", gotchas))
    if machine := user_gotchas_prompt():  # lines learned alike in several projects; changes only when one is added
        parts.append(("machine-gotchas", machine))

    # a control-arm session of an A/B experiment goes without
    if learned and (overlay := overlay_prompt(session_id)):
        parts.append(("overlay", overlay))
    return parts


def frozen_learned_sections(
    frozen: dict[str, Any] | None, *, cwd: str | Path, config: Any, session_id: str | None = None
) -> list[tuple[str, str]]:
    """``learned_sections``, kept in ``frozen`` for a session: its background writers (the review at user turn 7,
    13, ..., the daily distill of USER.md, a re-scan, an overlay) rewrite those files mid-session, and a prompt read
    from disk every turn then changed its prefix and missed the provider's cache. The snapshot is taken at the first
    prompt and kept until the session clears it (``LiveSession.refresh_prompt_inputs``: compaction, /clear, a
    project move, /memory add) or the inputs it was taken for change (the directory, learning on or off, the cap)."""
    from k3code.learning import learning_cfg

    key = [str(Path(cwd).resolve()), bool(learning_cfg(config)["enabled"]), memory_limit(config), session_id or ""]
    return list(_frozen(frozen, "learned", key, lambda: learned_sections(cwd, config, session_id)))


def _frozen(frozen: dict[str, Any] | None, slot: str, key: list[Any], make: Callable[[], Any]) -> Any:
    """``make()``, kept in ``frozen[slot]`` for the inputs ``key``: the same value until the session clears the slot
    (``LiveSession.refresh_prompt_inputs``) or asks for other inputs. No snapshot (``frozen`` None): ``make()`` now."""
    if frozen is None:
        return make()
    hit = frozen.get(slot)
    if hit is None or hit[0] != key:
        value = make()
        if slot == "mcp" and not value:
            return value  # no server is connected yet: keep looking, a snapshot of nothing would hide it for good
        hit = frozen[slot] = (key, value)
    return hit[1]


def build_system_prompt(
    base: str,
    *,
    cwd: str | Path,
    config: Any,
    session_meta: dict[str, Any] | None = None,
    mcp: Any = None,
    skills: bool = True,
    advisor: bool = True,
    attended: bool = True,
    session_id: str | None = None,
    frozen: dict[str, Any] | None = None,
    model_key: str = "",
    provider: str = "",
) -> str:
    sections = prompt_sections(
        base,
        cwd=cwd,
        config=config,
        session_meta=session_meta,
        mcp=mcp,
        skills=skills,
        advisor=advisor,
        attended=attended,
        session_id=session_id,
        frozen=frozen,
        model_key=model_key,
        provider=provider,
    )
    return "\n\n".join(text for _, text in sections) + "\n"


#: The heading of the base prompt's last section: every line of the base that names a tool is in it (a test pins that)
TOOL_USE_HEADING = "## Tool Use"
_TOOL_REF = re.compile(r"`([a-z_]+)`")


@functools.cache
def _known_tools() -> frozenset[str]:
    """Every tool name the base prompt can mention: the registry's, plus the ones a loop registers on top of it."""
    from k3code.tools import build_registry

    return frozenset(build_registry().names()) | {"skill", "task", "task_result", "advisor", "ask_user_question"}


def split_tool_use(base: str) -> tuple[str, str]:
    """``base`` as (everything before its tool-use section, that section); the section is "" when there is none."""
    at = base.find(f"\n{TOOL_USE_HEADING}\n")
    return (base, "") if at < 0 else (base[: at + 1], base[at + 1 :])


def tool_use_for(section: str, tools: Collection[str]) -> str:
    """``section`` without the lines that name a tool outside ``tools``; "" when nothing is left under its heading."""
    kept = [ln for ln in section.splitlines() if all(n in tools for n in _TOOL_REF.findall(ln) if n in _known_tools())]
    return "\n".join(kept).strip() if sum(1 for ln in kept if ln.strip()) > 1 else ""


_LIST_ITEM = re.compile(r"(?:- |(\d+)\. )(?:\*\*)?")
#: Base-prompt items (by how they start) a planning turn goes without: it must stop at the plan and changes nothing
_PLAN_DROPS = ("Finish the task.", "Execute:")
#: ... and a sub-agent: nobody watches its plan, its task is one step of the parent's
_SUBAGENT_DROPS = ("For more than two steps",)
#: The sentence that asks for the ``Tips:`` footer: a sub-agent's report goes to its parent, which has no use for it
_TIPS_SENTENCE = re.compile(r" [^.\n]*`Tips:`[^.\n]*\.")


def drop_items(text: str, starts: tuple[str, ...]) -> str:
    """``text`` without the list items that start with one of ``starts``; the numbered steps left count from 1."""
    out: list[str] = []
    step = 0
    for line in text.split("\n"):
        item = _LIST_ITEM.match(line)
        if item and line[item.end() :].startswith(starts):
            continue
        if item and item.group(1):
            step += 1
            line = f"{step}{line[item.end(1) :]}"
        out.append(line)
    return "\n".join(out)


def plan_base(base: str) -> str:
    """The base prompt of a planning turn: without the lines that tell the model to change files, name a tool plan mode
    refuses, or tell it to go on past the plan. Plan mode itself is enforced by the permission engine, not here."""
    from k3code.tools import build_registry

    head, tool_use = split_tool_use(base)
    read_only = {s.name for s in build_registry().specs() if not s.side_effect}
    return drop_items(head, _PLAN_DROPS) + tool_use_for(tool_use, read_only)


def subagent_sections(
    base: str,
    *,
    name: str,
    description: str,
    body: str,
    tools: Collection[str],
    cwd: str | Path,
    config: Any,
    session_meta: dict[str, Any] | None = None,
    session_id: str | None = None,
    note: str = "",
) -> list[tuple[str, str]]:
    """A sub-agent's prompt as ``(name, text)`` sections, with what its types share first.

    The provider's cache matches a prompt from the top, so the base (without its tool-use section) and the session's own
    sections come first and are the same for every child of a session. What follows differs by type: the tool-use lines
    for the tools the child has, the skills index when it has the ``skill`` tool to load them, the type's own text; the
    task, which differs per child, is last. A child never hears of a tool it does not have: it has no MCP tools and no
    advisor, so neither's note is in its prompt either."""
    head, tool_use = split_tool_use(base)
    sections = prompt_sections(
        _TIPS_SENTENCE.sub("", drop_items(head, _SUBAGENT_DROPS)),
        cwd=cwd,
        config=config,
        session_meta=session_meta,
        mcp=None,
        skills="skill" in tools,
        advisor=False,
        attended=False,  # a child's output goes to its parent, not to a person who could fill in a TODO(human)
        session_id=session_id,
    )
    skills = [s for s in sections if s[0] == "skills"]
    sections = [s for s in sections if s[0] != "skills"]
    if text := tool_use_for(tool_use, tools):
        sections.append(("tools", text))
    return [*sections, *skills, ("agent-type", body), ("agent-task", f"[agent:{name}] {description}{note}")]


def subagent_system_prompt(base: str, **kwargs: Any) -> str:
    return "\n\n".join(text for _, text in subagent_sections(base, **kwargs)) + "\n"


def prompt_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def tokens_of(text: str) -> int:
    """The estimate every budget in k3code uses: about 4 characters per token."""
    return len(text) // 4


def mode_names(project_dir: str | Path | None = None) -> list[str]:
    from k3code.subagents.types import load_agent_types

    return ["interactive", "headless", "plan", *(f"subagent:{n}" for n in sorted(load_agent_types(project_dir)))]


def assemble_mode(mode: str, *, cwd: str | Path, config: Any) -> tuple[str, list[tuple[str, str]]]:
    """The prompt a loop of ``mode`` starts with and its sections, composed from what is on disk (no session, no MCP
    connection: an MCP server's tool names join the interactive prompt only in a running daemon)."""
    from k3code.routing.tiers import active_provider

    # a headless run starts with the first block in config order, a session with the active one
    base = base_prompt(prompt_profile(config, "" if mode == "headless" else active_provider(config)))
    if mode in ("interactive", "headless"):
        sections = prompt_sections(base, cwd=cwd, config=config)
    elif mode == "plan":
        from k3code.autonomy.plan_first import PLAN_ADDENDUM

        sections = prompt_sections(plan_base(base), cwd=cwd, config=config, skills=False, advisor=False)
        text = "\n\n".join(t for _, t in sections) + "\n" + PLAN_ADDENDUM  # as plan_first appends it
        return text, [*sections, ("plan-addendum", PLAN_ADDENDUM)]
    elif mode.startswith("subagent:"):
        from k3code.subagents.types import load_agent_types

        name = mode.partition(":")[2]
        atype = load_agent_types(cwd).get(name)
        if atype is None:
            raise ValueError(f"unknown sub-agent type {name!r} (one of {', '.join(mode_names(cwd))})")
        tools = set(atype.tools) or {*_known_tools()}  # a type without a tools list gets them all
        sections = subagent_sections(  # as SubagentManager.build_loop
            base, name=name, description="<task description>", body=atype.prompt, tools=tools, cwd=cwd, config=config
        )
        return "\n\n".join(t for _, t in sections) + "\n", sections
    else:
        raise ValueError(f"unknown mode {mode!r} (one of {', '.join(mode_names(cwd))})")
    return "\n\n".join(t for _, t in sections) + "\n", sections


def section_table(sections: list[tuple[str, str]], tool_schemas: str = "") -> str:
    rows = [(name, len(text), tokens_of(text)) for name, text in sections]
    if tool_schemas:
        rows.append(("tool schemas", len(tool_schemas), tokens_of(tool_schemas)))
    width = max(len(r[0]) for r in [*rows, ("total", 0, 0)])
    lines = [f"{'section':<{width}}  {'chars':>7}  {'tokens':>7}"]
    lines += [f"{n:<{width}}  {c:>7}  {t:>7}" for n, c, t in rows]
    lines.append(f"{'total':<{width}}  {sum(r[1] for r in rows):>7}  {sum(r[2] for r in rows):>7}")
    return "\n".join(lines)


def tool_schemas_json() -> str:
    from k3code.tools import build_registry

    return json.dumps(
        [{"name": s.name, "description": s.description, "parameters": s.parameters} for s in build_registry().specs()],
        ensure_ascii=False,
        indent=2,
    )


def prompt_fingerprints(config: Any, cwd: str | Path) -> dict[str, Any]:
    """Hash and section sizes per mode, for the debug bundle: which prompt a session ran with, without its text.

    ``hash`` is the first 16 hex digits of the SHA-256: a full 64-digit hash is what the bundle's redaction hides as a
    credential."""
    from k3code.routing.tiers import active_provider

    base_text = base_prompt(prompt_profile(config, active_provider(config)))
    out: dict[str, Any] = {"base": {"hash": prompt_hash(base_text)[:16], "chars": len(base_text)}}
    for mode in mode_names(cwd):
        try:
            text, sections = assemble_mode(mode, cwd=cwd, config=config)
        except Exception as e:  # noqa: BLE001  # a broken memory file must not stop the bundle
            out[mode] = {"error": f"{type(e).__name__}: {e}"}
            continue
        out[mode] = {
            "hash": prompt_hash(text)[:16],
            "chars": len(text),
            "tokens": tokens_of(text),
            "sections": {name: len(t) for name, t in sections},
        }
    return out
