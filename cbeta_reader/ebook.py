"""Build EPUB 3 ebooks from CBETA TEI XML.

One EPUB per text, one XHTML per juan. The body markup, mulu anchors and
gaiji resolution all come from parser.py, so an ebook reads the same as the
site. Differences from the web output:

- inline notes become real EPUB footnotes (noteref -> aside), instead of
  parenthesised text
- fonts are sliced per book: LXGW WenKai Medium for the body, Jigmo for the
  rare characters it lacks, as TTF for AZW3 and woff2 for EPUB
- no writing-mode by default: Kindle ignores vertical-rl, so horizontal is
  the default and --vertical is opt-in for Kobo/Apple Books

Usage:
    uv run python -m cbeta_reader.ebook T10n0293
    uv run python -m cbeta_reader.ebook --collections T X TX -o build/epub
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import tempfile
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from multiprocessing import Pool, cpu_count
from pathlib import Path

from .app import CBETA_PATH, catalog
from .parser import parse_xml
from .toc import TocEntry, build_toc

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FONTS_DIR = PROJECT_ROOT / "static" / "fonts"
JIGMO_CSS = FONTS_DIR / "jigmo" / "jigmo.css"
LANGUAGE = "zh-Hant"
WENKAI_FAMILY = "CBETA WenKai"
GAIJI_FAMILY = "CBETA Gaiji"


# --- Jigmo font subsets -----------------------------------------------------


@dataclass(frozen=True)
class FontFace:
    file: str
    unicode_range: str
    lo: int
    hi: int


@lru_cache(maxsize=1)
def _jigmo_faces() -> tuple[FontFace, ...]:
    """Parse jigmo.css into the (file, unicode-range) pairs of its subsets.

    cn-font-split emits one @font-face per subset, each holding a single
    unicode-range, so a codepoint maps to at most one file.
    """
    css = JIGMO_CSS.read_text(encoding="utf-8")
    faces: list[FontFace] = []
    for block in re.findall(r"@font-face\{([^}]*)\}", css):
        url_match = re.search(r'url\("?([^")]+)"?\)', block)
        range_match = re.search(r"unicode-range:([^;]+)", block)
        if not url_match or not range_match:
            continue
        value = range_match.group(1).strip()
        bounds = re.fullmatch(r"U\+([0-9A-Fa-f]+)-([0-9A-Fa-f]+)", value)
        if not bounds:
            continue
        faces.append(
            FontFace(
                file=Path(url_match.group(1)).name,
                unicode_range=value,
                lo=int(bounds.group(1), 16),
                hi=int(bounds.group(2), 16),
            )
        )
    return tuple(faces)


def _needs_font(cp: int) -> bool:
    """Codepoints stock device fonts don't carry: Ext A, compatibility, Ext B+."""
    return 0x3400 <= cp <= 0x4DBF or 0xF900 <= cp <= 0xFAFF or cp >= 0x20000


def _select_faces(chars: set[str]) -> list[FontFace]:
    """The Jigmo subsets covering the rare characters used by one book."""
    needed: dict[str, FontFace] = {}
    for ch in chars:
        cp = ord(ch)
        if not _needs_font(cp):
            continue
        for face in _jigmo_faces():
            if face.lo <= cp <= face.hi:
                needed.setdefault(face.file, face)
                break
    return [needed[name] for name in sorted(needed)]


def _font_css(faces: list[FontFace]) -> str:
    return "".join(
        f'@font-face{{font-family:"{GAIJI_FAMILY}";'
        f'src:url("fonts/{face.file}") format("woff2");'
        f"font-weight:400;font-style:normal;unicode-range:{face.unicode_range};}}\n"
        for face in faces
    )


# --- body post-processing ---------------------------------------------------


_ID_BAD = re.compile(r"[^\w.-]+")
_NOTE_SPAN = re.compile(r'<span class="inline-note">（([^<]*)）</span>')


def _epub_id(anchor: str) -> str:
    """Make an anchor usable as an XML id.

    mulu anchors are `mulu-<text>`, and Chinese is legal in an NCName, so only
    punctuation and a leading digit need fixing.
    """
    clean = _ID_BAD.sub("_", anchor)
    if not clean or not (clean[0].isalpha() or clean[0] == "_"):
        clean = f"id-{clean}"
    return clean


def _anchor_map(parsed_mulu: list[dict]) -> dict[str, str]:
    """Map raw parser anchors to unique XML ids for one juan."""
    mapping: dict[str, str] = {}
    counts: dict[str, int] = {}
    for entry in parsed_mulu:
        anchor = str(entry["anchor"])
        base = _epub_id(anchor)
        counts[base] = counts.get(base, 0) + 1
        mapping[anchor] = base if counts[base] == 1 else f"{base}-{counts[base]}"
    return mapping


def _apply_anchor_map(html: str, mapping: dict[str, str]) -> str:
    for raw, epub_id in mapping.items():
        if raw != epub_id:
            html = html.replace(f'id="{raw}"', f'id="{epub_id}"')
    return html


def _convert_notes(html: str) -> tuple[str, list[str]]:
    """Turn inline notes into noterefs; return the html and the note texts."""
    notes: list[str] = []

    def replace(match: re.Match[str]) -> str:
        notes.append(match.group(1))
        n = len(notes)
        return f'<a class="noteref" epub:type="noteref" href="#fn{n}" id="fnref{n}">[{n}]</a>'

    html = _NOTE_SPAN.sub(replace, html)
    # Commentary paragraphs are body text set apart, not annotations.
    html = html.replace('<p class="inline-note">', '<p class="commentary">')
    return html, notes


def _footnotes(notes: list[str]) -> str:
    return "".join(
        f'<aside class="footnote" epub:type="footnote" id="fn{n}"><p>（{text}）</p></aside>\n'
        for n, text in enumerate(notes, start=1)
    )


_RARE_CHAR = r"[\U00020000-\U0010FFFF\u3400-\u4DBF\uF900-\uFAFF]"
_RARE_RUN = re.compile(f"{_RARE_CHAR}+")
_TAG_SPLIT = re.compile(r"(<[^>]*>)")


def _wrap_bare_rare(html: str) -> str:
    """Wrap rare characters left bare by the parser in a gaiji span.

    The parser already wraps a gaiji whose entry carries a composition string;
    the rest are emitted as plain text. Kindle switches fonts per element (it
    mishandles unicode-range), and the body font may lack the glyph, so every
    rare character needs an element the stylesheet can target.
    """
    parts = _TAG_SPLIT.split(html)
    in_gaiji = False
    for index, part in enumerate(parts):
        if part.startswith("<"):
            if part.startswith('<span class="gaiji"'):
                in_gaiji = True
            elif part == "</span>" and in_gaiji:
                in_gaiji = False
        elif not in_gaiji and _RARE_RUN.search(part):
            parts[index] = _RARE_RUN.sub(
                lambda m: f'<span class="gaiji">{m.group(0)}</span>', part
            )
    return "".join(parts)


# --- book assembly ----------------------------------------------------------


@dataclass
class JuanPage:
    juan: int
    body: str
    anchor_map: dict[str, str] = field(default_factory=dict)

    @property
    def href(self) -> str:
        return f"text/juan-{self.juan:03d}.xhtml"


@dataclass
class Book:
    text_id: str
    title: str
    author: str
    doc_number: str
    pages: list[JuanPage]
    toc: list[TocEntry]

    @property
    def uid(self) -> str:
        return f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, f'cbeta-reader:{self.text_id}')}"


def _juan_number(juan_file: Path) -> int:
    match = re.search(r"_(\d+)$", juan_file.stem)
    return int(match.group(1)) if match else 1


def _juan_files(text_id: str) -> list[Path]:
    """All juan files of a text, e.g. 'T10n0293' -> XML/T/T10/T10n0293_*.xml."""
    match = re.match(r"([A-Z]+)(\d+)n(.+)$", text_id)
    if not match:
        raise ValueError(f"not a text id: {text_id}")
    collection, volume, text_no = match.groups()
    volume_dir = f"{collection}{volume}"
    xml_dir = CBETA_PATH / "XML" / collection / volume_dir
    return sorted(xml_dir.glob(f"{volume_dir}n{text_no}_*.xml"), key=_juan_number)


def _book_metadata(text_id: str, first_parsed) -> tuple[str, str, str]:
    """(title, author, doc_number), falling back to catalog.txt."""
    # catalog.txt keys are collection + text number, e.g. 'T0293'.
    key = re.sub(r"^([A-Z]+)\d+n", r"\1", text_id)
    entry = catalog.get_entry(key)
    title = first_parsed.title or (entry.title if entry else text_id)
    author = first_parsed.author or (entry.author if entry else "")
    return title, author, first_parsed.doc_number


def build_book(text_id: str) -> Book:
    """Parse every juan of a text and assemble its EPUB contents."""
    files = _juan_files(text_id)
    if not files:
        raise FileNotFoundError(f"no XML files for {text_id}")

    pages: list[JuanPage] = []
    first_parsed = None
    for juan_file in files:
        parsed = parse_xml(juan_file)
        if first_parsed is None:
            first_parsed = parsed
        mapping = _anchor_map(parsed.mulu)
        body = _apply_anchor_map(parsed.body_html, mapping)
        body, notes = _convert_notes(body)
        pages.append(
            JuanPage(
                juan=_juan_number(juan_file),
                body=_wrap_bare_rare(body + _footnotes(notes)),
                anchor_map=mapping,
            )
        )

    assert first_parsed is not None
    title, author, doc_number = _book_metadata(text_id, first_parsed)
    href = files[0].relative_to(CBETA_PATH).as_posix()
    return Book(
        text_id=text_id,
        title=title,
        author=author,
        doc_number=doc_number,
        pages=pages,
        toc=build_toc(CBETA_PATH, href),
    )


# --- XHTML / OPF / NCX ------------------------------------------------------


def _esc(text: str) -> str:
    return (
        text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    )


def _juan_xhtml(book: Book, page: JuanPage) -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<!DOCTYPE html>\n"
        '<html xmlns="http://www.w3.org/1999/xhtml" '
        'xmlns:epub="http://www.idpf.org/2007/ops" '
        f'xml:lang="{LANGUAGE}" lang="{LANGUAGE}">\n'
        "<head>\n"
        '  <meta charset="utf-8"/>\n'
        f"  <title>{_esc(book.title)} 卷{page.juan}</title>\n"
        '  <link rel="stylesheet" type="text/css" href="../style.css"/>\n'
        "</head>\n"
        "<body>\n"
        f"{page.body}"
        "</body>\n"
        "</html>\n"
    )


def _toc_target(entry: TocEntry, page_by_juan: dict[int, JuanPage]) -> str:
    """Link target for a TOC entry; "" for entries that carry no label of its own.

    An inherited entry is the enclosing section, repeated by CBETA at the top
    of the juan it continues into. It has no anchor of its own here, so it is
    rendered as a plain label in the nav (its children keep their depth) and
    flattened away in the NCX, which cannot express a label without a target.
    """
    if entry.inherited:
        return ""
    page = page_by_juan.get(entry.juan)
    if page is None:
        return ""
    epub_id = page.anchor_map.get(entry.anchor, "") if entry.anchor else ""
    return f"{page.href}#{epub_id}" if epub_id else page.href


def _nav_items(entries: list[TocEntry], page_by_juan: dict[int, JuanPage]) -> str:
    parts: list[str] = []
    for entry in entries:
        target = _toc_target(entry, page_by_juan)
        label = _esc(entry.text)
        link = f'<a href="{target}">{label}</a>' if target else f"<span>{label}</span>"
        children = _nav_items(entry.children, page_by_juan) if entry.children else ""
        parts.append(f"<li>{link}{children}</li>\n")
    return f"<ol>\n{''.join(parts)}</ol>\n"


def _nav_xhtml(book: Book) -> str:
    page_by_juan = {page.juan: page for page in book.pages}
    entries = book.toc or [
        TocEntry(level=0, text=f"卷{p.juan}", type="卷", juan=p.juan, is_juan=True)
        for p in book.pages
    ]
    first = book.pages[0].href
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<!DOCTYPE html>\n"
        '<html xmlns="http://www.w3.org/1999/xhtml" '
        'xmlns:epub="http://www.idpf.org/2007/ops" '
        f'xml:lang="{LANGUAGE}" lang="{LANGUAGE}">\n'
        "<head>\n"
        '  <meta charset="utf-8"/>\n'
        f"  <title>目錄 — {_esc(book.title)}</title>\n"
        '  <link rel="stylesheet" type="text/css" href="style.css"/>\n'
        "</head>\n"
        "<body>\n"
        '  <nav epub:type="toc" id="toc">\n'
        f"    <h1>{_esc(book.title)}</h1>\n"
        f"{_nav_items(entries, page_by_juan)}"
        "  </nav>\n"
        '  <nav epub:type="landmarks" hidden="hidden">\n'
        "    <ol>\n"
        f'      <li><a epub:type="bodymatter" href="{first}">正文</a></li>\n'
        "    </ol>\n"
        "  </nav>\n"
        "</body>\n"
        "</html>\n"
    )


def _ncx_points(
    entries: list[TocEntry],
    page_by_juan: dict[int, JuanPage],
    state: dict[str, int],
    level: int = 0,
) -> str:
    """Render navPoints; `state` carries the running playOrder and max depth."""
    parts: list[str] = []
    for entry in entries:
        target = _toc_target(entry, page_by_juan)
        if not target:
            # Inherited wrapper with no text of its own on this page: keep its
            # children at their original depth without inventing a navPoint.
            parts.append(_ncx_points(entry.children, page_by_juan, state, level))
            continue
        state["order"] += 1
        order = state["order"]
        state["depth"] = max(state["depth"], level + 1)
        children = _ncx_points(entry.children, page_by_juan, state, level + 1)
        parts.append(
            f'<navPoint id="navpoint-{order}" playOrder="{order}">'
            f"<navLabel><text>{_esc(entry.text)}</text></navLabel>"
            f'<content src="{target}"/>'
            f"{children}</navPoint>\n"
        )
    return "".join(parts)


def _toc_ncx(book: Book) -> str:
    page_by_juan = {page.juan: page for page in book.pages}
    entries = book.toc or [
        TocEntry(level=0, text=f"卷{p.juan}", type="卷", juan=p.juan, is_juan=True)
        for p in book.pages
    ]
    state = {"order": 0, "depth": 0}
    points = _ncx_points(entries, page_by_juan, state)
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
        "<head>\n"
        f'  <meta name="dtb:uid" content="{book.uid}"/>\n'
        f'  <meta name="dtb:depth" content="{max(state["depth"], 1)}"/>\n'
        '  <meta name="dtb:totalPageCount" content="0"/>\n'
        '  <meta name="dtb:maxPageNumber" content="0"/>\n'
        "</head>\n"
        f"<docTitle><text>{_esc(book.title)}</text></docTitle>\n"
        "<navMap>\n"
        f"{points}"
        "</navMap>\n"
        "</ncx>\n"
    )


def _content_opf(book: Book, font_items: list[str], vertical: bool) -> str:
    modified = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    manifest = [
        (
            '    <item id="nav" href="nav.xhtml" '
            'media-type="application/xhtml+xml" properties="nav"/>'
        ),
        '    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        '    <item id="css" href="style.css" media-type="text/css"/>',
    ]
    manifest.extend(font_items)
    for page in book.pages:
        manifest.append(
            f'    <item id="juan-{page.juan:03d}" href="{page.href}" '
            'media-type="application/xhtml+xml"/>'
        )
    spine = [f'    <itemref idref="juan-{page.juan:03d}"/>' for page in book.pages]
    progression = ' page-progression-direction="rtl"' if vertical else ""
    creator = f"    <dc:creator>{_esc(book.author)}</dc:creator>\n" if book.author else ""
    source = " ".join(part for part in ("CBETA", book.text_id, book.doc_number) if part)
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" '
        f'unique-identifier="pub-id" xml:lang="{LANGUAGE}">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
        f'    <dc:identifier id="pub-id">{book.uid}</dc:identifier>\n'
        f"    <dc:title>{_esc(book.title)}</dc:title>\n"
        f"{creator}"
        f"    <dc:language>{LANGUAGE}</dc:language>\n"
        f"    <dc:source>{_esc(source)}</dc:source>\n"
        f'    <meta property="dcterms:modified">{modified}</meta>\n'
        "  </metadata>\n"
        "  <manifest>\n" + "\n".join(manifest) + "\n  </manifest>\n"
        f'  <spine toc="ncx"{progression}>\n' + "\n".join(spine) + "\n  </spine>\n"
        "</package>\n"
    )


CONTAINER_XML = """\
<?xml version="1.0" encoding="utf-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""

BASE_CSS = """\
html { margin: 0; padding: 0; }
body {
  font-family: __BODY_FONT__;
  line-height: 1.75;
  margin: 0 1em;
  text-align: justify;
}
h2.juan {
  font-size: 1.1em;
  font-weight: normal;
  text-align: center;
  margin: 1.5em 0 1em;
}
h3 { font-size: 1.05em; font-weight: bold; margin: 1.2em 0 0.6em; }
p.body-text { text-indent: 2em; margin: 0; }
p.byline { text-align: right; margin: 0.5em 0; color: #555; }
p.verse-line { text-indent: 0; margin: 0; text-align: center; }
p.commentary { font-size: 0.9em; color: #444; text-indent: 0; margin: 0.5em 0; }
span.gaiji { font-family: __GAIJI_FONT__; }
a.noteref { font-size: 0.75em; vertical-align: super; text-decoration: none; }
nav li > span { color: #777; }
aside.footnote { font-size: 0.85em; color: #444; margin: 0.5em 0; }
aside.footnote p { text-indent: 0; margin: 0; }
"""

VERTICAL_CSS = """\
html {
  writing-mode: vertical-rl;
  -epub-writing-mode: vertical-rl;
}
p.body-text { text-align: left; }
p.verse-line { text-align: left; }
"""


def _style_css(assets: FontAssets, vertical: bool) -> str:
    css = assets.font_css + BASE_CSS.replace("__BODY_FONT__", assets.body_font).replace(
        "__GAIJI_FONT__", assets.gaiji_font
    )
    if vertical:
        css += VERTICAL_CSS
    return css


# --- zip --------------------------------------------------------------------


def _zip_info(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o644 << 16
    return info


@dataclass
class FontAssets:
    """Everything the stylesheet, manifest and zip need to carry the fonts."""

    font_css: str
    manifest: list[str]
    files: dict[str, bytes]
    body_font: str
    gaiji_font: str


def _book_chars(book: Book) -> set[str]:
    """The non-ASCII characters the book renders, for font subsetting."""
    chars: set[str] = set("目錄正文卷")
    for page in book.pages:
        chars.update(page.body)
    for entry in _walk_toc(book.toc):
        chars.update(entry.text)
    chars.update(book.title)
    chars.update(book.author)
    return {char for char in chars if ord(char) > 0x7F}


def _write_book_epub(book: Book, out_path: Path, vertical: bool, assets: FontAssets) -> Path:
    files: dict[str, str] = {
        "META-INF/container.xml": CONTAINER_XML,
        "OEBPS/content.opf": _content_opf(book, assets.manifest, vertical),
        "OEBPS/nav.xhtml": _nav_xhtml(book),
        "OEBPS/toc.ncx": _toc_ncx(book),
        "OEBPS/style.css": _style_css(assets, vertical),
    }
    for page in book.pages:
        files[f"OEBPS/{page.href}"] = _juan_xhtml(book, page)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_path, "w") as zf:
        info = zipfile.ZipInfo("mimetype", date_time=(1980, 1, 1, 0, 0, 0))
        info.compress_type = zipfile.ZIP_STORED
        info.external_attr = 0o644 << 16
        zf.writestr(info, "application/epub+zip")
        for name, text in files.items():
            zf.writestr(_zip_info(name), text.encode("utf-8"))
        for name, data in assets.files.items():
            zf.writestr(_zip_info(name), data)
    return out_path


def write_epub(book: Book, out_path: Path, vertical: bool = False) -> Path:
    """Write one EPUB 3 file (with NCX fallback) for a book."""
    assets = _font_assets(_book_chars(book), "woff2")
    return _write_book_epub(book, out_path, vertical, assets)


def _walk_toc(entries: list[TocEntry]):
    for entry in entries:
        yield entry
        yield from _walk_toc(entry.children)


# --- fonts ------------------------------------------------------------------

# The body font is LXGW WenKai Medium (Kindle won't adjust the weight of an
# embedded font, and Regular reads too thin) and Jigmo supplies the handful of
# gaiji it lacks. Both are cut down to the glyphs this book uses: ~0.35 KB per
# character instead of ~1 MB of range subsets, and no reliance on unicode-range
# (which Kindle mishandles). A full font installed on this machine is sliced
# directly; otherwise the cn-font-split subsets are merged first.

_BOOK_FONTS_SCRIPT = """\
import io, json, re, sys
from pathlib import Path

from fontTools import subset
from fontTools.merge import Merger
from fontTools.ttLib import TTFont

FONTS = Path(sys.argv[1])
chars = {ord(char) for char in Path(sys.argv[2]).read_text(encoding="utf-8")}
out = Path(sys.argv[3])
full_fonts = json.loads(Path(sys.argv[4]).read_text(encoding="utf-8"))


def family_faces(family):
    # (subset file, codepoints it covers) pairs from a cn-font-split css
    css = (FONTS / family / f"{family}.css").read_text(encoding="utf-8")
    faces = []
    for block in re.findall(r"@font-face\\{([^}]*)\\}", css):
        url = re.search(r'url\\("?([^")]+)"?\\)', block)
        ranges = re.search(r"unicode-range:([^;]+)", block)
        if not url or not ranges:
            continue
        points = set()
        for part in ranges.group(1).split(","):
            part = part.strip().lstrip("U+")
            low, dash, high = part.partition("-")
            if dash:
                points.update(range(int(low, 16), int(high, 16) + 1))
            elif part:
                points.add(int(part, 16))
        faces.append((Path(url.group(1)).name, points))
    return faces


def trim(font, covered):
    options = subset.Options()
    options.layout_features = ["*"]
    options.notdef_outline = True
    subsetter = subset.Subsetter(options=options)
    subsetter.populate(unicodes=sorted(covered))
    subsetter.subset(font)
    return font


MERGE_DROP = ("GSUB", "GPOS", "GDEF", "vhea", "vmtx")


def merge_fonts(fonts):
    pieces = []
    for index, font in enumerate(fonts):
        # the FSung files disagree on these (GDEF/GSUB present in one, vertical
        # metrics in another), which makes Merger trip; gaiji need outlines only
        for tag in MERGE_DROP:
            if tag in font:
                del font[tag]
        path = out / f"_piece{index}.ttf"
        font.save(str(path))
        pieces.append(str(path))
    merged = io.BytesIO()
    Merger().merge(pieces).save(merged)
    for path in pieces:
        Path(path).unlink()
    merged.seek(0)
    return TTFont(merged)


def merge_subsets(family, wanted):
    # merge the subsets covering `wanted` and keep only those glyphs
    files, covered = [], set()
    for name, points in family_faces(family):
        hit = points & wanted
        if hit:
            files.append(name)
            covered |= hit
    if not covered:
        return set(), None
    fonts = []
    for name in files:
        source = TTFont(str(FONTS / family / name))
        source.flavor = None
        fonts.append(source)
    return covered, trim(merge_fonts(fonts), covered)


def build(stem, family, wanted):
    # installed full fonts are sliced first; whatever they miss comes from the
    # cn-font-split subsets, and the pieces are merged into one face
    pieces, covered = [], set()
    for path in full_fonts.get(stem) or []:
        font = TTFont(path)
        hit = wanted & set(font.getBestCmap() or {})
        if hit:
            pieces.append(trim(font, hit))
            covered |= hit
    remaining = wanted - covered
    if remaining:
        more, font = merge_subsets(family, remaining)
        if font is not None:
            pieces.append(font)
            covered |= more
    if not pieces:
        return set(), None
    return covered, pieces[0] if len(pieces) == 1 else merge_fonts(pieces)


covered, wenkai = build("wenkai", "lxgw-wenkai", chars)
missing = chars - covered
gaiji_covered = set()
if missing:
    gaiji_covered, gaiji = build("gaiji", "jigmo", missing)
else:
    gaiji = None
(out / "uncovered.txt").write_text(
    "".join(chr(cp) for cp in sorted(missing - gaiji_covered)), encoding="utf-8"
)
for stem, font in (("wenkai", wenkai), ("gaiji", gaiji)):
    if font is None:
        continue
    font.save(str(out / f"{stem}.ttf"))
    font.flavor = "woff2"
    font.save(str(out / f"{stem}.woff2"))
"""


# Full fonts to slice instead of merging subsets, in the families the stylesheet
# uses: LXGW WenKai Medium reads better on Kindle, where an embedded font's
# weight cannot be adjusted. Resolved through fontconfig, so a font installed
# under ~/.local/share/fonts is enough. Gaiji: Jigmo, or 全宋體 (FSung) if that
# is what the machine has — FSung-2 holds the extensions past the BMP and
# FSung-p the rest.
_FONT_SOURCES = (
    ("wenkai", (("LXGW WenKai:style=Medium", "LXGW WenKai"),)),
    (
        "gaiji",
        (
            ("Jigmo:style=Regular", "Jigmo"),
            ("FSung\\-2", "FSung-2"),
            ("FSung\\-p", "FSung-p"),
        ),
    ),
)


@lru_cache(maxsize=4)
def _installed_font(query: str, expected: str) -> str:
    """Path to an installed font matching `query`, or "" when there is none.

    fc-match always answers, with a substitute when nothing matches, so the
    returned family list has to be checked before trusting the path.
    """
    if not shutil.which("fc-match"):
        return ""
    result = subprocess.run(
        ["fc-match", "-f", "%{file}\t%{family}", query],
        capture_output=True,
        text=True,
        check=False,
    )
    path, _, families = result.stdout.partition("\t")
    names = {name.strip() for name in families.split(",")}
    if result.returncode == 0 and path and expected in names and Path(path).exists():
        return path
    return ""


def _build_book_fonts(chars: set[str], workdir: Path) -> dict[str, dict[str, bytes]] | None:
    """Subset the reader fonts for one book, using calibre's bundled fontTools.

    Returns {"wenkai": {"ttf": ..., "woff2": ...}, "gaiji": {...}}, either key
    missing when that font has no glyphs for this book, or None when
    calibre-debug is not installed.
    """
    if not shutil.which("calibre-debug"):
        print("  calibre-debug not found; run `sudo dnf install calibre`")
        return None
    script = workdir / "book_fonts.py"
    script.write_text(_BOOK_FONTS_SCRIPT, encoding="utf-8")
    chars_file = workdir / "chars.txt"
    chars_file.write_text("".join(sorted(chars)), encoding="utf-8")
    sources_file = workdir / "sources.json"
    sources = {
        stem: [
            path for query, expected in candidates if (path := _installed_font(query, expected))
        ]
        for stem, candidates in _FONT_SOURCES
    }
    sources_file.write_text(json.dumps(sources), encoding="utf-8")
    result = subprocess.run(
        [
            "calibre-debug",
            str(script),
            str(FONTS_DIR),
            str(chars_file),
            str(workdir),
            str(sources_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        tail = (result.stderr or "").strip().splitlines()
        print(f"  font subsetting failed: {tail[-1] if tail else 'unknown error'}")
        return None
    uncovered_file = workdir / "uncovered.txt"
    if uncovered_file.exists() and uncovered_file.read_text(encoding="utf-8"):
        uncovered = uncovered_file.read_text(encoding="utf-8")
        print(f"  {len(uncovered)} character(s) in neither WenKai nor Jigmo: {uncovered[:20]}")
    fonts: dict[str, dict[str, bytes]] = {}
    for stem in ("wenkai", "gaiji"):
        entry = {}
        for ext in ("ttf", "woff2"):
            path = workdir / f"{stem}.{ext}"
            if path.exists():
                entry[ext] = path.read_bytes()
        if entry:
            fonts[stem] = entry
    return fonts


@lru_cache(maxsize=8)
def _cached_book_fonts(chars_key: str) -> dict[str, dict[str, bytes]] | None:
    """Subset fonts once per character set: EPUB and AZW3 share the glyphs."""
    with tempfile.TemporaryDirectory() as tmp:
        return _build_book_fonts(set(chars_key), Path(tmp))


def _font_assets(chars: set[str], ext: str) -> FontAssets:
    """Fonts for one book: merged WenKai + Jigmo, or range subsets without calibre."""
    fonts = _cached_book_fonts("".join(sorted(chars)))
    if fonts is None:
        print("  font subsetting unavailable; falling back to Jigmo range subsets")
        return _range_assets(chars)
    font_css: list[str] = []
    manifest: list[str] = []
    files: dict[str, bytes] = {}
    for stem, family in (("wenkai", WENKAI_FAMILY), ("gaiji", GAIJI_FAMILY)):
        data = fonts.get(stem, {}).get(ext)
        if not data:
            continue
        name = f"{stem}.{ext}"
        fmt = "woff2" if ext == "woff2" else "truetype"
        media = "font/woff2" if ext == "woff2" else "application/x-font-ttf"
        font_css.append(
            f'@font-face{{font-family:"{family}";src:url("fonts/{name}") '
            f'format("{fmt}");font-weight:400;font-style:normal;}}\n'
        )
        manifest.append(f'    <item id="font-{stem}" href="fonts/{name}" media-type="{media}"/>')
        files[f"OEBPS/fonts/{name}"] = data
    return FontAssets(
        font_css="".join(font_css),
        manifest=manifest,
        files=files,
        body_font=f'"{WENKAI_FAMILY}", serif',
        gaiji_font=f'"{GAIJI_FAMILY}"',
    )


def _range_assets(chars: set[str]) -> FontAssets:
    """Fallback without calibre: Jigmo subsets gated by unicode-range."""
    faces = _select_faces(chars)
    manifest = [
        f'    <item id="font-{Path(face.file).stem[:12]}" href="fonts/{face.file}" '
        'media-type="font/woff2"/>'
        for face in faces
    ]
    files = {
        f"OEBPS/fonts/{face.file}": (JIGMO_CSS.parent / face.file).read_bytes() for face in faces
    }
    return FontAssets(
        font_css=_font_css(faces),
        manifest=manifest,
        files=files,
        body_font=f'"{GAIJI_FAMILY}", "Noto Serif CJK TC", "Source Han Serif TC", serif',
        gaiji_font="inherit",
    )


# --- AZW3 (optional, needs calibre) -----------------------------------------


def write_azw3(book: Book, epub_path: Path, vertical: bool = False) -> Path | None:
    """Write an AZW3 next to the EPUB with calibre for USB sideloading.

    calibre's MOBI/KF8 writer only embeds TTF/OTF (it drops woff2), so this
    rebuilds the book with the TTF fonts in a work directory and converts that.
    """
    exe = shutil.which("ebook-convert")
    if not exe:
        print("  ebook-convert not found; skipping AZW3")
        return None
    out = epub_path.with_suffix(".azw3")
    assets = _font_assets(_book_chars(book), "ttf")
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        source = _write_book_epub(book, workdir / epub_path.name, vertical, assets)
        result = subprocess.run(
            [exe, str(source), str(out), "--output-profile", "kindle_pw3"],
            capture_output=True,
            text=True,
            check=False,
        )
    if result.returncode != 0:
        tail = (result.stderr or "").strip().splitlines()
        print(f"  AZW3 failed for {epub_path.name}: {tail[-1] if tail else 'unknown error'}")
        return None
    return out


# --- CLI --------------------------------------------------------------------


def _output_path(out_dir: Path, text_id: str) -> Path:
    collection = re.match(r"[A-Z]+", text_id)
    subdir = collection.group(0) if collection else "misc"
    return out_dir / subdir / f"{text_id}.epub"


def _build_one(args: tuple[str, str, bool, bool]) -> tuple[str, str, int, str]:
    text_id, out_dir, vertical, azw3 = args
    try:
        book = build_book(text_id)
        path = write_epub(book, _output_path(Path(out_dir), text_id), vertical)
        if azw3:
            write_azw3(book, path, vertical)
        return text_id, str(path), path.stat().st_size, ""
    except Exception as exc:  # noqa: BLE001 - report per-text failures
        return text_id, "", 0, f"{type(exc).__name__}: {exc}"


def _available_collections() -> list[str]:
    return sorted(p.name for p in (CBETA_PATH / "XML").iterdir() if p.is_dir())


def _text_ids_for(collections: list[str]) -> list[str]:
    ids: list[str] = []
    for collection in collections:
        for xml in sorted((CBETA_PATH / "XML" / collection).glob("*/*.xml")):
            stem = re.sub(r"_\d+$", "", xml.stem)
            if stem not in ids:
                ids.append(stem)
    return ids


def main() -> None:
    parser = argparse.ArgumentParser(description="Build EPUB 3 ebooks from CBETA TEI XML")
    parser.add_argument("texts", nargs="*", help="Text IDs, e.g. T10n0293")
    parser.add_argument(
        "--collections",
        nargs="*",
        default=None,
        help="Collection codes to build (e.g. T X TX)",
    )
    parser.add_argument("-o", "--output", default="build/epub", help="Output directory")
    parser.add_argument(
        "--vertical", action="store_true", help="Vertical writing (Kobo / Apple Books)"
    )
    parser.add_argument("--azw3", action="store_true", help="Also convert to AZW3 with calibre")
    parser.add_argument("-j", "--jobs", type=int, default=cpu_count(), help="Worker processes")
    args = parser.parse_args()

    text_ids = list(args.texts)
    if args.collections is not None:
        collections = args.collections or _available_collections()
        for text_id in _text_ids_for(collections):
            if text_id not in text_ids:
                text_ids.append(text_id)
    if not text_ids:
        parser.error("give at least one text id or --collections")

    out_dir = Path(args.output)
    tasks = [(tid, str(out_dir), args.vertical, args.azw3) for tid in text_ids]
    print(f"Building {len(tasks)} EPUB(s) into {out_dir} ...")

    t0 = time.time()
    errors = 0
    total_bytes = 0
    if len(tasks) == 1:
        results = [_build_one(tasks[0])]
    else:
        with Pool(min(args.jobs, len(tasks))) as pool:
            results = list(pool.imap_unordered(_build_one, tasks, chunksize=4))
    for text_id, path, size, error in results:
        if error:
            errors += 1
            print(f"ERR {text_id}: {error}")
        else:
            total_bytes += size
            print(f"OK  {text_id} -> {path} ({size / 1024:.0f} KB)")

    elapsed = time.time() - t0
    print(
        f"\nDone: {len(tasks) - errors} ok, {errors} failed in {elapsed:.1f}s, "
        f"{total_bytes / 1024 / 1024:.1f} MB"
    )


if __name__ == "__main__":
    main()
