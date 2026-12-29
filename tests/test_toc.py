"""Tests for TOC building across juan files."""

from cbeta_reader.toc import build_toc

TEI_HEAD = """<?xml version="1.0" encoding="UTF-8"?>
<TEI xmlns="http://www.tei-c.org/ns/1.0" xmlns:cb="http://www.cbeta.org/ns/1.0">
  <teiHeader><fileDesc><titleStmt><title level="m">測試經</title></titleStmt></fileDesc></teiHeader>
  <text><body>
"""

TEI_TAIL = """  </body></text>
</TEI>
"""


def _write_juan(tmp_path, juan: int, mulu: str = "", context: str = "") -> None:
    """Write a juan file; `context` land before the juan milestone, `mulu` after."""
    body = (
        f'{context}\n<milestone unit="juan" n="{juan}"/>\n{mulu}\n<cb:div><p>經文</p></cb:div>\n'
    )
    path = tmp_path / f"T00n0001_{juan:03d}.xml"
    path.write_text(TEI_HEAD + body + TEI_TAIL, encoding="utf-8")


def _mulu(level: int, mtype: str, text: str) -> str:
    return f'<cb:mulu level="{level}" type="{mtype}">{text}</cb:mulu>'


def test_each_juan_is_a_top_level_entry(tmp_path):
    """Every juan gets its own node, even when it has no mulu entries."""
    _write_juan(tmp_path, 1, _mulu(1, "品", "1 品"))
    _write_juan(tmp_path, 2)
    _write_juan(tmp_path, 3, _mulu(1, "品", "2 品"))

    toc = build_toc(tmp_path, "T00n0001_001.xml")

    assert [e.text for e in toc] == ["卷1", "卷2", "卷3"]
    assert all(e.is_juan for e in toc)
    assert [e.juan for e in toc] == [1, 2, 3]
    assert toc[1].children == []


def test_section_continued_in_next_juan_is_not_repeated(tmp_path):
    """A 品 repeated before the milestone is not listed again in that juan.

    Matches T09n0278: 世間淨眼品 之一 starts in 卷一; 卷二 repeats both before
    its milestone and starts 之二. Only 之二 belongs to 卷二.
    """
    _write_juan(tmp_path, 1, _mulu(1, "品", "1 世間淨眼品") + _mulu(2, "品", "之一"))
    _write_juan(
        tmp_path,
        2,
        mulu=_mulu(2, "品", "之二"),
        context=_mulu(1, "品", "1 世間淨眼品") + _mulu(2, "品", "之一"),
    )

    toc = build_toc(tmp_path, "T00n0001_001.xml")

    # 世間淨眼品 stays as an invisible wrapper so 之二 keeps 之一's depth
    (pin,) = toc[1].children
    assert (pin.text, pin.inherited, pin.anchor) == ("1 世間淨眼品", True, "")
    assert [(c.text, c.anchor) for c in pin.children] == [("之二", "mulu-之二")]


def test_stale_context_from_ended_section_is_dropped(tmp_path):
    """Context for a section that ended in the previous juan leaves no trace.

    Matches T09n0278 卷6: CBETA still repeats 6 菩薩明難品 before the milestone
    although 卷5 closed it, and 卷6 starts 7 淨行品 at the same level.
    """
    _write_juan(
        tmp_path,
        6,
        mulu=_mulu(1, "品", "7 淨行品"),
        context=_mulu(1, "品", "6 菩薩明難品"),
    )
    _write_juan(tmp_path, 7, mulu=_mulu(1, "品", "8 賢首菩薩品"))

    toc = build_toc(tmp_path, "T00n0001_001.xml")

    assert [c.text for c in toc[0].children] == ["7 淨行品"]
    assert [c.text for c in toc[1].children] == ["8 賢首菩薩品"]


def test_inherited_wrapper_keeps_child_depth(tmp_path):
    """A section continued from the previous juan wraps its child at level 2.

    Matches T09n0278 卷3: 盧舍那佛品 started in 卷二, 之一 started in 卷二 and
    之二 starts here — so 之二 must sit one indent deeper, wrapped by the
    (unrendered) 盧舍那佛品.
    """
    _write_juan(
        tmp_path,
        3,
        mulu=_mulu(2, "品", "之二"),
        context=_mulu(1, "品", "2 盧舍那佛品") + _mulu(2, "品", "之一"),
    )

    toc = build_toc(tmp_path, "T00n0001_001.xml")

    (pin,) = toc[0].children
    assert (pin.text, pin.inherited, pin.anchor) == ("2 盧舍那佛品", True, "")
    assert [(c.text, c.level, c.anchor) for c in pin.children] == [("之二", 2, "mulu-之二")]


def test_juan_with_only_inherited_context_is_empty(tmp_path):
    """A juan that only continues previous sections lists no entries.

    Matches G104n2285 卷3, a plain continuation with nothing new starting.
    """
    _write_juan(
        tmp_path,
        3,
        context=_mulu(1, "其他", "一總釋") + _mulu(2, "其他", "二別解"),
    )

    toc = build_toc(tmp_path, "T00n0001_001.xml")

    assert toc[0].text == "卷3"
    assert toc[0].children == []


def test_nesting_and_anchors_within_juan(tmp_path):
    """Levels nest inside their juan; anchors and juan numbers are set."""
    _write_juan(
        tmp_path,
        2,
        _mulu(1, "分", "1 分") + _mulu(2, "經", "1 大本經") + _mulu(3, "", "1"),
    )

    toc = build_toc(tmp_path, "T00n0001_001.xml")
    juan = toc[0]

    assert juan.text == "卷2"
    assert juan.anchor == ""
    (fen,) = juan.children
    assert (fen.text, fen.type, fen.level) == ("1 分", "分", 1)
    assert fen.anchor == "mulu-1 分"
    (jing,) = fen.children
    assert (jing.text, jing.level, jing.juan) == ("1 大本經", 2, 2)
    (pin,) = jing.children
    assert pin.text == "1"
    assert pin.anchor == "mulu-1"


def test_duplicate_entries_within_same_juan_are_dropped(tmp_path):
    """Repeated mulu inside one juan is emitted once."""
    _write_juan(tmp_path, 1, _mulu(1, "品", "1 品") + _mulu(1, "品", "1 品"))

    toc = build_toc(tmp_path, "T00n0001_001.xml")

    assert [c.text for c in toc[0].children] == ["1 品"]


def test_real_entry_same_text_as_inherited_is_kept(tmp_path):
    """A section starting in this juan is not swallowed by an inherited repeat."""
    _write_juan(
        tmp_path,
        2,
        mulu=_mulu(1, "品", "1 品"),
        context=_mulu(1, "品", "1 品"),
    )

    toc = build_toc(tmp_path, "T00n0001_001.xml")

    # The repeated context is dropped, the real entry keeps a unique anchor
    assert [(c.text, c.anchor) for c in toc[0].children] == [("1 品", "mulu-1 品-2")]
