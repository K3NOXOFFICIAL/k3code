"""Check every link and asset reference in the built site.

Usage: python tools/check_links.py <site dir>

Rules:
- every href/src/srcset in every .html file, and every url() in CSS (files, <style>, style=""),
  resolves to a file inside the site dir, and a #fragment to an id in that file;
- an external http(s) URL is allowed only as the href of an <a> element; no remote script, style
  sheet, image, font, frame or other subresource anywhere;
- no root-absolute paths ("/x"): links must be relative so the site works under a sub-path;
- wiki-md: every [text](Page-Name) link names a page that exists in wiki-md.
Prints "LINKS OK" and exits 0, or lists the problems and exits 1.
"""
import os
import re
import sys
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

URL_ATTRS = {"href", "src", "srcset", "poster", "data", "action", "formaction", "background"}
CSS_URL = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)")
CSS_IMPORT = re.compile(r"@import\s+(?:url\()?\s*['\"]?([^'\")\s;]+)")


class Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.ids, self.refs, self.styles = set(), [], []
        self._in_style = False

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if value is None:
                continue
            if name in ("id", "name") and (name == "id" or tag == "a"):
                self.ids.add(value)
            if name == "style":
                self.styles.append(value)
            if name in URL_ATTRS:
                urls = [p.strip().split()[0] for p in value.split(",") if p.strip()] if name == "srcset" else [value]
                self.refs += [(tag, name, u) for u in urls]
        self._in_style = tag == "style"

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag == "style":
            self._in_style = False

    def handle_data(self, data):
        if self._in_style:
            self.styles.append(data)


def parse(path):
    page = Page()
    with open(path, encoding="utf-8") as fh:
        page.feed(fh.read())
    return page


def is_external(url):
    return bool(re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", url)) or url.startswith("//")


def check_target(site, here, url, ids_of, problems, where):
    parts = urlsplit(url)
    if parts.path.startswith("/"):
        problems.append(f"{where}: root-absolute path {url}")
        return
    if not parts.path:
        target = here
    else:
        target = os.path.normpath(os.path.join(os.path.dirname(here), unquote(parts.path)))
        if url.split("#")[0].split("?")[0].endswith("/") or os.path.isdir(target):
            target = os.path.join(target, "index.html")
    if os.path.commonpath([site, target]) != site:
        problems.append(f"{where}: {url} leaves the site")
        return
    if not os.path.isfile(target):
        problems.append(f"{where}: {url} -> missing file {os.path.relpath(target, site)}")
        return
    frag = unquote(parts.fragment)
    if frag and target.endswith(".html") and frag not in ids_of(target):
        problems.append(f"{where}: {url} -> no id '{frag}' in {os.path.relpath(target, site)}")


def check_css(site, path, text, problems, where):
    for _, url in CSS_URL.findall(text):
        if url.startswith("data:"):
            continue
        if is_external(url):
            problems.append(f"{where}: remote url() {url}")
        else:
            check_target(site, path, url, lambda p: set(), problems, where)
    for url in CSS_IMPORT.findall(text):
        if is_external(url):
            problems.append(f"{where}: remote @import {url}")


def check_wiki(site, problems):
    wiki = os.path.join(site, "wiki-md")
    if not os.path.isdir(wiki):
        return 0
    names = {f[:-3] for f in os.listdir(wiki) if f.endswith(".md")}
    count = 0
    for name in sorted(names):
        with open(os.path.join(wiki, f"{name}.md"), encoding="utf-8") as fh:
            text = fh.read()
        text = re.sub(r"^```.*?^```", "", text, flags=re.S | re.M)
        text = re.sub(r"`[^`\n]*`", "", text)
        for url in re.findall(r"\]\(([^()\s]+)\)", text):
            count += 1
            if is_external(url) or url.startswith("#"):
                continue
            if url.split("#")[0] not in names:
                problems.append(f"wiki-md/{name}.md: link to missing wiki page {url}")
    return count


def main():
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    site = os.path.abspath(sys.argv[1])
    cache, problems, checked = {}, [], 0

    def ids_of(path):
        if path not in cache:
            cache[path] = parse(path).ids
        return cache[path]

    for dirpath, dirnames, filenames in os.walk(site):
        dirnames[:] = sorted(d for d in dirnames if d != ".git")
        for fname in sorted(filenames):
            path = os.path.join(dirpath, fname)
            rel = os.path.relpath(path, site)
            if fname.endswith(".html"):
                page = parse(path)
                cache[path] = page.ids
                for tag, attr, url in page.refs:
                    checked += 1
                    where = f"{rel} <{tag} {attr}>"
                    if url.startswith("data:") and tag != "a":
                        continue
                    if is_external(url):
                        if tag != "a" or not re.match(r"^https://", url):
                            problems.append(f"{where}: external reference not allowed: {url}")
                        continue
                    check_target(site, path, url, ids_of, problems, where)
                for style in page.styles:
                    check_css(site, path, style, problems, f"{rel} <style>")
            elif fname.endswith(".css"):
                with open(path, encoding="utf-8") as fh:
                    check_css(site, path, fh.read(), problems, rel)
    checked += check_wiki(site, problems)
    if problems:
        print("\n".join(problems))
        print(f"LINKS FAILED: {len(problems)} problem(s) in {checked} references")
        return 1
    print(f"LINKS OK ({checked} references)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
