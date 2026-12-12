"""HTML side of the site build: markdown to HTML, code highlighting and page templates."""
import html
import re

import markdown
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import get_lexer_by_name
from pygments.util import ClassNotFound

from sitesrc import BuildError, GH_URL, github_slug, unique_slug

MD_EXTENSIONS = ["tables", "sane_lists"]
PLACEHOLDER = "K3CODEBLOCK{:04d}"
TAG = re.compile(r"<[^>]+>")
HEAD = re.compile(r"<h([1-6])>(.*?)</h\1>", re.S)
TOC_LEVELS = (2, 3)
EXCERPT_CHARS = 40000


def text_of(fragment):
    return re.sub(r"\s+", " ", html.unescape(TAG.sub("", fragment))).strip()


def inline(md_text):
    out = markdown.markdown(md_text, extensions=MD_EXTENSIONS, output_format="html")
    return re.sub(r"^<p>(.*)</p>$", r"\1", out, flags=re.S)


def highlight_code(block):
    """One code block as HTML: language label, copy button, highlighted <pre>."""
    lang = block.lang
    body = block.body
    try:
        lexer = get_lexer_by_name(lang, stripnl=False, ensurenl=True) if lang else None
    except ClassNotFound:
        lexer = None
    if lexer is None:
        code = html.escape(body, quote=False)
    else:
        code = highlight(body, lexer, HtmlFormatter(nowrap=True))
        if code.endswith("\n"):
            code = code[:-1]
        elif code.endswith("\n</span>"):
            code = code[:-8] + "</span>"
    label = html.escape(lang or "text")
    return (f'<div class="codeblock"><div class="code-head"><span class="code-lang">{label}</span>'
            f'<button type="button" class="copy js-only" aria-label="Copy {label} code">Copy</button></div>'
            f'<pre class="hl" tabindex="0"><code>{code}</code></pre></div>')


def render_segments(segs):
    parts, blocks = [], []
    for kind, val in segs:
        if kind == "text":
            parts.append("\n".join(val))
        else:
            blocks.append(val)
            parts.append("\n" + PLACEHOLDER.format(len(blocks) - 1) + "\n")
    out = markdown.markdown("\n".join(parts), extensions=MD_EXTENSIONS, output_format="html")
    for i, block in enumerate(blocks):
        mark = f"<p>{PLACEHOLDER.format(i)}</p>"
        if out.count(mark) != 1:
            raise BuildError(f"code block placeholder {i} was not rendered as its own paragraph")
        out = out.replace(mark, highlight_code(block))
    out = re.sub(r"<table>", '<div class="table-wrap" tabindex="0" role="region" aria-label="Table">'
                 "<table>", out)
    return out.replace("</table>", "</table></div>")


def add_heading_ids(body, h1_id):
    """Give every heading a GitHub-style id; return (html, toc entries)."""
    seen, toc = {h1_id: 0}, []

    def sub(m):
        level, inner = int(m.group(1)), m.group(2)
        slug = unique_slug(github_slug(text_of(inner)), seen)
        if level in TOC_LEVELS:
            toc.append((level, slug, inner))
        return f'<h{level} id="{slug}">{inner}</h{level}>'
    return HEAD.sub(sub, body), toc


def search_entries(page_title, url, body, lead=""):
    """Split rendered HTML at h2-h4 headings into search entries (title, section, url, text)."""
    entries = []
    chunks = re.split(r'(<h[234] id="[^"]+">.*?</h[234]>)', body, flags=re.S)
    current, section = url, ""
    text = lead
    for chunk in chunks:
        m = re.match(r'<h[234] id="([^"]+)">(.*?)</h[234]>', chunk, flags=re.S)
        if m:
            entries.append({"t": page_title, "s": section, "u": current, "x": text_of(text)[:EXCERPT_CHARS]})
            current, section, text = f"{url}#{m.group(1)}", text_of(m.group(2)), ""
        else:
            text += chunk
    entries.append({"t": page_title, "s": section, "u": current, "x": text_of(text)[:EXCERPT_CHARS]})
    return [e for e in entries if e["x"] or e["s"]]


# ---- icons (inline SVG, decorative) ---------------------------------------------------------

def icon(name):
    paths = {
        "menu": '<path d="M4 7h16M4 12h16M4 17h16"/>',
        "close": '<path d="M6 6l12 12M18 6L6 18"/>',
        "theme": '<circle cx="12" cy="12" r="8"/><path d="M12 4a8 8 0 0 0 0 16z" fill="currentColor"/>',
        "search": '<circle cx="11" cy="11" r="6.5"/><path d="M16 16l4.5 4.5"/>',
        "repo": '<path d="M5 4.5A1.5 1.5 0 0 1 6.5 3H19v15H6.5A1.5 1.5 0 0 0 5 19.5z"/>'
                '<path d="M5 19.5A1.5 1.5 0 0 0 6.5 21H19"/>',
        "prev": '<path d="M15 5l-7 7 7 7"/>',
        "next": '<path d="M9 5l7 7-7 7"/>',
    }
    return ('<svg class="icon" viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" '
            f'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{paths[name]}</svg>')


# The GitHub mark (filled, 16-unit grid), so the GitHub link does not look like the Docs link.
GITHUB_MARK = ('<svg class="icon" viewBox="0 0 16 16" width="20" height="20" fill="currentColor" aria-hidden="true">'
               '<path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49'
               '-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82'
               '.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15'
               '-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2'
               '-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73'
               '.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.013 8.013 0 0 0 16 8c0-4.42-3.58-8-8-8z"/></svg>')

LOGO = ('<svg class="logo" viewBox="0 0 32 32" width="28" height="28" aria-hidden="true">'
        '<rect width="32" height="32" rx="8" fill="#ff2e97"/>'
        '<path d="M8 11l6 5-6 5M16 22h8" fill="none" stroke="#14000a" stroke-width="3" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg>')


# ---- page chrome ----------------------------------------------------------------------------

THEME_BOOT = ("<script>(function(){var d=document.documentElement;d.classList.add('js');"
              "try{var t=localStorage.getItem('k3code-theme');if(t==='light'||t==='dark')d.dataset.theme=t}"
              "catch(e){}})();</script>")


def head(root, title, desc):
    return f"""<!doctype html>
<html lang="en" data-root="{root}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<meta name="theme-color" content="#f6f5fb" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#0a0a12" media="(prefers-color-scheme: dark)">
<title>{html.escape(title)}</title>
<meta name="description" content="{html.escape(desc)}">
{THEME_BOOT}
<link rel="icon" href="{root}assets/favicon.svg" type="image/svg+xml">
<link rel="stylesheet" href="{root}assets/site.css">
<link rel="stylesheet" href="{root}assets/code.css">
<script src="{root}assets/site.js" defer></script>
</head>
"""


def topbar(root, with_menu):
    menu = (f'<button class="icon-btn menu-btn" type="button" popovertarget="k3-nav" '
            f'aria-label="Open the documentation menu">{icon("menu")}<span>Menu</span></button>'
            if with_menu else
            f'<a class="icon-btn docs-link" href="{root}docs/what-it-does.html">{icon("repo")}<span>Docs</span></a>')
    return f"""<a class="skip" href="#k3-main">Skip to content</a>
<header class="topbar">
<div class="topbar-inner glass">
<a class="brand" href="{root}">{LOGO}<span>k3code</span></a>
{menu}
<div class="search js-only" role="search">
<label for="k3-search" class="sr-only">Search the docs</label>
{icon("search")}
<input id="k3-search" type="search" placeholder="Search docs" autocomplete="off" spellcheck="false"
 role="combobox" aria-expanded="false" aria-controls="k3-results" aria-autocomplete="list">
<kbd aria-hidden="true">/</kbd>
<ul id="k3-results" role="listbox" aria-label="Search results" hidden></ul>
</div>
<a class="icon-btn gh-link" href="{GH_URL}" aria-label="k3code on GitHub">{GITHUB_MARK}<span class="wide-only">GitHub</span></a>
<button class="icon-btn theme-toggle js-only" type="button" aria-label="Switch colour theme">{icon("theme")}</button>
</div>
</header>
"""


def sidebar(root, groups, current):
    out = [f'<nav class="sidebar glass" id="k3-nav" popover aria-label="Documentation">',
           '<div class="sidebar-head"><span class="sidebar-title">Documentation</span>'
           f'<button class="icon-btn close-btn" type="button" popovertarget="k3-nav" popovertargetaction="hide" '
           f'aria-label="Close the menu">{icon("close")}</button></div>',
           f'<a class="nav-home" href="{root}">Home</a>']
    for gi, (label, pages) in enumerate(groups):
        out.append(f'<p class="nav-group" id="k3-nav-g{gi}">{html.escape(label)}</p>')
        out.append(f'<ul aria-labelledby="k3-nav-g{gi}">')
        for p in pages:
            cur = ' aria-current="page"' if p is current else ""
            out.append(f'<li><a href="{root}docs/{p.slug}.html"{cur}>{html.escape(p.nav)}</a></li>')
        out.append("</ul>")
    out.append("</nav>")
    return "\n".join(out)


def footer(root, meta):
    return f"""<footer class="site-footer">
<p>k3code {html.escape(meta["version"])} · Built from Main @ <a href="{GH_URL}/commit/{meta["sha_full"]}"><code>{meta["sha"]}</code></a>
· <a href="{GH_URL}/blob/Main/LICENSE">MIT License</a> · {html.escape(meta["copyright"])}</p>
<p>These pages are generated from the documentation in the <a href="{GH_URL}">k3code repository</a>.</p>
</footer>
<p class="sr-only" id="k3-live" aria-live="polite"></p>
</body>
</html>
"""


def toc_list(toc, root_href=""):
    if not toc:
        return ""
    items = []
    for level, slug, inner in toc:
        items.append(f'<li class="toc-l{level}"><a href="{root_href}#{slug}">{inner}</a></li>')
    return "<ul>" + "".join(items) + "</ul>"


def doc_page(page, body, toc, groups, prev_page, next_page, meta, src_url, desc):
    root = "../"
    toc_html = toc_list(toc)
    pager = []
    if prev_page:
        pager.append(f'<a class="pager-prev glass" href="{prev_page.slug}.html" rel="prev">{icon("prev")}'
                     f'<span><small>Previous</small>{html.escape(prev_page.nav)}</span></a>')
    if next_page:
        pager.append(f'<a class="pager-next glass" href="{next_page.slug}.html" rel="next">'
                     f'<span><small>Next</small>{html.escape(next_page.nav)}</span>{icon("next")}</a>')
    mobile_toc = (f'<details class="toc-mobile"><summary>On this page</summary>{toc_html}</details>'
                  if toc_html else "")
    aside = (f'<aside class="toc" aria-labelledby="k3-toc-title"><p class="toc-title" id="k3-toc-title">'
             f'On this page</p>{toc_html}</aside>' if toc_html else "")
    return (head(root, f"{page.nav} · k3code docs", desc)
            + f'<body class="doc-page">\n{topbar(root, True)}<div class="layout">\n'
            + sidebar(root, groups, page)
            + f"""
<main id="k3-main" tabindex="-1">
<article class="doc glass" data-source="{html.escape(page.key)}">
<p class="eyebrow">{html.escape(page.group)}</p>
<h1 id="{page.h1_id}">{inline(page.title)}</h1>
{mobile_toc}
<div class="prose">
{body}
</div>
<p class="source-link"><a href="{src_url}">View this page's source on GitHub</a></p>
</article>
<nav class="pager" aria-label="Previous and next page">{''.join(pager)}</nav>
</main>
{aside}
</div>
""" + footer(root, meta))


def home_page(meta, tagline, intro_html, installs, cards, groups, first_page):
    root = ""
    install_html = "".join(f'<p class="install-label">{label}</p>{code}' for label, code in installs)
    cards_html = "".join(f'<li class="card glass"><h3>{title}</h3><p>{text}</p></li>' for title, text in cards)
    browse = []
    for gi, (label, pages) in enumerate(groups):
        links = "".join(f'<li><a href="docs/{p.slug}.html">{html.escape(p.nav)}</a></li>' for p in pages)
        browse.append(f'<div class="browse-group glass"><h3>{html.escape(label)}</h3><ul>{links}</ul></div>')
    return (head(root, "k3code", text_of(tagline))
            + f'<body class="home-page" data-source="README.md">\n{topbar(root, False)}'
            + f"""<main id="k3-main" tabindex="-1" class="home">
<section class="hero" aria-labelledby="k3-hero-title">
<p class="eyebrow">Version {html.escape(meta["version"])} · Built from Main @ <code>{meta["sha"]}</code></p>
<h1 id="k3-hero-title">k3code</h1>
<p class="tagline">{tagline}</p>
<div class="cta">
<a class="btn primary" href="docs/quick-start.html">Get started</a>
<a class="btn secondary" href="docs/{first_page.slug}.html">Read the docs</a>
<a class="btn secondary" href="{GH_URL}">View on GitHub</a>
</div>
</section>
<section class="intro glass prose" aria-label="Overview">
{intro_html}
</section>
<section class="install" aria-labelledby="k3-install">
<h2 id="k3-install">Install</h2>
<div class="install-body glass prose">
{install_html}
<p><a href="docs/quick-start.html#install">All install options</a></p>
</div>
</section>
<section class="features" aria-labelledby="k3-features">
<h2 id="k3-features">What it does</h2>
<ul class="cards">{cards_html}</ul>
</section>
<section class="browse" aria-labelledby="k3-browse">
<h2 id="k3-browse">Browse the docs</h2>
<div class="browse-grid">{''.join(browse)}</div>
</section>
</main>
""" + footer(root, meta))


NOT_FOUND_DARK = "color-scheme:dark;--bg:#0a0a12;--fg:#ededf5;--muted:#b3b1c4;--link:#ff7cc2;--btn:#ff2e97;--on:#1a0010;--ring:#ff4fa8"
NOT_FOUND_CSS = """
:root{color-scheme:light;--bg:#f6f5fb;--fg:#16141f;--muted:#4b4759;--link:#b3125f;--btn:#c3126b;--on:#fff;--ring:#d0146f}
:root[data-theme=dark]{%s}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){%s}}
""" % (NOT_FOUND_DARK, NOT_FOUND_DARK) + """*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;padding:24px;background:var(--bg);color:var(--fg);
font:1rem/1.6 system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,"Noto Sans",sans-serif}
main{max-width:34rem;text-align:center}
h1{font-size:2rem;margin:.5rem 0}
p{color:var(--muted)}
a{color:var(--link)}
.more{display:inline-flex;align-items:center;min-height:44px;padding:0 8px}
.skip{position:absolute;left:12px;top:12px;padding:10px 16px;border-radius:12px;background:var(--btn);color:var(--on);
font-weight:600;transform:translateY(-200%)}
.skip:focus{transform:none}
main:focus{outline:none}
.btn{display:inline-flex;align-items:center;min-height:44px;padding:0 20px;border-radius:999px;background:var(--btn);
color:var(--on);font-weight:600;text-decoration:none}
:focus-visible{outline:3px solid var(--ring);outline-offset:3px}
"""


def not_found_page(meta):
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Page not found · k3code docs</title>
<meta name="robots" content="noindex">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 32 32%22%3E%3Crect width=%2232%22 height=%2232%22 rx=%228%22 fill=%22%23ff2e97%22/%3E%3C/svg%3E">
{THEME_BOOT}
<style>{NOT_FOUND_CSS}</style>
</head>
<body>
<a class="skip" href="#k3-main">Skip to content</a>
<main id="k3-main" tabindex="-1">
{LOGO}
<h1>Page not found</h1>
<p>There is no page at this address. It may have moved.</p>
<p><a class="btn" href="https://k3noxofficial.github.io/k3code/">Go to the k3code docs</a></p>
<p><a class="more" href="{GH_URL}">k3code on GitHub</a></p>
</main>
</body>
</html>
"""
