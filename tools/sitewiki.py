"""Wiki side of the site build: GitHub wiki markdown from the same pages and links."""
import re

from sitesrc import GH_URL, SITE_URL, join_segments, map_text, rewrite_links


def wiki_name(page):
    """GitHub wiki file stem: Title-Case-With-Hyphens; brand words (k3...) and acronyms keep their case."""
    words = re.sub(r"[^0-9A-Za-z]+", " ", page.nav).split()
    return "-".join(w if w.startswith("k3") or w.isupper() else w[:1].upper() + w[1:] for w in words)


def banner(meta, source_key=None):
    lines = [f"<!-- Mirrored from K3NOXOFFICIAL/k3code Main@{meta['sha']}. Edit the docs in the repo, not here. -->"]
    if source_key:
        lines.append(f"<!-- Source: {source_key} -->")
    return "\n".join(lines) + "\n"


def wiki_formatter(resolver, page):
    def fmt(url):
        kind, *rest = resolver.resolve(url, page.source)
        if kind in ("ext", "repo"):
            return rest[0]
        if kind == "home":
            return "Home"
        target, frag = rest
        if target is page:
            return f"#{frag}" if frag else wiki_name(page)
        return wiki_name(target) + (f"#{frag}" if frag else "")
    return fmt


def page_markdown(page, resolver, meta):
    segs = map_text(page.segments, lambda ls: rewrite_links(ls, wiki_formatter(resolver, page)))
    body = join_segments(segs).strip("\n")
    title = "" if page.source == "README.md" else f"# {page.title}\n"
    return banner(meta, page.key) + "\n" + title + body + "\n"


def index_lines(groups):
    out = []
    for label, pages in groups:
        out.append(f"**{label}**")
        out.append("")
        out.extend(f"- [{p.nav}]({wiki_name(p)})" for p in pages)
        out.append("")
    return out


def write_wiki(write, pages, groups, resolver, meta, tagline_md):
    names = {}
    for page in pages:
        name = wiki_name(page)
        if name in names or name in ("Home", "_Sidebar", "_Footer"):
            raise ValueError(f"wiki page name clash: {name}")
        names[name] = page
        write(f"wiki-md/{name}.md", page_markdown(page, resolver, meta))
    home = [banner(meta), "# k3code", "", tagline_md, "",
            f"Documentation site: {SITE_URL}", "", *index_lines(groups)]
    write("wiki-md/Home.md", "\n".join(home).rstrip("\n") + "\n")
    sidebar = [banner(meta), "[Home](Home)", "", *index_lines(groups)]
    write("wiki-md/_Sidebar.md", "\n".join(sidebar).rstrip("\n") + "\n")
    foot = [banner(meta),
            f"Mirrored from [K3NOXOFFICIAL/k3code]({GH_URL}) Main @ `{meta['sha']}`. "
            f"Edit the docs in the repository, not here. Site: {SITE_URL}"]
    write("wiki-md/_Footer.md", "\n".join(foot) + "\n")
    return sorted(names)
