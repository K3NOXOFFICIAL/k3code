"""Check that every fenced code block of the included docs appears verbatim in the output.

Usage: python tools/check_fidelity.py --src <clone of Main> --out <site dir>

Each site page declares its source on <article data-source="..."> (README sections as
"README.md|<heading>"), and each wiki page in a "<!-- Source: ... -->" comment. For every
fenced block in a source doc this checks:
- HTML: the text content of one <pre> on the matching page equals the block body exactly;
- wiki: the block, fence lines included, is a byte-identical substring of the matching wiki page.
Inline code spans get the same two checks: the span as GFM shows it (a backslash before a pipe
dropped in table rows) is the text of one inline <code> on the page, and the raw span is in the wiki.
It also checks that every README '## ' section (except Contents) and every included doc has a
page on the site and in the wiki. Prints "CODE OK n/n" and exits 0, or lists problems and exits 1.
"""
import argparse
import os
import re
import sys
from html.parser import HTMLParser

INCLUDED = ["README.md", "CONTRIBUTING.md", "SECURITY.md", "docs/tui-contract.md",
            "docs/RELEASING.md", "docs/UPSTREAM.md"]
SKIPPED_README_SECTIONS = {"Contents"}
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def fences(text):
    """Yield (heading-2 above it or None, raw block, body) for each fenced block."""
    lines = text.split("\n")
    section, i = None, 0
    while i < len(lines):
        m = FENCE.match(lines[i])
        if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
            mark = m.group(1)
            j = i + 1
            while j < len(lines) and not re.match(
                    r"^ {0,3}" + re.escape(mark[0]) + "{" + str(len(mark)) + r",}[ \t]*$", lines[j]):
                j += 1
            yield section, "\n".join(lines[i:j + 1]), "\n".join(lines[i + 1:j])
            i = j + 1
            continue
        h = re.match(r"^##[ \t]+(.*?)[ \t]*#*[ \t]*$", lines[i])
        if h:
            section = h.group(1)
        i += 1


SPAN = re.compile(r"(?<![`\\])(`+)(?!`)(.+?)(?<!`)\1(?!`)", re.S)


def spans(text):
    """Yield (heading-2 above it or None, raw span, text as GFM shows it) for each inline code span."""
    section, block, infence = None, [], None

    def flush():
        joined = "\n".join(block)
        table = bool(block) and block[0].lstrip().startswith("|")
        for m in SPAN.finditer(joined):
            shown = m.group(2).replace("\n", " ")
            if table:
                shown = shown.replace("\\|", "|")
            if len(shown) > 2 and shown[0] == " " and shown[-1] == " " and shown.strip():
                shown = shown[1:-1]
            yield section, m.group(0), shown
        block.clear()

    for line in text.split("\n") + [""]:
        m = FENCE.match(line)
        if infence:
            if re.match(r"^ {0,3}" + re.escape(infence[0]) + "{" + str(len(infence)) + r",}[ \t]*$", line):
                infence = None
            continue
        if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
            yield from flush()
            infence = m.group(1)
            continue
        h = re.match(r"^##[ \t]+(.*?)[ \t]*#*[ \t]*$", line)
        if not line.strip() or h or (block and line.lstrip().startswith("|") != block[0].lstrip().startswith("|")):
            yield from flush()
        if h:
            section = h.group(1)
        if line.strip():
            block.append(line)


def readme_sections(text):
    out, infence = [], False
    for line in text.split("\n"):
        if FENCE.match(line):
            infence = not infence
        elif not infence:
            h = re.match(r"^##[ \t]+(.*?)[ \t]*#*[ \t]*$", line)
            if h and h.group(1) not in SKIPPED_README_SECTIONS:
                out.append(h.group(1))
    return out


class PreText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.pres, self.codes, self.source, self._depth, self._code = [], [], None, 0, 0

    def handle_starttag(self, tag, attrs):
        if tag == "article":
            self.source = dict(attrs).get("data-source", self.source)
        if tag == "pre":
            self._depth += 1
            self.pres.append("")
        if tag == "code" and not self._depth:
            self._code += 1
            self.codes.append("")

    def handle_endtag(self, tag):
        if tag == "pre":
            self._depth -= 1
        if tag == "code" and self._code:
            self._code -= 1

    def handle_data(self, data):
        if self._depth:
            self.pres[-1] += data
        elif self._code:
            self.codes[-1] += data


def html_pages(out):
    pages = {}
    docs = os.path.join(out, "docs")
    for name in sorted(os.listdir(docs)):
        if name.endswith(".html"):
            parser = PreText()
            with open(os.path.join(docs, name), encoding="utf-8") as fh:
                parser.feed(fh.read())
            if parser.source:
                pages[parser.source] = (f"docs/{name}", [p[:-1] if p.endswith("\n") else p for p in parser.pres],
                                         [c.replace("\n", " ").strip() for c in parser.codes])
    return pages


def wiki_pages(out):
    pages = {}
    wiki = os.path.join(out, "wiki-md")
    for name in sorted(os.listdir(wiki)):
        with open(os.path.join(wiki, name), encoding="utf-8") as fh:
            text = fh.read()
        m = re.search(r"^<!-- Source: (.*?) -->$", text, re.M)
        if m:
            pages[m.group(1)] = (f"wiki-md/{name}", text)
    return pages


def main():
    ap = argparse.ArgumentParser(description="code block fidelity check")
    ap.add_argument("--src", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    site, wiki = html_pages(args.out), wiki_pages(args.out)
    problems, total, ok, span_total, span_ok = [], 0, 0, 0, 0
    for doc in INCLUDED:
        with open(os.path.join(args.src, doc), encoding="utf-8") as fh:
            text = fh.read()
        keys = [f"README.md|{s}" for s in readme_sections(text)] if doc == "README.md" else [doc]
        for key in keys:
            if key not in site:
                problems.append(f"no site page declares source {key}")
            if key not in wiki:
                problems.append(f"no wiki page declares source {key}")
        for section, raw, body in fences(text):
            if doc == "README.md" and section is None:
                continue  # README preamble has no code blocks; nothing to place
            key = f"README.md|{section}" if doc == "README.md" else doc
            total += 1
            good = True
            if key in site and body not in site[key][1]:
                problems.append(f"{doc} ({key}): block not verbatim in {site[key][0]}: {body[:60]!r}")
                good = False
            if key in wiki and raw not in wiki[key][1]:
                problems.append(f"{doc} ({key}): block not byte-identical in {wiki[key][0]}: {body[:60]!r}")
                good = False
            ok += good and key in site and key in wiki
        for section, raw, shown in spans(text):
            if doc == "README.md" and (section is None or section in SKIPPED_README_SECTIONS):
                continue  # the README preamble goes to the home page, Contents is not published
            key = f"README.md|{section}" if doc == "README.md" else doc
            span_total += 1
            good = True
            if key in site and shown.strip() not in site[key][2]:
                problems.append(f"{doc} ({key}): inline code not shown as GFM shows it in {site[key][0]}: {shown[:60]!r}")
                good = False
            if key in wiki and raw not in wiki[key][1]:
                problems.append(f"{doc} ({key}): inline code not byte-identical in {wiki[key][0]}: {raw[:60]!r}")
                good = False
            span_ok += good and key in site and key in wiki
    print(f"INLINE {'OK' if span_ok == span_total else 'FAILED'} {span_ok}/{span_total}")
    if problems or total == 0 or span_total == 0:
        print("\n".join(problems))
        print(f"CODE FAILED {ok}/{total}")
        return 1
    print(f"CODE OK {ok}/{total}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
