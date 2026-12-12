# Site tools

This folder builds the k3code documentation site (the `gh-pages` root) and the wiki mirror in
`wiki-md/`. The pages are generated from the docs in the repository, so do not edit the HTML or
the wiki pages by hand: edit the docs on `Main` and run the build again.

## Regenerate

From the site root (this folder's parent), with a clone of `Main` somewhere:

```sh
uv run --with markdown --with pygments python tools/build_site.py --src <clone of Main> --out .
```

The build is deterministic: the same commit gives byte-identical files. It fails when a doc links
to a path that does not exist at that commit.

What it reads: `README.md` (split at its `## ` headings), `CONTRIBUTING.md`, `SECURITY.md`,
`docs/tui-contract.md`, `docs/RELEASING.md`, `docs/UPSTREAM.md`, `VERSION` and `LICENSE`.
Links to any other repository path go to the file on GitHub.

What it writes: `index.html`, `docs/*.html`, `404.html`, `sitemap.xml`, `robots.txt`, `.nojekyll`,
`assets/code.css`, `assets/search-index.json` and `wiki-md/*.md`. Files in `docs/` and `wiki-md/`
that a run does not write are removed. `assets/site.css`, `assets/site.js` and
`assets/favicon.svg` are hand-written; the build only reads them.

The page order and the sidebar groups are the `GROUPS` list in `sitesrc.py`.

## Checks

```sh
python tools/check_links.py .
uv run --with markdown python tools/check_fidelity.py --src <clone of Main> --out .
```

`check_links.py` prints `LINKS OK` when every link and asset resolves inside the site and nothing
loads from another host. `check_fidelity.py` prints `CODE OK n/n` when every code block of the
source docs appears verbatim on its site page and byte-identical on its wiki page. It also prints
`INLINE OK n/n` when every inline code span shows on the site as GitHub shows it and is
byte-identical on the wiki page.

## Wiki

Copy `wiki-md/*.md` into a clone of the repository's wiki and push it. Every page starts with a
comment that names the commit it was mirrored from.
