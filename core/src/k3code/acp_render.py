"""The formats an ACP client can render (``clientCapabilities._meta["k3bot/render"]``), as a system prompt section.

The client sends ``{"version": 1, "formats": [...]}`` with ``initialize``. Only names in :data:`FORMATS` count, and the
prompt gets the text written here, never a string of the client. Anything malformed or unknown is ignored.
"""

from __future__ import annotations

from typing import Any

CAPABILITY = "k3bot/render"
VERSION = 1

#: format name -> its line in the prompt, in the order the prompt lists them
FORMATS = {
    "tables": "GitHub tables: compare items by several attributes",
    "alerts": "Alerts (`> [!NOTE]`, `> [!TIP]`, `> [!WARNING]`): a point the user must not miss",
    "details": "`<details><summary>`: long output that is optional to read",
    "inline-html": "Inline HTML (br kbd mark sub sup u b i s): keys, highlights, indices",
    "math": "LaTeX math: formulas",
    "svg": "Fenced `svg` blocks, shown as pictures: simple diagrams and charts",
    "html": "Fenced `html` blocks, opened in a sandboxed popup without network: self-contained interactive previews",
}


def client_formats(capabilities: Any) -> tuple[str, ...]:
    """The known formats the client declared, in the order of :data:`FORMATS`; empty without a valid capability."""
    meta = capabilities.get("_meta") if isinstance(capabilities, dict) else None
    render = meta.get(CAPABILITY) if isinstance(meta, dict) else None
    if not isinstance(render, dict) or render.get("version") != VERSION or isinstance(render["version"], bool):
        return ()
    declared = render.get("formats")
    return tuple(f for f in FORMATS if f in declared) if isinstance(declared, list) else ()


def prompt_section(formats: tuple[str, ...]) -> str:
    """The section to append to the system prompt; "" when the client declared no known format."""
    if not formats:
        return ""
    lines = "".join(f"\n- {FORMATS[f]}" for f in formats)
    return (
        "\n\n# Reply formats\n\nThe user's app renders the Markdown of your replies. Prefer plain prose; use one of "
        f"these only when structure helps the reader:\n{lines}"
    )
