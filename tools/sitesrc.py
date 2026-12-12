"""Source side of the site build: read the repo docs, split the README, resolve links.

Everything here works on the markdown text. Code fences are split out first and never
changed, so every transform below touches prose only.
"""
import os
import posixpath
import re
import subprocess
import unicodedata
from dataclasses import dataclass, field

REPO = "K3NOXOFFICIAL/k3code"
BRANCH = "Main"
GH_URL = f"https://github.com/{REPO}"
SITE_URL = "https://k3noxofficial.github.io/k3code/"

# (group label, [(source key, nav label)]); README sections are keyed "README.md|<heading>".
GROUPS = [
    ("Getting started", [("README.md|What it does", None), ("README.md|Quick start", None)]),
    ("Using k3code", [("README.md|Using k3code", None)]),
    ("Operating", [("README.md|Running 24/7", None), ("README.md|Safety", None),
                   ("README.md|Configuration", None)]),
    ("Reference", [("README.md|How it works", None), ("README.md|Documentation", None),
                   ("docs/tui-contract.md", "TUI gateway contract"),
                   ("docs/UPSTREAM.md", "Upstream policy")]),
    ("Project", [("README.md|Development", None), ("CONTRIBUTING.md", "Contributing"),
                 ("docs/RELEASING.md", "Releasing"), ("SECURITY.md", "Security policy"),
                 ("README.md|Status", None), ("README.md|Credits and licenses", None)]),
]
SKIPPED_SECTIONS = {"Contents"}

FENCE_OPEN = re.compile(r"^( {0,3})(`{3,}|~{3,})(.*)$")
HEADING = re.compile(r"^(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
LIST_ITEM = re.compile(r"^( *)([-*+]|\d+[.)])[ \t]")
LINK = re.compile(r"(!?)\[((?:[^\[\]]|\[[^\[\]]*\])*)\]\(([^()\s]+)(\s+\"[^\"]*\")?\)")
CODE_SPAN = re.compile(r"(`+)(.+?)\1", re.S)


class BuildError(Exception):
    pass


@dataclass
class CodeBlock:
    lines: list  # opening fence line, body lines, closing fence line (if any)

    @property
    def lang(self):
        info = FENCE_OPEN.match(self.lines[0]).group(3).strip()
        return info.split()[0] if info else ""

    @property
    def body(self):
        closed = len(self.lines) > 1 and FENCE_OPEN.match(self.lines[-1]) is not None
        return "\n".join(self.lines[1:-1] if closed else self.lines[1:])

    @property
    def raw(self):
        return "\n".join(self.lines)


@dataclass
class Page:
    key: str          # "README.md|Quick start" or "CONTRIBUTING.md"
    source: str       # repo path of the source file
    slug: str         # output file stem
    title: str        # h1, inline markdown
    nav: str          # nav label, plain text
    group: str
    segments: list    # [("text", [lines]) | ("code", CodeBlock)], h1 removed
    h1_id: str = ""
    anchors: set = field(default_factory=set)


def git(src, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    res = subprocess.run(["git", "-C", src, *args], capture_output=True, text=True, env=env)
    if res.returncode != 0:
        raise BuildError(f"git {' '.join(args)} failed: {res.stderr.strip()}")
    return res.stdout


def repo_tree(src):
    """Map every tracked path (files and directories) at HEAD to 'blob' or 'tree'."""
    tree = {}
    for entry in git(src, "ls-tree", "-r", "-t", "-z", "--full-tree", "HEAD").split("\0"):
        if entry:
            meta, path = entry.split("\t", 1)
            tree[path] = meta.split()[1]
    return tree


def split_segments(text):
    """Split markdown into ('text', lines) and ('code', CodeBlock) runs; joining restores it."""
    lines = text.split("\n")
    out, buf, i = [], [], 0
    while i < len(lines):
        m = FENCE_OPEN.match(lines[i])
        if m and not (m.group(2)[0] == "`" and "`" in m.group(3)):
            fence = m.group(2)
            close = re.compile(r"^ {0,3}" + re.escape(fence[0]) + "{" + str(len(fence)) + r",}[ \t]*$")
            j = i + 1
            while j < len(lines) and not close.match(lines[j]):
                j += 1
            if buf:
                out.append(("text", buf))
                buf = []
            out.append(("code", CodeBlock(lines[i:j + 1])))
            i = j + 1
        else:
            buf.append(lines[i])
            i += 1
    if buf:
        out.append(("text", buf))
    return out


def join_segments(segs):
    return "\n".join("\n".join(v) if k == "text" else v.raw for k, v in segs)


def plain_heading(md):
    """Heading markdown to the text GitHub slugs: no code ticks, emphasis or link targets."""
    text = LINK.sub(lambda m: m.group(2), md)
    text = CODE_SPAN.sub(lambda m: m.group(2), text)
    return text.replace("**", "").replace("*", "")


def github_slug(text):
    keep = []
    for ch in text.lower():
        cat = unicodedata.category(ch)
        if ch in " -_" or cat[0] in "LNM" or cat == "Pc":
            keep.append(ch)
    return "".join(keep).replace(" ", "-")


def unique_slug(slug, seen):
    if slug not in seen:
        seen[slug] = 0
        return slug
    seen[slug] += 1
    candidate = f"{slug}-{seen[slug]}"
    while candidate in seen:
        seen[slug] += 1
        candidate = f"{slug}-{seen[slug]}"
    seen[candidate] = 0
    return candidate


def headings(segs):
    for kind, val in segs:
        if kind == "text":
            for line in val:
                m = HEADING.match(line)
                if m:
                    yield len(m.group(1)), m.group(2)


def map_text(segs, fn):
    return [(k, fn(v) if k == "text" else v) for k, v in segs]


def shift_headings(lines, by):
    out = []
    for line in lines:
        m = HEADING.match(line)
        out.append("#" * (len(m.group(1)) - by) + line[len(m.group(1)):] if m else line)
    return out


def strip_rules(segs):
    """Drop '---' rules and blank lines at the end of a split section (section separators)."""
    segs = list(segs)
    while segs and segs[-1][0] == "text":
        lines = list(segs[-1][1])
        while lines and lines[-1].strip() in ("", "---"):
            lines.pop()
        if lines:
            segs[-1] = ("text", lines)
            break
        segs.pop()
    return segs


def load_doc(src, path):
    with open(os.path.join(src, path), encoding="utf-8") as fh:
        return fh.read()


def build_model(src):
    """Read the sources and return (pages in nav order, home dict, README anchor map)."""
    readme = split_segments(load_doc(src, "README.md"))
    sections, intro, current = {}, [], None
    for kind, val in readme:
        if kind == "code":
            (sections[current] if current else intro).append(("code", val))
            continue
        for line in val:
            m = HEADING.match(line)
            if m and len(m.group(1)) == 2:
                current = m.group(2)
                sections[current] = []
                continue
            target = sections[current] if current else intro
            if target and target[-1][0] == "text":
                target[-1][1].append(line)
            else:
                target.append(("text", [line]))

    # GitHub anchors for the README, deduplicated over the whole file.
    readme_anchors, seen, owner = {}, {}, None
    for level, text in headings(readme):
        slug = unique_slug(github_slug(plain_heading(text)), seen)
        if level == 2:
            owner = text
            readme_anchors[slug] = (text, None)
        elif level > 2 and owner:
            readme_anchors[slug] = (owner, slug)

    pages = []
    for group, entries in GROUPS:
        for key, nav in entries:
            if key.startswith("README.md|"):
                name = key.split("|", 1)[1]
                if name not in sections:
                    raise BuildError(f"README has no section '## {name}'")
                segs = strip_rules(map_text(sections[name], lambda ls: shift_headings(ls, 1)))
                slug = github_slug(plain_heading(name))
                page = Page(key, "README.md", slug, name, nav or plain_heading(name), group, segs,
                            h1_id=slug)
                page.anchors = {a for a, (sec, _) in readme_anchors.items() if sec == name}
            else:
                segs = split_segments(load_doc(src, key))
                title, rest, found = None, [], False
                for kind, val in segs:
                    if kind == "text" and not found:
                        lines = []
                        for line in val:
                            m = HEADING.match(line)
                            if m and len(m.group(1)) == 1 and not found:
                                title, found = m.group(2), True
                                continue
                            lines.append(line)
                        rest.append(("text", lines))
                    else:
                        rest.append((kind, val))
                if not title:
                    raise BuildError(f"{key} has no '# ' title")
                seen_doc = {}
                ids = [unique_slug(github_slug(plain_heading(t)), seen_doc) for _, t in headings(segs)]
                stem = posixpath.splitext(posixpath.basename(key))[0].lower()
                page = Page(key, key, stem, title, nav, group, rest, h1_id=ids[0], anchors=set(ids))
            pages.append(page)
    extra = sorted(set(sections) - SKIPPED_SECTIONS - {p.title for p in pages if p.source == "README.md"})
    if extra:
        raise BuildError(f"README sections without a page: {extra}")
    return pages, intro, sections, readme_anchors


# ---- prose transforms (text segments only) -------------------------------------------------

def fix_lists(lines):
    """Python-Markdown needs 4-space nesting and a blank line before a list; add both."""
    out = []
    for line in lines:
        m = LIST_ITEM.match(line)
        if m and 1 < len(m.group(1)) < 4:
            line = "    " + line.lstrip(" ")
        if m and not m.group(1) and out and out[-1].strip() and not LIST_ITEM.match(out[-1]) \
                and not out[-1].startswith((" ", "|", "#", ">")):
            out.append("")
        out.append(line)
    return out


def unescape_table_pipes(lines):
    """GFM drops the backslash of a '\\|' inside a code span in a table row; Python-Markdown keeps it."""
    def unescape(m):
        return m.group(0).replace("\\|", "|")
    return [CODE_SPAN.sub(unescape, line) if line.lstrip().startswith("|") else line for line in lines]


def protect_code_spans(text):
    spans = []

    def stash(m):
        spans.append(m.group(0))
        return f"\x00{len(spans) - 1}\x00"
    return CODE_SPAN.sub(stash, text), spans


def restore_code_spans(text, spans):
    return re.sub(r"\x00(\d+)\x00", lambda m: spans[int(m.group(1))], text)


def rewrite_links(lines, fmt):
    """Rewrite every [text](url) in prose with fmt(url); code spans are left alone."""
    text, spans = protect_code_spans("\n".join(lines))

    def sub(m):
        if m.group(1):
            raise BuildError(f"image in source: {m.group(0)[:60]}")
        url = fmt(restore_code_spans(m.group(3), spans))
        return f"[{m.group(2)}]({url}{m.group(4) or ''})"
    return restore_code_spans(LINK.sub(sub, text), spans).split("\n")


class Resolver:
    """Turn a link found in a source doc into a target the site or the wiki can format."""

    def __init__(self, pages, readme_anchors, tree):
        self.pages = {p.key: p for p in pages}
        self.by_source = {p.source: p for p in pages if p.source != "README.md"}
        self.readme_section = {p.title: p for p in pages if p.source == "README.md"}
        self.readme_anchors = readme_anchors
        self.tree = tree

    def resolve(self, url, source):
        """Return ('ext', url) | ('repo', url) | ('home', '') | ('page', Page, fragment)."""
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", url) or url.startswith("//"):
            return ("ext", url)
        path, _, frag = url.partition("#")
        target = source if not path else posixpath.normpath(
            posixpath.join(posixpath.dirname(source), path))
        if target.startswith(".."):
            raise BuildError(f"{source}: link leaves the repository: {url}")
        if target == "README.md":
            if not frag:
                return ("home", "")
            if frag not in self.readme_anchors:
                raise BuildError(f"{source}: README anchor not found: #{frag}")
            section, anchor = self.readme_anchors[frag]
            if section in SKIPPED_SECTIONS:
                return ("home", "")
            return ("page", self.readme_section[section], anchor or "")
        if target in self.by_source:
            page = self.by_source[target]
            if frag and frag not in page.anchors:
                raise BuildError(f"{source}: anchor not found in {target}: #{frag}")
            return ("page", page, "" if frag == page.h1_id else frag)
        kind = self.tree.get(target.rstrip("/"))
        if kind not in ("blob", "tree"):
            raise BuildError(f"{source}: link to a path missing at HEAD: {url}")
        return ("repo", f"{GH_URL}/{kind}/{BRANCH}/{target}" + (f"#{frag}" if frag else ""))


def page_markdown(page, fmt):
    """Page body as markdown with links formatted by fmt(url) and list fixes applied."""
    segs = map_text(page.segments, lambda ls: unescape_table_pipes(fix_lists(rewrite_links(ls, fmt))))
    return segs


def source_url(page):
    if page.source == "README.md":
        return f"{GH_URL}/blob/{BRANCH}/README.md#{page.h1_id}"
    return f"{GH_URL}/blob/{BRANCH}/{page.source}"
