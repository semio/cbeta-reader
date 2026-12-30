# CBETA Reader

A minimal CBETA reader for Linux (CBreader doesn't support Linux).

## Requirements

- Customizable fonts/backgrounds (dark mode, sepia, font size, font family)
- Browsable index of the full bookcase and per-book table of contents
- Nice, clean reading experience for classical Chinese Buddhist texts

## Development Environment

Use the project venv (`.venv/bin/python3`) or activate it before running Python scripts.

## Code Formatting

After editing code, format with the appropriate tool:
- Python: `ruff check --fix && ruff format`
- JS/CSS: `prettier --write <files>`
- Jinja2 templates: `djlint --reformat <files>`

## Architecture

- Core Python library (no UI dependencies) for XML parsing, catalog, navigation
- Thin frontend adapters (Flask first, then optionally PyQt6 or others)

## CBETA Data

**Path:** `./data/Bookcase/CBETA` (relative to project root)

**Structure:**
- `simple_nav.xhtml` / `advance_nav.xhtml` / `bulei_nav.xhtml` — catalog navigation files
- `catalog.txt` — CSV-like: collection, category, volume, text_no, juan_count, title, author
- `XML/{collection}/{volume}/{volume}n{text_no}_{juan}.xml` — TEI XML P5 files
  - e.g., `XML/T/T01/T01n0001_001.xml` = Taishō vol.1, text 1, fascicle 1
  - 26 collections: A, B, C, CC, D, F, G, GA, GB, I, J, K, L, LC, M, N, P, S, T, TX, U, X, Y, YP, ZS, ZW
- TEI XML contains: teiHeader (metadata, char declarations), body with milestones, lb, notes, app/lem/rdg (critical apparatus), cb:mulu (table of contents entries), paragraphs
- Special characters defined in `<charDecl>` with Unicode mappings and PUA fallbacks
- `gaiji-CB/` and `font/` directories contain custom character images/fonts

## Web Fonts

Self-hosted webfonts live in `static/fonts/<name>/` and are mapped in `WEB_FONT_CSS` (`static/base.js`); the CSS is loaded lazily when the reader selects that family. Each font is one CSS file plus hundreds of small `woff2` subsets (unicode-range split), so a page only downloads the glyphs it uses. `Jigmo` is always loaded as the fallback for gaiji/rare characters.

- `lxgw-wenkai/` — 霞鶩文楷, built from `LXGWWenKai-Regular.ttf` **v1.530** (cn-font-split). Use the full SC+TC variant, not `LXGWWenKaiTC-*.ttf`: the TC-only build lacks ~1,000 characters that occur in the canon (虗, 嚩, 惒 …), which would fall back to Jigmo.
- `jigmo/` — fallback font, also cn-font-split.
- `noto-serif-tc/`, `noto-sans-tc/` — generated with fontsource, not cn-font-split.

Regenerating a cn-font-split font:

```bash
npx cn-font-split run -i /path/to/Font.ttf -o /tmp/out --css.fontFamily "LXGW WenKai"
rm -f static/fonts/lxgw-wenkai/*.woff2
cp /tmp/out/*.woff2 static/fonts/lxgw-wenkai/
sed 's|url("\./|url("/static/fonts/lxgw-wenkai/|g' /tmp/out/result.css \
  > static/fonts/lxgw-wenkai/lxgw-wenkai.css
```

cn-font-split emits relative `url("./…")` paths, so the `sed` rewrites them to the absolute paths the site serves. `make static` (or `make build`) then syncs `static/` into `dist/`.

**Check vertical metrics after regenerating** (needs `fonttools` + `brotli`): `vhea.ascent/descent` should be about ±UPM/2 (500/−500 for UPM 1000). The older "LXGW WenKai Screen" v1.501 build had inflated metrics (5085/−3090 at UPM 2048), making character boxes 4× too tall in 直排 (vertical-rl) mode; all 301 subsets had to be binary-patched. LXGW WenKai v1.530 is correct out of the box, but re-check if the source font changes.

Renaming a font family also means updating the `<option>` and `WEB_FONT_CSS` in `static/base.js`, plus a `localStorage` migration for readers who saved the old preset (see the "LXGW WenKai Screen" → "LXGW WenKai" migration).

## Ebooks (EPUB / AZW3)

`cbeta_reader/ebook.py` builds one EPUB 3 per text: one XHTML per juan, `nav.xhtml` (EPUB 3 nav) plus an NCX fallback, inline notes as real footnotes (`noteref` → `aside`), and the same mulu anchors and TOC nesting as the site. AZW3 is optional and goes through calibre.

```bash
uv run python -m cbeta_reader.ebook T10n0293            # EPUB -> build/epub/T/T10n0293.epub
uv run python -m cbeta_reader.ebook T10n0293 --azw3    # EPUB + AZW3
uv run python -m cbeta_reader.ebook --collections T X  # whole collections
make epub COLLECTIONS="T X"                            # same, via make
```

Flags: `--vertical` (Kobo / Apple Books; Kindle ignores `writing-mode`), `--azw3`, `-o/--output`, `-j/--jobs`.

### Fonts

A book's fonts are sliced down to the glyphs it actually uses (~0.35 KB per unique character) and embedded as one face per family — woff2 in the EPUB, TTF in the AZW3, since calibre's MOBI writer ignores woff2. The full fonts come from the system via fontconfig (`fc-match`), so *they have to be installed*; the cn-font-split subsets in `static/fonts/` are only a fallback.

- **Body — LXGW WenKai Medium**, queried as `LXGW WenKai:style=Medium` (full SC+TC v1.530, e.g. `~/.local/share/fonts/lxgw-wenkai/`). Medium, not Regular: Kindle won't adjust the weight of an embedded font and Regular reads too thin. Change the query in `_FONT_SOURCES` to `style=Regular` to switch.
- **Gaiji — Jigmo, or FSung-全宋體**: whichever is installed, `Jigmo:style=Regular` or FSung's `FSung-2` (extensions past the BMP) plus `FSung-p` (the rest). Anything neither source covers is reported as uncovered rather than dropped.

The slicing runs in `calibre-debug`, which ships the fontTools/brotli that calibre carries (`sudo dnf install calibre`). Without calibre the fonts can't be merged: the EPUB falls back to the Jigmo `unicode-range` subsets in `static/fonts/jigmo/` (larger, and unreliable on Kindle) and the AZW3 is skipped.

Rare characters are wrapped in `<span class="gaiji">` and switched by `span.gaiji { font-family: "CBETA Gaiji" }` instead of `unicode-range`, which Kindle handles unreliably.

## XML Parsing: Known Hurdles & Solutions

Issues encountered and resolved while building the TEI XML parser:

1. **Gaiji (外字) character resolution** — CBETA uses Private Use Area (PUA) codepoints for rare characters. The `<charDecl>` section in each file maps these to Unicode via `<mapping type="unicode">`, but some chars lack a Unicode mapping entirely. Solution: build a char map from `<charDecl>`, preferring Unicode mappings, then falling back to the `<charDecl>` composition/description text for rare chars with no Unicode equivalent.

2. **cb:mulu (目次) anchor placement** — `<cb:mulu>` elements define TOC entries but are not always followed by a `<head>` element. Initially we only emitted anchor spans when the next sibling was `<head>`, which broke ~6,900 TOC links in the T collection alone. Fix: also emit anchors when mulu is followed by `<p>`, `<lg>`, `<l>`, or other block elements. Additionally, when a mulu is followed by a `<cb:div>` containing another nested mulu (e.g. 1節→1項 in T30n1579), the outer mulu's pending anchor was overwritten and lost. Fix: emit any unconsumed pending anchor before setting a new one.

3. **Inline notes vs commentary paragraphs** — `<note place="inline">` inside `<p>` can be either a small annotation within running text or the entire content of a commentary paragraph (`<p cb:place="inline">`). Naively styling all paragraphs containing inline notes as commentary broke texts like X02n0193 where the note is just a small part of a regular paragraph. Fix: only apply the commentary/note style when the `<note>` is the first real child with no preceding text content.

4. **Redundant structural elements** — `<cb:jhead>`, `<cb:jfoot>`, and `<cb:juan>` are structural markers that duplicate information already captured elsewhere (juan number, headers). Rendering them produced duplicate headings. Fix: skip these elements entirely during body traversal.

5. **Bilingual annotations (cb:tt)** — Some texts contain `<cb:tt>` elements with parallel Chinese and Pali/Sanskrit text. Rendering both clutters the reading experience. Fix: filter to show only the Chinese text child, hiding the foreign-language parallel.

6. **Critical apparatus (app/lem/rdg)** — Textual variants are encoded as `<app><lem>…</lem><rdg>…</rdg></app>`. The reader renders only the lemma (main reading) and ignores variant readings to keep the text clean.

7. **List/item elements** — Some texts use `<list>` and `<item>` for structured content. These needed explicit handling to render as proper paragraphs with their HTML content preserved, rather than being silently dropped.

8. **Page-break anchors for reading position** — Pixel-based scroll positions broke across font size or window changes. Fix: emit `<pb>` milestone elements as named anchor spans in the HTML output, then track reading position and bookmarks by the nearest pb/mulu anchor ID instead of scroll offset.
