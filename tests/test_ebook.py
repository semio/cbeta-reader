"""Tests for EPUB generation."""

from __future__ import annotations

import posixpath
import re
import shutil
import zipfile
from pathlib import Path

import pytest
from lxml import etree

from cbeta_reader.ebook import (
    JuanPage,
    _epub_id,
    _nav_items,
    _ncx_points,
    build_book,
    write_azw3,
    write_epub,
)
from cbeta_reader.toc import TocEntry

XHTML = "{http://www.w3.org/1999/xhtml}"
OPF = "{http://www.idpf.org/2007/opf}"
DC = "{http://purl.org/dc/elements/1.1/}"
NCX = "{http://www.daisy.org/z3986/2005/ncx/}"
NCNAME = re.compile(r"^[^\W\d][\w.-]*$")

SMALL = "T01n0004"  # one juan, no mulu, no rare characters
NOTES = "T08n0256"  # one juan with inline notes, mulu and rare characters


def _build(tmp_path: Path, text_id: str, vertical: bool = False) -> tuple[Path, dict]:
    path = write_epub(build_book(text_id), tmp_path / f"{text_id}.epub", vertical=vertical)
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        docs = {
            name: etree.fromstring(zf.read(name))
            for name in names
            if name.endswith((".xhtml", ".opf", ".ncx", ".xml"))
        }
        fonts = {name: zf.getinfo(name).file_size for name in names if name.endswith(".woff2")}
    return path, {"names": names, "docs": docs, "fonts": fonts}


def _ids(doc) -> dict[str, str]:
    return {el.get("id"): etree.QName(el).localname for el in doc.iter() if el.get("id")}


def _target(base: str, href: str) -> tuple[str, str]:
    file, _, fragment = href.partition("#")
    if not file:
        return base, fragment
    return posixpath.normpath(posixpath.join(posixpath.dirname(base), file)), fragment


def test_mimetype_is_first_and_stored(tmp_path: Path) -> None:
    path = write_epub(build_book(SMALL), tmp_path / "book.epub")
    with zipfile.ZipFile(path) as zf:
        first = zf.infolist()[0]
        assert first.filename == "mimetype"
        assert first.compress_type == zipfile.ZIP_STORED
        assert zf.read("mimetype") == b"application/epub+zip"


def test_package_documents_manifest_and_spine(tmp_path: Path) -> None:
    _, ctx = _build(tmp_path, SMALL)
    opf = ctx["docs"]["OEBPS/content.opf"]
    assert opf.get("version") == "3.0"
    assert opf.find(f"{OPF}metadata/{DC}title").text == "七佛父母姓字經"
    assert opf.find(f"{OPF}metadata/{DC}language").text == "zh-Hant"

    manifest = {i.get("id"): i.get("href") for i in opf.iter(f"{OPF}item")}
    listed = {f"OEBPS/{href}" for href in manifest.values()}
    on_disk = {name for name in ctx["names"] if name.startswith("OEBPS/")} - {"OEBPS/content.opf"}
    assert listed == on_disk

    spine = [ref.get("idref") for ref in opf.iter(f"{OPF}itemref")]
    assert [manifest[idref] for idref in spine] == ["text/juan-001.xhtml"]


def test_every_link_and_fragment_resolves(tmp_path: Path) -> None:
    _, ctx = _build(tmp_path, NOTES)
    ids = {name: _ids(doc) for name, doc in ctx["docs"].items()}
    for name, doc in ctx["docs"].items():
        if name.endswith(".ncx"):
            refs = [c.get("src") for c in doc.iter(f"{NCX}content")]
        else:
            refs = [
                el.get("href") for el in doc.iter(f"{XHTML}a", f"{XHTML}link") if el.get("href")
            ]
        for href in refs:
            target, fragment = _target(name, href)
            assert target in ctx["names"], f"{href} in {name}"
            if fragment:
                assert fragment in ids.get(target, {}), f"{href} in {name}"


def test_ids_are_valid_and_unique(tmp_path: Path) -> None:
    _, ctx = _build(tmp_path, NOTES)
    for name, doc in ctx["docs"].items():
        if not name.endswith(".xhtml"):
            continue
        seen = [el.get("id") for el in doc.iter() if el.get("id")]
        assert len(seen) == len(set(seen)), name
        assert all(NCNAME.match(i) for i in seen), name


def test_inline_notes_become_footnotes(tmp_path: Path) -> None:
    _, ctx = _build(tmp_path, NOTES)
    juan = ctx["docs"]["OEBPS/text/juan-001.xhtml"]
    assert not juan.findall(f".//{XHTML}span[@class='inline-note']")
    refs = {a.get("id") for a in juan.iter(f"{XHTML}a") if a.get("class") == "noteref"}
    notes = {a.get("id") for a in juan.iter(f"{XHTML}aside") if a.get("class") == "footnote"}
    assert len(refs) > 0
    assert len(refs) == len(notes)


def test_rare_characters_get_embedded_font_subsets(tmp_path: Path) -> None:
    _, ctx = _build(tmp_path, NOTES)
    assert ctx["fonts"], "expected Jigmo subsets for a text with rare characters"
    opf = ctx["docs"]["OEBPS/content.opf"]
    manifest = {i.get("href") for i in opf.iter(f"{OPF}item")}
    style = zipfile.ZipFile(tmp_path / f"{NOTES}.epub").read("OEBPS/style.css").decode()
    for name in ctx["fonts"]:
        assert f"fonts/{Path(name).name}" in manifest
        assert f'url("fonts/{Path(name).name}")' in style


def test_plain_text_gets_body_font_only(tmp_path: Path) -> None:
    _, ctx = _build(tmp_path, SMALL)
    assert list(ctx["fonts"]) == ["OEBPS/fonts/wenkai.woff2"]  # no gaiji needed


def test_vertical_orientation(tmp_path: Path) -> None:
    _, ctx = _build(tmp_path, SMALL, vertical=True)
    opf = ctx["docs"]["OEBPS/content.opf"]
    assert opf.find(f"{OPF}spine").get("page-progression-direction") == "rtl"
    style = zipfile.ZipFile(tmp_path / f"{SMALL}.epub").read("OEBPS/style.css").decode()
    assert "writing-mode: vertical-rl" in style


def test_epub_id_sanitizes_punctuation() -> None:
    assert _epub_id("mulu-大周新譯序") == "mulu-大周新譯序"
    assert _epub_id("mulu-1 序") == "mulu-1_序"
    assert _epub_id("123") == "id-123"


def test_inherited_toc_entry_is_a_label_not_a_link() -> None:
    page = JuanPage(juan=2, body="", anchor_map={"mulu-之二": "mulu-之二"})
    entries = [
        TocEntry(
            level=1,
            text="1 世間淨眼品",
            type="品",
            juan=2,
            inherited=True,
            children=[
                TocEntry(level=2, text="之二", type="品", juan=2, anchor="mulu-之二"),
            ],
        ),
    ]
    nav = _nav_items(entries, {2: page})
    assert "<span>1 世間淨眼品</span><ol>" in nav
    assert 'href="text/juan-002.xhtml#mulu-之二"' in nav

    state = {"order": 0, "depth": 0}
    ncx = _ncx_points(entries, {2: page}, state)
    assert "1 世間淨眼品" not in ncx
    assert 'src="text/juan-002.xhtml#mulu-之二"' in ncx
    assert state["depth"] == 1


@pytest.mark.skipif(shutil.which("ebook-convert") is None, reason="calibre not installed")
def test_azw3_keeps_the_embedded_fonts(tmp_path: Path) -> None:
    """calibre drops woff2 on MOBI output, so fonts are converted to TTF first."""
    book = build_book(NOTES)
    path = write_epub(book, tmp_path / f"{NOTES}.epub")
    azw3 = write_azw3(book, path)
    assert azw3 is not None and azw3.exists()
    data = azw3.read_bytes()
    assert data.count(b"FONT") > 0, "AZW3 has no embedded font records"
